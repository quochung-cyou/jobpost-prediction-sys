from __future__ import annotations

import datetime as dt
import email.utils
import hashlib
import json
import logging
import os
import random
import threading
import time
from collections.abc import Callable
from dataclasses import asdict, dataclass, field
from enum import StrEnum
from functools import lru_cache
from pathlib import Path
from typing import Any

import anthropic

from labeler import ARTIFACTS_DIR
from labeler.llm.cache import ReplayCache, request_key
from labeler.llm.config import model_ids
from labeler.pricing import call_cost

SPEND_LOG = ARTIFACTS_DIR / "llm_cache" / "spend.jsonl"
REGION = os.environ.get("LABELER_AWS_REGION") or os.environ.get("AWS_REGION") or "us-west-2"
MAX_CONCURRENCY_PER_MODEL = 8
PREFIX_TTL_S = 240.0
PREFIX_FAIL_HOLD_S = 30.0
MIN_ATTEMPT_S = 1.0
MAX_RETRIES = 0
CALL_RETRIES = 2
log = logging.getLogger("labeler.llm")


def prefix_key(model_id: str, body: dict) -> str | None:
    system = body.get("system")
    if not isinstance(system, list) or not any(
        isinstance(b, dict) and b.get("cache_control") for b in system
    ):
        return None
    fmt = (body.get("output_config") or {}).get("format")
    payload = {"model": model_id, "tools": body.get("tools"), "format": fmt, "system": system}
    return hashlib.sha256(json.dumps(payload, sort_keys=True, ensure_ascii=False).encode()).hexdigest()


class Mode(StrEnum):
    LIVE = "live"
    RECORD = "record"
    REPLAY = "replay"


class LLMUnavailable(Exception):
    default_kind = "unavailable"

    def __init__(
        self, message: str = "", *, kind: str | None = None, status: int | None = None, retry_after_s: float | None = None
    ):
        super().__init__(message)
        self.kind = kind or self.default_kind
        self.status = status
        self.retry_after_s = retry_after_s
        self.partial_run = None


class CircuitOpen(LLMUnavailable):
    default_kind = "circuit_open"


class ReplayMiss(LLMUnavailable):
    default_kind = "replay_miss"


class LLMBadRequest(Exception):
    def __init__(self, message: str = "", *, status: int | None = None):
        super().__init__(message)
        self.status = status


@dataclass
class CallUsage:
    model: str
    input_tokens: int = 0
    output_tokens: int = 0
    cache_read_tokens: int = 0
    cache_write_tokens: int = 0
    cost_usd: float = 0.0
    latency_ms: float = 0.0
    wall_ms: float = 0.0
    replayed: bool = False
    served_model: str | None = None
    request_id: str | None = None

    def to_dict(self) -> dict:
        return asdict(self)


@dataclass
class LLMResponse:
    model: str
    key: str
    content: list[dict]
    stop_reason: str | None
    usage: CallUsage

    def text(self) -> str:
        return "".join(b.get("text", "") for b in self.content if b.get("type") == "text")

    def tool_uses(self) -> list[dict]:
        return [b for b in self.content if b.get("type") == "tool_use"]

    def assistant_content(self) -> list[dict]:
        out = []
        for b in self.content:
            if b.get("type") == "thinking" and not b.get("signature"):
                continue
            if b.get("type") == "redacted_thinking" and not b.get("data"):
                continue
            out.append(b)
        return out


@dataclass
class _Breaker:
    threshold: int = 5
    cooldown_s: float = 30.0
    failures: int = 0
    open_until: float = 0.0
    lock: threading.Lock = field(default_factory=threading.Lock)

    def check(self, model: str) -> None:
        with self.lock:
            if self.failures >= self.threshold and time.monotonic() < self.open_until:
                raise CircuitOpen(f"circuit open for {model} ({self.failures} consecutive failures)")

    def success(self) -> None:
        with self.lock:
            self.failures = 0

    def failure(self) -> None:
        with self.lock:
            self.failures += 1
            if self.failures >= self.threshold:
                self.open_until = time.monotonic() + self.cooldown_s


@dataclass
class _Prefix:
    lock: threading.Lock = field(default_factory=threading.Lock)
    last_use: float = -1e9
    failed_at: float = -1e9

    def cold(self, now: float) -> bool:
        return now - self.last_use >= PREFIX_TTL_S and now - self.failed_at >= PREFIX_FAIL_HOLD_S


def _retry_after(exc: Exception) -> float | None:
    headers = getattr(getattr(exc, "response", None), "headers", None)
    if headers is None:
        return None
    try:
        ms = headers.get("retry-after-ms")
        if ms is not None:
            return max(0.0, float(ms) / 1000)
        raw = headers.get("retry-after")
        if raw is None:
            return None
        try:
            return max(0.0, float(raw))
        except ValueError:
            parsed = email.utils.parsedate_tz(raw)
            return max(0.0, email.utils.mktime_tz(parsed) - time.time()) if parsed else None
    except (TypeError, ValueError):
        return None


def _usage_from(model_key: str, usage: dict) -> CallUsage:
    u = CallUsage(
        model=model_key,
        input_tokens=int(usage.get("input_tokens") or 0),
        output_tokens=int(usage.get("output_tokens") or 0),
        cache_read_tokens=int(usage.get("cache_read_input_tokens") or 0),
        cache_write_tokens=int(usage.get("cache_creation_input_tokens") or 0),
    )
    u.cost_usd = call_cost(
        model_key, u.input_tokens, u.output_tokens, u.cache_read_tokens, u.cache_write_tokens
    )
    return u


def _block_dict(block: Any) -> dict:
    d = block.model_dump(mode="json", exclude_none=True)
    return d


class LLMClient:
    def __init__(
        self,
        mode: Mode | str | None = None,
        cache: ReplayCache | None = None,
        max_retries: int = MAX_RETRIES,
        sdk_client: Any = None,
        spend_log: Path | None = SPEND_LOG,
        breaker: bool = True,
        retry_base_s: float = 0.5,
        retry_cap_s: float = 8.0,
        sleep: Callable[[float], None] = time.sleep,
        retries: int = CALL_RETRIES,
    ):
        self.mode = Mode(mode or os.environ.get("LABELER_LLM_MODE", Mode.REPLAY))
        self.cache = cache or ReplayCache()
        self.sdk_max_retries = max(0, max_retries)
        self.retries = max(0, retries)
        self.retry_base_s = retry_base_s
        self.retry_cap_s = retry_cap_s
        self._sleep = sleep
        self._sdk = sdk_client
        self._sdk_lock = threading.Lock()
        self._regional: dict[str, Any] = {}
        self.use_breaker = breaker
        self._breakers: dict[str, _Breaker] = {}
        self._sems: dict[str, threading.BoundedSemaphore] = {}
        self._lock = threading.Lock()
        self.spend_log = spend_log
        self.metering_errors = 0
        self._prefixes: dict[str, _Prefix] = {}

    @property
    def sdk(self) -> Any:
        with self._sdk_lock:
            if self._sdk is None:
                self._sdk = anthropic.AnthropicBedrock(aws_region=REGION, max_retries=self.sdk_max_retries)
            return self._sdk

    def sdk_for(self, region: str | None) -> Any:
        if region is None or region == REGION:
            return self.sdk
        with self._sdk_lock:
            if region not in self._regional:
                self._regional[region] = anthropic.AnthropicBedrock(aws_region=region, max_retries=self.sdk_max_retries)
            return self._regional[region]

    def _breaker(self, model_key: str) -> _Breaker:
        with self._lock:
            return self._breakers.setdefault(model_key, _Breaker())

    def _sem(self, model_key: str) -> threading.BoundedSemaphore:
        with self._lock:
            return self._sems.setdefault(model_key, threading.BoundedSemaphore(MAX_CONCURRENCY_PER_MODEL))

    @staticmethod
    def model_id(model_key: str) -> str:
        ids = model_ids()
        if model_key not in ids:
            raise ValueError(f"unknown model {model_key!r}; config/pricing.yaml lists {sorted(ids)}")
        return ids[model_key]

    def available(self, model_key: str) -> bool:
        b = self._breaker(model_key)
        return not (b.failures >= b.threshold and time.monotonic() < b.open_until)

    def create(
        self,
        model_key: str,
        body: dict,
        timeout_s: float = 30.0,
        tag: str = "",
        *,
        region: str | None = None,
        profile_id: str | None = None,
    ) -> LLMResponse:
        model_id = self.model_id(model_key)
        key = request_key(model_id, body)
        send_id = profile_id or model_id
        t0 = time.perf_counter()
        if self.mode != Mode.LIVE:
            entry = self.cache.get(key)
            if entry is not None:
                usage = _usage_from(model_key, entry["usage"])
                usage.latency_ms = float(entry.get("latency_ms", 0.0))
                usage.wall_ms = (time.perf_counter() - t0) * 1000
                usage.replayed = True
                return LLMResponse(model_key, key, entry["content"], entry["stop_reason"], usage)
            if self.mode == Mode.REPLAY:
                raise ReplayMiss(
                    f"no cached response for {model_key} request {key[:12]} (LABELER_LLM_MODE=replay)"
                )

        route = (region, send_id)
        budget_end = t0 + max(0.0, timeout_s)
        pk = prefix_key(model_id, body)
        if pk is None:
            return self._send(model_key, model_id, key, body, budget_end, tag, t0, route)
        pk = f"{pk}:{region or REGION}:{send_id}"
        with self._lock:
            prefix = self._prefixes.setdefault(pk, _Prefix())
        if prefix.cold(time.monotonic()):
            got = prefix.lock.acquire(timeout=max(0.0, budget_end - time.perf_counter()))
            try:
                if got and prefix.cold(time.monotonic()):
                    try:
                        resp = self._send(model_key, model_id, key, body, budget_end, tag, t0, route)
                    except Exception:
                        prefix.failed_at = time.monotonic()
                        raise
                    prefix.last_use = time.monotonic()
                    return resp
            finally:
                if got:
                    prefix.lock.release()
        resp = self._send(model_key, model_id, key, body, budget_end, tag, t0, route)
        prefix.last_use = time.monotonic()
        return resp

    def _send(
        self,
        model_key: str,
        model_id: str,
        key: str,
        body: dict,
        budget_end: float,
        tag: str,
        t0: float,
        route: tuple[str | None, str] | None = None,
    ) -> LLMResponse:
        region, send_id = route or (None, model_id)
        breaker = self._breaker(model_key)
        attempt = 0
        while True:
            if self.use_breaker:
                breaker.check(model_key)
            try:
                resp, latency_ms = self._attempt(model_key, body, budget_end, region, send_id)
            except LLMUnavailable as err:
                breaker.failure()
                attempt += 1
                left = budget_end - time.perf_counter()
                if attempt > self.retries or left < MIN_ATTEMPT_S:
                    raise
                wait = err.retry_after_s
                if wait is None:
                    wait = random.uniform(0.0, min(self.retry_cap_s, self.retry_base_s * 2**attempt))
                if wait > left - MIN_ATTEMPT_S:
                    raise
                self._sleep(wait)
                continue
            break
        breaker.success()

        content = [_block_dict(b) for b in resp.content]
        raw_usage = resp.usage.model_dump(mode="json", exclude_none=True) if resp.usage else {}
        keep = ("input_tokens", "output_tokens", "cache_read_input_tokens", "cache_creation_input_tokens")
        raw_usage = {k: raw_usage.get(k, 0) or 0 for k in keep}
        usage = _usage_from(model_key, raw_usage)
        usage.latency_ms = latency_ms
        usage.wall_ms = (time.perf_counter() - t0) * 1000
        served = getattr(resp, "model", None)
        usage.served_model = served if isinstance(served, str) else None
        rid = getattr(resp, "_request_id", None) or getattr(resp, "id", None)
        usage.request_id = rid if isinstance(rid, str) else None
        if self.mode == Mode.RECORD:
            try:
                self.cache.put(key, model_id, content, resp.stop_reason, raw_usage, latency_ms)
            except Exception:
                self.metering_errors += 1
                log.exception("record mode: could not store the answer for %s in the replay cache", key[:12])
        self._log_spend(key, usage, resp.stop_reason, tag)
        return LLMResponse(model_key, key, content, resp.stop_reason, usage)

    def _attempt(self, model_key: str, body: dict, budget_end: float, region: str | None, send_id: str) -> tuple[Any, float]:
        sem = self._sem(model_key)
        if not sem.acquire(timeout=max(0.0, budget_end - time.perf_counter())):
            raise LLMUnavailable(f"{model_key}: no free client slot within the call budget", kind="timeout")
        try:
            left = budget_end - time.perf_counter()
            if left < MIN_ATTEMPT_S / 2:
                raise LLMUnavailable(f"{model_key}: call budget used up before the request", kind="timeout")
            t1 = time.perf_counter()
            try:
                resp = self.sdk_for(region).messages.create(
                    model=send_id,
                    **body,
                    timeout=anthropic.Timeout(left, connect=min(5.0, left)),
                )
            except (
                anthropic.APIConnectionError,
                anthropic.RateLimitError,
                anthropic.InternalServerError,
            ) as exc:
                if isinstance(exc, anthropic.RateLimitError):
                    kind, status = "throttle", 429
                elif isinstance(exc, anthropic.InternalServerError):
                    kind, status = "server", exc.status_code
                else:
                    kind, status = ("timeout" if isinstance(exc, anthropic.APITimeoutError) else "connection"), None
                raise LLMUnavailable(
                    f"{model_key}: {type(exc).__name__}: {exc}", kind=kind, status=status, retry_after_s=_retry_after(exc)
                ) from exc
            except anthropic.APIStatusError as exc:
                if exc.status_code in (408, 409, 429) or exc.status_code >= 500:
                    kind = "timeout" if exc.status_code == 408 else ("throttle" if exc.status_code in (409, 429) else "server")
                    raise LLMUnavailable(
                        f"{model_key}: HTTP {exc.status_code}: {exc}", kind=kind, status=exc.status_code, retry_after_s=_retry_after(exc)
                    ) from exc
                raise LLMBadRequest(f"{model_key}: HTTP {exc.status_code}: {exc}", status=exc.status_code) from exc
            return resp, (time.perf_counter() - t1) * 1000
        finally:
            sem.release()

    def _log_spend(self, key: str, usage: CallUsage, stop_reason: str | None, tag: str) -> None:
        try:
            self._write_spend(key, usage, stop_reason, tag)
        except Exception:
            self.metering_errors += 1
            log.exception("could not append to the spend log %s", self.spend_log)

    def _write_spend(self, key: str, usage: CallUsage, stop_reason: str | None, tag: str) -> None:
        if not self.spend_log:
            return
        row = {
            "ts": dt.datetime.now(dt.UTC).isoformat(timespec="seconds"),
            "model": usage.model,
            "tag": tag,
            "key": key[:16],
            "in": usage.input_tokens,
            "out": usage.output_tokens,
            "cache_read": usage.cache_read_tokens,
            "cache_write": usage.cache_write_tokens,
            "usd": round(usage.cost_usd, 6),
            "ms": round(usage.latency_ms),
            "stop": stop_reason,
        }
        self.spend_log.parent.mkdir(parents=True, exist_ok=True)
        with self._lock, self.spend_log.open("a") as f:
            f.write(json.dumps(row) + "\n")


@lru_cache(maxsize=1)
def get_client() -> LLMClient:
    return LLMClient()
