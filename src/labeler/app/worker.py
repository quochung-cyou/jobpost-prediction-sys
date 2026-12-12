from __future__ import annotations

import json
import logging
import math
import os
import signal
import socket
import threading
import time
import uuid

from labeler.agent.prompt import DEV_BOUNDARY_KEY
from labeler.app import dryrun, events, labeling, relabel
from labeler.app.db import Connection, Database, Row, now_iso
from labeler.app.labeling import NoPublishedPolicy  # noqa: F401
from labeler.app.policy_store import policy_from_yaml, published_version
from labeler.app.queue import DbQueue, Job
from labeler.app.repositories import LabelRepo, PostingRepo
from labeler.app.settings import Settings
from labeler.engine import Engine, load_engine
from labeler.llm.client import ReplayMiss

log = logging.getLogger("labeler.worker")


class LeaseLost(Exception):
    pass


class EngineUnavailable(RuntimeError):
    ...


def _pin(conn: Connection, row: Row) -> str | None:
    if row["kind"] == "dry_run":
        r = conn.execute("SELECT policy_version FROM dry_runs WHERE id = ?", (row["ref_id"],)).fetchone()
        return r["policy_version"] if r else None
    if row["kind"] == "label":
        PostingRepo(conn).set_status(row["job_id"], "processing", only_from=("queued",))
    return published_version(conn)


def check_boundary_key(engine_spec: str) -> None:
    if not engine_spec.startswith("labeler.pipeline:"):
        return
    mode = os.environ.get("LABELER_LLM_MODE", "replay").strip().lower()
    key = os.environ.get("LABELER_BOUNDARY_KEY", "").strip()
    if mode != "replay" and (not key or key == DEV_BOUNDARY_KEY):
        raise RuntimeError(
            f"LABELER_LLM_MODE={mode} needs LABELER_BOUNDARY_KEY set to a secret of your own "
            "(uv run labeler app gen-token); the development key is public and only replay mode may use it"
        )


def _on_dead(conn: Connection, job: Job, error: str) -> None:
    log.warning("dead-lettered job %s (%s %s): %s", job.id, job.kind, job.job_id, error)
    posting_status = None
    if job.kind == "label":
        PostingRepo(conn).mark_failed_if_unlabeled(job.job_id)
        row = PostingRepo(conn).get(job.job_id)
        posting_status = row["status"] if row is not None else None
    elif job.kind == "relabel" and job.ref_id is not None:
        relabel.record_item(conn, job.ref_id, job.job_id, "failed")
    elif job.kind == "dry_run" and job.ref_id is not None:
        dryrun.record_item(conn, job.ref_id, job.job_id, None, None, failed=True)
    events.emit(
        conn,
        "queue.dead_lettered",
        "queue_job",
        str(job.id),
        {
            "queue_job_id": job.id,
            "kind": job.kind,
            "job_id": job.job_id,
            "lane": job.lane,
            "attempts": job.attempts,
            "ref_id": job.ref_id,
            "content_hash": job.content_hash,
            "error_type": error.split(":", 1)[0].strip()[:80],
            "posting_status": posting_status,
        },
        audience="marketplace" if job.kind == "label" else "internal",
    )


def build_queue(settings: Settings, db: Database, clock=time.time) -> DbQueue:
    kwargs = dict(
        lease_seconds=settings.lease_seconds,
        max_attempts=settings.max_attempts,
        backoff_base=settings.backoff_base_seconds,
        backoff_max=settings.backoff_max_seconds,
        backoff_jitter=settings.backoff_jitter,
        backfill_rate=settings.backfill_rate,
        pinner=_pin,
        on_dead=_on_dead,
        clock=clock,
    )
    if settings.jobs.kafka:
        from labeler.app.jobs.topics import TopicNames
        from labeler.app.jobs.transport import KafkaQueue

        return KafkaQueue(db, names=TopicNames(settings.jobs.topic_prefix), max_bytes=settings.jobs.message_max_bytes,
                          admit_window=settings.jobs.admit_window, **kwargs)
    return DbQueue(db, **kwargs)


class Worker:
    def __init__(
        self,
        settings: Settings,
        db: Database,
        engine: Engine | None = None,
        *,
        threads: int | None = None,
        worker_id: str | None = None,
        clock=time.time,
    ):
        self.settings = settings
        self.db = db
        self.engine: Engine | None = None
        self.engine_hash: str | None = None
        self.engine_error: str | None = None
        self.engine_attempts = 0
        self.threads = max(1, threads or settings.worker_threads)
        self.worker_id = worker_id or f"{socket.gethostname()}-{os.getpid()}-{uuid.uuid4().hex[:4]}"
        self.clock = clock
        self.queue = build_queue(settings, db, clock)
        share = min(1.0, max(0.0, settings.backfill_max_share))
        self.backfill_cap = self.threads if share >= 1.0 else math.ceil(self.threads * share)
        self.stop = threading.Event()
        self._lock = threading.Lock()
        self._in_flight: dict[int, Job] = {}
        self._backfill_busy = 0
        self._threads: list[threading.Thread] = []
        self.processed = 0
        self._force_cache: dict[int, bool] = {}
        if engine is not None:
            self._set_engine(engine)

    @property
    def engine_status(self) -> str:
        if self.engine is not None:
            return "ok"
        return "error" if self.engine_error else "loading"

    def _set_engine(self, engine: Engine) -> None:
        description = engine.describe()
        with self.db.write() as c:
            h = LabelRepo(c).ensure_engine(description, self.settings.engine, deployed=True)
        self.engine_hash = h
        self.engine_error = None
        self.engine = engine

    def try_load_engine(self) -> bool:
        self.engine_attempts += 1
        try:
            check_boundary_key(self.settings.engine)
            self._set_engine(load_engine(self.settings.engine, **self._engine_kwargs()))
        except Exception as exc:
            self.engine_error = f"{type(exc).__name__}: {exc}"[:2000]
            log.exception("engine %s failed to load (attempt %d): %s", self.settings.engine, self.engine_attempts, self.engine_error)
            return False
        log.info("engine %s loaded: %s", self.settings.engine, json.dumps(self.engine.describe(), default=str))
        return True

    def _engine_kwargs(self) -> dict:
        from labeler.app.jobs.runner import _with_client
        from labeler.llm.client import get_client
        from labeler.llm.faults import from_env

        return _with_client(self.settings.engine, dict(self.settings.engine_kwargs), from_env(get_client()))

    def _engine_loop(self) -> None:
        while self.engine is None and not self.stop.is_set():
            if self.try_load_engine():
                self._heartbeat()
                return
            self._heartbeat()
            self.stop.wait(self.settings.engine_retry_seconds)

    def start(self) -> None:
        self._heartbeat()
        for i in range(self.threads):
            t = threading.Thread(target=self._loop, name=f"worker-{i}", daemon=True)
            t.start()
            self._threads.append(t)
        hb = threading.Thread(target=self._heartbeat_loop, name="worker-heartbeat", daemon=True)
        hb.start()
        self._threads.append(hb)
        if self.engine is None:
            loader = threading.Thread(target=self._engine_loop, name="worker-engine", daemon=True)
            loader.start()
            self._threads.append(loader)
        log.info("worker %s: %d threads (backfill cap %d), engine %s", self.worker_id, self.threads, self.backfill_cap, self.settings.engine)

    def shutdown(self, timeout: float = 30.0) -> None:
        self.stop.set()
        deadline = time.time() + timeout
        for t in self._threads:
            t.join(max(0.0, deadline - time.time()))
        try:
            with self.db.write() as c:
                c.execute("DELETE FROM workers WHERE worker_id = ?", (self.worker_id,))
        except Exception:
            log.exception("could not deregister worker %s", self.worker_id)

    def run_forever(self) -> None:
        def _stop(signum, _frame):
            log.info("signal %s: finishing in-flight jobs", signum)
            self.stop.set()

        signal.signal(signal.SIGTERM, _stop)
        signal.signal(signal.SIGINT, _stop)
        self.start()
        while not self.stop.is_set():
            self.stop.wait(1.0)
        self.shutdown()

    def run_until_idle(self, max_jobs: int | None = None) -> int:
        if self.engine is None and not self.try_load_engine():
            raise EngineUnavailable(self.engine_error or "engine not loaded")
        n = 0
        while max_jobs is None or n < max_jobs:
            if not self.process_one():
                break
            n += 1
        return n

    def _reserve_backfill(self) -> bool:
        with self._lock:
            if self._backfill_busy < self.backfill_cap:
                self._backfill_busy += 1
                return True
            return False

    def _release_backfill(self) -> None:
        with self._lock:
            self._backfill_busy -= 1

    def process_one(self) -> bool:
        if self.engine is None:
            return False
        reserved = self._reserve_backfill()
        try:
            job = self.queue.claim(self.worker_id, allow_backfill=reserved)
        except Exception:
            if reserved:
                self._release_backfill()
            raise
        if reserved and (job is None or job.lane != "backfill"):
            self._release_backfill()
            reserved = False
        if job is None:
            return False
        with self._lock:
            self._in_flight[job.id] = job
        try:
            self._handle(job)
        except LeaseLost:
            log.info("job %s: lease lost or job cancelled; result discarded", job.id)
        except Exception as exc:  # noqa: BLE001
            outcome = self.queue.fail(job, f"{type(exc).__name__}: {exc}", permanent=isinstance(exc, ReplayMiss))
            if outcome == "retry" and job.kind == "label":
                with self.db.write() as c:
                    PostingRepo(c).set_status(job.job_id, "queued", only_from=("processing",))
            log.warning("job %s (%s %s) attempt %d failed (%s): %s", job.id, job.kind, job.job_id, job.attempts, outcome, exc)
        finally:
            with self._lock:
                self._in_flight.pop(job.id, None)
            if reserved:
                self._release_backfill()
            self.processed += 1
        return True

    def _loop(self) -> None:
        idle = self.settings.poll_interval_seconds
        while not self.stop.is_set():
            try:
                worked = self.process_one()
            except Exception:
                log.exception("worker loop error")
                worked = False
            if worked:
                idle = self.settings.poll_interval_seconds
            else:
                self.stop.wait(idle)
                idle = min(idle * 2, 0.25)

    def _handle(self, job: Job) -> None:
        c = self.db.conn()
        ctx = labeling.load(c, job)
        if ctx.skip is not None:
            with self.db.write() as w:
                if not self.queue.complete(w, job):
                    raise LeaseLost()
            return
        posting, policy = ctx.posting, ctx.policy
        if job.kind == "dry_run":
            return self._handle_dry_run(job, posting)
        same = labeling.reusable(c, job, ctx, self.engine_hash, labeling.forced(c, job, self._force_cache))
        if same is not None:
            with self.db.write() as w:
                if not self.queue.complete(w, job):
                    raise LeaseLost()
                labeling.write_reuse(w, job, ctx, same, self.engine_hash, self.clock())
            return
        t0 = time.perf_counter()
        result = self.engine.label(posting, policy)
        engine_ms = (time.perf_counter() - t0) * 1000
        result = _normalise(result, posting.job_id, policy.version, engine_ms)
        done_at = self.clock()
        with self.db.write() as w:
            if not self.queue.complete(w, job):
                raise LeaseLost()
            labeling.write_label(w, job, ctx, result, self.engine_hash, done_at)

    def _handle_dry_run(self, job: Job, posting) -> None:
        c = self.db.conn()
        run = c.execute("SELECT * FROM dry_runs WHERE id = ?", (job.ref_id,)).fetchone()
        if run is None or run["status"] != "running":
            with self.db.write() as w:
                if not self.queue.complete(w, job):
                    raise LeaseLost()
            return
        new_policy = policy_from_yaml(run["policy_yaml"])
        engine = self.engine
        old = None
        if run["baseline"] == "rerun":
            old_policy = policy_from_yaml(run["baseline_yaml"])
            t0 = time.perf_counter()
            old = _normalise(engine.label(posting, old_policy), posting.job_id, old_policy.version, (time.perf_counter() - t0) * 1000)
        t0 = time.perf_counter()
        new = _normalise(engine.label(posting, new_policy), posting.job_id, new_policy.version, (time.perf_counter() - t0) * 1000)
        with self.db.write() as w:
            if not self.queue.complete(w, job):
                raise LeaseLost()
            dryrun.record_item(w, run["id"], job.job_id, old, new)

    def _heartbeat(self) -> None:
        with self._lock:
            ids = list(self._in_flight)
        if ids:
            self.queue.extend(self.worker_id, ids)
        engine = self.engine
        with self.db.write() as c:
            c.execute(
                "INSERT INTO workers (worker_id, host, pid, engine, engine_hash, threads, in_flight, started_at, last_seen, "
                "engine_status, engine_error, engine_attempts) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?) "
                "ON CONFLICT (worker_id) DO UPDATE SET in_flight = excluded.in_flight, last_seen = excluded.last_seen, "
                "engine = excluded.engine, engine_hash = excluded.engine_hash, engine_status = excluded.engine_status, "
                "engine_error = excluded.engine_error, engine_attempts = excluded.engine_attempts",
                (
                    self.worker_id,
                    socket.gethostname(),
                    os.getpid(),
                    engine.name if engine is not None else self.settings.engine,
                    self.engine_hash if engine is not None else None,
                    self.threads,
                    len(ids),
                    now_iso(),
                    time.time(),
                    self.engine_status,
                    self.engine_error,
                    self.engine_attempts,
                ),
            )

    def _heartbeat_loop(self) -> None:
        while not self.stop.wait(self.settings.heartbeat_seconds):
            try:
                self._heartbeat()
            except Exception:
                log.exception("heartbeat failed")
            relabel.drive_leased(self.db, self.queue, self.settings.governance, self.worker_id)


_normalise = labeling.normalise
