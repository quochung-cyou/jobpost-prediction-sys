from __future__ import annotations

import json

import pytest

from labeler.app import events
from labeler.app.fake_engine import FakeEngine
from labeler.app.relay import DeliveryError, JsonlSink, Relay, build_sink
from labeler.app.repositories import LabelRepo, PostingRepo
from labeler.app.worker import Worker
from labeler.schemas import Label, LabelResult, Posting
from tests.test_app_support import (
    ADMIN,
    FEE,
    MKT,
    PLAIN,
    TRIAL,
    governed_publish,
    posting,
    review,
    v2_yaml,
)


def _events(db, type_=None):
    return [e for e in events.read(db.conn(), limit=10_000) if type_ is None or e["type"] == type_]


def test_each_write_point_emits_its_event(client, worker, db):
    (seeded,) = _events(db)
    assert seeded["type"] == "policy.published" and seeded["payload"]["version"] == "v1" and seeded["payload"]["rollback"] is False
    client.post("/v1/postings:batch", json={"postings": [posting("e1", FEE), posting("e2", TRIAL)]}, headers=MKT)
    worker.run_until_idle()
    labeled = {e["entity_id"]: e["payload"] for e in _events(db, "posting.labeled")}
    assert labeled["e1"]["label"] == "VIOLATING" and labeled["e1"]["policy_sections"] == ["§1"]
    assert labeled["e1"]["previous_label_id"] is None and labeled["e1"]["content_changed"] is True
    assert labeled["e1"]["policy_version"] == "v1" and labeled["e1"]["policy_epoch"] == 1 and labeled["e1"]["origin"] == "live"
    assert _events(db, "label.changed") == []

    review(client, "e1", "ALLOWED", note="real employer")
    (rev,) = _events(db, "review.completed")
    assert (rev["payload"]["decision"], rev["payload"]["outcome"]) == ("ALLOWED", "overturned")
    (changed,) = _events(db, "label.changed")
    assert (changed["payload"]["cause"], changed["payload"]["label"], changed["payload"]["previous_label"]) == ("review", "ALLOWED", "VIOLATING")

    client.post("/v1/policies", json={"parent_version": "v1", "yaml": v2_yaml()}, headers=ADMIN)
    out = governed_publish(client, worker, "v2").json()
    pub = _events(db, "policy.published")[-1]
    assert pub["payload"] == {"version": "v2", "previous_version": "v1", "publish_seq": 2, "rollback": False,
                              "content_hash": pub["payload"]["content_hash"]}
    worker.run_until_idle()
    e2 = [e["payload"] for e in _events(db, "label.changed") if e["entity_id"] == "e2"]
    assert e2 == [e2[0]] and (e2[0]["cause"], e2[0]["previous_label"], e2[0]["label"], e2[0]["policy_version"]) == (
        "label", "ALLOWED", "VIOLATING", "v2")
    e1 = [e["payload"] for e in _events(db, "label.changed") if e["entity_id"] == "e1"]
    assert [x["cause"] for x in e1] == ["review"]
    (fin,) = _events(db, "relabel.finished")
    assert fin["payload"]["relabel_id"] == out["relabel_job_id"] and fin["payload"]["status"] == "done"
    assert fin["payload"]["done"] == fin["payload"]["selected"] == 1

    governed_publish(client, worker, "v1")
    worker.run_until_idle()
    rb = _events(db, "policy.published")[-1]["payload"]
    assert rb["version"] == "v1" and rb["rollback"] is True and rb["publish_seq"] == 3
    last_e2 = [e["payload"] for e in _events(db, "posting.labeled") if e["entity_id"] == "e2"][-1]
    assert last_e2["origin"].startswith("reused:") and last_e2["policy_epoch"] == 3 and last_e2["label"] == "ALLOWED"

    blob = json.dumps([e["payload"] for e in _events(db)])
    assert "training fee" not in blob and "unpaid trial" not in blob and "real employer" not in blob and "gold" not in blob


def test_dead_letter_and_superseded_relabel_emit(settings, db, client, worker):
    w = Worker(settings, db, engine=FakeEngine(fail_job_ids=["bad"]), threads=1, worker_id="dl")
    client.post("/v1/postings", json=posting("bad", PLAIN), headers=MKT)
    w.run_until_idle()
    (dead,) = _events(db, "queue.dead_lettered")
    p = dead["payload"]
    assert (p["kind"], p["job_id"], p["attempts"], p["error_type"], p["posting_status"]) == ("label", "bad", settings.max_attempts,
                                                                                            "FakeEngineError", "failed")
    assert db.conn().execute("SELECT audience FROM events WHERE id = ?", (dead["id"],)).fetchone()[0] == "marketplace"
    assert "simulated" not in json.dumps(p)

    client.post("/v1/policies", json={"parent_version": "v1", "yaml": v2_yaml()}, headers=ADMIN)
    first = governed_publish(client, worker, "v2", {"since_days": 30, "scope": "all"}).json()
    governed_publish(client, worker, "v1", None)
    statuses = {e["payload"]["relabel_id"]: e["payload"]["status"] for e in _events(db, "relabel.finished")}
    assert statuses == {first["relabel_job_id"]: "superseded"}


def test_event_commits_with_its_change_or_not_at_all(db):
    before = len(_events(db))
    with pytest.raises(RuntimeError), db.write() as c:
        row, _ = PostingRepo(c).upsert(Posting(**posting("tx", FEE)))
        repo = LabelRepo(c)
        lid = repo.insert(LabelResult(job_id="tx", label=Label.VIOLATING, confidence=0.9, policy_version="v1"),
                          content_hash=row["content_hash"], policy_hash="h", policy_epoch=1,
                          engine_hash=repo.ensure_engine({"name": "t"}), origin="test")
        repo.promote("tx", lid, row["content_hash"], 1)
        assert [e["type"] for e in events.read(c, limit=10_000)[before:]] == ["posting.labeled", "label.written"]
        raise RuntimeError("roll back")
    assert len(_events(db)) == before and PostingRepo(db.conn()).get("tx") is None


class _FlakySink:
    name = "flaky"

    def __init__(self, failures: int):
        self.failures = failures
        self.batches: list[list[int]] = []

    def send(self, batch):
        if self.failures > 0:
            self.failures -= 1
            raise DeliveryError("down")
        self.batches.append([e["id"] for e in batch])


def test_relay_moves_the_cursor_only_after_delivery(client, worker, db, tmp_path):
    client.post("/v1/postings:batch", json={"postings": [posting(f"r{i}", PLAIN) for i in range(3)]}, headers=MKT)
    worker.run_until_idle()
    path = tmp_path / "out" / "events.jsonl"
    relay = Relay(db, JsonlSink(path), batch_size=2, types=["posting.labeled"])
    assert relay.drain() == 3 and relay.cursor() == _events(db, "posting.labeled")[-1]["id"]
    lines = [json.loads(x) for x in path.read_text().splitlines()]
    assert [e["entity_id"] for e in lines] == ["r0", "r1", "r2"] and relay.drain() == 0

    sleeps: list[float] = []
    flaky = _FlakySink(failures=2)
    r2 = Relay(db, flaky, max_attempts=5, backoff_base=1.0, sleep=sleeps.append)
    assert r2.run_once() == 7 and sleeps == [1.0, 2.0] and r2.cursor() == _events(db)[-1]["id"]
    row = db.conn().execute("SELECT * FROM event_cursors WHERE sink = 'flaky'").fetchone()
    assert (row["delivered"], row["failures"], row["last_error"]) == (7, 2, None)

    client.post("/v1/postings", json=posting("r9", FEE), headers=MKT)
    worker.run_until_idle()
    down = Relay(db, _FlakySink(failures=99), name="flaky", max_attempts=3, sleep=sleeps.append)
    before = down.cursor()
    with pytest.raises(DeliveryError):
        down.run_once()
    assert down.cursor() == before
    assert Relay(db, flaky).run_once() == 2 and flaky.batches[-1] == [e["id"] for e in _events(db)[-2:]]


def test_sink_specs():
    with pytest.raises(ValueError):
        build_sink("kafka:topic")
    with pytest.raises(ValueError):
        build_sink("webhook:https://hooks.example/x")
    assert build_sink("jsonl:/tmp/x.jsonl").name == "jsonl:/tmp/x.jsonl"


def test_cli_relay_once(db, settings, monkeypatch, capsys, tmp_path, client, worker):
    from labeler.app import cli

    client.post("/v1/postings", json=posting("c1", FEE), headers=MKT)
    worker.run_until_idle()
    monkeypatch.setenv("LABELER_DATABASE_URL", settings.database_url)
    out = tmp_path / "relay.jsonl"
    cli.main(["relay", "--sink", f"jsonl:{out}", "--once", "--types", "posting.labeled"])
    printed = json.loads(capsys.readouterr().out)
    assert printed["delivered"] == 1 and [json.loads(x)["type"] for x in out.read_text().splitlines()] == ["posting.labeled"]
