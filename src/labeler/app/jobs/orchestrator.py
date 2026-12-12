from __future__ import annotations

import datetime as dt
import json
import logging
import os
import random
import socket
import threading
import time
import uuid
from dataclasses import asdict
from typing import Any

from labeler.agent.runtime import MIN_CALL_S, AgentRun, Clock
from labeler.app import labeling, relabel
from labeler.app.db import Connection, Database, IntegrityError, OperationalError, Row
from labeler.app.jobs import controls
from labeler.app.jobs.bus import Bus, OutRecord, Record
from labeler.app.jobs.consumer import ConsumerLoop, Retry
from labeler.app.jobs.envelope import Envelope, EnvelopeError
from labeler.app.jobs.model_worker import policy_digest, tier_models
from labeler.app.jobs.resilience import Category, classify, error_from
from labeler.app.jobs.topics import LANES
from labeler.app.jobs.transport import KafkaQueue, job_of, producer_info
from labeler.app.jobs.variants import EngineOptionError, EngineVariants, option_of
from labeler.app.jobs.variants import dumps as dump_option
from labeler.app.policy_store import policy_from_yaml, published_version
from labeler.app.queue import Job, NewJob
from labeler.app.repositories import PostingRepo
from labeler.app.settings import Settings
from labeler.codec import run_from_dict, state_from_dict, state_to_dict
from labeler.llm.client import LLMUnavailable
from labeler.pipeline import CascadeState
from labeler.policy import Policy
from labeler.schemas import LabelResult, Posting

log = logging.getLogger("labeler.jobs.orchestrator")
ACTIVE = ("running", "waiting")
HOLD_NOTE = "Held for review: no labeling model answered within the posting's maximum age (model unavailable)."
HOLD_KINDS = frozenset({"access"})
CURRENT_TTL_S = 5.0


def coalesce_key(job_id: str, content_hash: str, policy_version: str, epoch: int) -> str:
    return f"{job_id}|{content_hash}|{policy_version}|{epoch}"


def ledger_error(exc: BaseException) -> tuple[str, bool]:
    info = classify(exc)
    return f"{type(exc).__name__}: [{info.category}/{info.kind}] {exc}"[:2000], info.category == Category.PERMANENT


def _iso(t: float) -> str:
    return dt.datetime.fromtimestamp(t, dt.UTC).isoformat(timespec="milliseconds").replace("+00:00", "Z")


class Orchestrator:
    def __init__(
        self,
        settings: Settings,
        db: Database,
        bus: Bus,
        engine: Any,
        engine_hash: str,
        queue: KafkaQueue,
        *,
        variants: EngineVariants | None = None,
        worker_id: str | None = None,
        clock=time.time,
    ):
        self.settings = settings
        self.jobs = settings.jobs
        self.db = db
        self.bus = bus
        self.engine = engine
        self.engine_hash = engine_hash
        self.variants = variants or EngineVariants(engine, engine_hash)
        self.queue = queue
        self.names = queue.names
        self.outbox = queue.outbox
        self.clock = clock
        self.worker_id = worker_id or f"orchestrator-{socket.gethostname()}-{os.getpid()}-{uuid.uuid4().hex[:4]}"
        self.steps = all(hasattr(engine, m) for m in ("start", "run_call", "advance", "hold"))
        self.tiers = [t for t in ("tier1", "tier2") if tier_models(engine, t)] if self.steps else []
        self.producer = producer_info("orchestrator", engine_hash)
        self.status_writer = controls.StatusWriter(db, self.worker_id, "orchestrator", getattr(engine, "name", "engine"),
                                                   self.jobs.orchestrator_concurrency)
        self.group = f"{self.jobs.topic_prefix}.orchestrator"
        topics = [self.names.label_requests(lane) for lane in LANES] + [self.names.model_results(lane) for lane in LANES]
        self.loop = ConsumerLoop(bus, self.group, topics, self.handle, name=self.worker_id, workers=self.jobs.orchestrator_concurrency,
                                 max_in_flight=max(self.jobs.consumer_buffer, self.jobs.orchestrator_concurrency),
                                 priority=self.names.lane_rank, on_error=self.on_error)
        self.counts: dict[str, int] = {}
        self._lock = threading.Lock()
        self._force_cache: dict[int, bool] = {}
        self._last = {"reconcile": 0.0, "rerun": 0.0}
        self._current: tuple[float, str | None] = (-1e18, None)
        self.stop = threading.Event()

    def _count(self, key: str, n: int = 1) -> None:
        with self._lock:
            self.counts[key] = self.counts.get(key, 0) + n

    def max_age(self, lane: str) -> float:
        return self.jobs.max_age_s if lane == "live" else self.jobs.backfill_max_age_s

    def current_engine(self) -> str:
        at, value = self._current
        now = time.monotonic()
        if now - at < CURRENT_TTL_S and value:
            return value
        row = self.db.conn().execute(
            "SELECT engine_hash FROM component_status WHERE role = 'orchestrator' AND status != 'stopped' AND updated_at > ? "
            "ORDER BY started_at DESC, component DESC LIMIT 1",
            (time.time() - max(60.0, 4 * self.jobs.status_interval_s),),
        ).fetchone()
        value = row["engine_hash"] if row is not None and row["engine_hash"] else self.engine_hash
        self._current = (now, value)
        return value

    def may_take(self, run: Row) -> bool:
        return run["engine_hash"] == self._expected_hash(run) or self.current_engine() == self.engine_hash

    def _engine_of(self, run: Row) -> tuple[Any, str]:
        return self.variants.get(option_of(run["engine_option"]))

    def _expected_hash(self, run: Row) -> str | None:
        try:
            return self._engine_of(run)[1]
        except EngineOptionError:
            return None

    def handle(self, rec: Record) -> None:
        env = Envelope.decode(rec.value, expect=("label_request", "model_result"))
        try:
            if env.type == "label_request":
                self.on_label_request(env)
            else:
                self.on_model_result(env)
        except IntegrityError as exc:
            raise Retry(0.2, f"concurrent transition: {exc}") from exc
        except OperationalError as exc:
            raise Retry(1.0, f"database: {exc}") from exc

    def on_error(self, rec: Record, exc: BaseException) -> None:
        info = classify(exc)
        if info.category != Category.PERMANENT:
            raise exc
        self._count(f"poison:{info.kind}")
        log.error("orchestrator: dead-lettering a message from %s@%d: %s", rec.topic, rec.offset, exc)
        payload: dict[str, Any] = {"source_topic": rec.topic, "source_partition": rec.partition, "source_offset": rec.offset,
                                   "error": info.to_dict(), "worker": self.worker_id}
        try:
            env = Envelope.decode(rec.value)
            payload |= {"original": env.to_dict(), "run_id": env.payload.get("run_id"), "tier": env.payload.get("tier"),
                        "lane": env.payload.get("lane")}
            dl = Envelope(type="dlq_record", job_id=env.job_id, call_id=env.call_id, trace_id=env.trace_id, producer=self.producer,
                          payload=payload)
        except EnvelopeError:
            payload["original_raw"] = (rec.value or b"")[:100_000].decode("utf-8", errors="replace")
            dl = Envelope(type="dlq_record", job_id=rec.key or "unknown", producer=self.producer, payload=payload)
        p = self.bus.producer(self.worker_id + "-dlq")
        try:
            p.send([OutRecord(self.names.dlq, dl.key, dl.encode(self.jobs.message_max_bytes), dl.headers())])
        except Exception as send_exc:
            raise Retry(2.0, f"dead letter not published: {send_exc}") from send_exc
        finally:
            p.close()

    def on_label_request(self, env: Envelope) -> None:
        qid = int(env.payload["queue_job_id"])
        row = self.db.conn().execute("SELECT * FROM queue_jobs WHERE id = ?", (qid,)).fetchone()
        if row is None or row["status"] != "queued":
            self._count("request_ignored")
            return
        now = self.clock()
        if row["available_at"] > now + 1.0:
            with self.db.write() as w:
                again = w.execute("SELECT * FROM queue_jobs WHERE id = ? AND status = 'queued'", (qid,)).fetchone()
                if again is not None:
                    self.queue.announce(w, again, "not_due", delay_s=again["available_at"] - now)
            self._count("request_not_due")
            return
        self.start_job(row, env.trace_id)

    def _claim(self, w: Connection, row: Row, owner: str, pinned: str | None) -> Job | None:
        from labeler.app.worker import _pin

        fresh = w.execute("SELECT * FROM queue_jobs WHERE id = ?", (row["id"],)).fetchone()
        if fresh is None or fresh["status"] != "queued":
            return None
        if _pin(w, fresh) != pinned:
            raise Retry(0.0, "policy published while the run was being prepared")
        return self.queue.claim_for_run(w, fresh, owner, pinned)

    def start_job(self, row: Row, trace_id: str | None = None) -> None:
        c = self.db.conn()
        kind = row["kind"]
        owner = f"run:{row['id']}.{row['attempts'] + 1}"
        trace_id = trace_id or uuid.uuid4().hex
        probe = job_of(row)
        legs: list[tuple[str, Policy]] = []
        engine, engine_hash, option = self.engine, self.engine_hash, None
        if kind == "dry_run":
            dr = c.execute("SELECT * FROM dry_runs WHERE id = ?", (row["ref_id"],)).fetchone()
            pinned = dr["policy_version"] if dr is not None else None
            if dr is None or dr["status"] != "running":
                return self._without_call(row, owner, pinned, "complete", "dry run not running")
            try:
                option = option_of(dr["engine_option"])
                engine, engine_hash = self.variants.get(option)
            except EngineOptionError as exc:
                return self._without_call(row, owner, pinned, "dead", f"EngineOptionError: [permanent/engine_option] {exc}")
            if dr["baseline"] == "rerun":
                legs.append(("baseline", policy_from_yaml(dr["baseline_yaml"])))
            legs.append(("new", policy_from_yaml(dr["policy_yaml"])))
        else:
            pinned = published_version(c)
        probe.pinned_policy_version = pinned
        try:
            ctx = labeling.load(c, probe)
        except labeling.NoPublishedPolicy as exc:
            return self._without_call(row, owner, pinned, "retry", f"NoPublishedPolicy: [retryable/no_policy] {exc}")
        if ctx.skip is not None:
            return self._without_call(row, owner, pinned, "complete", ctx.skip)
        if kind != "dry_run":
            same = labeling.reusable(c, probe, ctx, self.engine_hash, labeling.forced(c, probe, self._force_cache))
            if same is not None:
                with self.db.write() as w:
                    job = self._claim(w, row, owner, pinned)
                    if job is None or not self.queue.complete(w, job):
                        return
                    labeling.write_reuse(w, job, ctx, same, self.engine_hash, self.clock())
                self._count("reused")
                return
            legs.append(("new", ctx.policy))
            key = coalesce_key(row["job_id"], ctx.content_hash, ctx.policy.version, ctx.epoch)
            if c.execute(f"SELECT 1 FROM label_runs WHERE coalesce_key = ? AND status IN {ACTIVE}", (key,)).fetchone():
                return self._coalesce(row, pinned, key)
            if c.execute(f"SELECT 1 FROM label_runs WHERE job_id = ? AND kind = 'label' AND content_hash != ? AND status IN {ACTIVE}",
                         (row["job_id"], ctx.content_hash)).fetchone() and self._behind_stale_runs(row, pinned, ctx.content_hash):
                return
        if not self.steps:
            return self._run_in_process(row, owner, pinned, ctx, legs, engine)
        try:
            started = [(leg, policy, engine.start(ctx.posting, policy)) for leg, policy in legs]
        except Exception as exc:
            error, permanent = ledger_error(exc)
            if not permanent:
                raise
            log.exception("job %s: tier 0 raised; dead-lettering the job", row["id"])
            self._count("engine_defect")
            return self._without_call(row, owner, pinned, "dead", error)
        with self.db.write() as w:
            seq = int(w.execute("SELECT COALESCE(MAX(run_attempt), 0) + 1 FROM label_runs WHERE queue_job_id = ?",
                                (row["id"],)).fetchone()[0])
            job = self._claim(w, row, f"run:{row['id']}.{seq}", pinned)
            if job is None:
                self._count("request_raced")
                return
            age_start = max(row["enqueued_at"], row["available_at"] or 0.0)
            for leg, policy, state in started:
                key = (coalesce_key(row["job_id"], ctx.content_hash, policy.version, ctx.epoch) if kind != "dry_run"
                       else f"dry:{row['id']}:{seq}:{leg}")
                run = self._insert_run(w, job, seq, leg, ctx, policy, state, key, trace_id, age_start, engine_hash, option)
                if state.done:
                    self._finish_leg(w, run, state, ctx.posting, policy)
                else:
                    self._issue(w, run, state, ctx.posting, policy)
        self._count("started")

    def _coalesce(self, row: Row, pinned: str | None, key: str) -> None:
        with self.db.write() as w:
            active = w.execute(f"SELECT id FROM label_runs WHERE coalesce_key = ? AND status IN {ACTIVE} FOR UPDATE", (key,)).fetchone()
            if active is None:
                raise Retry(0.0, "the run to join has ended")
            job = self._claim(w, row, f"coalesced:{active['id']}", pinned)
            if job is None:
                self._count("request_raced")
                return
            w.execute("UPDATE queue_jobs SET coalesced_into = ? WHERE id = ?", (active["id"], job.id))
        self._count("coalesced")

    def _behind_stale_runs(self, row: Row, pinned: str | None, content_hash: str) -> bool:
        now = self.clock()
        with self.db.write() as w:
            stale = w.execute(f"SELECT * FROM label_runs WHERE job_id = ? AND kind = 'label' AND content_hash != ? AND status IN {ACTIVE} FOR UPDATE",
                              (row["job_id"], content_hash)).fetchall()
            busy = None
            for run in stale:
                if run["status"] == "waiting":
                    self._supersede(w, run)
                    continue
                if run["superseded_at"] is None:
                    w.execute("UPDATE label_runs SET superseded_at = ? WHERE id = ?", (now, run["id"]))
                busy = busy or run
            if busy is None:
                return False
            job = self._claim(w, row, f"after:{busy['id']}", pinned)
            if job is None:
                self._count("request_raced")
                return True
            w.execute("UPDATE queue_jobs SET coalesced_into = ? WHERE id = ?", (busy["id"], job.id))
        self._count("behind_stale_run")
        return True

    def _supersede(self, w, run) -> None:
        now = self.clock()
        w.execute(
            f"UPDATE label_runs SET status = 'cancelled', outcome = 'superseded', finished_at = ?, updated_at = ?, due_at = NULL "
            f"WHERE queue_job_id = ? AND run_attempt = ? AND status IN {ACTIVE}",
            (now, now, run["queue_job_id"], run["run_attempt"]),
        )
        job = self._ledger_job(w, run)
        if job is not None:
            self.queue.complete(w, job)
        self._release_coalesced(w, run)
        self._count("superseded")

    def _insert_run(self, w, job: Job, seq: int, leg: str, ctx: labeling.Context, policy: Policy, state: CascadeState, key: str,
                    trace_id: str, age_start: float, engine_hash: str, option: dict | None) -> Row:
        now = self.clock()
        doc = {"cascade": state_to_dict(state), "posting": ctx.posting.model_dump(mode="json"), "policy": policy.model_dump(mode="json")}
        cur = w.execute(
            "INSERT INTO label_runs (queue_job_id, run_attempt, leg, kind, lane, job_id, content_hash, policy_version, policy_epoch, "
            "engine_hash, engine_option, coalesce_key, status, state, trace_id, enqueued_at, started_at, updated_at) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'running', ?, ?, ?, ?, ?) RETURNING id",
            (job.id, seq, leg, job.kind, job.lane, job.job_id, ctx.content_hash, policy.version,
             ctx.epoch if job.kind != "dry_run" else 0, engine_hash, dump_option(option), key, json.dumps(doc, ensure_ascii=False), trace_id,
             age_start, now, now),
        )
        run_id = int(cur.fetchone()[0])
        return w.execute("SELECT * FROM label_runs WHERE id = ?", (run_id,)).fetchone()

    def _without_call(self, row, owner: str, pinned: str | None, outcome: str, why: str) -> None:
        with self.db.write() as w:
            job = self._claim(w, row, owner, pinned)
            if job is None:
                return
            if outcome == "complete":
                self.queue.complete(w, job)
            else:
                self.queue.fail_in(w, job, why, permanent=outcome == "dead")
        self._count(f"{outcome}:{why.split(':', 1)[0]}")

    def _run_in_process(self, row, owner: str, pinned: str | None, ctx: labeling.Context, legs, engine: Any) -> None:
        out: dict[str, LabelResult] = {}
        for leg, policy in legs:
            t0 = time.perf_counter()
            try:
                res = engine.label(ctx.posting, policy)
            except Exception as exc:  # noqa: BLE001
                error, permanent = ledger_error(exc)
                with self.db.write() as w:
                    job = self._claim(w, row, owner, pinned)
                    if job is not None:
                        self.queue.fail_in(w, job, error, permanent=permanent)
                self._count("in_process_failed")
                return
            out[leg] = labeling.normalise(res, ctx.posting.job_id, policy.version, (time.perf_counter() - t0) * 1000)
        with self.db.write() as w:
            job = self._claim(w, row, owner, pinned)
            if job is None or not self.queue.complete(w, job):
                return
            if row["kind"] == "dry_run":
                labeling.write_dry_run(w, row["ref_id"], row["job_id"], out.get("baseline"), out["new"])
            else:
                labeling.write_label(w, job, ctx, out["new"], self.engine_hash, self.clock())
        self._count("in_process_done")

    def _issue(self, w, run: Row, state: CascadeState, posting: Posting, policy: Policy, *,
               call_id: str | None = None, doc: dict | None = None) -> None:
        call = state.pending
        tier = call.tier
        reissue = call_id is not None
        call_id = call_id or f"{run['queue_job_id']}.{run['run_attempt']}.{run['leg']}.{tier}.{run['call_issued'] + 1}"
        policy_d = policy.model_dump(mode="json")
        deadline = state.clock.deadline_at()
        payload = {
            "run_id": run["id"], "leg": run["leg"], "tier": tier, "lane": run["lane"], "kind": run["kind"],
            "call": asdict(call), "posting": posting.model_dump(mode="json"), "policy": policy_d,
            "policy_digest": policy_digest(policy_d), "policy_version": policy.version, "state": state_to_dict(state),
        }
        producer = self.producer
        option = option_of(run["engine_option"])
        if option is not None:
            payload["engine_option"] = option
            producer = producer_info("orchestrator", self._expected_hash(run) or run["engine_hash"])
        env = Envelope(type="model_call", job_id=run["job_id"], call_id=call_id, deadline=deadline, trace_id=run["trace_id"],
                       producer=producer, payload=payload)
        self.outbox.add(w, self.names.model_calls(tier, run["lane"]), env)
        doc = doc if doc is not None else json.loads(run["state"])
        doc["cascade"] = state_to_dict(state)
        now = self.clock()
        check_at = max(deadline, now) if reissue else deadline
        w.execute(
            "UPDATE label_runs SET status = 'running', step = ?, call_id = ?, state = ?, deadline_at = ?, due_at = NULL, "
            "call_issued = call_issued + 1, reissues = reissues + ?, updated_at = ? WHERE id = ?",
            (tier, call_id, json.dumps(doc, ensure_ascii=False), check_at, int(reissue), now, run["id"]),
        )
        self._count(f"issued:{tier}" + (":reissue" if reissue else ""))

    def on_model_result(self, env: Envelope) -> None:
        p = env.payload
        with self.db.write() as w:
            self._lock_ledger(w, w.execute("SELECT queue_job_id FROM label_runs WHERE id = ?", (int(p["run_id"]),)).fetchone())
            run = w.execute("SELECT * FROM label_runs WHERE id = ? FOR UPDATE", (int(p["run_id"]),)).fetchone()
            if run is None or run["status"] != "running" or run["call_id"] != env.call_id:
                self._count("result_ignored")
                return
            if self._orphaned(w, run):
                return
            if run["engine_hash"] != self._expected_hash(run):
                if not self.may_take(run):
                    raise Retry(5.0, "a run of another engine: left to the current orchestrator")
                return self._wait(w, run, "restart", 0.0, "engine changed: restarted under the current engine")
            state, posting, policy, doc = self._load(run)
            status = p["status"]
            self._count(f"result:{status}")
            for banked in p.get("banked") or []:
                _bank(doc, run_from_dict(banked))
            if status in ("engine_mismatch", "dropped") and p.get("banked"):
                w.execute("UPDATE label_runs SET state = ? WHERE id = ?", (json.dumps(doc, ensure_ascii=False), run["id"]))
            if status == "engine_mismatch":
                return self._wait(w, run, "reissue", self._backoff(run["reissues"]), "model workers run another engine")
            if status == "dropped":
                return self._wait(w, run, "reissue", self._backoff(run["reissues"]), "call dropped by a model worker")
            if status == "ok":
                agent_run = run_from_dict(p["run"])
                if p.get("clock"):
                    state.clock = Clock.restore(p["clock"])
                if agent_run.status == "deadline":
                    _bank(doc, agent_run)
                    return self._unavailable(w, run, state, posting, policy, doc, LLMUnavailable("item deadline reached", kind="deadline"))
                return self._advance(w, run, state, posting, policy, doc, agent_run, None)
            info = p.get("error") or {}
            err = error_from(info)
            if p.get("partial"):
                err.partial_run = run_from_dict(p["partial"])
            if info.get("category") == Category.PERMANENT and info.get("kind") not in HOLD_KINDS:
                return self._advance(w, run, state, posting, policy, doc, None, err)
            _bank(doc, err.partial_run)
            return self._unavailable(w, run, state, posting, policy, doc, err)

    def _load(self, run: Row) -> tuple[CascadeState, Posting, Policy, dict]:
        doc = json.loads(run["state"])
        return state_from_dict(doc["cascade"]), Posting.model_validate(doc["posting"]), Policy.model_validate(doc["policy"]), doc

    def _advance(self, w, run, state: CascadeState, posting: Posting, policy: Policy, doc: dict, agent_run: AgentRun | None,
                 err: LLMUnavailable | None) -> None:
        try:
            state = self._engine_of(run)[0].advance(state, posting, policy, agent_run, err)
        except EngineOptionError as exc:
            return self._fail_job(w, run, f"EngineOptionError: [permanent/engine_option] {exc}")
        except LLMUnavailable as exc:
            error, permanent = ledger_error(exc)
            if permanent:
                return self._fail_job(w, run, error)
            return self._hold(w, run, state, posting, policy, doc, "restart", f"no tier answered: {exc}")
        except Exception as exc:
            error, permanent = ledger_error(exc)
            if not permanent:
                raise
            log.exception("run %s: the engine raised after a %s result; dead-lettering the job", run["id"], run["step"])
            self._count("engine_defect")
            return self._fail_job(w, run, error)
        if state.done:
            return self._finish_leg(w, run, state, posting, policy, doc=doc)
        return self._issue(w, run, state, posting, policy, doc=doc)

    def _unavailable(self, w, run, state: CascadeState, posting: Posting, policy: Policy, doc: dict, err: LLMUnavailable) -> None:
        tier = state.pending.tier if state.pending is not None else run["step"]
        if tier == "tier2" and state.t1 is not None:
            return self._hold(w, run, state, posting, policy, doc, "tier2", f"tier 2 unavailable: {err}")
        if tier == "tier1" and "tier2" in self.tiers and state.clock.remaining_s() >= MIN_CALL_S:
            return self._advance(w, run, state, posting, policy, doc, None, err)
        return self._hold(w, run, state, posting, policy, doc, "restart", f"{tier} unavailable: {err}")

    def _backoff(self, n: int) -> float:
        base = self.jobs.hold_backoff_base_s * 2 ** max(0, min(n, 20))
        return min(self.jobs.hold_backoff_cap_s, base) * random.uniform(0.5, 1.0)

    def _hold(self, w, run, state: CascadeState, posting: Posting, policy: Policy, doc: dict, mode: str, reason: str) -> None:
        now = self.clock()
        end = run["enqueued_at"] + self.max_age(run["lane"])
        delay = min(self._backoff(run["holds"]), end - now)
        if delay <= 0:
            return self._fail_closed(w, run, state, posting, policy, doc, reason)
        doc["cascade"] = state_to_dict(state)
        w.execute(
            "UPDATE label_runs SET status = 'waiting', outcome = ?, due_at = ?, holds = holds + 1, error = ?, state = ?, updated_at = ? "
            "WHERE id = ?",
            (mode, now + delay, reason[:500], json.dumps(doc, ensure_ascii=False), now, run["id"]),
        )
        self._count(f"hold:{mode}")

    def _wait(self, w, run, mode: str, delay: float, reason: str) -> None:
        now = self.clock()
        w.execute(
            "UPDATE label_runs SET status = 'waiting', outcome = ?, due_at = ?, error = ?, updated_at = ? WHERE id = ?",
            (mode, now + delay, reason[:500], now, run["id"]),
        )
        self._count(f"wait:{mode}")

    def _fail_closed(self, w, run, state: CascadeState, posting: Posting, policy: Policy, doc: dict, reason: str) -> None:
        if run["kind"] != "label":
            return self._fail_job(w, run, f"ModelUnavailable: [retryable/max_age] {reason}"[:2000])
        state.errors.append(reason[:300])
        self.engine.hold(state, posting, policy, HOLD_NOTE)
        self._count("held")
        return self._finish_leg(w, run, state, posting, policy, outcome="held", doc=doc)

    def _fail_job(self, w, run, error: str) -> None:
        now = self.clock()
        job = self._ledger_job(w, run)
        w.execute(
            "UPDATE label_runs SET status = 'failed', outcome = 'dead', error = ?, finished_at = ?, updated_at = ?, due_at = NULL "
            f"WHERE queue_job_id = ? AND run_attempt = ? AND status IN {ACTIVE}",
            (error[:500], now, now, run["queue_job_id"], run["run_attempt"]),
        )
        if job is not None:
            self.queue.fail_in(w, job, error, permanent=True)
        self._release_coalesced(w, run)
        self._count("dead")

    def _orphaned(self, w, run) -> bool:
        if run["superseded_at"] is not None:
            self._supersede(w, run)
            return True
        row = w.execute("SELECT status, lease_owner FROM queue_jobs WHERE id = ?", (run["queue_job_id"],)).fetchone()
        if row is not None and row["status"] == "leased" and row["lease_owner"] == f"run:{run['queue_job_id']}.{run['run_attempt']}":
            return False
        now = self.clock()
        outcome = "cancelled" if row is not None and row["status"] == "cancelled" else "orphaned"
        w.execute(
            f"UPDATE label_runs SET status = 'cancelled', outcome = ?, finished_at = ?, updated_at = ?, due_at = NULL "
            f"WHERE queue_job_id = ? AND run_attempt = ? AND status IN {ACTIVE}",
            (outcome, now, now, run["queue_job_id"], run["run_attempt"]),
        )
        self._release_coalesced(w, run)
        self._count(f"stopped:{outcome}")
        return True

    def _ledger_job(self, w, run) -> Job | None:
        row = w.execute("SELECT * FROM queue_jobs WHERE id = ?", (run["queue_job_id"],)).fetchone()
        if row is None or row["status"] != "leased" or row["lease_owner"] != f"run:{run['queue_job_id']}.{run['run_attempt']}":
            return None
        return job_of(row)

    def _finish_leg(self, w, run, state: CascadeState, posting: Posting, policy: Policy, outcome: str = "labeled",
                    doc: dict | None = None) -> None:
        now = self.clock()
        doc = doc if doc is not None else json.loads(run["state"])
        result = _with_spent(labeling.normalise(state.result, posting.job_id, policy.version, state.clock.elapsed_ms()), doc)
        w.execute(
            "UPDATE label_runs SET status = 'done', outcome = ?, result = ?, finished_at = ?, updated_at = ?, due_at = NULL WHERE id = ?",
            (outcome, result.model_dump_json(), now, now, run["id"]),
        )
        self._lock_ledger(w, run)
        legs = w.execute("SELECT * FROM label_runs WHERE queue_job_id = ? AND run_attempt = ?",
                         (run["queue_job_id"], run["run_attempt"])).fetchall()
        if any(r["status"] != "done" for r in legs):
            return
        job = self._ledger_job(w, run)
        if job is None or not self.queue.complete(w, job):
            w.execute("UPDATE label_runs SET outcome = 'discarded' WHERE queue_job_id = ? AND run_attempt = ?",
                      (run["queue_job_id"], run["run_attempt"]))
            self._release_coalesced(w, run)
            self._count("discarded")
            return
        if run["kind"] == "dry_run":
            by_leg = {r["leg"]: LabelResult.model_validate_json(r["result"]) for r in legs}
            labeling.write_dry_run(w, job.ref_id, job.job_id, by_leg.get("baseline"), by_leg["new"])
            self._count("finished:dry_run")
            return
        prow = PostingRepo(w).get(run["job_id"])
        policy_row = w.execute("SELECT * FROM policies WHERE version = ?", (run["policy_version"],)).fetchone()
        ctx = labeling.Context(prow, posting, policy_row, policy, int(run["policy_epoch"]), run["content_hash"])
        label_id = labeling.write_label(w, job, ctx, result, run["engine_hash"], now)
        if label_id is None:
            got = w.execute("SELECT id FROM labels WHERE queue_job_id = ?", (job.id,)).fetchone()
            label_id = got["id"] if got else None
        self._complete_coalesced(w, run, ctx, label_id)
        self._count(f"finished:{run['kind']}:{outcome}")

    def _complete_coalesced(self, w, run, ctx: labeling.Context, label_id: int | None) -> None:
        for row in w.execute("SELECT * FROM queue_jobs WHERE coalesced_into = ? AND status = 'leased'", (run["id"],)).fetchall():
            cjob = job_of(row)
            joined = (row["lease_owner"] or "").startswith("coalesced:")
            if label_id is not None and joined and self.queue.complete(w, cjob):
                labeling.record_reused(w, cjob, label_id, ctx)
                self._count("coalesced_done")
            else:
                self._release_one(w, row, "coalesced run ended without a label")

    def _release_coalesced(self, w, run) -> None:
        for row in w.execute("SELECT * FROM queue_jobs WHERE coalesced_into = ? AND status = 'leased'", (run["id"],)).fetchall():
            self._release_one(w, row, "coalesced run ended")

    def _release_one(self, w, row, reason: str) -> None:
        w.execute("UPDATE queue_jobs SET coalesced_into = NULL WHERE id = ?", (row["id"],))
        self.queue.release(w, job_of(row), reason)
        self._count("released")

    def sweep(self) -> dict[str, int]:
        now = self.clock()
        c = self.db.conn()
        out = {"resumed": 0, "reissued": 0, "timed_out": 0, "max_age": 0, "cancelled": 0}
        for run in c.execute("SELECT * FROM label_runs WHERE status = 'waiting' AND due_at <= ? ORDER BY due_at LIMIT 200", (now,)).fetchall():
            if self.may_take(run):
                out["resumed"] += int(self._resume(run))
        for run in c.execute("SELECT * FROM label_runs WHERE status = 'running' AND deadline_at + ? < ? LIMIT 200",
                             (self.jobs.call_grace_s, now)).fetchall():
            if self.may_take(run):
                key = "reissued" if run["reissues"] < self.jobs.call_reissues else "timed_out"
                out[key] += int(self._timed_out(run))
        for lane in LANES:
            for run in c.execute("SELECT * FROM label_runs WHERE status = 'waiting' AND lane = ? AND enqueued_at + ? < ? LIMIT 200",
                                 (lane, self.max_age(lane), now)).fetchall():
                if self.may_take(run):
                    out["max_age"] += int(self._max_age(run))
        for run in c.execute(
            f"SELECT r.* FROM label_runs r JOIN queue_jobs q ON q.id = r.queue_job_id WHERE r.status IN {ACTIVE} "
            "AND q.status = 'cancelled' LIMIT 200"
        ).fetchall():
            with self.db.write() as w:
                cur = w.execute(f"UPDATE label_runs SET status = 'cancelled', outcome = 'cancelled', finished_at = ?, updated_at = ?, due_at = NULL "
                                f"WHERE id = ? AND status IN {ACTIVE}", (now, now, run["id"]))
                if cur.rowcount:
                    self._release_coalesced(w, run)
                    out["cancelled"] += 1
        if hasattr(self.queue, "admit_all"):
            out["admitted"] = self.queue.admit_all()
        if now - self._last["reconcile"] >= min(30.0, self.jobs.reconcile_after_s):
            self._last["reconcile"] = now
            out |= self.reconcile()
        if now - self._last["rerun"] >= self.jobs.hold_rerun_interval_s:
            self._last["rerun"] = now
            out["held_reruns"] = self.rerun_held(min_age_s=self.jobs.hold_rerun_min_age_s)
        relabel.drive_leased(self.db, self.queue, self.settings.governance, self.worker_id)
        for k, v in out.items():
            if v:
                self._count(f"sweep:{k}", v)
        return out

    @staticmethod
    def _lock_ledger(w, row: Row | None) -> None:
        if row is not None:
            w.execute("SELECT 1 FROM queue_jobs WHERE id = ? FOR UPDATE", (row["queue_job_id"],))

    def _cas(self, w, run) -> Row | None:
        self._lock_ledger(w, run)
        cur = w.execute("UPDATE label_runs SET updated_at = ? WHERE id = ? AND status = ? AND updated_at = ?",
                        (self.clock(), run["id"], run["status"], run["updated_at"]))
        if not cur.rowcount:
            return None
        return w.execute("SELECT * FROM label_runs WHERE id = ?", (run["id"],)).fetchone()

    def _resume(self, run) -> bool:
        if not self.steps:
            return False
        state, posting, policy, doc = self._load(run)
        try:
            engine, engine_hash = self._engine_of(run)
        except EngineOptionError as exc:
            with self.db.write() as w:
                cur = self._cas(w, run)
                if cur is None or self._orphaned(w, cur):
                    return False
                self._fail_job(w, cur, f"EngineOptionError: [permanent/engine_option] {exc}")
            return True
        restart = run["outcome"] == "restart" or run["engine_hash"] != engine_hash
        fresh = engine.start(posting, policy) if restart else None
        with self.db.write() as w:
            cur = self._cas(w, run)
            if cur is None or self._orphaned(w, cur):
                return False
            if restart:
                _bank(doc, state.t1)
                _bank(doc, state.t2)
                w.execute("UPDATE label_runs SET restarts = restarts + 1, engine_hash = ? WHERE id = ?", (engine_hash, run["id"]))
                cur = w.execute("SELECT * FROM label_runs WHERE id = ?", (run["id"],)).fetchone()
                if fresh.done:
                    self._finish_leg(w, cur, fresh, posting, policy, doc=doc)
                else:
                    self._issue(w, cur, fresh, posting, policy, doc=doc)
                return True
            if state.pending is None:
                log.error("run %s waiting without a pending call; restarting", run["id"])
                self._wait(w, cur, "restart", 0.0, "no pending call")
                return False
            if run["outcome"] == "tier2" or state.clock.remaining_s() < MIN_CALL_S:
                state.clock = Clock(state.clock.deadline_s)
                self._issue(w, cur, state, posting, policy, doc=doc)
            else:
                self._issue(w, cur, state, posting, policy, call_id=run["call_id"], doc=doc)
        return True

    def _timed_out(self, run) -> bool:
        state, posting, policy, doc = self._load(run)
        with self.db.write() as w:
            cur = self._cas(w, run)
            if cur is None or self._orphaned(w, cur):
                return False
            if cur["reissues"] < self.jobs.call_reissues:
                self._issue(w, cur, state, posting, policy, call_id=cur["call_id"], doc=doc)
            else:
                self._unavailable(w, cur, state, posting, policy, doc, LLMUnavailable("no result for the call", kind="timeout"))
            return True

    def _max_age(self, run) -> bool:
        state, posting, policy, doc = self._load(run)
        with self.db.write() as w:
            cur = self._cas(w, run)
            if cur is None or self._orphaned(w, cur):
                return False
            state.pending = None
            self._fail_closed(w, cur, state, posting, policy, doc, "maximum age reached")
            return True

    def reconcile(self) -> dict[str, int]:
        now = self.clock()
        after = self.jobs.reconcile_after_s
        c = self.db.conn()
        out = {"reannounced": 0, "released": 0, "reenqueued": 0}
        for lane in LANES:
            try:
                lag = self.bus.group_lag(self.group, [self.names.label_requests(lane)])
            except Exception:
                log.warning("reconciler: lag of %s unknown", lane, exc_info=True)
                continue
            if any(v > 0 for v in lag.values()):
                continue
            rows = c.execute(
                "SELECT * FROM queue_jobs q WHERE q.status = 'queued' AND q.admitted = 1 AND q.lane = ? AND q.available_at < ? AND NOT EXISTS ("
                " SELECT 1 FROM outbox_commands o WHERE o.published_at IS NULL AND o.msg_key = q.job_id) "
                "ORDER BY q.available_at LIMIT 500",
                (lane, now - after),
            ).fetchall()
            for row in rows:
                with self.db.write() as w:
                    cur = w.execute("UPDATE queue_jobs SET available_at = ? WHERE id = ? AND status = 'queued' AND available_at = ?",
                                    (now, row["id"], row["available_at"]))
                    if cur.rowcount:
                        self.queue.announce(w, w.execute("SELECT * FROM queue_jobs WHERE id = ?", (row["id"],)).fetchone(), "reconciled")
                        out["reannounced"] += 1
        leased = c.execute(
            "SELECT q.* FROM queue_jobs q WHERE q.status = 'leased' AND q.claimed_at < ? AND ("
            " (q.lease_owner LIKE 'run:%' AND NOT EXISTS (SELECT 1 FROM label_runs r WHERE r.queue_job_id = q.id "
            "   AND 'run:' || r.queue_job_id || '.' || r.run_attempt = q.lease_owner AND r.status IN ('running', 'waiting')))"
            " OR ((q.lease_owner LIKE 'coalesced:%' OR q.lease_owner LIKE 'after:%') AND NOT EXISTS (SELECT 1 FROM label_runs r "
            "   WHERE r.id = q.coalesced_into "
            "   AND r.status IN ('running', 'waiting')))) LIMIT 500",
            (now - after,),
        ).fetchall()
        for row in leased:
            with self.db.write() as w:
                again = w.execute("SELECT * FROM queue_jobs WHERE id = ? AND status = 'leased' AND lease_owner = ? FOR UPDATE",
                                  (row["id"], row["lease_owner"])).fetchone()
                if again is None:
                    continue
                if row["lease_owner"].startswith("run:"):
                    log.error("reconciler: ledger job %s leased by %s has no live run; released", row["id"], row["lease_owner"])
                self._release_one(w, again, "reconciled: no live run")
                out["released"] += 1
        stuck = c.execute(
            "SELECT p.job_id, p.content_hash FROM postings p WHERE p.status IN ('queued', 'processing') AND p.updated_at < ? "
            "AND NOT EXISTS (SELECT 1 FROM queue_jobs q WHERE q.job_id = p.job_id AND q.status IN ('queued', 'leased')) LIMIT 500",
            (_iso(now - after),),
        ).fetchall()
        for p in stuck:
            with self.db.write() as w:
                again = w.execute("SELECT status FROM postings WHERE job_id = ? FOR UPDATE", (p["job_id"],)).fetchone()
                busy = w.execute("SELECT 1 FROM queue_jobs WHERE job_id = ? AND status IN ('queued', 'leased')", (p["job_id"],)).fetchone()
                if again is None or again["status"] not in ("queued", "processing") or busy:
                    continue
                PostingRepo(w).set_status(p["job_id"], "queued")
                self.queue.enqueue(w, [NewJob(kind="label", job_id=p["job_id"], lane="live", content_hash=p["content_hash"])])
                out["reenqueued"] += 1
        if any(out.values()):
            log.warning("reconciler: %d re-announced, %d released, %d postings re-enqueued", out["reannounced"], out["released"], out["reenqueued"])
        return out

    def models_healthy(self) -> bool:
        quiet = self.jobs.recovery_quiet_s
        seen: set[str] = set()
        for comp in controls.components(self.db.conn()):
            if not comp["live"] or not comp["role"].startswith("model-worker-"):
                continue
            detail, age = comp["detail"], float(comp["age_s"])
            for b in detail.get("breakers", []):
                if b.get("state") == "open":
                    return False
                ago = b.get("last_failure_s_ago")
                if b.get("consecutive_failures") and ago is not None and ago + age < quiet:
                    return False
            for lim in detail.get("limiters", {}).values():
                ago = lim.get("last_throttle_s_ago")
                if ago is not None and ago + age < quiet:
                    return False
            seen.add(comp["role"].removeprefix("model-worker-"))
        return bool(self.tiers) and all(t in seen for t in self.tiers)

    def rerun_held(self, limit: int = 200, min_age_s: float = 60.0) -> int:
        if not self.steps or not self.models_healthy():
            return 0
        rows = labeling.held_postings(self.db.conn(), limit, labeled_before=_iso(self.clock() - min_age_s), max_holds=self.jobs.hold_reruns)
        n = 0
        for r in rows:
            with self.db.write() as w:
                w.execute("SELECT 1 FROM postings WHERE job_id = ? FOR UPDATE", (r["job_id"],))
                if w.execute("SELECT 1 FROM queue_jobs WHERE job_id = ? AND status IN ('queued', 'leased')", (r["job_id"],)).fetchone():
                    continue
                self.queue.enqueue(w, [NewJob(kind="label", job_id=r["job_id"], lane="backfill", content_hash=r["content_hash"], priority=50)])
                n += 1
        return n

    def status(self) -> dict[str, Any]:
        c = self.db.conn()
        runs = {r["status"]: r["n"] for r in c.execute("SELECT status, COUNT(*) AS n FROM label_runs GROUP BY status")}
        return {"consumer": self.loop.status(), "counts": dict(self.counts), "runs": runs, "step_engine": self.steps,
                "current_engine": self.current_engine(), "engine_variants": self.variants.built()}

    def write_status(self, status: str = "ok") -> None:
        try:
            self.status_writer.write(engine_hash=self.engine_hash, status=status, detail=self.status(), in_flight=self.loop.in_flight)
        except Exception:
            log.exception("orchestrator status write failed")
        self._current = (-1e18, None)

    def _background(self) -> None:
        last_status = time.monotonic()
        while not self.stop.wait(self.jobs.sweep_interval_s):
            try:
                self.sweep()
            except OperationalError:
                log.warning("sweeper: database busy", exc_info=True)
            except Exception:
                log.exception("sweeper failed")
            if time.monotonic() - last_status >= self.jobs.status_interval_s:
                last_status = time.monotonic()
                self.write_status("draining" if self.loop.draining else "ok")

    def run(self, stop: threading.Event | None = None) -> None:
        stop = stop or self.stop
        self.stop = stop
        self.write_status()
        t = threading.Thread(target=self._background, name=f"{self.worker_id}-sweeper", daemon=True)
        t.start()
        try:
            self.loop.run(stop, drain_s=self.jobs.drain_s)
        finally:
            self.status_writer.remove()


def _bank(doc: dict, run: AgentRun | None) -> None:
    if run is None or not run.calls:
        return
    t = run.totals()
    spent = doc.setdefault("spent", {"calls": 0, "cost_usd": 0.0, "input_tokens": 0, "output_tokens": 0, "cache_read_tokens": 0})
    spent["calls"] += len(run.calls)
    for k in ("cost_usd", "input_tokens", "output_tokens", "cache_read_tokens"):
        spent[k] += t[k]


def _with_spent(result: LabelResult, doc: dict) -> LabelResult:
    spent = doc.get("spent")
    if not spent or not spent.get("calls"):
        return result
    return result.model_copy(update={
        "cost_usd": result.cost_usd + spent["cost_usd"],
        "input_tokens": result.input_tokens + spent["input_tokens"],
        "output_tokens": result.output_tokens + spent["output_tokens"],
        "cache_read_tokens": result.cache_read_tokens + spent["cache_read_tokens"],
        "errors": [*result.errors, f"includes {spent['calls']} billed model calls of earlier attempts"],
    })
