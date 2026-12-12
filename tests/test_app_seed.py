from __future__ import annotations

import json

import pytest
from fastapi.testclient import TestClient

from labeler import POLICIES_DIR, REPO_ROOT
from labeler.app.api import create_app
from labeler.app.db import Database
from labeler.app.policy_store import PolicyStore
from labeler.app.seed import import_run, seed, seed_policies
from labeler.schemas import Label, LabelResult, RouteStep
from tests import pg_support
from tests.test_app_support import ANALYST, MKT, make_settings, tiny_split, v2_yaml


def test_seed_policies_v1_published_later_drafts(tmp_path):
    pdir = tmp_path / "policies"
    pdir.mkdir()
    (pdir / "v1.yaml").write_text((POLICIES_DIR / "v1.yaml").read_text())
    (pdir / "v2.yaml").write_text(v2_yaml().replace("status: draft", "status: published"))
    (pdir / "v10.yaml").write_text(v2_yaml().replace("version: v2", "version: v10"))
    db = Database(pg_support.database_for(tmp_path / "s.db"))
    db.migrate()
    out = seed_policies(db, pdir)
    store = PolicyStore(db.conn())
    assert store.active_row()["version"] == "v1"
    assert {r["version"]: r["status"] for r in store.list()} == {"v1": "published", "v2": "draft", "v10": "draft"}
    assert [r["version"] for r in store.list()] == ["v1", "v2", "v10"]
    assert "imported" in out["v1"]
    again = seed_policies(db, pdir)
    assert all(v.startswith("exists") for v in again.values())
    refused = seed_policies(db, pdir, publish=("v2",))
    assert "not published" in refused["v2"] and store.active_row()["version"] == "v1"
    fresh = Database(pg_support.database_for(tmp_path / "f.db"))
    fresh.migrate()
    seed_policies(fresh, pdir, publish=("v2",))
    assert PolicyStore(fresh.conn()).active_row()["version"] == "v2"


def _fake_run(tmp_path, split="dev_val", name="smoke-unit"):
    run = tmp_path / "runs" / split / name
    run.mkdir(parents=True)
    df = tiny_split()
    rows = []
    for jid, fraud in zip(df.job_id, df.fraudulent, strict=True):
        res = LabelResult(job_id=jid, label=Label.VIOLATING if fraud else Label.ALLOWED, policy_sections=["§1"] if fraud else [],
                          confidence=0.8, policy_version="v1", decided_by="tier1:test", risk_score=0.5,
                          route_steps=[RouteStep(step="tier1", outcome="decided", cost_usd=0.0012, latency_ms=850.0)])
        rows.append(res.model_dump(mode="json") | {"gold": int(fraud)})
    (run / "predictions.jsonl").write_text("".join(json.dumps(r) + "\n" for r in rows[:5]))
    (run / "run.json").write_text(json.dumps({"run_name": name, "split": split, "engine_spec": "tests:fake", "engine_kwargs": {},
                                              "engine": {"name": "unit"}, "policy_version": "v1", "policy_hash": "x"}))
    return run


def test_import_run_populates_labels_once(tmp_path, monkeypatch):
    import labeler.data

    monkeypatch.setattr(labeler.data, "load_split", lambda name: tiny_split())
    settings = make_settings(tmp_path)
    db = Database(settings.database_url)
    db.migrate()
    run = _fake_run(tmp_path)
    out = seed(db, runs=[str(run)])
    assert out["runs"][0]["status"] == "imported" and out["runs"][0]["labels"] == 5
    assert import_run(db, run)["status"] == "already imported"
    c = TestClient(create_app(settings, db))
    items = c.get("/v1/labels", headers=ANALYST).json()["items"]
    assert len(items) == 5 and {i["decided_by"] for i in items} == {"tier1:test"}
    detail = c.get("/v1/postings/9000", headers=ANALYST).json()
    assert detail["status"] == "labeled" and detail["gold"] == 1 and detail["split"] == "dev_val"
    mkt = c.get("/v1/postings/9000", headers=MKT).json()
    assert not {"gold", "split", "source"} & set(mkt)
    assert detail["history"][0]["origin"] == "seed:smoke-unit"
    assert detail["result"]["route_steps"] == [{"step": "tier1", "outcome": "decided", "cost_usd": 0.0012, "latency_ms": 850.0}]
    s = c.get("/v1/stats", headers=ANALYST).json()
    assert s["by_label"] == {"VIOLATING": 3, "ALLOWED": 2} and s["latency_ms"]["n"] == 0


@pytest.mark.skipif(
    not (REPO_ROOT / "runs/dev_val/cascade-prec/predictions.jsonl").exists() or not (REPO_ROOT / "data/splits/dev_val.parquet").exists(),
    reason="needs the committed default-cascade run and the dev_val split",
)
def test_import_committed_cascade_run(tmp_path):
    settings = make_settings(tmp_path)
    db = Database(settings.database_url)
    db.migrate()
    out = seed(db, runs=["runs/dev_val/cascade-prec"])
    assert out["runs"][0]["status"] == "imported" and out["runs"][0]["missing_postings"] == 0
    n = db.conn().execute("SELECT COUNT(*) FROM current_labels").fetchone()[0]
    assert n == out["runs"][0]["labels"] > 0
