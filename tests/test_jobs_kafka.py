from __future__ import annotations

import functools
import json
import os
import signal
import subprocess
import sys
import threading
import time
import uuid

import pytest

from labeler import REPO_ROOT
from labeler.app.db import Database
from labeler.app.jobs.bus import OutRecord
from labeler.app.jobs.runner import Stack, build_bus, ensure_topics, make_model_worker, specs_for
from labeler.app.jobs.topics import apply
from labeler.app.seed import seed_policies
from labeler.app.settings import JobSettings
from labeler.app.worker import build_queue
from labeler.llm.client import LLMClient, ReplayMiss
from labeler.llm.faults import FaultyClient
from labeler.schemas import Posting
from tests.jobs_support import all_labeled, labels, submit, wait_for
from tests.test_app_support import make_settings

BOOTSTRAP = os.environ.get("LABELER_KAFKA_BOOTSTRAP", "")
COMPOSE_PROJECT = os.environ.get("LABELER_KAFKA_COMPOSE_PROJECT", "")
RECORDED = REPO_ROOT / "runs" / "dev_val" / "cascade-prec"
ENGINE = "labeler.pipeline:build_cascade"

pytestmark = [
    pytest.mark.skipif(not BOOTSTRAP or BOOTSTRAP == "memory", reason="needs a Kafka broker: set LABELER_KAFKA_BOOTSTRAP=host:port"),
    pytest.mark.skipif(not (RECORDED / "predictions.jsonl").exists() or not (REPO_ROOT / "data/splits/dev_val.parquet").exists(),
                       reason="needs the recorded run runs/dev_val/cascade-prec and the dev_val split"),
]


@functools.cache
def recorded() -> dict[str, dict]:
    with open(RECORDED / "predictions.jsonl") as f:
        return {r["job_id"]: r for r in map(json.loads, f)}


@functools.cache
def _postings() -> dict[str, Posting]:
    from labeler.data import load_split, to_postings

    return {p.job_id: p for p in to_postings(load_split("dev_val"))}


def pick(n_tier1: int, n_tier2: int, skip: int = 0) -> list[Posting]:
    rec = list(recorded().values())
    t1 = [r["job_id"] for r in rec if r["decided_by"].startswith("tier1:")][skip:skip + n_tier1]
    t2 = [r["job_id"] for r in rec if r["decided_by"].startswith("tier2:") and any(s["step"] == "tier1" for s in r["route_steps"])]
    return [_postings()[j] for j in t1 + t2[skip:skip + n_tier2]]


def _steps(result: dict) -> list[tuple]:
    return [(s.get("step"), s.get("outcome")) for s in result.get("route_steps") or []]


def mismatches(db: Database, items: list[Posting]) -> list[dict]:
    got, rec, out = labels(db), recorded(), []
    for p in items:
        g, r = got[p.job_id], rec[p.job_id]
        res = json.loads(g["result"]) if g["result"] else {}
        mine = (g["label"], res.get("policy_sections"), g["decided_by"], _steps(res))
        want = (r["label"], r["policy_sections"], r["decided_by"], _steps(r))
        if mine != want:
            out.append({"job_id": p.job_id, "got": mine, "recorded": want})
    return out


def count(db: Database, sql: str, *args) -> int:
    return db.conn().execute(sql, args).fetchone()[0]


def duplicate_labels(db: Database) -> int:
    return count(db, "SELECT COUNT(*) FROM (SELECT job_id FROM labels GROUP BY job_id HAVING COUNT(*) > 1)")


JOBS = dict(
    transport="kafka",
    replication_factor=1,
    min_insync_replicas=1,
    partitions=3,
    session_timeout_ms=6000,
    sweep_interval_s=0.2,
    status_interval_s=0.5,
    call_grace_s=3.0,
    call_lease_s=5.0,
    reconcile_after_s=5.0,
    drain_s=10.0,
    call_backoff_base_s=0.2,
    call_backoff_cap_s=2.0,
    hold_backoff_base_s=0.2,
    hold_backoff_cap_s=2.0,
    breaker_cooldown_s=1.0,
    breaker_max_cooldown_s=3.0,
)


@pytest.fixture
def kenv(tmp_path, monkeypatch):
    monkeypatch.setenv("LABELER_LLM_MODE", "replay")
    monkeypatch.delenv("LABELER_LLM_FAULTS", raising=False)
    jobs = JobSettings(**(JOBS | {"bootstrap": BOOTSTRAP, "topic_prefix": f"it{uuid.uuid4().hex[:10]}"}))
    settings = make_settings(tmp_path, engine=ENGINE, engine_kwargs={}, jobs=jobs)
    db = Database(settings.database_url)
    db.migrate()
    seed_policies(db)
    bus = build_bus(settings)
    apply(bus.admin(), specs_for(settings))
    ensure_topics(bus, settings, wait_s=60)
    _wait_for_group_coordinator(bus, settings)
    return settings, db, bus


def _wait_for_group_coordinator(bus, settings, timeout_s: float = 120.0) -> None:
    from labeler.app.jobs.topics import TopicNames

    joined = threading.Event()
    c = bus.consumer(f"{settings.jobs.topic_prefix}.warm-up", "warm-up")
    try:
        c.subscribe([TopicNames(settings.jobs.topic_prefix).dlq], on_assign=lambda _tps: joined.set())
        deadline = time.monotonic() + timeout_s
        while not joined.is_set() and time.monotonic() < deadline:
            c.poll(0.5)
        assert joined.is_set(), "no consumer group join within the warm-up time"
    finally:
        c.close()


def replay_client() -> LLMClient:
    return LLMClient(breaker=False, retries=0)


def test_the_polling_thread_makes_no_blocking_broker_request(kenv):
    from labeler.app.jobs.topics import TopicNames

    settings, _db, bus = kenv
    names = TopicNames(settings.jobs.topic_prefix)
    topics = [names.label_requests(lane) for lane in ("live", "backfill")] + [names.model_results(lane) for lane in ("live", "backfill")]
    assigned = threading.Event()
    c = bus.consumer(f"{settings.jobs.topic_prefix}.poll-check", "poll-check")
    try:
        c.subscribe(topics, on_assign=lambda _tps: assigned.set())
        p = bus.producer("poll-check")
        p.send([OutRecord(topics[0], str(i), b"{}", {}) for i in range(5)])
        got, end = [], time.monotonic() + 60
        while len(got) < 5 and time.monotonic() < end:
            rec = c.poll(0.2)
            if rec is not None:
                got.append(rec)
        assert assigned.is_set() and len(got) == 5
        lag_s, commit_s = [], []
        for _ in range(5):
            t0 = time.monotonic()
            c.lag()
            lag_s.append(time.monotonic() - t0)
            t0 = time.monotonic()
            c.commit({got[-1].tp: got[-1].offset + 1}, asynchronous=True)
            commit_s.append(time.monotonic() - t0)
            c.poll(0.1)
        assert max(lag_s) < 0.05 and max(commit_s) < 0.05, (lag_s, commit_s)
        assert c.failed_commits() == []
        p.close()
    finally:
        c.close()


def test_recorded_dev_val_items_label_as_recorded_over_kafka(kenv):
    settings, db, bus = kenv
    items = pick(12, 12)
    with Stack(settings, db, bus=bus) as stack:
        submit(db, build_queue(settings, db), items)
        assert wait_for(lambda: all_labeled(db, len(items)), timeout=180)
        answered = {t: sum(v for k, v in w.counts.items() if k.startswith("ok:")) for t, w in stack.workers.items()}
        counts = {"orchestrator": dict(stack.orchestrator.counts)} | {t: dict(w.counts) for t, w in stack.workers.items()}
    assert mismatches(db, items) == []
    assert duplicate_labels(db) == 0
    assert count(db, "SELECT COUNT(*) FROM model_call_results WHERE executions != 1") == 0
    assert count(db, "SELECT COUNT(*) FROM dlq_entries") == 0
    assert answered == {"tier1": len(items), "tier2": 12}, counts


class DoublingBus:
    def __init__(self, inner):
        self.inner = inner

    def __getattr__(self, name):
        return getattr(self.inner, name)

    def producer(self, name: str = ""):
        inner = self.inner.producer(name)

        class _P:
            def send(self, records: list[OutRecord], timeout: float = 30.0):
                inner.send([r for r in records for _ in range(2)], timeout)

            def close(self):
                inner.close()

        return _P()


def test_every_message_twice_on_the_broker_changes_nothing(kenv):
    settings, db, bus = kenv
    items = pick(4, 4, skip=12)
    with Stack(settings, db, bus=DoublingBus(bus)) as stack:
        submit(db, build_queue(settings, db), items)
        assert wait_for(lambda: all_labeled(db, len(items)), timeout=180)
        time.sleep(2.0)
        orch = dict(stack.orchestrator.counts)
        served = sum(w.counts.get("duplicate_served", 0) + w.counts.get("busy_elsewhere", 0) for w in stack.workers.values())
    assert mismatches(db, items) == []
    assert duplicate_labels(db) == 0
    assert count(db, "SELECT COUNT(*) FROM model_call_results WHERE executions != 1") == 0
    assert orch.get("request_ignored", 0) + orch.get("request_raced", 0) >= len(items)
    assert orch.get("result_ignored", 0) >= len(items) and served >= len(items)


def _child_env(settings, **extra: str) -> dict[str, str]:
    j = settings.jobs
    return os.environ | {
        "LABELER_DATABASE_URL": settings.database_url,
        "LABELER_ENGINE": ENGINE,
        "LABELER_ENGINE_KWARGS": "{}",
        "LABELER_LLM_MODE": "replay",
        "LABELER_TRANSPORT": "kafka",
        "LABELER_KAFKA_BOOTSTRAP": BOOTSTRAP,
        "LABELER_KAFKA_TOPIC_PREFIX": j.topic_prefix,
        "LABELER_KAFKA_REPLICATION_FACTOR": "1",
        "LABELER_KAFKA_MIN_INSYNC_REPLICAS": "1",
        "LABELER_KAFKA_PARTITIONS": str(j.partitions),
        "LABELER_KAFKA_SESSION_TIMEOUT_MS": str(j.session_timeout_ms),
        "LABELER_CALL_LEASE_SECONDS": str(j.call_lease_s),
        "LABELER_STATUS_INTERVAL_SECONDS": str(j.status_interval_s),
    } | extra


def test_a_model_worker_process_killed_mid_call_loses_nothing(kenv, tmp_path):
    settings, db, bus = kenv
    items = pick(4, 2, skip=16)
    env = _child_env(settings, LABELER_LLM_FAULTS=json.dumps({"latency_ms": 120_000}), LABELER_CALL_LEASE_SECONDS="15")
    log_path = tmp_path / "model-worker-tier1.log"
    with open(log_path, "wb") as log:
        child = subprocess.Popen([sys.executable, "-m", "labeler.cli", "app", "model-worker", "--tier", "tier1"], env=env,
                                 cwd=REPO_ROOT, stdout=log, stderr=subprocess.STDOUT)
    try:
        with Stack(settings, db, bus=bus, tiers=("tier2",)) as stack:
            submit(db, build_queue(settings, db), items)
            mark = f"-{child.pid}-"

            def running_in_child() -> int:
                return count(db, "SELECT COUNT(*) FROM model_call_results WHERE status = 'running' AND strpos(owner, ?) > 0", mark)

            assert wait_for(lambda: running_in_child() == len(items), timeout=90), log_path.read_text(errors="replace")[-3000:]
            killed = [r[0] for r in db.conn().execute("SELECT call_id FROM model_call_results WHERE status = 'running'")]
            child.send_signal(signal.SIGKILL)
            child.wait(10)
            replacement = make_model_worker(settings, db, bus, "tier1", worker_id="tier1-replacement")
            t = threading.Thread(target=replacement.run, args=(stack.stop,), daemon=True)
            t.start()
            assert wait_for(lambda: all_labeled(db, len(items)), timeout=180)
            waited = replacement.counts.get("busy_elsewhere", 0)
        t.join(30)
    finally:
        if child.poll() is None:
            child.kill()
            child.wait(10)
    assert mismatches(db, items) == []
    assert duplicate_labels(db) == 0
    marks = ",".join("?" * len(killed))
    rows = db.conn().execute(f"SELECT executions, result FROM model_call_results WHERE call_id IN ({marks})", killed).fetchall()
    assert [r["executions"] for r in rows] == [2] * len(killed)
    assert {json.loads(r["result"])["payload"]["worker"] for r in rows} == {"tier1-replacement"}
    assert waited >= 1


@pytest.mark.skipif(not COMPOSE_PROJECT, reason="restarts the broker: set LABELER_KAFKA_COMPOSE_PROJECT")
def test_a_broker_restart_mid_run_loses_and_duplicates_nothing(kenv):
    settings, db, bus = kenv
    items = pick(6, 4, skip=20)
    slow = FaultyClient(replay_client(), {"latency_ms": 1500})
    with Stack(settings, db, bus=bus, inner=slow):
        submit(db, build_queue(settings, db), items)
        assert wait_for(lambda: count(db, "SELECT COUNT(*) FROM model_call_results WHERE status = 'running'") >= 1, timeout=90)
        out = subprocess.run(["docker", "compose", "-p", COMPOSE_PROJECT, "restart", "kafka"], check=False, capture_output=True,
                             text=True, timeout=180)
        assert out.returncode == 0, out.stderr
        assert wait_for(lambda: all_labeled(db, len(items)), timeout=300)
    assert mismatches(db, items) == []
    assert duplicate_labels(db) == 0
    assert count(db, "SELECT COUNT(*) FROM outbox_commands WHERE published_at IS NULL") == 0
    assert count(db, "SELECT COUNT(*) FROM dlq_entries") == 0


class AlwaysMiss:
    mode = "replay"

    def create(self, model_key: str, body: dict, timeout_s: float = 30.0, tag: str = "", **_route):
        raise ReplayMiss(f"no cached response for {model_key} (LABELER_LLM_MODE=replay)")


def test_a_dead_lettered_job_goes_through_the_dlq_and_replays_once_fixed(kenv):
    settings, db, bus = kenv
    items = pick(0, 1, skip=24)
    with Stack(settings, db, bus=bus, inner=AlwaysMiss()):
        (qid,) = submit(db, build_queue(settings, db), items)
        assert wait_for(lambda: count(db, "SELECT COUNT(*) FROM queue_jobs WHERE id = ? AND status = 'dead'", qid) == 1, timeout=90)
        assert wait_for(lambda: count(db, "SELECT COUNT(*) FROM dlq_entries") == 2, timeout=60)
    entries = db.conn().execute("SELECT * FROM dlq_entries ORDER BY tier").fetchall()
    assert [(e["tier"], e["error_category"], e["error_kind"]) for e in entries] == [("tier1", "permanent", "replay_miss"),
                                                                                    ("tier2", "permanent", "replay_miss")]
    assert all(e["source_topic"].startswith(f"{settings.jobs.topic_prefix}.model-calls.") for e in entries)
    queue = build_queue(settings, db)
    assert queue.requeue_dead([qid]) == 0
    with Stack(settings, db, bus=bus):
        assert queue.requeue_dead([qid], include_permanent=True) == 1
        assert wait_for(lambda: all_labeled(db, 1), timeout=120)
    assert mismatches(db, items) == []
    assert count(db, "SELECT COUNT(*) FROM queue_jobs WHERE id = ? AND status = 'done'", qid) == 1
