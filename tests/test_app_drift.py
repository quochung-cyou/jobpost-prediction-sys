from __future__ import annotations

import datetime as dt
import math

from labeler.app import drift
from labeler.app.repositories import LabelRepo, PostingRepo
from labeler.schemas import Label, LabelResult, Posting
from tests.test_app_support import ANALYST, FEE, MKT, PLAIN, posting

NOW = dt.datetime(2026, 12, 9, 12, 0, tzinfo=dt.UTC)


def _label(db, job_id, label, *, days_ago, risk, description=PLAIN, company_profile="Acme Ltd", sections=(), route=(), origin="live"):
    with db.write() as c:
        row, _ = PostingRepo(c).upsert(Posting(**posting(job_id, description, company_profile=company_profile)))
        repo = LabelRepo(c)
        result = LabelResult(job_id=job_id, label=label, policy_sections=list(sections), confidence=0.8, policy_version="v1",
                             risk_score=risk, route=list(route), decided_by="tier1:haiku", input_tokens=100, output_tokens=10)
        lid = repo.insert(result, content_hash=row["content_hash"], policy_hash="h", policy_epoch=1,
                          engine_hash=repo.ensure_engine({"name": "t"}), origin=origin,
                          labeled_at=drift._iso(NOW - dt.timedelta(days=days_ago)))
        repo.promote(job_id, lid, row["content_hash"], 1)


def _fill(db):
    for i in range(18):
        _label(db, f"b{i}", Label.ALLOWED, days_ago=2 + i, risk=0.005)
    for i in range(2):
        _label(db, f"bv{i}", Label.VIOLATING, days_ago=3 + i, risk=0.8, description=FEE, sections=["§1"])
    for i in range(5):
        _label(db, f"w{i}", Label.NEEDS_REVIEW, days_ago=0.5, risk=0.25, company_profile="", sections=["§5"],
               route=["tier0:risk=0.250,signals=1", "tier1:haiku:ok:label=NEEDS_REVIEW", "escalate:low_confidence", "tier2:opus:ok"])
        _label(db, f"wa{i}", Label.ALLOWED, days_ago=0.25, risk=0.005)
    _label(db, "rl", Label.VIOLATING, days_ago=0.1, risk=0.9, origin="relabel:1")
    _label(db, "old", Label.VIOLATING, days_ago=40, risk=0.9)


def test_drift_signals_against_the_baseline(db):
    _fill(db)
    out = drift.drift(db.conn(), window_days=1, baseline_days=28, now=NOW)
    assert (out["window"]["labels"], out["baseline"]["labels"]) == (10, 20)
    assert out["needs_review_rate"] == {"window": 0.5, "baseline": 0.0, "delta": 0.5}
    assert out["label_mix"]["VIOLATING"] == {"window": 0.0, "baseline": 0.1, "delta": -0.1}
    assert out["tier2_rate"]["window"] == 0.5 and out["escalation_reasons"]["low_confidence"]["window"] == 0.5
    assert out["section_hit_rates"]["§5"]["window"] == 0.5 and out["section_hit_rates"]["§1"]["baseline"] == 0.1
    assert out["missingness"]["company_profile"] == {"window": 0.5, "baseline": 0.0, "delta": 0.5}
    assert out["decided_by"] == {"tier1": {"window": 1.0, "baseline": 1.0, "delta": 0.0}}
    assert out["model"]["tokens_per_label"]["window"] == 110
    w, b = [0.5, 0.5, 1e-4], [0.9, 1e-4, 0.1]
    expected = sum((x - y) * math.log(x / y) for x, y in zip(w, b, strict=True))
    assert out["risk"]["window"][0] == 0.5 and out["risk"]["window"][5] == 0.5 and out["risk"]["baseline"][8] == 0.1
    assert math.isclose(out["risk"]["psi"], round(expected, 4), abs_tol=1e-4)
    assert out["confidence"]["psi"] == 0.0
    assert set(out["not_available"]) == {"language", "link_domains", "templated_share"}


def test_drift_edits_empty_windows_and_bins(db, client):
    _fill(db)
    client.post("/v1/postings", json=posting("w0", PLAIN + " Edited."), headers=MKT)
    out = drift.drift(db.conn(), window_days=1, baseline_days=28, now=NOW)
    assert out["content_unavailable"]["window"] == 1 and out["missingness"]["company_profile"]["window"] == round(4 / 9, 4)
    later = drift.drift(db.conn(), window_days=1, baseline_days=1, now=NOW + dt.timedelta(days=100))
    assert later["window"]["labels"] == 0 and later["risk"]["psi"] is None and later["needs_review_rate"]["window"] is None
    assert drift.histogram([0.0, 0.0099, 1.0], drift.RISK_EDGES)[0] == 2 / 3 and drift.histogram([1.0], drift.RISK_EDGES)[-1] == 1.0
    assert client.get("/v1/drift", headers=ANALYST).status_code == 200
    assert client.get("/v1/drift", headers=MKT).status_code == 403
    assert client.get("/v1/drift", params={"window_days": 0}, headers=ANALYST).status_code == 422


def test_cli_drift(db, settings, monkeypatch, capsys):
    import json

    from labeler.app import cli

    monkeypatch.setenv("LABELER_DATABASE_URL", settings.database_url)
    cli.main(["drift", "--window-days", "2", "--baseline-days", "7"])
    out = json.loads(capsys.readouterr().out)
    assert {"label_mix", "risk", "missingness", "not_available"} <= set(out) and out["window"]["labels"] == 0

