from __future__ import annotations

import contextlib
import time
from collections import Counter

import pytest
from fastapi.testclient import TestClient

from labeler.app import relabel
from labeler.app.api import create_app
from labeler.app.db import Database
from labeler.app.policy_store import PolicyStore
from labeler.app.repositories import LabelRepo, PostingRepo
from labeler.app.settings import GovernanceSettings
from labeler.schemas import Label, LabelResult, Posting
from tests.test_app_support import (
    ADMIN,
    ANALYST,
    DEFAULT_RELABEL,
    FEE,
    MKT,
    PLAIN,
    TRIAL,
    DrivingWorker,
    add_draft,
    governed_publish,
    make_settings,
    posting,
    put_label,
    run_dry_run,
    v2_yaml,
)


@pytest.fixture
def settings(request, tmp_path):
    gov = {"chunk_size": 10, "drive_interval_seconds": 0.05} | getattr(request, "param", {})
    return make_settings(tmp_path, governance=GovernanceSettings(**gov))


def _status(client, rid):
    return client.get(f"/v1/relabel/{rid}", headers=ANALYST).json()


def _bulk_labels(db, n: int, description: str, label: Label, sections: list[str]) -> None:
    with db.write() as c:
        repo, prepo = LabelRepo(c), PostingRepo(c)
        eh = repo.ensure_engine({"name": "manual"}, "manual")
        prow = PolicyStore(c).row("v1")
        for i in range(n):
            row, _ = prepo.upsert(Posting(**posting(f"b{i:05d}", description)), status="labeled")
            result = LabelResult(job_id=row["job_id"], label=label, policy_sections=sections, confidence=0.7, policy_version="v1",
                                 decided_by="manual")
            lid = repo.insert(result, content_hash=row["content_hash"], policy_hash=prow["content_hash"],
                              policy_epoch=prow["publish_seq"], engine_hash=eh, origin="test")
            repo.promote(row["job_id"], lid, row["content_hash"], prow["publish_seq"])


_SCANS = "SELECT relname, seq_scan + COALESCE(idx_scan, 0) FROM pg_stat_xact_user_tables"


class _TracedWrites:
    def __init__(self, db):
        self.real = db.write
        self.transactions: list[dict] = []

    @contextlib.contextmanager
    def __call__(self, *args, **kwargs):
        with self.real(*args, **kwargs) as c:
            txn: dict = {"statements": [], "reads": set()}
            self.transactions.append(txn)
            before = dict(tuple(r) for r in c.execute(_SCANS))
            yield _Recording(c, txn["statements"])
            txn["reads"] = {name for name, n in c.execute(_SCANS) if n > before.get(name, 0)}


class _Recording:
    def __init__(self, conn, statements: list[str]):
        self._conn = conn
        self._statements = statements

    def execute(self, query, params=None, **kwargs):
        self._statements.append(query)
        return self._conn.execute(query, params, **kwargs)

    def executemany(self, query, params_seq):
        self._statements.append(query)
        return self._conn.executemany(query, params_seq)

    def __getattr__(self, name):
        return getattr(self._conn, name)


def test_publish_needs_a_clean_dry_run_of_exactly_this_content(client, worker, db):
    client.post("/v1/postings:batch", json={"postings": [posting("a1", TRIAL), posting("a2", FEE), posting("a3", PLAIN)]}, headers=MKT)
    worker.run_until_idle()
    client.post("/v1/policies", json={"parent_version": "v1", "yaml": v2_yaml()}, headers=ADMIN)
    gate = client.get("/v1/policies/v2/gate", headers=ANALYST).json()
    assert not gate["ready"] and [m["code"] for m in gate["missing"]] == ["dry_run"] and gate["rule"].startswith("a finished dry run")
    refused = client.post("/v1/policies/v2/publish", json={}, headers=ADMIN)
    assert refused.status_code == 409 and refused.json()["detail"]["code"] == "dry_run_required"

    dr = client.post("/v1/policies/v2/dry-run", json={"sample": "relabel"}, headers=ADMIN).json()
    running = client.post("/v1/policies/v2/publish", json={}, headers=ADMIN).json()["detail"]
    assert [m["code"] for m in running["missing"]] == ["dry_run_unfinished"]
    run_dry_run(worker, dr["dry_run_id"])
    gate = client.get("/v1/policies/v2/gate", headers=ANALYST).json()
    assert gate["ready"] and gate["missing"] == [] and gate["dry_run"]["dry_run_id"] == dr["dry_run_id"]

    client.put("/v1/policies/v2", json={"yaml": v2_yaml(change_section4=True)}, headers=ADMIN)
    stale = client.post("/v1/policies/v2/publish", json={}, headers=ADMIN)
    assert stale.status_code == 409 and [m["code"] for m in stale.json()["detail"]["missing"]] == ["dry_run"]
    named = client.post("/v1/policies/v2/publish", json={"dry_run_id": dr["dry_run_id"]}, headers=ADMIN).json()["detail"]
    assert "dry_run_content" in [m["code"] for m in named["missing"]]
    assert client.post("/v1/policies/v2/publish", json={}, headers=ANALYST).status_code == 403

    pub = governed_publish(client, worker, "v2")
    assert pub.status_code == 200, pub.text
    assert pub.json()["relabel_status"] == "selecting" and pub.json()["dry_run_id"] > dr["dry_run_id"]
    assert pub.json()["previous_version"] == "v1"
    assert client.post("/v1/policies/v2/publish", json={}, headers=ADMIN).json()["detail"]["code"] == "already_published"
    assert PolicyStore(db.conn()).active_row()["version"] == "v2"


def test_tier2_errors_in_the_dry_run_block_publish(settings, db, client):
    from labeler.llm.client import LLMBadRequest
    from labeler.llm.fake import FakeClient, assessment
    from labeler.pipeline import build_cascade
    from tests.test_pipeline import EV3, T1, T2, V1, _Prefilter

    wire = " Collect the parcels and forward them by Western Union."
    put_label(db, "t1", FEE + wire, Label.VIOLATING, ["§1"])
    put_label(db, "t2", "Earn $900 per day from home." + wire, Label.ALLOWED, [], hints=["§4"])
    put_label(db, "t3", "Message our recruiter on WhatsApp." + wire, Label.ALLOWED, ["§4"])
    add_draft(db, "v2", v2_yaml(extra_section=False, change_section4=True))
    calls = 2 * 3
    llm = FakeClient({T1: [assessment(V1, "VIOLATING", 0.4, s3=EV3) for _ in range(calls)],
                      T2: [LLMBadRequest(f"{T2}: HTTP 400: The compiled grammar is too large") for _ in range(calls)]})
    engine = build_cascade(tier1=T1, tier2=T2, use_precedents=False, prefilter=_Prefilter(0.5), client=llm, risk_high=0.8,
                           risk_low=0.05, tier0_allow_below=0.0)
    worker = DrivingWorker(settings, db, engine=engine, threads=1, worker_id="cascade-worker")

    dr = client.post("/v1/policies/v2/dry-run", json={"sample": "relabel"}, headers=ADMIN).json()
    run_dry_run(worker, dr["dry_run_id"])
    out = client.get(f"/v1/dry-runs/{dr['dry_run_id']}", headers=ANALYST).json()
    assert (out["status"], out["total"], out["done"], out["population"]) == ("done", 3, 3, 3)
    per_tier = {"tier0": 0, "tier1": 0, "tier2": 3, "other": 0}
    assert out["item_errors"] == {"new": per_tier, "old": per_tier, "items_with_errors": 3, "failed": 0}
    assert [m for m, _ in llm.calls].count(T2) == calls

    pub = client.post("/v1/policies/v2/publish", json={}, headers=ADMIN)
    assert pub.status_code == 409 and pub.json()["detail"]["code"] == "dry_run_required"
    [missing] = pub.json()["detail"]["missing"]
    assert missing["code"] == "dry_run_errors" and missing["item_errors"]["new"]["tier2"] == 3
    gate = client.get("/v1/policies/v2/gate", headers=ANALYST).json()
    assert not gate["ready"] and gate["dry_run"]["item_errors"]["new"]["tier2"] == 3
    assert PolicyStore(db.conn()).active_row()["version"] == "v1"


@pytest.mark.parametrize("settings", [{"chunk_size": 500}], indirect=True)
def test_the_publish_commit_does_not_read_the_window(client, worker, db, monkeypatch):
    n = 3000
    _bulk_labels(db, n, FEE, Label.VIOLATING, ["§1"])
    add_draft(db, "v2", v2_yaml())
    dr = client.post("/v1/policies/v2/dry-run", json={"sample": "relabel", "limit": 200, "relabel": DEFAULT_RELABEL}, headers=ADMIN)
    run_dry_run(worker, dr.json()["dry_run_id"])
    traced = _TracedWrites(db)
    with traced() as c:
        c.execute("SELECT COUNT(*) FROM labels").fetchone()
    assert "labels" in traced.transactions.pop()["reads"]
    monkeypatch.setattr(db, "write", traced)
    pub = client.post("/v1/policies/v2/publish", json={"relabel": DEFAULT_RELABEL}, headers=ADMIN)
    monkeypatch.undo()
    assert pub.status_code == 200, pub.text
    out = pub.json()
    assert out["selected"] == 0 and out["relabel_status"] == "selecting"
    assert out["transaction_ms"] < 250, out["transaction_ms"]
    [txn] = [t for t in traced.transactions if any("INSERT INTO relabel_jobs" in s for s in t["statements"])]
    assert any("UPDATE policies" in s for s in txn["statements"])
    assert not txn["reads"] & {"postings", "labels", "label_sections", "postings_fts"}, " ".join(sorted(txn["reads"]))
    c = db.conn()
    assert c.execute("SELECT COUNT(*) FROM relabel_items WHERE relabel_id = ?", (out["relabel_job_id"],)).fetchone()[0] == 0
    relabel.drive(db, worker.queue, worker.settings.governance, budget_seconds=60)
    st = _status(client, out["relabel_job_id"])
    assert (st["selected"], st["chunks"], st["selection_done"], st["chunks_released"]) == (n, 6, True, 1)


@pytest.mark.parametrize("settings", [{"chunk_size": 3}], indirect=True)
def test_selection_resumes_after_a_crash_without_duplicate_jobs(client, worker, db, settings, monkeypatch):
    for i in range(11):
        put_label(db, f"k{i:02d}", FEE, Label.VIOLATING, ["§1"])
    add_draft(db, "v2", v2_yaml())
    rid = governed_publish(client, worker, "v2").json()["relabel_job_id"]
    gov = settings.governance

    real_insert = relabel._insert_items
    inserts = Counter()

    def crash_in_second_chunk(conn, relabel_id, items, chunk=None):
        inserts["n"] += 1
        written = real_insert(conn, relabel_id, items, chunk)
        if inserts["n"] == 2:
            raise RuntimeError("simulated crash after the rows were written, before the commit")
        return written

    monkeypatch.setattr(relabel, "_insert_items", crash_in_second_chunk)
    assert relabel.drive(db, worker.queue, gov)["errors"] == 1
    st = relabel.status(db.conn(), rid)
    assert (st["status"], st["selected"], st["chunks"], st["selection_done"]) == ("selecting", 3, 1, False)
    monkeypatch.setattr(relabel, "_insert_items", real_insert)

    real_enqueue = worker.queue.enqueue

    def crash_on_enqueue(conn, jobs):
        raise RuntimeError("simulated crash while enqueueing a chunk")

    monkeypatch.setattr(worker.queue, "enqueue", crash_on_enqueue)
    stale = relabel._job(db.conn(), rid)
    assert relabel.drive(db, worker.queue, gov)["errors"] == 1
    st = relabel.status(db.conn(), rid)
    assert (st["selected"], st["chunks"], st["selection_done"], st["chunks_released"]) == (11, 4, True, 0)
    with pytest.raises(relabel._Lost):
        relabel._select_step(db, stale, time.monotonic() + 5, time.monotonic)
    monkeypatch.setattr(worker.queue, "enqueue", real_enqueue)

    worker.run_until_idle()
    st = relabel.status(db.conn(), rid)
    assert (st["status"], st["selected"], st["done"], st["chunks"], st["chunks_released"]) == ("done", 11, 11, 4, 4)
    c = db.conn()
    items = [r[0] for r in c.execute("SELECT job_id FROM relabel_items WHERE relabel_id = ?", (rid,))]
    assert sorted(items) == [f"k{i:02d}" for i in range(11)]
    jobs = Counter(r[0] for r in c.execute("SELECT job_id FROM queue_jobs WHERE kind = 'relabel' AND ref_id = ?", (rid,)))
    assert set(jobs) == set(items) and set(jobs.values()) == {1}
    chunks = [tuple(r) for r in c.execute("SELECT chunk, items FROM relabel_chunks WHERE relabel_id = ? ORDER BY chunk", (rid,))]
    assert chunks == [(1, 3), (2, 3), (3, 3), (4, 2)]


@pytest.mark.parametrize("settings", [{"chunk_size": 10, "error_max_share": 0.1}], indirect=True)
def test_item_errors_trip_the_breaker_and_a_resume_continues(client, worker, db):
    for i in range(30):
        put_label(db, f"e{i:02d}", FEE, Label.VIOLATING, ["§1"])
    add_draft(db, "v2", v2_yaml())
    rid = governed_publish(client, worker, "v2").json()["relabel_job_id"]
    worker.engine.fail_job_ids = {f"e{i:02d}" for i in range(30)}
    worker.run_until_idle()
    st = _status(client, rid)
    assert (st["status"], st["selected"], st["chunks"], st["chunks_released"], st["failed"]) == ("paused", 30, 3, 1, 10)
    assert st["breaker"]["paused_reason"] == "breaker" and st["breaker"]["trips"] == 1
    check = st["breaker"]["detail"]["check"]
    assert (check["ok"], check["n"], check["item_errors"]) == (False, 10, 10)
    c = db.conn()
    queued = c.execute("SELECT COUNT(*) FROM queue_jobs WHERE kind = 'relabel' AND ref_id = ? AND status = 'queued'", (rid,)).fetchone()[0]
    assert queued == 0

    assert client.post(f"/v1/relabel/{rid}:resume", json={}, headers=ANALYST).status_code == 403
    worker.engine.fail_job_ids = set()
    res = client.post(f"/v1/relabel/{rid}:resume", json={"note": "the model endpoint is back"}, headers=ADMIN)
    assert res.status_code == 200 and res.json()["resume"] == {"requeued": 0, "from_chunk": 2}
    worker.run_until_idle()
    st = _status(client, rid)
    assert (st["status"], st["done"], st["failed"], st["breaker"]["trips"]) == ("done", 20, 10, 1)
    assert client.post(f"/v1/relabel/{rid}:abort", headers=ADMIN).status_code == 409


@pytest.mark.parametrize("settings", [{"chunk_size": 3}], indirect=True)
def test_abort_stops_a_relabel_for_good(client, worker, db):
    for i in range(9):
        put_label(db, f"x{i}", FEE, Label.VIOLATING, ["§1"])
    add_draft(db, "v2", v2_yaml())
    rid = governed_publish(client, worker, "v2").json()["relabel_job_id"]
    relabel.drive(db, worker.queue, worker.settings.governance, budget_seconds=60)
    assert client.post(f"/v1/relabel/{rid}:abort", headers=ANALYST).status_code == 403
    out = client.post(f"/v1/relabel/{rid}:abort", headers=ADMIN)
    assert out.status_code == 200 and out.json()["status"] == "aborted"
    worker.run_until_idle()
    st = _status(client, rid)
    assert (st["status"], st["done"], st["aborted_by"]) == ("aborted", 0, "pat")
    c = db.conn()
    assert c.execute("SELECT COUNT(*) FROM relabel_items WHERE relabel_id = ? AND status = 'pending'", (rid,)).fetchone()[0] == 0
    assert c.execute("SELECT COUNT(*) FROM queue_jobs WHERE kind = 'relabel' AND ref_id = ? AND status = 'queued'", (rid,)).fetchone()[0] == 0
    assert client.post(f"/v1/relabel/{rid}:abort", headers=ADMIN).status_code == 409


def test_auth_off_acts_as_local_and_no_header_names_the_caller(tmp_path):
    settings = make_settings(tmp_path, auth=False)
    db = Database(settings.database_url)
    db.migrate()
    c = TestClient(create_app(settings, db))
    me = c.get("/v1/me").json()
    assert {k: me[k] for k in ("name", "role", "auth")} == {"name": "local", "role": "policy_admin", "auth": False} and "tenant" not in me
    assert c.get("/v1/me", headers={"X-Labeler-Actor": "pia"}).json()["name"] == "local"
    assert c.get("/v1/auth/config").json() == {"mode": "off"}
