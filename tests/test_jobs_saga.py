from __future__ import annotations

import dataclasses
import json
import threading
import time

import pytest

from labeler import pipeline
from labeler.agent.runtime import MIN_CALL_S
from labeler.app import relabel
from labeler.app.db import Database, OperationalError
from labeler.app.jobs.bus import InProcessBus, OutRecord
from labeler.app.jobs.runner import Stack
from labeler.app.seed import seed_policies
from labeler.app.worker import build_queue
from labeler.llm.client import ReplayMiss
from labeler.llm.faults import FaultyClient
from labeler.pipeline import HOLD_DECIDED_BY
from labeler.policy import Policy, dump_policy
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


def _v2() -> Policy:
    data = test_v1().model_dump(mode="json")
    data["version"] = "v2"
    data["status"] = "draft"
    return Policy.model_validate(data)


@pytest.fixture
def kdb(tmp_path):
    settings = kafka_settings(tmp_path)
    pdir = tmp_path / "policies"
    pdir.mkdir(exist_ok=True)
    (pdir / "v1.yaml").write_text("# test pack\n" + dump_policy(test_v1()))
    (pdir / "v2.yaml").write_text("# test pack v2\n" + dump_policy(_v2()))
    d = Database(settings.database_url)
    d.migrate()
    seed_policies(d, pdir)
    return settings, d


def reference(items, model=None):
    model = model or PostingModel()
    eng = build_test_cascade(client=model)
    return {p.job_id: eng.label(p, test_v1()) for p in items}, model


def count(db: Database, sql: str, *args) -> int:
    return db.conn().execute(sql, args).fetchone()[0]


MIX = [posting(1, "allowed"), posting(2, "violating"), posting(3, "escalate")]


class TapBus(InProcessBus):
    def __init__(self, tap):
        super().__init__(default_partitions=3)
        self.tap = tap

    def producer(self, name: str = ""):
        inner = super().producer(name)
        tap = self.tap

        class _P:
            def send(self, records, timeout: float = 30.0):
                inner.send([out for r in records for out in tap(r)], timeout)

            def close(self):
                inner.close()

        return _P()


def test_labels_match_the_in_process_driver(kdb):
    settings, db = kdb
    model = PostingModel()
    with Stack(settings, db, bus=new_bus(), inner=model):
        submit(db, build_queue(settings, db), MIX)
        assert wait_for(lambda: all_labeled(db, 3))
    got = labels(db)
    want, ref_model = reference(MIX)
    for p in MIX:
        assert got[p.job_id]["label"] == want[p.job_id].label.value, p.job_id
        assert got[p.job_id]["decided_by"] == want[p.job_id].decided_by, p.job_id
        result = json.loads(got[p.job_id]["result"])
        assert result["route"] == want[p.job_id].route, p.job_id
        assert result["policy_sections"] == want[p.job_id].policy_sections
    assert (model.count(T1), model.count(T2)) == (ref_model.count(T1), ref_model.count(T2))
    assert count(db, "SELECT COUNT(*) FROM outbox_commands WHERE published_at IS NULL") == 0


def _same_as(db, want: dict) -> dict:
    got = labels(db)
    out = {}
    for job_id, w in want.items():
        result = json.loads(got[job_id]["result"])
        assert (got[job_id]["label"], got[job_id]["decided_by"], result["route"]) == (w.label.value, w.decided_by, w.route), job_id
        assert result["errors"] == w.errors and result["policy_sections"] == w.policy_sections, job_id
        out[job_id] = result
    return out


@pytest.mark.parametrize("over", [("tier1",), ("tier1", "tier2")])
def test_an_over_budget_request_is_not_sent_and_the_step_machine_routes_it_as_in_process(kdb, monkeypatch, over):
    monkeypatch.setattr("labeler.agent.budget.input_budget_tokens", lambda role_name: 10 if role_name in over else None)
    settings, db = kdb
    items = [posting(1, "violating")]
    model = PostingModel()
    with Stack(settings, db, bus=new_bus(), inner=model):
        submit(db, build_queue(settings, db), items)
        assert wait_for(lambda: all_labeled(db, 1))
    want, ref_model = reference(items)
    result = _same_as(db, want)["job-1"]
    assert any(s.startswith("escalate:over_budget") for s in result["route"])
    assert any("request not sent" in e for e in result["errors"])
    assert model.count(T1) == ref_model.count(T1) == 0
    assert model.count(T2) == ref_model.count(T2) == (0 if "tier2" in over else 1)
    if "tier2" in over:
        assert want["job-1"].label.value == "NEEDS_REVIEW" and labels(db)["job-1"]["decided_by"] != HOLD_DECIDED_BY
    assert count(db, "SELECT COUNT(*) FROM label_runs WHERE holds > 0 OR restarts > 0") == 0


@pytest.mark.parametrize("engine", ["cascade", "single"])
def test_a_cut_field_carries_truncated_on_the_job_path_as_in_process(kdb, monkeypatch, engine):
    from labeler.agent import prompt
    from tests.jobs_support import build_test_single

    monkeypatch.setattr(prompt, "MAX_FIELD_CHARS", 40)
    settings, db = kdb
    if engine == "single":
        settings = dataclasses.replace(settings, engine="tests.jobs_support:build_test_single")
    items = [posting(1, "allowed"), posting(2, "violating")]
    assert all(prompt.truncated_fields(p) == ["description"] for p in items)
    with Stack(settings, db, bus=new_bus(), inner=PostingModel()):
        submit(db, build_queue(settings, db), items)
        assert wait_for(lambda: all_labeled(db, 2))
    if engine == "single":
        eng = build_test_single(client=PostingModel())
        want = {p.job_id: eng.label(p, test_v1()) for p in items}
    else:
        want, _ = reference(items)
    got = _same_as(db, want)
    if engine == "single":
        assert want["job-1"].label.value == "NEEDS_REVIEW" and "not read in full (truncated)" in got["job-1"]["rationale"]
    else:
        reasons = {j: [s.split(":", 1)[1].split(",") for s in got[j]["route"] if s.startswith("escalate:")] for j in got}
        assert all(len(r) == 1 and "truncated" in r[0] for r in reasons.values()), reasons
        assert all(got[j]["decided_by"] == f"tier2:{T2}" for j in got)


def test_a_reviewed_posting_relabeled_through_the_job_path_keeps_its_label(kdb):
    from labeler.app.analyst import state
    from labeler.app.repositories import LabelRepo, ReviewRepo

    settings, db = kdb

    def n_events(type_: str) -> int:
        return count(db, "SELECT COUNT(*) FROM events WHERE type = ? AND entity_id = 'job-2'", type_)

    with Stack(settings, db, bus=new_bus(), inner=PostingModel()):
        queue = build_queue(settings, db)
        submit(db, queue, MIX)
        assert wait_for(lambda: all_labeled(db, 3))
        first = db.conn().execute("SELECT current_label_id FROM postings WHERE job_id = 'job-2'").fetchone()["current_label_id"]
        with db.write() as w:
            row = LabelRepo(w).get(first)
            assert row["label"] == "VIOLATING"
            ReviewRepo(w).add(job_id="job-2", label_row=row, decision="ALLOWED", sections=[], note="licensed agent", reviewer="analyst-1")
        before = {t: n_events(t) for t in ("posting.labeled", "label.changed")}
        with db.write() as w:
            out = relabel.publish(w, queue, "v2", relabel_spec={"since_days": 30, "scope": "all", "force": True}, actor="test")
        rid = out["relabel_job_id"]
        assert wait_for(lambda: (relabel.status(db.conn(), rid) or {}).get("status") == "done", timeout=20)
    c = db.conn()
    assert c.execute("SELECT current_label_id FROM postings WHERE job_id = 'job-2'").fetchone()["current_label_id"] == first
    held = c.execute("SELECT * FROM labels WHERE job_id = 'job-2' AND policy_version = 'v2'").fetchone()
    assert held["id"] != first and (held["policy_version"], held["label"]) == ("v2", "VIOLATING")
    assert c.execute("SELECT COUNT(*) FROM label_runs WHERE kind = 'relabel' AND job_id = 'job-2' AND status = 'done'").fetchone()[0] == 1
    assert {t: n_events(t) for t in before} == before
    job = relabel.status(c, rid)
    assert (job["selected"], job["held"]) == (3, 1)
    versions = {r["job_id"]: r["policy_version"] for r in c.execute(
        "SELECT p.job_id, l.policy_version FROM postings p JOIN labels l ON l.id = p.current_label_id")}
    assert versions == {"job-1": "v2", "job-2": "v1", "job-3": "v2"}
    item = c.execute("SELECT effective_label FROM analyst_items WHERE job_id = 'job-2'").fetchone()
    assert item["effective_label"] == "ALLOWED"
    assert state.check(c) == []


def test_every_message_delivered_twice_changes_nothing(kdb):
    settings, db = kdb
    bus = TapBus(lambda r: [r, r])
    model = PostingModel()
    with Stack(settings, db, bus=bus, inner=model) as stack:
        submit(db, build_queue(settings, db), MIX)
        assert wait_for(lambda: all_labeled(db, 3))
        time.sleep(0.3)
        counts = stack.orchestrator.counts
    want, ref_model = reference(MIX)
    assert {k: v["label"] for k, v in labels(db).items()} == {k: v.label.value for k, v in want.items()}
    assert (model.count(T1), model.count(T2)) == (ref_model.count(T1), ref_model.count(T2))
    assert count(db, "SELECT COUNT(*) FROM labels") == 3
    assert counts.get("request_ignored", 0) + counts.get("request_raced", 0) >= 3
    assert counts.get("result_ignored", 0) >= 1


def test_out_of_order_and_late_results_are_ignored(kdb):
    settings, db = kdb
    model = PostingModel()
    with Stack(settings, db, bus=new_bus(), inner=model) as stack:
        submit(db, build_queue(settings, db), MIX[:1])
        assert wait_for(lambda: all_labeled(db, 1))
        run = db.conn().execute("SELECT * FROM label_runs").fetchone()
        stored = db.conn().execute("SELECT result FROM model_call_results").fetchone()["result"]
        before = stack.orchestrator.counts.get("result_ignored", 0)
        p = stack.bus.producer("test")
        p.send([OutRecord(stack.orchestrator.names.model_results("live"), run["job_id"], stored.encode(), {})])
        assert wait_for(lambda: stack.orchestrator.counts.get("result_ignored", 0) > before)
    assert count(db, "SELECT COUNT(*) FROM labels") == 1


def test_tier1_down_tier2_decides_alone_as_in_process(kdb):
    settings, db = kdb
    settings = with_jobs(settings, call_max_attempts=2)
    inner = FaultyClient(PostingModel(), {"server_error": 1.0, "only_models": [T1]})
    with Stack(settings, db, bus=new_bus(), inner=inner):
        submit(db, build_queue(settings, db), MIX)
        assert wait_for(lambda: all_labeled(db, 3))
        assert wait_for(lambda: count(db, "SELECT COUNT(*) FROM dlq_entries") >= 3)
    for job_id, row in labels(db).items():
        assert row["decided_by"] == f"tier2:{T2}", job_id
        assert "tier1:unavailable" in json.loads(row["result"])["route"]
    kinds = {r["error_kind"] for r in db.conn().execute("SELECT error_kind FROM dlq_entries")}
    assert kinds == {"server"}


def test_tier2_outage_is_held_and_retried_not_labeled_needs_review(kdb):
    settings, db = kdb
    settings = with_jobs(settings, call_max_attempts=2)
    inner = FaultyClient(PostingModel(), {"script": ["server_error"] * 5, "only_models": [T2]})
    with Stack(settings, db, bus=new_bus(), inner=inner):
        submit(db, build_queue(settings, db), [posting(3, "escalate")])
        assert wait_for(lambda: all_labeled(db, 1))
    row = labels(db)["job-3"]
    assert row["label"] == "VIOLATING" and row["decided_by"] == f"tier2:{T2}"
    run = db.conn().execute("SELECT * FROM label_runs").fetchone()
    assert run["holds"] >= 1 and run["outcome"] == "labeled"
    assert inner.stats()["injected"]["server_error"] == 5


def test_past_max_age_the_hold_label_is_written_then_rerun_after_recovery(kdb):
    settings, db = kdb
    settings = with_jobs(settings, call_max_attempts=1, max_age_s=1.0, recovery_quiet_s=3.0)
    inner = FaultyClient(PostingModel(), {"server_error": 1.0, "only_models": [T2]})
    with Stack(settings, db, bus=new_bus(), inner=inner) as stack:
        submit(db, build_queue(settings, db), [posting(1, "allowed"), posting(3, "escalate")])
        assert wait_for(lambda: all_labeled(db, 2))
        held = labels(db)
        assert {r["decided_by"] for r in held.values()} == {HOLD_DECIDED_BY}
        assert {r["label"] for r in held.values()} == {"NEEDS_REVIEW"}
        assert stack.orchestrator.rerun_held(min_age_s=0) == 0
        inner.plan["server_error"] = 0.0
        assert wait_for(stack.orchestrator.models_healthy, timeout=15)
        assert stack.orchestrator.rerun_held(min_age_s=0) == 2
        assert wait_for(lambda: {r["decided_by"] for r in labels(db).values()} == {f"tier2:{T2}"})
    assert count(db, "SELECT COUNT(*) FROM labels WHERE decided_by = ?", HOLD_DECIDED_BY) == 2


HOLD_RERUN = dict(call_max_attempts=1, max_age_s=1.0, recovery_quiet_s=0.5, hold_rerun_interval_s=0.5, hold_rerun_min_age_s=0.5)
RERUN_SLACK_S = 15.0
RERUN_BOUND_S = HOLD_RERUN["recovery_quiet_s"] + HOLD_RERUN["hold_rerun_interval_s"] + HOLD_RERUN["hold_rerun_min_age_s"] + RERUN_SLACK_S


def _held_by_outage(kdb, n: int):
    settings, db = kdb
    settings = with_jobs(settings, **HOLD_RERUN)
    inner = FaultyClient(PostingModel(), {"server_error": 1.0, "only_models": [T2]})
    return settings, db, inner, [posting(i, "escalate") for i in range(n)]


def _decided_by(db: Database) -> set[str]:
    return {r["decided_by"] for r in labels(db).values()}


def test_after_a_tier2_outage_the_sweeper_reruns_every_hold_within_the_bound(kdb):
    settings, db, inner, items = _held_by_outage(kdb, 8)
    with Stack(settings, db, bus=new_bus(), inner=inner) as stack:
        submit(db, build_queue(settings, db), items)
        assert wait_for(lambda: all_labeled(db, len(items)), timeout=30)
        assert _decided_by(db) == {HOLD_DECIDED_BY}
        inner.set_plan({})
        recovered = time.monotonic()
        assert wait_for(lambda: _decided_by(db) == {f"tier2:{T2}"}, timeout=RERUN_BOUND_S), _decided_by(db)
        took = time.monotonic() - recovered
    assert stack.orchestrator.counts["sweep:held_reruns"] == len(items)
    print(f"held postings labeled by tier 2 {took:.2f} s after recovery (bound {RERUN_BOUND_S:.1f} s)")
    assert took < RERUN_BOUND_S
    assert count(db, "SELECT COUNT(*) FROM labels WHERE decided_by = ?", HOLD_DECIDED_BY) == len(items)


def test_both_tiers_down_then_back_restarts_the_run(kdb):
    settings, db = kdb
    settings = with_jobs(settings, call_max_attempts=1)
    inner = FaultyClient(PostingModel(), {"script": ["server_error", "server_error"], "only_models": [T1, T2]})
    with Stack(settings, db, bus=new_bus(), inner=inner):
        submit(db, build_queue(settings, db), [posting(2, "violating")])
        assert wait_for(lambda: all_labeled(db, 1))
    want, _ = reference([posting(2, "violating")])
    assert labels(db)["job-2"]["label"] == want["job-2"].label.value
    run = db.conn().execute("SELECT * FROM label_runs").fetchone()
    assert run["restarts"] == 1


class _MissT1(PostingModel):
    def create(self, model_key, body, timeout_s=30.0, tag="", **route):
        if model_key == T1:
            raise ReplayMiss("no cached response")
        return super().create(model_key, body, timeout_s, tag, **route)


def test_a_permanent_tier1_error_follows_the_in_process_semantics(kdb):
    settings, db = kdb
    with Stack(settings, db, bus=new_bus(), inner=_MissT1()):
        submit(db, build_queue(settings, db), MIX)
        assert wait_for(lambda: all_labeled(db, 3))
        assert wait_for(lambda: count(db, "SELECT COUNT(*) FROM dlq_entries WHERE error_kind = 'replay_miss'") == 3)
    want, _ = reference(MIX, _MissT1())
    for job_id, row in labels(db).items():
        assert (row["label"], row["decided_by"]) == (want[job_id].label.value, want[job_id].decided_by)


class _MissAll(PostingModel):
    def __init__(self):
        super().__init__()
        self.miss = True

    def create(self, model_key, body, timeout_s=30.0, tag="", **route):
        if self.miss:
            raise ReplayMiss("no cached response")
        return super().create(model_key, body, timeout_s, tag, **route)


def test_no_tier_answering_permanently_dead_letters_the_job(kdb):
    settings, db = kdb
    model = _MissAll()
    with Stack(settings, db, bus=new_bus(), inner=model):
        submit(db, build_queue(settings, db), [posting(2, "violating")])
        assert wait_for(lambda: count(db, "SELECT COUNT(*) FROM queue_jobs WHERE status = 'dead'") == 1)
        assert wait_for(lambda: count(db, "SELECT COUNT(*) FROM dlq_entries") == 2)
        dead = db.conn().execute("SELECT last_error FROM queue_jobs WHERE status = 'dead'").fetchone()["last_error"]
        assert "[permanent/replay_miss]" in dead


def test_a_lost_result_is_reissued_with_the_same_call_id_and_served_from_the_store(kdb, monkeypatch):
    settings, db = kdb
    monkeypatch.setattr(pipeline, "deadline_s", lambda: MIN_CALL_S + 0.5)
    dropped = []

    def tap(r):
        if ".model-results." in r.topic and not dropped:
            dropped.append(r)
            return []
        return [r]

    model = PostingModel()
    with Stack(settings, db, bus=TapBus(tap), inner=model):
        submit(db, build_queue(settings, db), [posting(2, "violating")])
        assert wait_for(lambda: all_labeled(db, 1), timeout=10)
    assert dropped and model.count() == 1
    run = db.conn().execute("SELECT * FROM label_runs").fetchone()
    assert run["reissues"] == 1


def test_reconciler_reannounces_lost_requests_and_requeues_stuck_postings(kdb):
    settings, db = kdb
    queue = build_queue(settings, db)
    with db.write() as c:
        from labeler.app.queue import NewJob
        from labeler.app.repositories import PostingRepo

        row, _ = PostingRepo(c).upsert(posting(1, "violating"), status="queued")
        queue.enqueue(c, [NewJob(kind="label", job_id="job-1", lane="live", content_hash=row["content_hash"])])
        c.execute("UPDATE outbox_commands SET published_at = ?", (time.time(),))
        c.execute("UPDATE queue_jobs SET available_at = available_at - 5")
        PostingRepo(c).upsert(posting(2, "allowed"), status="processing")
        c.execute("UPDATE postings SET updated_at = '2000-01-01T00:00:00.000Z' WHERE job_id = 'job-2'")
    with Stack(settings, db, bus=new_bus(), inner=PostingModel()):
        assert wait_for(lambda: all_labeled(db, 2), timeout=15)


def test_a_killed_model_worker_mid_call_loses_nothing(kdb):
    from labeler.app.jobs.runner import make_model_worker

    settings, db = kdb
    gate, entered = threading.Event(), threading.Event()

    class FirstCallHangs(PostingModel):
        def create(self, model_key, body, timeout_s=30.0, tag="", **route):
            with self._lock:
                first = not entered.is_set()
                entered.set()
            if first:
                gate.wait(30)
            return super().create(model_key, body, timeout_s, tag, **route)

    model = FirstCallHangs()
    bus = new_bus()
    with Stack(settings, db, bus=bus, inner=model, tiers=("tier2",)) as stack:
        doomed = make_model_worker(settings, db, bus, "tier1", inner=model, worker_id="tier1-doomed")
        alive = threading.Event()

        def poll_loop():
            doomed.loop.start()
            while alive.is_set():
                doomed.loop.step()

        alive.set()
        poller = threading.Thread(target=poll_loop, daemon=True)
        poller.start()
        submit(db, build_queue(settings, db), [posting(2, "violating")])
        assert entered.wait(10)
        alive.clear()
        poller.join(5)
        doomed.loop.consumer.crash()
        replacement = make_model_worker(settings, db, bus, "tier1", inner=model, worker_id="tier1-replacement")
        t = threading.Thread(target=replacement.run, args=(stack.stop,), daemon=True)
        t.start()
        assert wait_for(lambda: all_labeled(db, 1), timeout=15)
        assert replacement.counts.get("busy_elsewhere", 0) >= 1
        gate.set()
        assert wait_for(lambda: doomed.counts.get("lost_race", 0) == 1)
    t.join(10)
    assert labels(db)["job-2"]["label"] == "VIOLATING"
    row = db.conn().execute("SELECT executions, result FROM model_call_results WHERE tier = 'tier1'").fetchone()
    assert row["executions"] == 2
    assert json.loads(row["result"])["payload"]["worker"] == "tier1-replacement"
    assert count(db, "SELECT COUNT(*) FROM labels") == 1


class FirstTier2CallHangs(PostingModel):
    def __init__(self):
        super().__init__()
        self.gate, self.entered = threading.Event(), threading.Event()

    def create(self, model_key, body, timeout_s=30.0, tag="", **route):
        first = False
        if model_key == T2:
            with self._lock:
                first = not self.entered.is_set()
                self.entered.set()
        if first:
            self.gate.wait(30)
        return super().create(model_key, body, timeout_s, tag, **route)


def _doomed_poll(loop) -> tuple[threading.Event, threading.Thread]:
    alive = threading.Event()
    alive.set()

    def poll():
        loop.start()
        while alive.is_set():
            loop.step()

    t = threading.Thread(target=poll, daemon=True)
    t.start()
    return alive, t


def test_a_killed_tier2_worker_mid_escalation_repays_no_tier1_call_and_labels_once(kdb):
    from labeler.app.jobs.runner import make_model_worker

    settings, db = kdb
    item = posting(3, "escalate")
    want, ref = reference([item])
    model = FirstTier2CallHangs()
    bus = new_bus()
    with Stack(settings, db, bus=bus, inner=model, tiers=("tier1",)) as stack:
        doomed = make_model_worker(settings, db, bus, "tier2", inner=model, worker_id="tier2-doomed")
        alive, poller = _doomed_poll(doomed.loop)
        submit(db, build_queue(settings, db), [item])
        assert model.entered.wait(15)
        alive.clear()
        poller.join(5)
        doomed.loop.consumer.crash()
        replacement = make_model_worker(settings, db, bus, "tier2", inner=model, worker_id="tier2-replacement")
        t = threading.Thread(target=replacement.run, args=(stack.stop,), daemon=True)
        t.start()
        stack.threads.append(t)
        assert wait_for(lambda: all_labeled(db, 1), timeout=30)
        model.gate.set()
        assert wait_for(lambda: doomed.counts.get("lost_race", 0) == 1)
    assert model.count(T1) == ref.count(T1)
    assert count(db, "SELECT COUNT(*) FROM labels") == 1
    assert labels(db)["job-3"]["label"] == want["job-3"].label.value
    assert replacement.counts.get("busy_elsewhere", 0) >= 1


def test_a_killed_orchestrator_mid_escalation_repays_no_tier1_call_and_labels_once(kdb):
    from labeler.app.jobs.runner import make_orchestrator

    settings, db = kdb
    item = posting(3, "escalate")
    want, ref = reference([item])
    model = FirstTier2CallHangs()
    bus = new_bus()
    stack = Stack(settings, db, bus=bus, inner=model)
    doomed = stack.orchestrator
    for name, fn in [("relay", stack.relay.run), *((f"model-worker-{t}", w.run) for t, w in stack.workers.items())]:
        th = threading.Thread(target=fn, args=(stack.stop,), name=name, daemon=True)
        th.start()
        stack.threads.append(th)
    try:
        alive, poller = _doomed_poll(doomed.loop)
        submit(db, build_queue(settings, db), [item])
        assert model.entered.wait(15)
        alive.clear()
        poller.join(5)
        doomed.loop.consumer.crash()
        model.gate.set()
        replacement = make_orchestrator(settings, db, bus, worker_id="orchestrator-replacement")
        th = threading.Thread(target=replacement.run, args=(stack.stop,), daemon=True)
        th.start()
        stack.threads.append(th)
        assert wait_for(lambda: all_labeled(db, 1), timeout=30)
    finally:
        stack.shutdown()
    assert model.count(T1) == ref.count(T1)
    assert model.count(T2) == ref.count(T2)
    assert count(db, "SELECT COUNT(*) FROM labels") == 1
    assert labels(db)["job-3"]["label"] == want["job-3"].label.value


def test_graceful_shutdown_finishes_the_call_and_a_new_stack_completes_the_run(kdb):
    settings, db = kdb
    model = PostingModel(latency_s=0.4)
    stack = Stack(settings, db, bus=(bus := new_bus()), inner=model).start()
    submit(db, build_queue(settings, db), [posting(2, "violating")])
    assert wait_for(lambda: model.count() == 1)
    stack.shutdown()
    assert count(db, "SELECT COUNT(*) FROM model_call_results WHERE status = 'ok'") == 1
    with Stack(settings, db, bus=bus, inner=model):
        assert wait_for(lambda: all_labeled(db, 1))
    want, ref_model = reference([posting(2, "violating")])
    assert labels(db)["job-2"]["label"] == want["job-2"].label.value
    assert model.count() == ref_model.count()


def test_a_throttling_storm_is_backpressure_not_dead_letters(kdb):
    settings, db = kdb
    settings = with_jobs(settings, tier1_max_rate=500.0, tier2_max_rate=500.0)
    items = [posting(i, ("allowed", "violating", "escalate")[i % 3]) for i in range(24)]
    inner = FaultyClient(PostingModel(), {"throttle": 0.5, "seed": 7})
    with Stack(settings, db, bus=new_bus(), inner=inner) as stack:
        submit(db, build_queue(settings, db), items)
        assert wait_for(lambda: all_labeled(db, len(items)), timeout=60)
        limiters = [lim.snapshot() for w in stack.workers.values() for lim in w.client.limiters.values()]
    want, _ = reference(items)
    assert {k: v["label"] for k, v in labels(db).items()} == {k: v.label.value for k, v in want.items()}
    assert count(db, "SELECT COUNT(*) FROM dlq_entries") == 0
    assert count(db, "SELECT COUNT(*) FROM labels WHERE decided_by = ?", HOLD_DECIDED_BY) == 0
    assert inner.stats()["injected"]["throttle"] > 10
    assert sum(lim["throttles"] for lim in limiters) == inner.stats()["injected"]["throttle"]


def test_jobs_for_the_same_content_share_one_run(kdb):
    from labeler.app.queue import NewJob

    settings, db = kdb
    model = PostingModel(latency_s=0.3)
    with Stack(settings, db, bus=new_bus(), inner=model):
        queue = build_queue(settings, db)
        submit(db, queue, [posting(3, "escalate")])
        assert wait_for(lambda: count(db, "SELECT COUNT(*) FROM label_runs WHERE status = 'running'") == 1)
        h = db.conn().execute("SELECT content_hash FROM postings WHERE job_id = 'job-3'").fetchone()[0]
        with db.write() as c:
            queue.enqueue(c, [NewJob(kind="label", job_id="job-3", lane="live", content_hash=h)])
        assert wait_for(lambda: count(db, "SELECT COUNT(*) FROM queue_jobs WHERE status = 'done'") == 2)
    _, ref_model = reference([posting(3, "escalate")])
    assert model.count() == ref_model.count()
    assert count(db, "SELECT COUNT(*) FROM label_runs") == 1 and count(db, "SELECT COUNT(*) FROM labels") == 1


def test_an_engine_change_restarts_runs_under_the_current_engine(kdb):
    settings, db = kdb
    bus = new_bus()
    old = Stack(settings, db, bus=bus, tiers=()).start()
    submit(db, build_queue(settings, db), MIX)
    assert wait_for(lambda: count(db, "SELECT COUNT(*) FROM label_runs WHERE status = 'running'") == 3)
    hash_a = old.orchestrator.engine_hash
    old.shutdown()
    new_settings = dataclasses.replace(settings, engine_kwargs={"risk_high": 0.7})
    with Stack(new_settings, db, bus=bus, inner=PostingModel()) as new:
        hash_b = new.orchestrator.engine_hash
        assert hash_a != hash_b
        assert wait_for(lambda: all_labeled(db, 3))
    assert {r["engine_hash"] for r in db.conn().execute("SELECT engine_hash FROM labels")} == {hash_b}
    assert {r["restarts"] for r in db.conn().execute("SELECT restarts FROM label_runs")} == {1}


def test_an_older_orchestrator_leaves_runs_of_the_current_engine_alone(kdb):
    settings, db = kdb
    from labeler.app.jobs.runner import make_orchestrator

    old = make_orchestrator(settings, db, new_bus(), worker_id="orch-old")
    new_settings = dataclasses.replace(settings, engine_kwargs={"risk_high": 0.7})
    new = make_orchestrator(new_settings, db, new_bus(), worker_id="orch-new")
    old.write_status()
    time.sleep(0.01)
    new.write_status()
    run_a = {"engine_hash": old.engine_hash, "engine_option": None}
    run_b = {"engine_hash": new.engine_hash, "engine_option": None}
    assert old.engine_hash != new.engine_hash
    assert old.current_engine() == new.current_engine() == new.engine_hash
    assert new.may_take(run_a) and new.may_take(run_b)
    assert old.may_take(run_a) and not old.may_take(run_b)
    new.status_writer.remove()
    old.write_status()
    assert old.current_engine() == old.engine_hash and old.may_take(run_b)


def test_job_processes_stamp_the_engine_they_start_with(kdb):
    from labeler.app.jobs.runner import make_model_worker, make_orchestrator

    settings, db = kdb
    new_settings = dataclasses.replace(settings, engine_kwargs={"risk_high": 0.7})
    old = make_orchestrator(settings, db, new_bus(), worker_id="orch-old")
    time.sleep(0.005)
    new = make_orchestrator(new_settings, db, new_bus(), worker_id="orch-new")
    stamps = dict(db.conn().execute("SELECT hash, deployed_at FROM engines").fetchall())
    assert stamps[new.engine_hash] > stamps[old.engine_hash]
    time.sleep(0.005)
    make_model_worker(settings, db, new_bus(), "tier1", inner=PostingModel(), worker_id="tier1-old")
    stamps = dict(db.conn().execute("SELECT hash, deployed_at FROM engines").fetchall())
    assert stamps[old.engine_hash] > stamps[new.engine_hash]


def test_poison_messages_go_to_the_dlq_and_the_stream_moves_on(kdb):
    settings, db = kdb
    with Stack(settings, db, bus=(bus := new_bus()), inner=PostingModel()) as stack:
        p = bus.producer("test")
        p.send([OutRecord(stack.orchestrator.names.label_requests("live"), "x", b"\xff not json", {})])
        submit(db, build_queue(settings, db), [posting(2, "violating")])
        assert wait_for(lambda: all_labeled(db, 1))
        assert wait_for(lambda: count(db, "SELECT COUNT(*) FROM dlq_entries WHERE error_kind = 'poison'") == 1)
    entry = db.conn().execute("SELECT * FROM dlq_entries").fetchone()
    assert entry["error_category"] == "permanent" and entry["source_topic"].endswith("label-requests.live")


def test_a_busy_database_is_retried(kdb, monkeypatch):
    settings, db = kdb
    with Stack(settings, db, bus=new_bus(), inner=PostingModel()) as stack:
        real = stack.orchestrator.on_label_request
        fails = {"n": 0}

        def flaky(env):
            if fails["n"] < 2:
                fails["n"] += 1
                raise OperationalError("database is locked")
            return real(env)

        stack.orchestrator.on_label_request = flaky
        submit(db, build_queue(settings, db), [posting(2, "violating")])
        assert wait_for(lambda: all_labeled(db, 1))
    assert fails["n"] == 2 and count(db, "SELECT COUNT(*) FROM dlq_entries") == 0


def test_relabel_after_publish_and_a_dry_run_run_on_the_backfill_lane(kdb):
    from labeler.app import dryrun
    from labeler.app.policy_store import PolicyStore

    settings, db = kdb
    with Stack(settings, db, bus=new_bus(), inner=PostingModel()):
        queue = build_queue(settings, db)
        submit(db, queue, MIX)
        assert wait_for(lambda: all_labeled(db, 3))
        with db.write() as c:
            out = relabel.publish(c, queue, "v2", relabel_spec={"since_days": 30, "scope": "all", "force": False}, actor="test")
        rid = out["relabel_job_id"]
        assert wait_for(lambda: (relabel.status(db.conn(), rid) or {}).get("status") == "done", timeout=20)
        assert {r["policy_version"] for r in db.conn().execute("SELECT l.policy_version FROM postings p JOIN labels l ON l.id = p.current_label_id")} == {"v2"}
        with db.write() as c:
            store = PolicyStore(c)
            run_id = dryrun.create(c, queue, policy_row=store.row("v2"), baseline_row=store.row("v1"), sample="recent", limit=3,
                                   baseline="rerun", actor="test")
        assert wait_for(lambda: (dryrun.status(db.conn(), run_id) or {}).get("status") == "done", timeout=20)
    assert count(db, "SELECT COUNT(*) FROM label_runs WHERE kind = 'dry_run'") == 6


def _dry_run_with_option(c, queue, job_id: str, policy_row, option: dict) -> int:
    from labeler.app.queue import NewJob

    run_id = c.execute(
        "INSERT INTO dry_runs (policy_version, policy_hash, policy_yaml, baseline_version, baseline_yaml, baseline, sample, "
        "limit_n, total, status, created_by, created_at, engine_option, lane) "
        "VALUES (?, ?, ?, ?, ?, 'stored', 'recent', 1, 1, 'running', 'test', ?, ?, 'backfill') RETURNING id",
        (policy_row["version"], policy_row["content_hash"], policy_row["yaml"], policy_row["version"], policy_row["yaml"],
         "2026-12-10T00:00:00.000Z", json.dumps(option, sort_keys=True)),
    ).fetchone()[0]
    c.execute("INSERT INTO dry_run_items (dry_run_id, job_id) VALUES (?, ?)", (run_id, job_id))
    queue.enqueue(c, [NewJob(kind="dry_run", job_id=job_id, lane="backfill", ref_id=run_id, priority=10)])
    return int(run_id)


def test_a_dry_run_engine_option_runs_on_its_variant_in_the_orchestrator_and_the_model_workers(kdb):
    from labeler.app import dryrun
    from labeler.app.policy_store import PolicyStore

    item_posting = posting(2, "violating")
    base_ref = build_test_cascade(client=PostingModel()).label(item_posting, test_v1())
    option_ref = build_test_cascade(client=PostingModel(), risk_low=0.6).label(item_posting, test_v1())
    assert (base_ref.decided_by, option_ref.decided_by) == (f"tier1:{T1}", f"tier2:{T2}")

    settings, db = kdb
    model = PostingModel()
    with Stack(settings, db, bus=new_bus(), inner=model) as stack:
        queue = build_queue(settings, db)
        submit(db, queue, [item_posting])
        assert wait_for(lambda: all_labeled(db, 1))
        assert model.count(T2) == 0
        ids = {}
        for name, kwargs in (("escalate-more", {"risk_low": 0.6}), ("broken", {"no_such_kwarg": 1})):
            with db.write() as c:
                store = PolicyStore(c)
                ids[name] = _dry_run_with_option(c, queue, item_posting.job_id, store.row("v1"), {"name": name, "kwargs": kwargs})
        assert wait_for(lambda: (dryrun.status(db.conn(), ids["escalate-more"]) or {}).get("status") == "done")
        assert wait_for(lambda: count(db, "SELECT COUNT(*) FROM queue_jobs WHERE kind = 'dry_run' AND ref_id = ? AND status = 'dead'",
                                      ids["broken"]) == 1)
        built = {h for w in stack.workers.values() for h in w.variants.built().values()}
        base = stack.orchestrator.engine_hash
    run = db.conn().execute("SELECT * FROM label_runs WHERE kind = 'dry_run'").fetchone()
    assert json.loads(run["engine_option"]) == {"name": "escalate-more", "kwargs": {"risk_low": 0.6}}
    assert run["engine_hash"] != base and built == {run["engine_hash"]}
    item = db.conn().execute("SELECT * FROM dry_run_items WHERE dry_run_id = ?", (ids["escalate-more"],)).fetchone()
    new = json.loads(item["new_result"])
    assert (item["new_label"], new["decided_by"], new["policy_sections"]) == (option_ref.label.value, option_ref.decided_by,
                                                                             option_ref.policy_sections)
    assert (model.count(T1), model.count(T2)) == (2, 1)
    dead = db.conn().execute("SELECT last_error FROM queue_jobs WHERE kind = 'dry_run' AND ref_id = ?", (ids["broken"],)).fetchone()
    assert dead["last_error"].startswith("EngineOptionError: [permanent/engine_option]") and "broken" in dead["last_error"]
    assert count(db, "SELECT COUNT(*) FROM label_runs") == 2


class GatedModel(PostingModel):
    def __init__(self):
        super().__init__()
        self.gate = threading.Event()
        self.gate.set()
        self.blocked = 0

    def create(self, model_key, body, timeout_s=30.0, tag="", **route):
        if not self.gate.is_set():
            with self._lock:
                self.blocked += 1
            self.gate.wait(30)
        return super().create(model_key, body, timeout_s, tag, **route)


def call_commands(db: Database, run_ids: list[int]) -> list[dict]:
    out = []
    for row in db.conn().execute("SELECT envelope FROM outbox_commands ORDER BY id"):
        env = json.loads(row["envelope"])
        if env["type"] == "model_call" and env["payload"]["run_id"] in run_ids:
            out.append(env)
    return out


def test_a_cancelled_relabel_stops_its_runs_and_promotes_nothing(kdb):
    from labeler.app.queue import NewJob

    settings, db = kdb
    model = GatedModel()
    with Stack(settings, db, bus=new_bus(), inner=model) as stack:
        queue = build_queue(settings, db)
        submit(db, queue, MIX)
        assert wait_for(lambda: all_labeled(db, 3))
        model.gate.clear()
        with db.write() as c:
            rid = relabel.publish(c, queue, "v2", relabel_spec={"since_days": 30, "scope": "all", "force": False}, actor="test")["relabel_job_id"]
        assert wait_for(lambda: model.blocked == 3)
        runs = [r["id"] for r in db.conn().execute("SELECT id FROM label_runs WHERE kind = 'relabel'")]
        assert len(runs) == 3
        h = db.conn().execute("SELECT content_hash FROM postings WHERE job_id = 'job-3'").fetchone()[0]
        with db.write() as c:
            (live,) = queue.enqueue(c, [NewJob(kind="label", job_id="job-3", lane="live", content_hash=h)])
        assert wait_for(lambda: count(db, "SELECT COUNT(*) FROM queue_jobs WHERE id = ? AND coalesced_into IS NOT NULL", live) == 1)

        with db.write() as c:
            assert relabel.supersede_running(c, queue) == [rid]
        assert count(db, "SELECT COUNT(*) FROM label_runs WHERE kind = 'relabel' AND status = 'cancelled' AND outcome = 'cancelled'") == 3
        assert count(db, "SELECT COUNT(*) FROM queue_jobs WHERE kind = 'relabel' AND status = 'cancelled'") == 3
        assert count(db, "SELECT COUNT(*) FROM queue_jobs WHERE id = ? AND coalesced_into IS NULL AND status IN ('queued', 'leased')", live) == 1

        model.gate.set()
        assert wait_for(lambda: stack.orchestrator.counts.get("result_ignored", 0) >= 3)
        assert wait_for(lambda: count(db, "SELECT COUNT(*) FROM queue_jobs WHERE id = ? AND status = 'done'", live) == 1)
        time.sleep(0.5)
    commands = call_commands(db, runs)
    assert len(commands) == 3 and {e["payload"]["tier"] for e in commands} == {"tier1"}
    assert count(db, "SELECT COUNT(*) FROM model_call_results WHERE run_id IN (?, ?, ?) AND tier = 'tier2'", *runs) == 0
    assert count(db, "SELECT COUNT(*) FROM label_runs WHERE kind = 'relabel' AND status = 'cancelled'") == 3
    assert count(db, "SELECT COUNT(*) FROM relabel_items WHERE relabel_id = ? AND status = 'done'", rid) == 0
    current = {r["job_id"]: r["policy_version"] for r in db.conn().execute(
        "SELECT p.job_id, l.policy_version FROM postings p JOIN labels l ON l.id = p.current_label_id")}
    assert current == {"job-1": "v1", "job-2": "v1", "job-3": "v2"}
    assert count(db, "SELECT COUNT(*) FROM labels WHERE policy_version = 'v2'") == 1


@pytest.mark.parametrize("path", ["kafka", "ledger-only"])
def test_a_cancelled_dry_run_drops_the_calls_still_on_the_topics(kdb, path):
    from labeler.app import dryrun
    from labeler.app.jobs.runner import make_model_worker
    from labeler.app.policy_store import PolicyStore
    from labeler.app.queue import DbQueue

    settings, db = kdb
    model = PostingModel()
    bus = new_bus()
    with Stack(settings, db, bus=bus, inner=model):
        submit(db, build_queue(settings, db), MIX)
        assert wait_for(lambda: all_labeled(db, 3))
    calls_before = model.count()
    with Stack(settings, db, bus=bus, inner=model, tiers=()) as stack:
        queue = build_queue(settings, db)
        with db.write() as c:
            store = PolicyStore(c)
            run_id = dryrun.create(c, queue, policy_row=store.row("v2"), baseline_row=store.row("v1"), sample="recent", limit=3,
                                   baseline="rerun", actor="test")
        assert wait_for(lambda: count(db, "SELECT COUNT(*) FROM label_runs WHERE kind = 'dry_run' AND status = 'running' "
                                          "AND call_id IS NOT NULL") == 6)
        assert wait_for(lambda: count(db, "SELECT COUNT(*) FROM outbox_commands WHERE published_at IS NULL") == 0)
        with db.write() as c:
            c.execute("UPDATE dry_runs SET status = 'cancelled' WHERE id = ?", (run_id,))
            cancel = queue.cancel if path == "kafka" else (lambda *a: DbQueue.cancel(queue, *a))
            assert cancel(c, "dry_run", [run_id]) == 3
        stopped = count(db, "SELECT COUNT(*) FROM label_runs WHERE kind = 'dry_run' AND status = 'cancelled'")
        assert stopped == (6 if path == "kafka" else 0)
        workers = [make_model_worker(settings, db, bus, t, inner=model, worker_id=f"{t}-late") for t in ("tier1", "tier2")]
        threads = [threading.Thread(target=w.run, args=(stack.stop,), daemon=True) for w in workers]
        for t in threads:
            t.start()
        assert wait_for(lambda: workers[0].counts.get("stale_call", 0) == 6)
        assert wait_for(lambda: count(db, "SELECT COUNT(*) FROM label_runs WHERE kind = 'dry_run' AND status = 'cancelled'") == 6)
    for t in threads:
        t.join(10)
    assert model.count() == calls_before
    assert count(db, "SELECT COUNT(*) FROM model_call_results r JOIN label_runs l ON l.id = r.run_id WHERE l.kind = 'dry_run'") == 0
    assert count(db, "SELECT COUNT(*) FROM dry_run_items WHERE dry_run_id = ? AND status = 'done'", run_id) == 0
    assert count(db, "SELECT COUNT(*) FROM labels") == 3


def test_billed_turns_of_an_attempt_that_ran_out_of_time_count_in_the_label(kdb):
    settings, db = kdb

    class SlowToolTurn(PostingModel):
        def __init__(self):
            super().__init__()
            self.first_t2 = True

        def create(self, model_key, body, timeout_s=30.0, tag="", **route):
            resp = super().create(model_key, body, timeout_s, tag, **route)
            with self._lock:
                first = model_key == T2 and self.first_t2
                if first:
                    self.first_t2 = False
            if not first:
                return resp
            resp.usage.replayed = True
            resp.usage.latency_ms = 54_000.0
            tool = {"type": "tool_use", "id": "tu-1", "name": "get_section", "input": {"section_id": "§3"}}
            return dataclasses.replace(resp, content=[tool], stop_reason="tool_use")

    model = SlowToolTurn()
    with Stack(settings, db, bus=new_bus(), inner=model):
        submit(db, build_queue(settings, db), [posting(3, "escalate")])
        assert wait_for(lambda: all_labeled(db, 1), timeout=15)
    row = labels(db)["job-3"]
    result = json.loads(row["result"])
    run = db.conn().execute("SELECT * FROM label_runs").fetchone()
    assert row["decided_by"] == f"tier2:{T2}" and run["holds"] == 1 and run["restarts"] == 0
    assert (model.count(T1), model.count(T2)) == (1, 2)
    assert "includes 1 billed model calls of earlier attempts" in result["errors"]
    assert result["cost_usd"] == pytest.approx(0.001 * 3)


class ToolTurnThenDown(PostingModel):
    def __init__(self, failures: int):
        super().__init__()
        self.failures, self.t2 = failures, 0

    def create(self, model_key, body, timeout_s=30.0, tag="", **route):
        from labeler.llm.client import LLMUnavailable

        if model_key != T2:
            return super().create(model_key, body, timeout_s, tag, **route)
        with self._lock:
            i, self.t2 = self.t2, self.t2 + 1
        if i % 2 == 1 and i // 2 < self.failures:
            raise LLMUnavailable(f"{T2}: injected HTTP 500", kind="server", status=500)
        resp = super().create(model_key, body, timeout_s, tag, **route)
        if i % 2 == 0:
            tool = {"type": "tool_use", "id": f"tu-{i}", "name": "get_section", "input": {"section_id": "§3"}}
            return dataclasses.replace(resp, content=[tool], stop_reason="tool_use")
        return resp


@pytest.mark.parametrize("call_max_attempts", [1, 4])
def test_a_tier2_failure_after_a_billed_tool_turn_counts_the_turn_in_the_label(kdb, call_max_attempts):
    settings, db = kdb
    settings = with_jobs(settings, call_max_attempts=call_max_attempts, call_backoff_base_s=0.05, call_backoff_cap_s=0.1)
    model = ToolTurnThenDown(failures=2)
    with Stack(settings, db, bus=new_bus(), inner=model):
        submit(db, build_queue(settings, db), [posting(3, "escalate")])
        assert wait_for(lambda: all_labeled(db, 1), timeout=30)
    row = labels(db)["job-3"]
    result = json.loads(row["result"])
    assert row["decided_by"] == f"tier2:{T2}"
    assert (model.count(T1), model.t2) == (1, 6)
    assert "includes 2 billed model calls of earlier attempts" in result["errors"]
    assert result["cost_usd"] == pytest.approx(0.001 * 5)
