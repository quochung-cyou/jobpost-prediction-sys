from __future__ import annotations

import json
import threading
import time
import zlib
from collections import Counter

import pytest

from labeler import pipeline
from labeler.agent.runtime import MIN_CALL_S
from labeler.app import events
from labeler.app.db import Database, OperationalError
from labeler.app.jobs.bus import partition_for
from labeler.app.jobs.runner import Stack
from labeler.app.queue import NewJob
from labeler.app.relay import DeliveryError, PermanentDeliveryError, Relay
from labeler.app.repositories import PostingRepo
from labeler.app.seed import seed_policies
from labeler.app.worker import build_queue
from labeler.llm.client import LLMUnavailable
from labeler.llm.faults import FaultyClient
from labeler.pipeline import HOLD_DECIDED_BY
from labeler.policy import dump_policy
from tests import pg_support
from tests.jobs_support import (
    T1,
    T2,
    PostingModel,
    all_labeled,
    build_test_cascade,
    kafka_settings,
    labels,
    new_bus,
    posting,
    submit,
    wait_for,
    with_jobs,
)
from tests.test_app_support import test_v1


@pytest.fixture
def kdb(tmp_path):
    settings = kafka_settings(tmp_path)
    pdir = tmp_path / "policies"
    pdir.mkdir(exist_ok=True)
    (pdir / "v1.yaml").write_text("# test pack\n" + dump_policy(test_v1()))
    d = Database(settings.database_url)
    d.migrate()
    seed_policies(d, pdir)
    return settings, d


def count(db: Database, sql: str, *args) -> int:
    return db.conn().execute(sql, args).fetchone()[0]


class Timed:
    def __init__(self, inner):
        self.inner = inner
        self.durations: list[tuple[str, float]] = []
        self._lock = threading.Lock()

    def __getattr__(self, name):
        return getattr(self.inner, name)

    def create(self, model_key, body, timeout_s=30.0, tag="", **route):
        t0 = time.monotonic()
        try:
            return self.inner.create(model_key, body, timeout_s=timeout_s, tag=tag, **route)
        finally:
            with self._lock:
                self.durations.append((model_key, time.monotonic() - t0))


def test_a_tier1_brownout_cannot_keep_the_in_process_engine_past_its_deadline(monkeypatch):
    monkeypatch.setattr(pipeline, "deadline_s", lambda: 6.0)
    model = Timed(FaultyClient(PostingModel(), {"latency_ms": 60_000, "only_models": [T1]}))
    eng = build_test_cascade(client=model)
    t0 = time.monotonic()
    res = eng.label(posting(1, "violating"), test_v1())
    wall = time.monotonic() - t0
    assert wall <= 6.0 + 0.5, wall
    assert res.label == "NEEDS_REVIEW" and any("deadline" in e for e in res.errors), (res.label, res.errors)
    assert all(d <= 6.0 + 0.2 for _, d in model.durations), model.durations


def test_a_tier1_brownout_cannot_keep_a_job_run_past_its_deadline(kdb, monkeypatch):
    budget = MIN_CALL_S + 1.0
    monkeypatch.setattr(pipeline, "deadline_s", lambda: budget)
    settings, db = kdb
    settings = with_jobs(settings, max_age_s=2.5 * budget, call_max_attempts=1)
    model = Timed(FaultyClient(PostingModel(), {"latency_ms": 60_000, "only_models": [T1]}))
    with Stack(settings, db, bus=new_bus(), inner=model):
        submit(db, build_queue(settings, db), [posting(1, "violating")])
        assert wait_for(lambda: all_labeled(db, 1), timeout=60)
    row = labels(db)["job-1"]
    assert row["label"] == "NEEDS_REVIEW" and row["decided_by"] == HOLD_DECIDED_BY
    tier1 = [d for m, d in model.durations if m == T1]
    assert len(tier1) >= 2 and max(tier1) <= budget + 0.3, tier1
    assert count(db, "SELECT COUNT(*) FROM label_runs WHERE outcome = 'held'") == 1


class RegionDown:
    mode = "fake"

    def __init__(self, inner, down: str):
        self.inner = inner
        self.down = down
        self.calls: Counter[str] = Counter()
        self._lock = threading.Lock()

    def create(self, model_key, body, timeout_s=30.0, tag="", region=None, profile_id=None, **route):
        with self._lock:
            self.calls[region or "?"] += 1
        if region == self.down:
            raise LLMUnavailable(f"{model_key}: {region} endpoint unavailable", kind="server", status=503)
        return self.inner.create(model_key, body, timeout_s=timeout_s, tag=tag, **route)


def test_a_source_region_outage_fails_over_to_the_second_region_and_its_breaker_stops_the_retries(kdb):
    settings, db = kdb
    routes = {m: [{"region": "us-west-2"}, {"region": "us-east-1", "profile_id": "us.profile-for-east"}] for m in (T1, T2)}
    settings = with_jobs(settings, model_routes=routes, breaker_failures=3, breaker_cooldown_s=60.0, breaker_max_cooldown_s=60.0)
    model = RegionDown(PostingModel(), "us-west-2")
    first = [posting(i, kind) for i, kind in enumerate(["allowed", "violating", "escalate"] * 4)]
    later = [posting(100 + i, kind) for i, kind in enumerate(["allowed", "violating", "escalate"] * 4)]
    with Stack(settings, db, bus=new_bus(), inner=model) as stack:
        submit(db, build_queue(settings, db), first)
        assert wait_for(lambda: all_labeled(db, len(first)), timeout=60)
        west = model.calls["us-west-2"]
        breakers = {b["key"]: b["state"] for w in stack.workers.values() for b in w.status()["breakers"]}
        submit(db, build_queue(settings, db), later)
        assert wait_for(lambda: all_labeled(db, len(first) + len(later)), timeout=60)
    ref = build_test_cascade(client=PostingModel())
    for p in first + later:
        want = ref.label(p, test_v1())
        got = labels(db)[p.job_id]
        assert (got["label"], got["decided_by"]) == (want.label, want.decided_by), p.job_id
    assert breakers[f"{T1}@us-west-2"] == "open" and breakers[f"{T1}@us-east-1/us.profile-for-east"] == "closed"
    assert model.calls["us-west-2"] == west
    assert count(db, "SELECT COUNT(*) FROM dlq_entries") == 0


def test_a_database_outage_after_the_model_calls_repays_no_call(kdb):
    settings, db = kdb
    model = PostingModel()
    items = [posting(1, "allowed"), posting(2, "violating"), posting(3, "escalate")]
    with Stack(settings, db, bus=new_bus(), inner=model) as stack:
        until = {"t": float("inf")}

        def down(real):
            def wrapped(*args, **kwargs):
                if time.monotonic() < until["t"]:
                    raise OperationalError("disk I/O error")
                return real(*args, **kwargs)
            return wrapped

        stack.orchestrator.on_model_result = down(stack.orchestrator.on_model_result)
        for w in stack.workers.values():
            w.calls.finish = down(w.calls.finish)
        until["t"] = time.monotonic() + 2.0
        submit(db, build_queue(settings, db), items)
        assert wait_for(lambda: model.count() >= len(items), timeout=30)
        assert wait_for(lambda: all_labeled(db, len(items)), timeout=60)
    want, ref_model = {}, PostingModel()
    ref = build_test_cascade(client=ref_model)
    for p in items:
        want[p.job_id] = ref.label(p, test_v1())
        assert labels(db)[p.job_id]["label"] == want[p.job_id].label.value
    assert model.count() == ref_model.count()
    assert count(db, "SELECT COUNT(*) FROM dlq_entries") == 0


def test_an_engine_raising_after_tier1_pays_one_call_and_dead_letters_the_job_with_its_class(kdb):
    settings, db = kdb
    model = PostingModel()
    with Stack(settings, db, bus=new_bus(), inner=model) as stack:
        engine = stack.orchestrator.engine
        real = engine.advance

        def broken(state, posting_, policy, run, error):
            if run is not None:
                raise KeyError("reconcile: section 9")
            return real(state, posting_, policy, run, error)

        engine.advance = broken
        submit(db, build_queue(settings, db), [posting(2, "violating")])
        assert wait_for(lambda: count(db, "SELECT COUNT(*) FROM queue_jobs WHERE status = 'dead'") == 1)
        time.sleep(1.0)
    assert model.count() == 1 and model.count(T1) == 1
    job = db.conn().execute("SELECT last_error FROM queue_jobs").fetchone()
    assert job["last_error"].startswith("KeyError: [permanent/internal]"), job["last_error"]
    run = db.conn().execute("SELECT status, outcome, restarts, reissues FROM label_runs").fetchone()
    assert tuple(run) == ("failed", "dead", 0, 0)
    assert db.conn().execute("SELECT status FROM postings WHERE job_id = 'job-2'").fetchone()["status"] == "failed"


def test_ten_edits_in_one_second_pay_for_at_most_two_cascades_and_leave_one_current_label(kdb):
    settings, db = kdb
    model = PostingModel(latency_s=1.5)
    queue = build_queue(settings, db)
    with Stack(settings, db, bus=new_bus(), inner=model):
        t0 = time.monotonic()
        for i in range(10):
            p = posting(1).model_copy(update={"description": f"We build accounting software, edit {i}. Salary listed."})
            with db.write() as c:
                row, _ = PostingRepo(c).upsert(p, status="queued")
                queue.enqueue(c, [NewJob(kind="label", job_id=p.job_id, lane="live", content_hash=row["content_hash"])])
            time.sleep(0.09)
        assert time.monotonic() - t0 < 1.5
        assert wait_for(lambda: count(db, "SELECT COUNT(*) FROM queue_jobs WHERE status IN ('queued', 'leased')") == 0, timeout=30)
        assert wait_for(lambda: all_labeled(db, 1), timeout=30)
    final = db.conn().execute("SELECT content_hash, current_label_id FROM postings WHERE job_id = 'job-1'").fetchone()
    current = db.conn().execute("SELECT content_hash FROM labels WHERE id = ?", (final["current_label_id"],)).fetchone()
    assert current["content_hash"] == final["content_hash"]
    cascades = count(db, "SELECT COUNT(*) FROM label_runs WHERE call_issued > 0")
    assert cascades <= 2, cascades
    assert model.count(T1) <= 2 * 2
    assert count(db, "SELECT COUNT(*) FROM queue_jobs WHERE status = 'done'") == 10


def test_job_id_keys_spread_postings_evenly():
    n, parts = 50_000, 12
    per = Counter(partition_for(f"acme-{i}", parts) for i in range(n))
    assert max(per.values()) / (n / parts) < 1.1
    assert all(partition_for(k, parts) == zlib.crc32(k.encode()) % parts for k in ("acme-1", "x", "17747"))


class PickySink:
    def __init__(self, name: str, reject: set[int] | None = None, down: bool = False):
        self.name = name
        self.reject = reject or set()
        self.down = down
        self.got: list[int] = []

    def send(self, batch):
        if self.down:
            raise DeliveryError("connection refused")
        bad = [e["id"] for e in batch if e["id"] in self.reject]
        if bad:
            raise PermanentDeliveryError(f"HTTP 422 for {bad}")
        self.got += [e["id"] for e in batch]


def _emit(db: Database, n: int) -> list[int]:
    ids = []
    with db.write() as c:
        for i in range(n):
            ids.append(events.emit(c, "posting.labeled", "posting", f"p{i}", {"job_id": f"p{i}", "label": "ALLOWED"}))
    return ids


def test_a_rejected_event_is_parked_for_its_sink_only_and_the_stream_moves_on(tmp_path):
    db = Database(pg_support.database_for(tmp_path / "relay.db"))
    db.migrate()
    ids = _emit(db, 5)
    picky = PickySink("picky", reject={ids[1]})
    happy = PickySink("happy")
    assert Relay(db, picky, name="picky", batch_size=10).drain() == 5
    assert Relay(db, happy, name="happy", batch_size=10).drain() == 5
    assert picky.got == [ids[0], ids[2], ids[3], ids[4]] and happy.got == ids
    parked = [tuple(r) for r in db.conn().execute("SELECT sink, event_id FROM event_dead_letters")]
    assert parked == [("picky", ids[1])]


def test_a_run_of_rejections_is_a_sink_outage_not_a_reason_to_park_everything(tmp_path):
    db = Database(pg_support.database_for(tmp_path / "relay.db"))
    db.migrate()
    ids = _emit(db, 6)
    sink = PickySink("bad", reject=set(ids))
    relay = Relay(db, sink, name="bad", batch_size=10, max_parked_in_row=2, max_attempts=1, sleep=lambda s: None)
    with pytest.raises(DeliveryError):
        relay.drain()
    assert count(db, "SELECT COUNT(*) FROM event_dead_letters") == 2
    assert relay.cursor() == ids[1]
    down = Relay(db, PickySink("bad", down=True), name="bad", max_attempts=1, sleep=lambda s: None)
    with pytest.raises(DeliveryError):
        down.run_once()
    assert down.cursor() == ids[1]


def test_the_kafka_event_sink_rejects_an_oversized_event_for_good(tmp_path):
    from labeler.app.jobs.bus import InProcessBus
    from labeler.app.relay import KafkaSink

    bus = InProcessBus()
    bus.ensure_topic("t.label-events", 3)
    sink = KafkaSink(bus, "t.label-events", max_bytes=2_000)
    db = Database(pg_support.database_for(tmp_path / "relay.db"))
    db.migrate()
    with db.write() as c:
        small = events.emit(c, "posting.labeled", "posting", "p1", {"job_id": "p1", "label": "ALLOWED"})
        big = events.emit(c, "posting.labeled", "posting", "p2", {"job_id": "p2", "rationale": "x" * 5_000})
    assert Relay(db, sink, name=sink.name).drain() == 2
    assert [tuple(r) for r in db.conn().execute("SELECT event_id FROM event_dead_letters")] == [(big,)]
    (sent,) = bus.records("t.label-events")
    assert sent.key == "p1" and json.loads(sent.value)["payload"]["id"] == small
