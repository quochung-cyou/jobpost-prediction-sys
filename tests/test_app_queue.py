from __future__ import annotations

import time

import pytest

from labeler.app.fake_engine import FakeEngine
from labeler.app.queue import NewJob
from labeler.app.repositories import LabelRepo
from labeler.app.worker import EngineUnavailable, Worker, build_queue
from labeler.schemas import Label
from tests.test_app_support import (
    ANALYST,
    FEE,
    MKT,
    PLAIN,
    TRIAL,
    add_draft,
    governed_publish,
    make_settings,
    posting,
    publish,
    put_label,
    v2_yaml,
)


class Clock:
    def __init__(self, t: float = 1_000_000.0):
        self.t = t

    def __call__(self) -> float:
        return self.t


def _enqueue(db, queue, *jobs: NewJob) -> list[int]:
    with db.write() as c:
        return queue.enqueue(c, list(jobs))


def _dead_jobs(db) -> list[dict]:
    return [dict(r) for r in db.conn().execute("SELECT * FROM queue_jobs WHERE status = 'dead' ORDER BY id DESC")]


def test_lease_expiry_redelivers_and_old_owner_cannot_complete(settings, db):
    clock = Clock()
    q = build_queue(settings, db, clock)
    _enqueue(db, q, NewJob(kind="label", job_id="1"))
    a = q.claim("worker-a")
    assert a is not None and a.attempts == 1 and a.pinned_policy_version == "v1"
    assert q.claim("worker-b") is None
    clock.t += settings.lease_seconds + 1
    b = q.claim("worker-b")
    assert b is not None and b.id == a.id and b.attempts == 2 and b.lease_owner == "worker-b"
    with db.write() as c:
        assert not q.complete(c, a)
        assert q.complete(c, b)
    assert q.depth()["live"] == {"queued": 0, "leased": 0, "dead": 0}


def test_heartbeat_extends_lease(settings, db):
    clock = Clock()
    q = build_queue(settings, db, clock)
    _enqueue(db, q, NewJob(kind="label", job_id="1"))
    a = q.claim("worker-a")
    clock.t += settings.lease_seconds * 0.9
    assert q.extend("worker-a", [a.id]) == 1
    clock.t += settings.lease_seconds * 0.5
    assert q.claim("worker-b") is None


def test_backoff_is_exponential_then_dead_letter(tmp_path, db):
    s = make_settings(tmp_path, backoff_base_seconds=2.0, backoff_jitter=0.0, max_attempts=3)
    clock = Clock()
    q = build_queue(s, db, clock)
    _enqueue(db, q, NewJob(kind="label", job_id="1"))
    delays = []
    for attempt in range(1, 4):
        job = q.claim("w")
        assert job is not None and job.attempts == attempt
        outcome = q.fail(job, "boom")
        row = db.conn().execute("SELECT status, available_at FROM queue_jobs WHERE id = ?", (job.id,)).fetchone()
        if outcome == "retry":
            delays.append(row["available_at"] - clock.t)
            assert q.claim("w") is None
            clock.t = row["available_at"]
    assert delays == [2.0, 4.0]
    assert outcome == "dead" and row["status"] == "dead"
    assert q.depth()["live"]["dead"] == 1


def test_live_lane_served_before_backfill(settings, db):
    q = build_queue(settings, db, Clock())
    _enqueue(db, q, *[NewJob(kind="label", job_id=f"b{i}", lane="backfill") for i in range(5)])
    _enqueue(db, q, NewJob(kind="label", job_id="live-1", lane="live"))
    assert q.claim("w").job_id == "live-1"
    assert q.claim("w").job_id == "b0"
    assert q.claim("w", allow_backfill=False) is None


def test_priority_within_lane(settings, db):
    q = build_queue(settings, db, Clock())
    _enqueue(db, q, NewJob(kind="relabel", job_id="r", lane="backfill", priority=0))
    _enqueue(db, q, NewJob(kind="dry_run", job_id="d", lane="backfill", priority=10))
    assert q.claim("w").job_id == "d"


def test_backfill_token_bucket(tmp_path, db):
    s = make_settings(tmp_path, backfill_rate=1.0)
    clock = Clock()
    q = build_queue(s, db, clock)
    _enqueue(db, q, *[NewJob(kind="label", job_id=f"b{i}", lane="backfill") for i in range(3)])
    assert q.claim("w") is not None
    assert q.claim("w") is None
    _enqueue(db, q, NewJob(kind="label", job_id="live", lane="live"))
    assert q.claim("w").job_id == "live"
    clock.t += 1.0
    assert q.claim("w") is not None


def test_backfill_share_cap(tmp_path, db):
    w = Worker(make_settings(tmp_path, backfill_max_share=0.5), db, engine=FakeEngine(), threads=4)
    assert w.backfill_cap == 2
    assert w._reserve_backfill() and w._reserve_backfill() and not w._reserve_backfill()
    w._release_backfill()
    assert w._reserve_backfill()
    assert Worker(make_settings(tmp_path, backfill_max_share=1.0), db, engine=FakeEngine(), threads=4).backfill_cap == 4


def test_engine_failures_retry_then_dead_letter(settings, db, client):
    w = Worker(settings, db, engine=FakeEngine(fail_job_ids=["bad"]), threads=1)
    client.post("/v1/postings", json=posting("bad", PLAIN), headers=MKT)
    client.post("/v1/postings", json=posting("good", PLAIN), headers=MKT)
    w.run_until_idle()
    assert client.get("/v1/postings/bad", headers=MKT).json()["status"] == "failed"
    assert client.get("/v1/postings/good", headers=MKT).json()["status"] == "labeled"
    dead = _dead_jobs(db)
    assert len(dead) == 1 and dead[0]["job_id"] == "bad" and dead[0]["attempts"] == settings.max_attempts
    assert "simulated engine failure" in dead[0]["last_error"]
    assert client.get("/v1/stats", headers=ANALYST).json()["queue"]["failed"] == 1


class _ReplayOnlyEngine(FakeEngine):
    def label(self, posting, policy):
        from labeler.llm.client import ReplayMiss

        if posting.job_id.startswith("new"):
            raise ReplayMiss(f"no cached response for request of {posting.job_id} (LABELER_LLM_MODE=replay)")
        return super().label(posting, policy)


def test_replay_miss_dead_letters_on_the_first_attempt(settings, db, client):
    w = Worker(settings, db, engine=_ReplayOnlyEngine(), threads=1)
    client.post("/v1/postings", json=posting("new1", PLAIN), headers=MKT)
    client.post("/v1/postings", json=posting("seen1", PLAIN), headers=MKT)
    w.run_until_idle()
    assert client.get("/v1/postings/new1", headers=MKT).json()["status"] == "failed"
    assert client.get("/v1/postings/seen1", headers=MKT).json()["status"] == "labeled"
    dead = _dead_jobs(db)
    assert len(dead) == 1 and dead[0]["attempts"] == 1 and dead[0]["last_error"].startswith("ReplayMiss:")
    assert settings.max_attempts > 1


def test_transient_failure_recovers(settings, db, client):
    w = Worker(settings, db, engine=FakeEngine(fail_first=1), threads=1)
    client.post("/v1/postings", json=posting("t1", FEE), headers=MKT)
    w.run_until_idle()
    body = client.get("/v1/postings/t1", headers=MKT).json()
    assert body["status"] == "labeled" and body["result"]["label"] == "VIOLATING"
    assert db.conn().execute("SELECT attempts FROM queue_jobs WHERE job_id = 't1'").fetchone()[0] == 2


def test_redelivered_job_writes_one_label(settings, db, worker):
    q = worker.queue
    with db.write() as c:
        from labeler.app.repositories import PostingRepo
        from labeler.schemas import Posting

        PostingRepo(c).upsert(Posting(**posting("r1", PLAIN)))
        q.enqueue(c, [NewJob(kind="label", job_id="r1")])
    job = q.claim(worker.worker_id)
    worker._handle(job)
    with db.write() as c:
        from labeler.schemas import LabelResult

        res = LabelResult(job_id="r1", label=Label.ALLOWED, confidence=0.5, policy_version="v1")
        assert LabelRepo(c).insert(res, content_hash="x", policy_hash="y", policy_epoch=1, engine_hash=worker.engine_hash,
                                   origin="live", queue_job_id=job.id) is None
    assert db.conn().execute("SELECT COUNT(*) FROM labels WHERE job_id = 'r1'").fetchone()[0] == 1


def test_late_write_under_older_policy_does_not_win(settings, db, worker):
    put_label(db, "e1", TRIAL, Label.ALLOWED, [])
    add_draft(db, "v2", v2_yaml())
    publish(db, "v2")
    newer = put_label(db, "e1", TRIAL, Label.VIOLATING, ["§6"], version="v2")
    row = db.conn().execute("SELECT * FROM postings WHERE job_id = 'e1'").fetchone()
    assert row["current_label_id"] == newer
    with db.write() as c:
        from labeler.schemas import LabelResult

        repo = LabelRepo(c)
        old = repo.insert(LabelResult(job_id="e1", label=Label.ALLOWED, confidence=0.5, policy_version="v1"),
                          content_hash=row["content_hash"], policy_hash="h", policy_epoch=1, engine_hash=worker.engine_hash, origin="live")
        assert not repo.promote("e1", old, row["content_hash"], 1)
    assert db.conn().execute("SELECT current_label_id FROM postings WHERE job_id = 'e1'").fetchone()[0] == newer


def test_publish_mid_flight_pins_claim_time_version(settings, db, client, worker):
    client.post("/v1/postings", json=posting("p1", TRIAL), headers=MKT)
    job = worker.queue.claim(worker.worker_id)
    add_draft(db, "v2", v2_yaml())
    assert governed_publish(client, worker, "v2", None).status_code == 200
    worker._handle(job)
    res = client.get("/v1/postings/p1", headers=MKT).json()["result"]
    assert res["policy_version"] == "v1" and res["label"] == "ALLOWED"
    client.post("/v1/postings", json=posting("p2", TRIAL), headers=MKT)
    worker.run_until_idle()
    res2 = client.get("/v1/postings/p2", headers=MKT).json()["result"]
    assert res2["policy_version"] == "v2" and res2["label"] == "VIOLATING" and res2["policy_sections"] == ["§6"]


def _wait(cond, timeout: float = 5.0) -> bool:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if cond():
            return True
        time.sleep(0.02)
    return cond()


def test_engine_load_failure_is_reported_not_fatal(tmp_path, db, client, monkeypatch):
    from labeler.app import cli

    assert client.get("/healthz").json() == {"status": "degraded", "reason": "no_worker"}
    broken = make_settings(tmp_path, engine="labeler.no_such_module:build", engine_retry_seconds=0.05)
    client.post("/v1/postings", json=posting("x1", FEE), headers=MKT)
    w = Worker(broken, db, threads=1, worker_id="broken-worker")
    with pytest.raises(EngineUnavailable, match="ModuleNotFoundError"):
        w.run_until_idle()
    w.start()
    try:
        assert _wait(lambda: w.engine_attempts >= 3)
        assert client.get("/healthz").json() == {"status": "degraded", "reason": "engine_error"}
        h = client.get("/v1/health", headers=ANALYST).json()
        assert h["ok"] and h["engine_status"] == "error" and "no_such_module" in h["engine_error"]
        assert h["workers"][0]["engine_status"] == "error" and h["workers"][0]["engine_attempts"] >= 1
        assert client.get("/v1/postings/x1", headers=MKT).json()["status"] == "queued"
        monkeypatch.setenv("LABELER_DATABASE_URL", broken.database_url)
        with pytest.raises(SystemExit, match="engine failed to load"):
            cli.main(["healthcheck", "--worker"])
    finally:
        w.shutdown(timeout=2)
    assert client.get("/healthz").json()["reason"] == "no_worker"
    fixed = Worker(make_settings(tmp_path), db, threads=1, worker_id="fixed-worker")
    fixed.start()
    try:
        assert _wait(lambda: client.get("/v1/postings/x1", headers=MKT).json()["status"] == "labeled")
        assert client.get("/healthz").json() == {"status": "ok", "reason": None}
        cli.main(["healthcheck", "--worker"])
    finally:
        fixed.shutdown(timeout=2)


