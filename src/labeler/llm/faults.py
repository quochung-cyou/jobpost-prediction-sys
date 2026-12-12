from __future__ import annotations

import json
import logging
import os
import random
import threading
import time
from collections import Counter
from dataclasses import replace
from typing import Any

from labeler.llm.client import LLMBadRequest, LLMResponse, LLMUnavailable

log = logging.getLogger(__name__)
FAULTS = ("throttle", "server_error", "timeout", "connection", "malformed", "refusal", "access_denied", "rejected")
SETTINGS = {"latency_ms", "jitter_ms", "recorded_latency_scale", "timeout_wait_ms", "script", "only_models", "seed", "latency_counts",
            "served_model", "prompt_cache", "system_nonce"}


class FaultyClient:
    def __init__(self, inner: Any, plan: dict[str, Any] | None = None, *, sleep=time.sleep):
        plan = dict(plan or {})
        unknown = set(plan) - set(FAULTS) - SETTINGS
        if unknown:
            raise ValueError(f"unknown fault settings {sorted(unknown)}")
        self.inner = inner
        self.plan = plan
        self.sleep = sleep
        self.rng = random.Random(plan.get("seed", 0))
        self.script = list(plan.get("script") or [])
        self.only = set(plan.get("only_models") or [])
        self._lock = threading.Lock()
        self.calls = 0
        self.injected: Counter[str] = Counter()
        self._prefixes: set[str] = set()

    def set_plan(self, plan: dict[str, Any]) -> None:
        fresh = FaultyClient(self.inner, plan, sleep=self.sleep)
        with self._lock:
            self.plan, self.rng, self.script, self.only = fresh.plan, fresh.rng, fresh.script, fresh.only

    def __getattr__(self, name: str) -> Any:
        return getattr(self.inner, name)

    def _pick(self, model_key: str) -> str | None:
        with self._lock:
            self.calls += 1
            if self.only and model_key not in self.only:
                return None
            if self.script:
                return self.script.pop(0)
            for name in FAULTS:
                p = float(self.plan.get(name, 0.0))
                if p and self.rng.random() < p:
                    return name
            return None

    def create(self, model_key: str, body: dict, timeout_s: float = 30.0, tag: str = "", **route: Any) -> LLMResponse:
        fault = self._pick(model_key)
        if fault is not None:
            with self._lock:
                self.injected[fault] += 1
        if fault == "throttle":
            raise LLMUnavailable(f"{model_key}: injected ThrottlingException", kind="throttle", status=429)
        if fault == "server_error":
            raise LLMUnavailable(f"{model_key}: injected HTTP 500", kind="server", status=500)
        if fault == "connection":
            raise LLMUnavailable(f"{model_key}: injected connection reset", kind="connection")
        if fault == "timeout":
            self.sleep(min(timeout_s, float(self.plan.get("timeout_wait_ms", 50.0)) / 1000))
            raise LLMUnavailable(f"{model_key}: injected timeout after {timeout_s:.1f} s", kind="timeout")
        if fault == "access_denied":
            raise LLMBadRequest(f"{model_key}: injected HTTP 403 AccessDeniedException", status=403)
        if fault == "rejected":
            raise LLMBadRequest(f"{model_key}: injected HTTP 400 request rejected (ValidationException)", status=400)
        if self.plan.get("system_nonce"):
            body = self._nonce(body)
        resp = self.inner.create(model_key, body, timeout_s=timeout_s, tag=tag, **route)
        if self.plan.get("prompt_cache"):
            self._cache(model_key, body, resp)
        delay_ms = float(self.plan.get("latency_ms", 0.0))
        if self.plan.get("jitter_ms"):
            with self._lock:
                delay_ms += self.rng.uniform(0.0, float(self.plan["jitter_ms"]))
        if self.plan.get("recorded_latency_scale"):
            delay_ms += float(self.plan["recorded_latency_scale"]) * resp.usage.latency_ms
        if delay_ms > 0:
            if delay_ms / 1000 > timeout_s:
                self.sleep(max(0.0, timeout_s))
                with self._lock:
                    self.injected["latency_timeout"] += 1
                raise LLMUnavailable(f"{model_key}: injected latency of {delay_ms:.0f} ms ran past the call timeout "
                                     f"({timeout_s:.1f} s)", kind="timeout")
            self.sleep(delay_ms / 1000)
            resp.usage.wall_ms += delay_ms
            if self.plan.get("latency_counts"):
                resp.usage.latency_ms += delay_ms
        if self.plan.get("served_model"):
            resp.usage.served_model = str(self.plan["served_model"])
        if fault == "malformed":
            return replace(resp, content=[{"type": "text", "text": '{"sections": {"truncated'}], stop_reason="end_turn")
        if fault == "refusal":
            return replace(resp, content=[{"type": "text", "text": ""}], stop_reason="refusal")
        return resp

    def _nonce(self, body: dict) -> dict:
        system = body.get("system")
        if not isinstance(system, list) or not system or not isinstance(system[0], dict):
            return body
        with self._lock:
            n = self.calls
        first = dict(system[0])
        first["text"] = f"{first.get('text', '')}{n}"
        return dict(body) | {"system": [first, *system[1:]]}

    def _cache(self, model_key: str, body: dict, resp: LLMResponse) -> None:
        from labeler.llm.client import prefix_key

        key = prefix_key(model_key, body)
        if key is None:
            return
        tokens = sum(len(str(b.get("text", ""))) for b in body.get("system", []) if isinstance(b, dict)) // 4
        with self._lock:
            hit = key in self._prefixes
            self._prefixes.add(key)
        u = resp.usage
        u.cache_read_tokens, u.cache_write_tokens = (tokens, 0) if hit else (0, tokens)

    def stats(self) -> dict[str, Any]:
        with self._lock:
            return {"calls": self.calls, "injected": dict(self.injected)}


def from_env(inner: Any) -> Any:
    raw = os.environ.get("LABELER_LLM_FAULTS", "").strip()
    if not raw:
        return inner
    plan = json.loads(raw)
    log.warning("LABELER_LLM_FAULTS is set: model calls get injected faults %s", plan)
    return FaultyClient(inner, plan)
