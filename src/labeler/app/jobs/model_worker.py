from __future__ import annotations

import hashlib
import json
import logging
import os
import socket
import threading
import time
import uuid
from dataclasses import dataclass
from typing import Any

from labeler.agent.runtime import MIN_CALL_S
from labeler.app.db import Connection, Database, DatabaseError, OperationalError, Row
from labeler.app.jobs import controls
from labeler.app.jobs.bus import Bus, OutRecord, Record
from labeler.app.jobs.consumer import ConsumerLoop, Retry
from labeler.app.jobs.envelope import Envelope, EnvelopeError
from labeler.app.jobs.resilience import (
    TIME_RETRY_KINDS,
    AimdLimiter,
    BreakerBoard,
    Category,
    ErrorInfo,
    PermanentCallError,
    classify,
    full_jitter,
)
from labeler.app.jobs.topics import LANES, TopicNames
from labeler.app.jobs.transport import producer_info
from labeler.app.jobs.variants import EngineOptionError, EngineVariants, option_of
from labeler.app.settings import Settings
from labeler.codec import run_to_dict, state_from_dict
from labeler.llm.cache import request_key
from labeler.llm.client import (
    REGION,
    CallUsage,
    CircuitOpen,
    LLMBadRequest,
    LLMClient,
    LLMResponse,
    LLMUnavailable,
    Mode,
    ReplayMiss,
)
from labeler.pipeline import TierCall
from labeler.policy import Policy
from labeler.schemas import Posting

log = logging.getLogger("labeler.jobs.model_worker")


def policy_digest(policy_dict: dict[str, Any]) -> str:
    return hashlib.sha256(json.dumps(policy_dict, sort_keys=True, ensure_ascii=False, separators=(",", ":")).encode()).hexdigest()[:16]


@dataclass
class CallContext:
    call_id: str
    lane: str
    memo: bool
    region: str | None = None


_local = threading.local()


@dataclass(frozen=True)
class Route:
    region: str
    profile_id: str | None = None

    @property
    def key(self) -> str:
        return self.region + (f"/{self.profile_id}" if self.profile_id else "")


class MemoStore:
    def __init__(self, db: Database):
        self.db = db

    def get(self, call_id: str, key: str) -> LLMResponse | None:
        r = self.db.conn().execute(
            "SELECT response FROM model_call_responses WHERE call_id = ? AND request_key = ?", (call_id, key)
        ).fetchone()
        if r is None:
            return None
        d = json.loads(r["response"])
        return LLMResponse(d["model"], d["key"], d["content"], d["stop_reason"], CallUsage(**d["usage"]))

    def put(self, call_id: str, resp: LLMResponse) -> None:
        body = json.dumps({"model": resp.model, "key": resp.key, "content": resp.content, "stop_reason": resp.stop_reason,
                           "usage": resp.usage.to_dict()}, ensure_ascii=False)
        with self.db.write() as c:
            c.execute(
                "INSERT INTO model_call_responses (call_id, request_key, response, created_at) VALUES (?, ?, ?, ?) "
                "ON CONFLICT DO NOTHING",
                (call_id, resp.key, body, time.time()),
            )


class RoutedClient:
    def __init__(
        self,
        inner: Any,
        db: Database,
        settings: Settings,
        *,
        board: BreakerBoard,
        limiters: dict[str, AimdLimiter],
        memo_default: bool | None = None,
    ):
        self.inner = inner
        self.db = db
        self.jobs = settings.jobs
        self.board = board
        self.limiters = limiters
        self.memo_store = MemoStore(db)
        mode = getattr(inner, "mode", Mode.REPLAY)
        self.memo_default = (mode != Mode.REPLAY) if memo_default is None else memo_default
        self.memo_hits = 0

    def __getattr__(self, name: str) -> Any:
        return getattr(self.inner, name)

    @staticmethod
    def bind(ctx: CallContext | None) -> None:
        _local.ctx = ctx

    @staticmethod
    def context() -> CallContext | None:
        return getattr(_local, "ctx", None)

    def routes(self, model_key: str) -> list[Route]:
        raw = self.jobs.model_routes.get(model_key) or [{"region": REGION}]
        return [Route(str(r.get("region") or REGION), r.get("profile_id")) for r in raw]

    def limiter(self, model_key: str) -> AimdLimiter | None:
        return self.limiters.get(model_key)

    def create(self, model_key: str, body: dict, timeout_s: float = 30.0, tag: str = "", **_route: Any) -> LLMResponse:
        ctx = self.context()
        lane = ctx.lane if ctx else "live"
        t0 = time.perf_counter()
        budget_end = t0 + max(0.0, timeout_s)
        key = request_key(LLMClient.model_id(model_key), body)
        if ctx is not None and ctx.memo:
            try:
                hit = self.memo_store.get(ctx.call_id, key)
            except DatabaseError:
                hit = None
            if hit is not None:
                self.memo_hits += 1
                hit.usage.wall_ms = (time.perf_counter() - t0) * 1000
                return hit
        last: LLMUnavailable | None = None
        tried = 0
        for route in self.routes(model_key):
            if tried >= 2 or budget_end - time.perf_counter() < MIN_CALL_S / 2:
                break
            breaker = self.board.get(model_key, route.key)
            permit = breaker.acquire()
            if permit is None:
                last = last or CircuitOpen(f"circuit open for {model_key} at {route.key}")
                continue
            limiter = self.limiter(model_key)
            if limiter is not None and not limiter.acquire(lane, timeout=max(0.0, budget_end - time.perf_counter() - MIN_CALL_S / 2)):
                breaker.neutral(permit)
                raise LLMUnavailable(f"{model_key}: local rate limit ({lane}) left no slot within the call budget", kind="rate_limit")
            tried += 1
            try:
                resp = self.inner.create(
                    model_key, body, timeout_s=max(0.0, budget_end - time.perf_counter()), tag=tag,
                    region=route.region, profile_id=route.profile_id,
                )
            except ReplayMiss:
                breaker.neutral(permit)
                raise
            except LLMUnavailable as exc:
                if exc.kind == "throttle":
                    breaker.neutral(permit)
                    if limiter is not None:
                        limiter.on_throttle()
                else:
                    breaker.failure(permit)
                last = exc
                continue
            except LLMBadRequest as exc:
                breaker.neutral(permit)
                if exc.status in (401, 403):
                    raise PermanentCallError(str(exc), kind="access", status=exc.status) from exc
                raise
            breaker.success(permit)
            if limiter is not None:
                limiter.on_success()
            if ctx is not None:
                ctx.region = route.region
            if ctx is not None and ctx.memo:
                try:
                    self.memo_store.put(ctx.call_id, resp)
                except DatabaseError:
                    log.warning("could not store the answer of %s for call %s", key[:12], ctx.call_id, exc_info=True)
            return resp
        if last is not None:
            raise last
        raise CircuitOpen(f"{model_key}: no route admitted the call")


class CallStore:
    def __init__(self, db: Database, clock=time.time):
        self.db = db
        self.clock = clock

    def stored(self, call_id: str) -> Row | None:
        row = self.db.conn().execute("SELECT * FROM model_call_results WHERE call_id = ?", (call_id,)).fetchone()
        return row if row is not None and row["status"] in ("ok", "failed") else None

    def renew(self, owner: str, call_ids: list[str], lease_s: float) -> int:
        if not call_ids:
            return 0
        marks = ",".join("?" * len(call_ids))
        with self.db.write() as c:
            cur = c.execute(
                f"UPDATE model_call_results SET lease_expires_at = ? WHERE status = 'running' AND owner = ? AND call_id IN ({marks})",
                (self.clock() + lease_s, owner, *call_ids),
            )
            return cur.rowcount

    def claim(self, env: Envelope, owner: str, lease_s: float) -> tuple[str, Row | None]:
        p = env.payload
        now = self.clock()
        with self.db.write() as c:
            first = c.execute(
                "INSERT INTO model_call_results (call_id, run_id, job_id, tier, lane, status, owner, lease_expires_at, executions, "
                "created_at, updated_at) VALUES (?, ?, ?, ?, ?, 'running', ?, ?, 1, ?, ?) ON CONFLICT (call_id) DO NOTHING RETURNING *",
                (env.call_id, p["run_id"], env.job_id, p["tier"], p["lane"], owner, now + lease_s, now, now),
            ).fetchone()
            if first is not None:
                return "run", first
            row = c.execute("SELECT * FROM model_call_results WHERE call_id = ? FOR UPDATE", (env.call_id,)).fetchone()
            if row["status"] in ("ok", "failed"):
                return "done", row
            if row["status"] == "running" and (row["lease_expires_at"] or 0) > now:
                return "busy", row
            return "run", c.execute(
                "UPDATE model_call_results SET status = 'running', owner = ?, lease_expires_at = ?, executions = executions + 1, "
                "updated_at = ? WHERE call_id = ? RETURNING *",
                (owner, now + lease_s, now, env.call_id),
            ).fetchone()

    def finish(self, c: Connection, call_id: str, status: str, result: Envelope, error_kind: str | None = None) -> bool:
        cur = c.execute(
            "UPDATE model_call_results SET status = ?, owner = NULL, lease_expires_at = NULL, result = ?, error_kind = ?, updated_at = ? "
            "WHERE call_id = ? AND status NOT IN ('ok', 'failed')",
            (status, result.encode(10**8).decode(), error_kind, self.clock(), call_id),
        )
        return cur.rowcount > 0

    def release(self, call_id: str, owner: str) -> None:
        with self.db.write() as c:
            c.execute(
                "UPDATE model_call_results SET status = 'retry', owner = NULL, lease_expires_at = NULL, updated_at = ? "
                "WHERE call_id = ? AND status = 'running' AND owner = ?",
                (self.clock(), call_id, owner),
            )

    def release_all(self, owner: str) -> int:
        with self.db.write() as c:
            cur = c.execute(
                "UPDATE model_call_results SET status = 'retry', owner = NULL, lease_expires_at = NULL, updated_at = ? "
                "WHERE status = 'running' AND owner = ?",
                (self.clock(), owner),
            )
            return cur.rowcount


class ModelWorker:
    def __init__(
        self,
        settings: Settings,
        db: Database,
        bus: Bus,
        tier: str,
        engine: Any,
        engine_hash: str,
        *,
        client: RoutedClient | None = None,
        variants: EngineVariants | None = None,
        worker_id: str | None = None,
        clock=time.time,
    ):
        self.settings = settings
        self.jobs = settings.jobs
        self.db = db
        self.bus = bus
        self.tier = tier
        self.engine = engine
        self.engine_hash = engine_hash
        self.variants = variants or EngineVariants(engine, engine_hash)
        self.client = client
        self.clock = clock
        self.worker_id = worker_id or f"model-{tier}-{socket.gethostname()}-{os.getpid()}-{uuid.uuid4().hex[:4]}"
        self.names = TopicNames(self.jobs.topic_prefix)
        self.calls = CallStore(db, clock)
        self.producer = bus.producer(self.worker_id)
        self.producer_info = producer_info(f"model-worker-{tier}", engine_hash)
        self.status_writer = controls.StatusWriter(db, self.worker_id, f"model-worker-{tier}", getattr(engine, "name", "engine"),
                                                   self.jobs.model_worker_concurrency)
        self.loop = ConsumerLoop(
            bus,
            f"{self.jobs.topic_prefix}.model-{tier}",
            [self.names.model_calls(tier, lane) for lane in LANES],
            self.handle,
            name=self.worker_id,
            workers=self.jobs.model_worker_concurrency,
            max_in_flight=max(self.jobs.consumer_buffer, self.jobs.model_worker_concurrency),
            priority=self.names.lane_rank,
            on_error=self.on_error,
        )
        self.counts: dict[str, int] = {}
        self._clock_lock = threading.Lock()
        self._running: set[str] = set()
        self.stop = threading.Event()

    def _count(self, key: str) -> None:
        with self._clock_lock:
            self.counts[key] = self.counts.get(key, 0) + 1

    def handle(self, rec: Record) -> None:
        env = Envelope.decode(rec.value, expect="model_call")
        p = env.payload
        if p.get("tier") != self.tier:
            raise EnvelopeError(f"a {p.get('tier')} call on the {self.tier} topic")
        if not env.call_id:
            raise EnvelopeError("a model call without call_id")
        try:
            done = self.calls.stored(env.call_id)
            if done is not None:
                return self._republish(env, done)
            wanted = self._wanted(env)
        except OperationalError as exc:
            raise Retry(1.0, f"idempotency store unavailable: {exc}") from exc
        if wanted == "gone":
            self._count("stale_call")
            return None
        if wanted == "superseded":
            self._count("superseded_call")
            return self._publish_result(env, "dropped")
        now = self.clock()
        try:
            engine, engine_hash = self.variants.get(option_of(p.get("engine_option")))
        except EngineOptionError as exc:
            engine, engine_hash = None, f"none ({exc})"
        if engine is None or env.producer.get("engine_hash") != engine_hash:
            self._count("engine_mismatch")
            return self._publish_result(env, "engine_mismatch", error={"category": "retryable", "kind": "engine_mismatch",
                                        "message": f"request engine {env.producer.get('engine_hash')}, worker engine {engine_hash}"[:500]})
        if env.deadline is not None and now >= env.deadline:
            self._count("expired")
            return self._publish_result(env, "expired", error={"category": "retryable", "kind": "deadline",
                                        "message": f"deadline passed {now - env.deadline:.1f} s before the call started"})
        try:
            verdict, row = self.calls.claim(env, self.worker_id, self.jobs.call_lease_s)
        except OperationalError as exc:
            raise Retry(1.0, f"idempotency store unavailable: {exc}") from exc
        if verdict == "done":
            return self._republish(env, row)
        if verdict == "busy":
            self._count("busy_elsewhere")
            raise Retry(max(0.5, min(self.jobs.call_lease_s, (row["lease_expires_at"] or now) - now + 0.5)), "call running elsewhere")
        with self._clock_lock:
            self._running.add(env.call_id)
        try:
            try:
                run, clock_snapshot = self._execute(env, engine)
            except Exception as exc:  # noqa: BLE001
                return self._failed(rec, env, exc)
            self._count(f"ok:{run.status}")
            result = self._result(env, "ok", run=run_to_dict(run), clock=clock_snapshot)
            self._store_and_publish(env, "ok", result)
        finally:
            with self._clock_lock:
                self._running.discard(env.call_id)
        return None

    def _wanted(self, env: Envelope) -> str:
        row = self.db.conn().execute(
            "SELECT r.status, r.call_id, r.superseded_at, q.status AS job_status FROM label_runs r "
            "LEFT JOIN queue_jobs q ON q.id = r.queue_job_id WHERE r.id = ?",
            (int(env.payload["run_id"]),),
        ).fetchone()
        if row is None or row["status"] != "running" or row["call_id"] != env.call_id or row["job_status"] != "leased":
            return "gone"
        return "superseded" if row["superseded_at"] is not None else "wanted"

    def _republish(self, env: Envelope, row: Row) -> None:
        self._count("duplicate_served")
        stored = Envelope.decode(row["result"], expect="model_result")
        self._send([OutRecord(self.names.model_results(env.payload["lane"]), stored.key, stored.encode(self.jobs.message_max_bytes), stored.headers())])

    def _execute(self, env: Envelope, engine: Any) -> tuple[Any, dict]:
        p = env.payload
        policy_dict = p["policy"]
        if policy_digest(policy_dict) != p.get("policy_digest"):
            raise EnvelopeError("policy digest mismatch: the message's policy is not the one the orchestrator pinned")
        policy = Policy.model_validate(policy_dict)
        posting = Posting.model_validate(p["posting"])
        state = state_from_dict(p["state"], now=self.clock())
        call = TierCall(**p["call"])
        RoutedClient.bind(CallContext(env.call_id, p["lane"], memo=self.client.memo_default if self.client else False))
        try:
            run = engine.run_call(call, posting, policy, state)
        finally:
            RoutedClient.bind(None)
        return run, state.clock.snapshot()

    def _failed(self, rec: Record, env: Envelope, exc: Exception) -> None:
        info = classify(exc)
        now = self.clock()
        partial = getattr(exc, "partial_run", None)
        partial_d = run_to_dict(partial) if partial is not None and partial.calls else None
        left = (env.deadline - now) if env.deadline is not None else float("inf")
        if info.retryable:
            hint = getattr(exc, "retry_after_s", None)
            delay = full_jitter(env.attempt, self.jobs.call_backoff_base_s, self.jobs.call_backoff_cap_s)
            if hint is not None:
                delay = max(delay, hint)
            time_based = info.kind in TIME_RETRY_KINDS
            attempts_left = env.attempt < self.jobs.call_max_attempts
            fits = delay < left - MIN_CALL_S
            if fits and (time_based or attempts_left):
                self._count(f"retry:{info.kind}")
                self._schedule_retry(rec, env, delay, banked=partial_d)
                self.calls.release(env.call_id, self.worker_id)
                return
            if time_based or not fits:
                self._count(f"unavailable:{info.kind}")
                result = self._result(env, "unavailable", error=info.to_dict() | {"deadline": True}, partial=partial_d)
                return self._store_and_publish(env, "failed", result, error_kind=info.kind)
        self._count(f"dead:{info.kind}")
        self._dead_letter(rec, env, info)
        result = self._result(env, "failed", error=info.to_dict(), partial=partial_d)
        self._store_and_publish(env, "failed", result, error_kind=info.kind)

    def _result(self, env: Envelope, status: str, *, run=None, clock=None, error=None, partial=None) -> Envelope:
        p = env.payload
        payload = {"run_id": p["run_id"], "leg": p.get("leg", "new"), "tier": p["tier"], "lane": p["lane"], "status": status,
                   "run": run, "clock": clock, "error": error, "partial": partial, "worker": self.worker_id}
        if p.get("banked"):
            payload["banked"] = p["banked"]
        return Envelope(type="model_result", job_id=env.job_id, call_id=env.call_id, attempt=env.attempt, deadline=env.deadline,
                        trace_id=env.trace_id, producer=self.producer_info, payload=payload)

    def _publish_result(self, env: Envelope, status: str, error: dict | None = None) -> None:
        result = self._result(env, status, error=error)
        self._send([OutRecord(self.names.model_results(env.payload["lane"]), result.key, result.encode(self.jobs.message_max_bytes), result.headers())])

    def _store_and_publish(self, env: Envelope, status: str, result: Envelope, *, error_kind: str | None = None) -> None:
        p = env.payload
        stored = False
        for attempt in range(3):
            try:
                with self.db.write() as c:
                    if not self.calls.finish(c, env.call_id, status, result, error_kind):
                        row = c.execute("SELECT result FROM model_call_results WHERE call_id = ?", (env.call_id,)).fetchone()
                        result = Envelope.decode(row["result"], expect="model_result")
                        self._count("lost_race")
                stored = True
                break
            except OperationalError:
                log.warning("result store for %s failed (try %d)", env.call_id, attempt + 1, exc_info=True)
                time.sleep(0.2 * (attempt + 1))
        if not stored:
            self._count("store_failed")
        self._send([OutRecord(self.names.model_results(p["lane"]), result.key, result.encode(self.jobs.message_max_bytes), result.headers())])

    def _schedule_retry(self, rec: Record, env: Envelope, delay: float, banked: dict | None = None) -> None:
        topic, _level = self.names.retry_for(delay)
        changes = {}
        if banked is not None:
            changes["payload"] = env.payload | {"banked": [*(env.payload.get("banked") or []), banked]}
        nxt = env.evolve(attempt=env.attempt + 1, not_before=self.clock() + delay, target=rec.topic, **changes)
        self._send([OutRecord(topic, nxt.key, nxt.encode(self.jobs.message_max_bytes), nxt.headers())])

    def _dead_letter(self, rec: Record, env: Envelope | None, info: ErrorInfo) -> None:
        payload = {"source_topic": rec.topic, "source_partition": rec.partition, "source_offset": rec.offset,
                   "error": info.to_dict(), "worker": self.worker_id}
        if env is not None:
            payload |= {"original": env.to_dict(), "run_id": env.payload.get("run_id"), "tier": env.payload.get("tier"),
                        "lane": env.payload.get("lane")}
            dl = Envelope(type="dlq_record", job_id=env.job_id, call_id=env.call_id, attempt=env.attempt, trace_id=env.trace_id,
                          producer=self.producer_info, payload=payload)
        else:
            payload["original_raw"] = (rec.value or b"")[:100_000].decode("utf-8", errors="replace")
            dl = Envelope(type="dlq_record", job_id=rec.key or "unknown", producer=self.producer_info, payload=payload)
        self._send([OutRecord(self.names.dlq, dl.key, dl.encode(self.jobs.message_max_bytes), dl.headers())])

    def on_error(self, rec: Record, exc: BaseException) -> None:
        info = classify(exc)
        if info.category != Category.PERMANENT:
            raise exc
        env = None
        if not isinstance(exc, EnvelopeError):
            try:
                env = Envelope.decode(rec.value)
            except EnvelopeError:
                env = None
        self._count(f"dead:{info.kind}")
        self._dead_letter(rec, env, info)

    def _send(self, records: list[OutRecord]) -> None:
        try:
            self.producer.send(records, timeout=30.0)
        except Exception as exc:
            raise Retry(2.0, f"publish failed: {exc}") from exc

    def status(self) -> dict[str, Any]:
        detail: dict[str, Any] = {"tier": self.tier, "consumer": self.loop.status(), "counts": dict(self.counts),
                                  "engine_variants": self.variants.built()}
        if self.client is not None:
            detail["breakers"] = self.client.board.snapshot()
            detail["limiters"] = {k: v.snapshot() for k, v in self.client.limiters.items()}
            detail["memo_hits"] = self.client.memo_hits
        return detail

    def write_status(self, status: str = "ok") -> None:
        try:
            self.status_writer.write(engine_hash=self.engine_hash, status=status, detail=self.status(), in_flight=self.loop.in_flight)
        except Exception:
            log.exception("%s: status write failed", self.worker_id)

    def renew_claims(self) -> int:
        with self._clock_lock:
            ids = sorted(self._running)
        try:
            return self.calls.renew(self.worker_id, ids, self.jobs.call_lease_s)
        except DatabaseError:
            log.warning("%s: could not renew %d call claims", self.worker_id, len(ids), exc_info=True)
            return 0

    def _status_loop(self) -> None:
        tick = max(0.2, min(self.jobs.status_interval_s, self.jobs.call_lease_s / 3))
        last = time.monotonic()
        while not self.stop.wait(tick):
            self.renew_claims()
            if time.monotonic() - last >= self.jobs.status_interval_s:
                last = time.monotonic()
                self.write_status("draining" if self.loop.draining else "ok")

    def warm_up(self) -> None:
        agent = getattr(self.engine, "tier2", None) if self.tier == "tier2" else None
        if agent is None or not hasattr(agent, "index"):
            return
        t0 = time.monotonic()
        try:
            agent.index()
        except Exception:
            log.exception("%s: warm-up failed", self.worker_id)
            return
        log.info("%s: warmed up in %.1f s", self.worker_id, time.monotonic() - t0)

    def run(self, stop: threading.Event | None = None) -> None:
        stop = stop or self.stop
        self.stop = stop
        self.write_status("loading")
        self.warm_up()
        self.write_status()
        t = threading.Thread(target=self._status_loop, name=f"{self.worker_id}-status", daemon=True)
        t.start()
        try:
            self.loop.run(stop, drain_s=self.jobs.drain_s)
        finally:
            released = self.calls.release_all(self.worker_id)
            if released:
                log.info("%s: released %d unfinished call claims", self.worker_id, released)
            self.status_writer.remove()
            self.producer.close()


def tier_models(engine: Any, tier: str) -> list[str]:
    out: list[str] = []
    for attr in ("t1", "t2", "cfg"):
        cfg = getattr(engine, attr, None)
        if cfg is None or not hasattr(cfg, "role"):
            continue
        if ("tier2" if cfg.role == "tier2" else "tier1") == tier and cfg.model not in out:
            out.append(cfg.model)
    return out


def limiters_for(engine: Any, settings: Settings, tier: str) -> dict[str, AimdLimiter]:
    share = min(1.0, max(0.0, settings.backfill_max_share))
    return {m: AimdLimiter(f"{m}@{tier}", settings.jobs.max_rate(tier), backfill_share=share) for m in tier_models(engine, tier)}


def breaker_board(settings: Settings) -> BreakerBoard:
    j = settings.jobs
    return BreakerBoard(failure_threshold=j.breaker_failures, cooldown_s=j.breaker_cooldown_s,
                        max_cooldown_s=j.breaker_max_cooldown_s, half_open_probes=j.breaker_probes)
