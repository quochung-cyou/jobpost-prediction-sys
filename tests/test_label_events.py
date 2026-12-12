from __future__ import annotations

import json

import pytest
from fastapi.testclient import TestClient

from labeler.app import relabel
from labeler.app.api import create_app
from labeler.app.db import Database
from labeler.app.jobs.envelope import Envelope
from labeler.app.jobs.runner import Stack
from labeler.app.jobs.topics import TopicNames
from labeler.app.label_events import LABEL_TYPE, REVIEW_TYPE, label_payload, tier_usage
from labeler.app.repositories import LabelRepo, ReviewRepo
from labeler.app.seed import import_run, seed_policies
from labeler.app.worker import build_queue
from labeler.policy import Policy, dump_policy
from labeler.schemas import Label, LabelResult, RouteStep
from tests.jobs_support import (
    T2,
    PostingModel,
    all_labeled,
    kafka_settings,
    new_bus,
    posting,
    submit,
    wait_for,
)
from tests.test_app_support import MKT, review, test_v1, tiny_split

TOPIC = TopicNames("labeler").label_events
WAREHOUSE_TYPES = (LABEL_TYPE, REVIEW_TYPE)


def _v2() -> Policy:
    data = test_v1().model_dump(mode="json") | {"version": "v2", "status": "draft"}
    return Policy.model_validate(data)


@pytest.fixture
def kdb(tmp_path):
    settings = kafka_settings(tmp_path)
    pdir = tmp_path / "policies"
    pdir.mkdir(exist_ok=True)
    (pdir / "v1.yaml").write_text("# test pack\n" + dump_policy(test_v1()))
    (pdir / "v2.yaml").write_text("# test pack v2\n" + dump_policy(_v2()))
    db = Database(settings.database_url)
    db.migrate()
    seed_policies(db, pdir)
    return settings, db


def _count(db: Database, sql: str, *args) -> int:
    return db.conn().execute(sql, args).fetchone()[0]


def _stored(db: Database) -> list[dict]:
    rows = db.conn().execute(f"SELECT payload FROM events WHERE type IN {WAREHOUSE_TYPES!r} ORDER BY id").fetchall()
    return [json.loads(r["payload"]) for r in rows]


def _published(bus) -> list[tuple[str, int, dict]]:
    out = []
    for r in bus.records(TOPIC):
        event = Envelope.decode(r.value, expect="label_event").payload
        assert set(event) == {"id", "type", "entity_type", "entity_id", "created_at", "payload"}
        if event["type"] in WAREHOUSE_TYPES:
            out.append((r.key, r.partition, event["payload"]))
    return out


def _current_label(c, job_id: str):
    return c.execute("SELECT l.* FROM postings p JOIN labels l ON l.id = p.current_label_id WHERE p.job_id = ?", (job_id,)).fetchone()


def test_every_label_written_and_every_review_goes_out_once_with_what_it_became(kdb):
    settings, db = kdb
    bus = new_bus()
    note = "The payment step is the employer's payroll provider, named on its site."
    with Stack(settings, db, bus=bus, inner=PostingModel()):
        queue = build_queue(settings, db)
        submit(db, queue, [posting(1, "allowed"), posting(2, "violating"), posting(3, "escalate")])
        assert wait_for(lambda: all_labeled(db, 3))
        with db.write() as c:
            job1 = _current_label(c, "job-1")
            confirmed = ReviewRepo(c).add(job_id="job-1", label_row=job1, decision=job1["label"], sections=[], note="", reviewer="ann")
            overturned = ReviewRepo(c).add(job_id="job-2", label_row=_current_label(c, "job-2"), decision="ALLOWED", sections=[], note=note,
                                           reviewer="ann")
        with db.write() as c:
            rid = relabel.publish(c, queue, "v2", relabel_spec={"since_days": 30, "scope": "all", "force": False}, actor="test")["relabel_job_id"]
        assert wait_for(lambda: (relabel.status(db.conn(), rid) or {}).get("status") == "done", timeout=30)
        assert relabel.status(db.conn(), rid)["held"] == 2
        assert wait_for(lambda: len(_published(bus)) >= 8)

    published = _published(bus)
    labels = db.conn().execute("SELECT l.*, p.source, p.received_at, p.current_label_id FROM labels l JOIN postings p ON p.job_id = l.job_id "
                               "ORDER BY l.id").fetchall()
    assert len(labels) == 6
    by_id = {p["event_id"]: (key, p) for key, _part, p in published}
    assert len(published) == len(by_id) == 6 + 2
    assert set(by_id) == {f"label:{r['id']}" for r in labels} | {f"review:{confirmed['id']}", f"review:{overturned['id']}"}
    assert {p["event_id"] for p in _stored(db)} == set(by_id)
    with db.write() as c:
        assert [_current_label(c, j)["policy_version"] for j in ("job-1", "job-2", "job-3")] == ["v1", "v1", "v2"]

    for r in labels:
        key, p = by_id[f"label:{r['id']}"]
        assert key == r["job_id"] == p["job_id"]
        assert (p["kind"], p["label_id"], p["label"], p["policy_version"], p["decided_by"]) == (
            "label", r["id"], r["label"], r["policy_version"], r["decided_by"])
        assert p["policy_sections"] == json.loads(r["result"])["policy_sections"]
        assert p["confidence"] == pytest.approx(r["confidence"]) and p["risk_score"] == pytest.approx(0.5)
        assert p["cost_usd"] == pytest.approx(r["cost_usd"]) and p["engine_latency_ms"] == pytest.approx(r["engine_latency_ms"])
        assert p["e2e_latency_ms"] == pytest.approx(r["e2e_ms"]) and p["queue_wait_ms"] == pytest.approx(r["queue_wait_ms"])
        assert p["e2e_latency_ms"] > 0
        assert (p["labeled_at"], p["event_at"], p["submitted_at"], p["source"]) == (r["labeled_at"], r["labeled_at"], r["received_at"], "api")
        assert (p["origin"], p["lane"], p["engine_hash"], p["policy_epoch"]) == (r["origin"], r["lane"], r["engine_hash"], r["policy_epoch"])
        assert p["cause"] == ("relabel" if r["policy_version"] == "v2" else "label")
        assert p["lane"] == ("backfill" if r["policy_version"] == "v2" else "live")
        assert p["verdict"] is None and p["overturned"] is None and p["note_length"] is None
        assert p["tier0_latency_ms"] is not None and p["tier1_latency_ms"] is not None
        escalated = any(s["step"] == "tier2" for s in json.loads(r["result"])["route_steps"])
        assert escalated == (r["job_id"] != "job-2")
        assert p["tiers"] == (["tier0", "tier1", "tier2"] if escalated else ["tier0", "tier1"])
        assert p["tier"] == ("tier2" if escalated else "tier1") == r["decided_by"].split(":")[0]
        assert p["tier1_cost_usd"] >= 0.001 and (p["tier2_cost_usd"] >= 0.001) == escalated
        assert p["tier1_cost_usd"] + p["tier2_cost_usd"] == pytest.approx(p["cost_usd"])
        assert (p["tier2_latency_ms"] is not None) == escalated
        assert p["decided_by"] == (f"tier2:{T2}" if escalated else "tier1:claude-haiku-5-5")
        held = r["policy_version"] == "v2" and r["job_id"] in ("job-1", "job-2")
        assert (p["current"], p["held"]) == (not held, held)
        if held:
            assert p["effective_label"] == {"job-1": confirmed, "job-2": overturned}[r["job_id"]]["decision"]
        else:
            assert p["effective_label"] == r["label"]

    for rev, overturn, text in ((confirmed, False, ""), (overturned, True, note)):
        key, p = by_id[f"review:{rev['id']}"]
        label_row = db.conn().execute("SELECT * FROM labels WHERE id = ?", (rev["label_id"],)).fetchone()
        assert key == rev["job_id"]
        assert (p["kind"], p["review_id"], p["label_id"], p["label"], p["verdict"]) == (
            "review", rev["id"], label_row["id"], label_row["label"], rev["decision"])
        assert (p["overturned"], p["note_length"], p["cause"], p["event_at"]) == (overturn, len(text), "review", rev["created_at"])
        assert (p["policy_version"], p["decided_by"], p["labeled_at"]) == ("v1", label_row["decided_by"], label_row["labeled_at"])
        assert (p["current"], p["held"], p["effective_label"]) == (True, False, rev["decision"])
        assert p["cost_usd"] == 0.0 and p["tier1_cost_usd"] == 0.0 and p["e2e_latency_ms"] is None and p["tiers"] == []
        assert "note" not in p and "reviewer" not in p

    for job_id in ("job-1", "job-2", "job-3"):
        assert len({part for key, part, _p in published if key == job_id}) == 1


def test_a_review_through_the_api_writes_its_record(kdb):
    settings, db = kdb
    bus = new_bus()
    with Stack(settings, db, bus=bus, inner=PostingModel()):
        client = TestClient(create_app(settings, db))
        r = client.post("/v1/postings", json=posting(5, "violating").model_dump(), headers=MKT)
        assert r.status_code == 202, r.text
        assert wait_for(lambda: all_labeled(db, 1))
        out = review(client, "job-5", "ALLOWED", note="A payroll provider, named on the employer's site.")
        assert out.status_code == 200, out.text
        assert wait_for(lambda: len(_published(bus)) >= 2)
    kinds = sorted(p["kind"] for _key, _part, p in _published(bus))
    assert kinds == ["label", "review"]
    (rev,) = [p for _key, _part, p in _published(bus) if p["kind"] == "review"]
    assert rev["overturned"] is True and rev["verdict"] == "ALLOWED" and rev["label"] == "VIOLATING"
    assert rev["effective_label"] == "ALLOWED" and rev["current"] is True


def test_a_label_and_its_record_commit_together(kdb):
    settings, db = kdb
    submit(db, build_queue(settings, db), [posting(1)])
    content_hash = db.conn().execute("SELECT content_hash FROM postings WHERE job_id = 'job-1'").fetchone()[0]
    result = LabelResult(job_id="job-1", label=Label.ALLOWED, confidence=0.9, policy_version="v1")
    with pytest.raises(RuntimeError), db.write() as c:
        repo = LabelRepo(c)
        engine = repo.ensure_engine({"name": "unit"}, "tests:unit")
        lid = repo.insert(result, content_hash=content_hash, policy_hash="p", policy_epoch=1, engine_hash=engine, origin="live")
        assert c.execute("SELECT COUNT(*) FROM events WHERE type = ?", (LABEL_TYPE,)).fetchone()[0] == 0
        assert repo.promote("job-1", lid, content_hash, 1)
        assert c.execute("SELECT COUNT(*) FROM events WHERE type = ?", (LABEL_TYPE,)).fetchone()[0] == 1
        raise RuntimeError("the process dies before the commit")
    assert _count(db, "SELECT COUNT(*) FROM labels") == 0
    assert _count(db, "SELECT COUNT(*) FROM events WHERE type = ?", LABEL_TYPE) == 0


def test_promoting_a_stored_label_again_writes_no_second_record(kdb):
    settings, db = kdb
    submit(db, build_queue(settings, db), [posting(1)])
    content_hash = db.conn().execute("SELECT content_hash FROM postings WHERE job_id = 'job-1'").fetchone()[0]
    result = LabelResult(job_id="job-1", label=Label.ALLOWED, confidence=0.9, policy_version="v1")
    with db.write() as c:
        repo = LabelRepo(c)
        engine = repo.ensure_engine({"name": "unit"}, "tests:unit")
        lid = repo.insert(result, content_hash=content_hash, policy_hash="p", policy_epoch=1, engine_hash=engine, origin="live")
        repo.promote("job-1", lid, content_hash, 1)
    with db.write() as c:
        LabelRepo(c).promote("job-1", lid, content_hash, 1)
    assert [p["event_id"] for p in _stored(db)] == [f"label:{lid}"]


def test_a_seed_import_writes_one_record_per_imported_label(tmp_path, monkeypatch):
    import labeler.data
    from tests.test_app_seed import _fake_run

    monkeypatch.setattr(labeler.data, "load_split", lambda name: tiny_split())
    settings = kafka_settings(tmp_path)
    db = Database(settings.database_url)
    db.migrate()
    seed_policies(db)
    out = import_run(db, _fake_run(tmp_path))
    payloads = _stored(db)
    assert len(payloads) == out["labels"] == 5
    assert {p["cause"] for p in payloads} == {"seed"} and {p["source"] for p in payloads} == {"seed"}
    assert all(p["current"] and not p["held"] for p in payloads)
    assert all(p["e2e_latency_ms"] is None and p["tier1_cost_usd"] == pytest.approx(0.0012) for p in payloads)


def test_tier_usage_adds_repair_turns_and_skips_a_tier_that_was_unavailable():
    result = LabelResult(
        job_id="j", label=Label.NEEDS_REVIEW, confidence=0.4, policy_version="v1", decided_by="hold:model_unavailable",
        cost_usd=0.02,
        route_steps=[
            RouteStep(step="tier0", outcome="risk 0.910", latency_ms=21.0),
            RouteStep(step="tier1", outcome="VIOLATING 0.62", cost_usd=0.004, latency_ms=2100.0),
            RouteStep(step="tier1-repair", outcome="repair", cost_usd=0.001, latency_ms=900.0),
            RouteStep(step="escalate", outcome="escalate: low confidence"),
            RouteStep(step="tier2", outcome="unavailable"),
            RouteStep(step="decision", outcome="NEEDS_REVIEW"),
        ],
    )
    assert tier_usage(result) == {"tier0": {"cost_usd": 0.0, "latency_ms": 21.0}, "tier1": {"cost_usd": 0.005, "latency_ms": 3000.0}}
    p = label_payload(result, label_id=7, origin="live", lane="live", policy_epoch=1, engine_hash="e", labeled_at="2026-12-10T10:00:00.000Z",
                      queue_wait_ms=5.0, e2e_ms=3100.0, posting=None, current=True, held=False, effective_label="NEEDS_REVIEW")
    assert (p["event_id"], p["tier"], p["tiers"], p["cost_usd"]) == ("label:7", "hold", ["tier0", "tier1"], 0.02)
    assert (p["tier1_cost_usd"], p["tier2_cost_usd"], p["tier2_latency_ms"]) == (0.005, 0.0, None)
    assert p["source"] is None and p["submitted_at"] is None
