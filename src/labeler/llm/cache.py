from __future__ import annotations

import hashlib
import json
import os
import threading
from pathlib import Path
from typing import Any

from labeler import ARTIFACTS_DIR

DEFAULT_DIR = ARTIFACTS_DIR / "llm_cache"
THINKING_TYPES = ("thinking", "redacted_thinking")


def canonical(obj: Any) -> str:
    return json.dumps(obj, sort_keys=True, ensure_ascii=False, separators=(",", ":"))


def _strip_thinking(messages: list[dict]) -> list[dict]:
    out = []
    for m in messages:
        content = m.get("content")
        if isinstance(content, list):
            content = [b for b in content if not (isinstance(b, dict) and b.get("type") in THINKING_TYPES)]
        out.append({**m, "content": content})
    return out


def request_key(model_id: str, body: dict) -> str:
    keyed = dict(body)
    if "messages" in keyed:
        keyed["messages"] = _strip_thinking(keyed["messages"])
    return hashlib.sha256(canonical({"model": model_id, "body": keyed}).encode()).hexdigest()


def compact_content(content: list[dict]) -> list[dict]:
    out = []
    for b in content:
        if b.get("type") == "thinking":
            out.append({"type": "thinking", "thinking": "", "signature": ""})
        elif b.get("type") == "redacted_thinking":
            out.append({"type": "redacted_thinking", "data": ""})
        else:
            out.append(b)
    return out


class ReplayCache:
    def __init__(self, directory: Path | None = None, fallbacks: list[Path] | None = None):
        env_dir = os.environ.get("LABELER_LLM_CACHE")
        self.dir = Path(directory or env_dir or DEFAULT_DIR)
        if fallbacks is None:
            raw = os.environ.get("LABELER_LLM_CACHE_FALLBACK", "")
            fallbacks = [Path(p) for p in raw.split(":") if p]
        self.fallbacks = [p for p in fallbacks if p.resolve() != self.dir.resolve()]
        self._lock = threading.Lock()

    def _path(self, root: Path, key: str) -> Path:
        return root / key[:2] / f"{key}.json"

    def get(self, key: str) -> dict | None:
        path = self._path(self.dir, key)
        if path.exists():
            return json.loads(path.read_text())
        for root in self.fallbacks:
            alt = self._path(root, key)
            if alt.exists():
                entry = json.loads(alt.read_text())
                self._write(path, entry)
                return entry
        return None

    def put(
        self,
        key: str,
        model_id: str,
        content: list[dict],
        stop_reason: str | None,
        usage: dict,
        latency_ms: float,
    ) -> dict:
        entry = {
            "key": key,
            "model": model_id,
            "content": compact_content(content),
            "stop_reason": stop_reason,
            "usage": usage,
            "latency_ms": round(latency_ms, 1),
        }
        self._write(self._path(self.dir, key), entry)
        return entry

    def _write(self, path: Path, entry: dict) -> None:
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_suffix(f".tmp{threading.get_ident()}")
        tmp.write_text(canonical(entry))
        with self._lock:
            tmp.replace(path)

    def stats(self) -> dict:
        files = list(self.dir.glob("??/*.json"))
        return {"dir": str(self.dir), "entries": len(files), "bytes": sum(f.stat().st_size for f in files)}
