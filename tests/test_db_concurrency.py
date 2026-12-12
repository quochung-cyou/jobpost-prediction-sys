from __future__ import annotations

import threading
from collections import Counter

from labeler.app.analyst import review
from labeler.app.db import Database
from labeler.app.jobs.envelope import Envelope
from labeler.app.jobs.model_worker import CallStore
from labeler.app.policy_store import PolicyStore
from labeler.app.queue import NewJob
from labeler.app.repositories import LabelRepo, ReviewRepo
from labeler.app.worker import build_queue
from labeler.schemas import Label, LabelResult
from tests.test_app_support import TRIAL, put_label


def _together(n: int, fn) -> list:
    start = threading.Barrier(n)
    out: list = [None] * n
    errors: list[BaseException] = []

    def run(i: int) -> None:
        start.wait()
        try:
            out[i] = fn(i)
        except BaseException as exc:  # noqa: BLE001
            errors.append(exc)

    threads = [threading.Thread(target=run, args=(i,)) for i in range(n)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(60)
    assert not errors, errors
    return out


def test_concurrent_claimers_take_every_job_exactly_once(settings, db):
    queue = build_queue(settings, db)
    with db.write() as c:
        queue.enqueue(c, [NewJob(kind="label", job_id=f"j{i}", lane="live" if i % 3 else "backfill") for i in range(120)])
    pools = [Database(settings.database_url, max_size=2) for _ in range(6)]

    def drain(i: int) -> list[int]:
        q = build_queue(settings, pools[i])
        got = []
        while (job := q.claim(f"claimer-{i}")) is not None:
            got.append(job.id)
            with pools[i].write() as c:
                assert q.complete(c, job)
        return got

    claimed = [jid for got in _together(len(pools), drain) for jid in got]
    assert len(claimed) == 120 and len(set(claimed)) == 120
    assert queue.depth()["live"]["queued"] == queue.depth()["backfill"]["queued"] == 0


def test_expired_leases_are_reaped_once_while_claimers_race(settings, db):
    clock = [1_000_000.0]
    queue = build_queue(settings, db, lambda: clock[0])
    with db.write() as c:
        queue.enqueue(c, [NewJob(kind="label", job_id=f"r{i}") for i in range(30)])
    first = [queue.claim("gone") for _ in range(30)]
    assert all(j is not None for j in first)
    clock[0] += settings.lease_seconds + 1 + settings.backoff_max_seconds
    pools = [Database(settings.database_url, max_size=2) for _ in range(6)]

    def drain(i: int) -> list:
        q = build_queue(settings, pools[i], lambda: clock[0])
        got = []
        while (job := q.claim(f"claimer-{i}")) is not None:
            got.append((job.id, job.attempts))
        return got

    claimed = [x for got in _together(len(pools), drain) for x in got]
    assert sorted(j for j, _ in claimed) == sorted(j.id for j in first)
    assert {a for _, a in claimed} == {2}
    attempts = db.conn().execute("SELECT attempts, COUNT(*) AS n FROM queue_jobs GROUP BY attempts").fetchall()
    assert [tuple(r) for r in attempts] == [(2, 30)]


def test_one_model_call_is_run_by_one_worker(settings, db):
    env = Envelope(type="model_call", job_id="m1", call_id="7.1.new.tier1", payload={"run_id": 7, "tier": "tier1", "lane": "live"})
    stores = [CallStore(Database(settings.database_url, max_size=1)) for _ in range(8)]
    verdicts = _together(len(stores), lambda i: stores[i].claim(env, f"worker-{i}", 30.0)[0])
    assert Counter(verdicts) == {"run": 1, "busy": 7}
    row = db.conn().execute("SELECT status, executions FROM model_call_results WHERE call_id = ?", (env.call_id,)).fetchone()
    assert (row["status"], row["executions"]) == ("running", 1)


def _second_label(db, job_id: str) -> tuple[int, str, int]:
    with db.write() as c:
        row = c.execute("SELECT content_hash FROM postings WHERE job_id = ?", (job_id,)).fetchone()
        prow = PolicyStore(c).row("v1")
        repo = LabelRepo(c)
        result = LabelResult(job_id=job_id, label=Label.VIOLATING, policy_sections=["§6"], confidence=0.9, policy_version="v1",
                             decided_by="manual")
        epoch = prow["publish_seq"] or 0
        lid = repo.insert(result, content_hash=row["content_hash"], policy_hash=prow["content_hash"], policy_epoch=epoch,
                          engine_hash=repo.ensure_engine({"name": "manual"}, "manual"), origin="test")
        return lid, row["content_hash"], epoch


def test_a_label_landing_during_a_review_waits_for_it_and_is_held(settings, db):
    first = put_label(db, "rv1", TRIAL, Label.ALLOWED, [])
    second, content_hash, epoch = _second_label(db, "rv1")
    other = Database(settings.database_url, max_size=1)
    promoted: list[bool] = []

    def land() -> None:
        with other.write() as c:
            promoted.append(LabelRepo(c).promote("rv1", second, content_hash, epoch))

    with db.write() as c:
        _, label_row = review.check(c, job_id="rv1", label_id=first, content_hash=content_hash)
        t = threading.Thread(target=land)
        t.start()
        t.join(1.0)
        assert t.is_alive(), "the promote did not wait for the review"
        ReviewRepo(c).add(job_id="rv1", label_row=label_row, decision="ALLOWED", sections=[], note="", reviewer="ann")
    t.join(30)
    assert promoted == [False]
    assert db.conn().execute("SELECT current_label_id FROM postings WHERE job_id = 'rv1'").fetchone()[0] == first


def test_a_review_during_a_promote_waits_and_sees_the_label_moved(settings, db):
    first = put_label(db, "rv2", TRIAL, Label.ALLOWED, [])
    second, content_hash, epoch = _second_label(db, "rv2")
    other = Database(settings.database_url, max_size=1)
    outcome: list[BaseException] = []

    def submit() -> None:
        try:
            with other.write() as c:
                review.check(c, job_id="rv2", label_id=first, content_hash=content_hash)
        except review.LabelMoved as exc:
            outcome.append(exc)

    with db.write() as c:
        assert LabelRepo(c).promote("rv2", second, content_hash, epoch)
        t = threading.Thread(target=submit)
        t.start()
        t.join(1.0)
        assert t.is_alive(), "the review checks did not wait for the promote"
    t.join(30)
    assert len(outcome) == 1 and outcome[0].info["current_label_id"] == second
    assert db.conn().execute("SELECT COUNT(*) FROM reviews WHERE job_id = 'rv2'").fetchone()[0] == 0
