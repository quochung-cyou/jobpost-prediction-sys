from __future__ import annotations

import random
import threading
import time
from collections.abc import Callable
from dataclasses import dataclass
from enum import StrEnum
from typing import Any

from labeler.app.db import OperationalError
from labeler.llm.client import CircuitOpen, LLMBadRequest, LLMUnavailable, ReplayMiss


class Category(StrEnum):
    RETRYABLE = "retryable"
    PERMANENT = "permanent"
    OUTPUT = "output"


@dataclass(frozen=True)
class ErrorInfo:
    category: Category
    kind: str
    error_class: str
    message: str
    status: int | None = None

    @property
    def retryable(self) -> bool:
        return self.category == Category.RETRYABLE

    def to_dict(self) -> dict[str, Any]:
        return {"category": self.category.value, "kind": self.kind, "error_class": self.error_class,
                "message": self.message[:500], "status": self.status}


class PermanentCallError(LLMUnavailable):
    default_kind = "bad_request"

    def __init__(self, message: str, kind: str = "bad_request", status: int | None = None):
        super().__init__(message, kind=kind, status=status)


def error_from(info: dict[str, Any]) -> LLMUnavailable:
    kind = info.get("kind") or "unavailable"
    msg = info.get("message") or kind
    if kind == "replay_miss":
        return ReplayMiss(msg)
    if kind == "circuit_open":
        return CircuitOpen(msg)
    if info.get("category") == Category.PERMANENT:
        return PermanentCallError(msg, kind=kind, status=info.get("status"))
    return LLMUnavailable(msg, kind=kind, status=info.get("status"))


RETRYABLE_KINDS = frozenset({"throttle", "server", "timeout", "connection", "circuit_open", "rate_limit", "unavailable", "db_unavailable"})
PERMANENT_KINDS = frozenset({"access", "bad_request", "replay_miss", "poison", "internal"})
TIME_RETRY_KINDS = frozenset({"throttle", "circuit_open", "rate_limit"})


def classify(exc: BaseException) -> ErrorInfo:
    name = type(exc).__name__
    msg = str(exc)
    if isinstance(exc, ReplayMiss):
        return ErrorInfo(Category.PERMANENT, "replay_miss", name, msg)
    if isinstance(exc, CircuitOpen):
        return ErrorInfo(Category.RETRYABLE, "circuit_open", name, msg)
    if isinstance(exc, PermanentCallError):
        return ErrorInfo(Category.PERMANENT, exc.kind, name, msg, exc.status)
    if isinstance(exc, LLMUnavailable):
        kind = getattr(exc, "kind", "unavailable") or "unavailable"
        status = getattr(exc, "status", None)
        if kind in PERMANENT_KINDS:
            return ErrorInfo(Category.PERMANENT, kind, name, msg, status)
        return ErrorInfo(Category.RETRYABLE, kind, name, msg, status)
    if isinstance(exc, LLMBadRequest):
        status = getattr(exc, "status", None)
        return ErrorInfo(Category.PERMANENT, "access" if status in (401, 403) else "bad_request", name, msg, status)
    from labeler.app.jobs.envelope import EnvelopeError

    if isinstance(exc, EnvelopeError):
        return ErrorInfo(Category.PERMANENT, "poison", name, msg)
    if isinstance(exc, TimeoutError):
        return ErrorInfo(Category.RETRYABLE, "timeout", name, msg)
    if isinstance(exc, OperationalError):
        return ErrorInfo(Category.RETRYABLE, "db_unavailable", name, msg)
    if isinstance(exc, ConnectionError | OSError):
        return ErrorInfo(Category.RETRYABLE, "connection", name, msg)
    return ErrorInfo(Category.PERMANENT, "internal", name, msg)


OUTPUT_STATUSES = frozenset({"malformed", "refusal", "rejected"})


def full_jitter(attempt: int, base_s: float, cap_s: float, rng: random.Random | None = None) -> float:
    r = rng or random
    return r.uniform(0.0, min(cap_s, base_s * 2 ** max(1, attempt)))


@dataclass
class Permit:
    probe: bool = False


class CircuitBreaker:
    def __init__(
        self,
        key: str,
        *,
        failure_threshold: int = 5,
        cooldown_s: float = 30.0,
        max_cooldown_s: float = 300.0,
        half_open_probes: int = 1,
        clock: Callable[[], float] = time.monotonic,
    ):
        self.key = key
        self.failure_threshold = max(1, failure_threshold)
        self.base_cooldown_s = cooldown_s
        self.max_cooldown_s = max(cooldown_s, max_cooldown_s)
        self.half_open_probes = max(1, half_open_probes)
        self.clock = clock
        self._lock = threading.Lock()
        self._state = "closed"
        self.failures = 0
        self.cooldown_s = cooldown_s
        self.open_until = 0.0
        self.probes = 0
        self.opened = 0
        self.last_failure_at: float | None = None
        self.last_success_at: float | None = None

    @property
    def state(self) -> str:
        with self._lock:
            return self._state_locked()

    def _state_locked(self) -> str:
        if self._state == "open" and self.clock() >= self.open_until:
            self._state, self.probes = "half_open", 0
        return self._state

    def acquire(self) -> Permit | None:
        with self._lock:
            state = self._state_locked()
            if state == "closed":
                return Permit()
            if state == "half_open" and self.probes < self.half_open_probes:
                self.probes += 1
                return Permit(probe=True)
            return None

    def success(self, permit: Permit) -> None:
        with self._lock:
            if permit.probe or self._state == "half_open":
                self._state, self.cooldown_s, self.probes = "closed", self.base_cooldown_s, 0
            self.failures = 0
            self.last_success_at = self.clock()

    def failure(self, permit: Permit) -> None:
        with self._lock:
            self.last_failure_at = self.clock()
            if permit.probe or self._state == "half_open":
                self.cooldown_s = min(self.max_cooldown_s, self.cooldown_s * 2)
                self._open()
                return
            self.failures += 1
            if self.failures >= self.failure_threshold and self._state == "closed":
                self._open()

    def neutral(self, permit: Permit) -> None:
        with self._lock:
            if permit.probe and self.probes > 0:
                self.probes -= 1

    def _open(self) -> None:
        self._state, self.open_until, self.probes = "open", self.clock() + self.cooldown_s, 0
        self.opened += 1

    def snapshot(self) -> dict[str, Any]:
        with self._lock:
            state = self._state_locked()
            now = self.clock()
            return {
                "key": self.key,
                "state": state,
                "consecutive_failures": self.failures,
                "opened": self.opened,
                "cooldown_s": self.cooldown_s,
                "retry_in_s": round(max(0.0, self.open_until - now), 2) if state == "open" else 0.0,
                "last_failure_s_ago": round(now - self.last_failure_at, 2) if self.last_failure_at is not None else None,
                "last_success_s_ago": round(now - self.last_success_at, 2) if self.last_success_at is not None else None,
            }


class BreakerBoard:
    def __init__(self, **kwargs: Any):
        self.kwargs = kwargs
        self._lock = threading.Lock()
        self._breakers: dict[tuple[str, str], CircuitBreaker] = {}

    def get(self, model: str, region: str) -> CircuitBreaker:
        with self._lock:
            key = (model, region)
            if key not in self._breakers:
                self._breakers[key] = CircuitBreaker(f"{model}@{region}", **self.kwargs)
            return self._breakers[key]

    def snapshot(self) -> list[dict[str, Any]]:
        with self._lock:
            items = list(self._breakers.values())
        return [b.snapshot() for b in items]


class AimdLimiter:
    def __init__(
        self,
        name: str,
        max_rate: float,
        *,
        min_rate: float | None = None,
        initial_rate: float | None = None,
        increase: float | None = None,
        decrease: float = 0.5,
        cooldown_s: float = 2.0,
        backfill_share: float = 0.5,
        recover_s: float = 10.0,
        clock: Callable[[], float] = time.monotonic,
    ):
        if max_rate <= 0:
            raise ValueError("max_rate must be positive")
        self.name = name
        self.max_rate = float(max_rate)
        self.min_rate = float(min_rate if min_rate is not None else max(0.05, max_rate * 0.2))
        self.rate = float(initial_rate if initial_rate is not None else max_rate)
        self.increase = float(increase if increase is not None else max(0.05, max_rate / 20))
        self.decrease = decrease
        self.cooldown_s = cooldown_s
        self.recover_s = recover_s
        self.target_backfill_share = max(0.0, min(1.0, backfill_share))
        self.backfill_share = self.target_backfill_share
        self.clock = clock
        self._cond = threading.Condition()
        now = clock()
        self._tokens = 1.0
        self._bf_tokens = 1.0
        self._updated = now
        self._last_decrease = -1e18
        self._live_waiting = 0
        self.throttles = 0
        self.last_throttle_at: float | None = None
        self.successes = 0

    def _refill(self, now: float) -> None:
        dt = max(0.0, now - self._updated)
        self._updated = now
        burst = max(1.0, self.rate)
        self._tokens = min(burst, self._tokens + dt * self.rate)
        bf_rate = self.rate * max(0.0, min(1.0, self.backfill_share))
        self._bf_tokens = min(max(1.0, bf_rate), self._bf_tokens + dt * bf_rate)

    def set_backfill_share(self, share: float) -> None:
        with self._cond:
            self.target_backfill_share = max(0.0, min(1.0, share))
            if self.backfill_share > self.target_backfill_share or not self.throttled_recently_locked():
                self.backfill_share = self.target_backfill_share
            self._cond.notify_all()

    def throttled_recently_locked(self) -> bool:
        return self.last_throttle_at is not None and self.clock() - self.last_throttle_at < self.recover_s

    def acquire(self, lane: str = "live", timeout: float | None = None) -> bool:
        deadline = None if timeout is None else self.clock() + max(0.0, timeout)
        live = lane != "backfill"
        with self._cond:
            if live:
                self._live_waiting += 1
            try:
                while True:
                    now = self.clock()
                    self._refill(now)
                    if live and self._tokens >= 1.0:
                        self._tokens -= 1.0
                        return True
                    if not live and self._live_waiting == 0 and self.backfill_share > 0 and self._tokens >= 1.0 and self._bf_tokens >= 1.0:
                        self._tokens -= 1.0
                        self._bf_tokens -= 1.0
                        return True
                    if deadline is not None and now >= deadline:
                        return False
                    need = max(0.0, 1.0 - self._tokens) / max(self.rate, 1e-9)
                    wait = min(0.25, need if need > 0 else 0.05)
                    if deadline is not None:
                        wait = min(wait, max(0.0, deadline - now))
                    self._cond.wait(max(0.001, wait))
            finally:
                if live:
                    self._live_waiting -= 1
                    self._cond.notify_all()

    def on_success(self) -> None:
        with self._cond:
            self.successes += 1
            self.rate = min(self.max_rate, self.rate + self.increase / max(self.rate, 1e-9))
            if self.backfill_share < self.target_backfill_share and not self.throttled_recently_locked():
                self.backfill_share = min(self.target_backfill_share, self.backfill_share + 0.05)
                self._cond.notify_all()

    def on_throttle(self) -> None:
        with self._cond:
            now = self.clock()
            self.throttles += 1
            self.last_throttle_at = now
            if now - self._last_decrease < self.cooldown_s:
                return
            self._last_decrease = now
            if self.backfill_share > 0:
                cut = self.backfill_share * self.decrease
                self.backfill_share = cut if cut >= 0.05 else 0.0
                self._bf_tokens = min(self._bf_tokens, 0.0)
                return
            self.rate = max(self.min_rate, self.rate * self.decrease)
            self._tokens = min(self._tokens, 0.0)

    def throttled_within(self, seconds: float) -> bool:
        with self._cond:
            return self.last_throttle_at is not None and self.clock() - self.last_throttle_at <= seconds

    def snapshot(self) -> dict[str, Any]:
        with self._cond:
            return {
                "name": self.name,
                "rate_per_s": round(self.rate, 3),
                "max_rate_per_s": self.max_rate,
                "backfill_share": round(self.backfill_share, 3),
                "backfill_share_allowed": self.target_backfill_share,
                "live_floor_per_s": self.min_rate,
                "live_waiting": self._live_waiting,
                "throttles": self.throttles,
                "successes": self.successes,
                "last_throttle_s_ago": round(self.clock() - self.last_throttle_at, 1) if self.last_throttle_at is not None else None,
            }
