from __future__ import annotations

import json
import threading
from collections.abc import Callable
from typing import Any

Builder = Callable[[dict[str, Any]], tuple[Any, str]]


class EngineOptionError(Exception):
    ...


def option_of(raw: Any) -> dict[str, Any] | None:
    if raw is None or raw == "":
        return None
    if isinstance(raw, str):
        try:
            raw = json.loads(raw)
        except ValueError as exc:
            raise EngineOptionError(f"unreadable engine option: {exc}") from exc
    if not isinstance(raw, dict) or not isinstance(raw.get("kwargs", {}), dict):
        raise EngineOptionError(f"an engine option is {{'name', 'kwargs'}}, got {raw!r}"[:300])
    if not raw.get("kwargs"):
        return None
    return {"name": str(raw.get("name") or "option"), "kwargs": dict(raw["kwargs"])}


def dumps(option: dict[str, Any] | None) -> str | None:
    return None if option is None else json.dumps(option, sort_keys=True, ensure_ascii=False)


class EngineVariants:
    def __init__(self, base: Any, base_hash: str, build: Builder | None = None):
        self.base = base
        self.base_hash = base_hash
        self._build = build
        self._cache: dict[str, tuple[Any, str]] = {}
        self._lock = threading.Lock()

    def get(self, option: dict[str, Any] | None) -> tuple[Any, str]:
        if option is None:
            return self.base, self.base_hash
        key = json.dumps(option["kwargs"], sort_keys=True, ensure_ascii=False)
        with self._lock:
            hit = self._cache.get(key)
            if hit is not None:
                return hit
            if self._build is None:
                raise EngineOptionError(f"engine option {option['name']!r}: this process cannot build engine variants")
            try:
                built = self._build(dict(option["kwargs"]))
            except Exception as exc:
                raise EngineOptionError(f"engine option {option['name']!r} cannot be built: {type(exc).__name__}: {exc}") from exc
            self._cache[key] = built
            return built

    def hash_of(self, option: dict[str, Any] | None) -> str | None:
        try:
            return self.get(option)[1]
        except EngineOptionError:
            return None

    def built(self) -> dict[str, str]:
        with self._lock:
            return {k: v[1] for k, v in self._cache.items()}
