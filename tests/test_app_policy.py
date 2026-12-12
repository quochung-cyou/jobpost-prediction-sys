from __future__ import annotations

import pytest
import yaml

from labeler.app import relabel
from labeler.app.db import iso_ago
from labeler.app.policy_store import PolicyStore, policy_from_row
from labeler.schemas import Label
from tests.test_app_support import (
    ADMIN,
    ANALYST,
    CHAT,
    FEE,
    MKT,
    PAY,
    PLAIN,
    TRIAL,
    add_draft,
    governed_publish,
    posting,
    put_label,
    tiny_split,
    v2_yaml,
)


def test_draft_edit_validate_publish_archive(client, worker):
    created = client.post("/v1/policies", json={"parent_version": "v1"}, headers=ADMIN)
    assert created.status_code == 201
    draft = created.json()
    assert draft["version"] == "v2" and draft["status"] == "draft" and draft["parent_version"] == "v1"
    assert "# Test policy pack" in draft["yaml"]
    text = v2_yaml()
    r = client.put("/v1/policies/v2", json={"yaml": text}, headers=ADMIN)
    assert r.status_code == 200 and "§6" in r.json()["rendered"] and r.json()["status"] == "draft"
    assert yaml.safe_load(r.json()["yaml"])["version"] == "v2"

    bad_regex = text.replace(r"\bunpaid trial\b", "(unclosed")
    r = client.put("/v1/policies/v2", json={"yaml": bad_regex}, headers=ADMIN)
    assert r.status_code == 422 and r.json()["detail"][0]["type"] == "regex_error"
    assert r.json()["detail"][0]["loc"][:2] == ["sections", 5]
    dup = yaml.safe_load(text)
    dup["sections"].append(dict(dup["sections"][0]))
    r = client.put("/v1/policies/v2", json={"policy": dup}, headers=ADMIN)
    assert r.status_code == 422 and [e["type"] for e in r.json()["detail"]] == ["duplicate_id"]
    assert r.json()["detail"][0]["loc"] == ["sections", 6, "id"]
    assert client.put("/v1/policies/v2", json={"yaml": "sections: [unclosed"}, headers=ADMIN).status_code == 422
    missing = {k: v for k, v in yaml.safe_load(text).items() if k != "decision"}
    r = client.put("/v1/policies/v2", json={"policy": missing}, headers=ADMIN)
    assert r.status_code == 422 and r.json()["detail"][0]["loc"] == ["decision"]

    d = client.get("/v1/policies/v2/diff", params={"against": "v1"}, headers=ANALYST).json()
    assert d["added"] == ["§6"] and d["changed"] == [] and not d["global_change"]

    alone = client.post("/v1/policies/v2/publish", json={"relabel": None}, headers=ADMIN)
    assert alone.status_code == 409 and alone.json()["detail"]["code"] == "dry_run_required"
    pub = governed_publish(client, worker, "v2", None)
    assert pub.status_code == 200 and pub.json()["previous_version"] == "v1" and pub.json()["relabel_job_id"] is None
    statuses = {p["version"]: p["status"] for p in client.get("/v1/policies", headers=ANALYST).json()}
    assert statuses == {"v1": "archived", "v2": "published"}
    assert client.get("/v1/policies/active", headers=ANALYST).json()["version"] == "v2"
    assert client.put("/v1/policies/v2", json={"yaml": text}, headers=ADMIN).status_code == 409
    assert client.put("/v1/policies/v1", json={"yaml": text}, headers=ADMIN).status_code == 409
    assert client.post("/v1/policies/v2/publish", json={}, headers=ADMIN).status_code == 409
    assert client.post("/v1/policies", json={"parent_version": "v1", "version": "v2"}, headers=ADMIN).status_code == 409
    back = governed_publish(client, worker, "v1", None)
    assert back.status_code == 200 and back.json()["previous_version"] == "v2"
    assert client.get("/v1/policies/v1", headers=ANALYST).json()["status"] == "published"
    assert client.get("/v1/policies/nope", headers=ANALYST).status_code == 404


def test_validate_only_lists_every_error_with_its_line(client):
    text = v2_yaml()
    r = client.post("/v1/policies/v2/validate", json={"yaml": text}, headers=ANALYST)
    assert r.status_code == 200
    ok = r.json()
    assert ok["ok"] and ok["version"] == "v2" and not ok["exists"] and ok["status"] == "draft" and ok["sections"][-1] == "§6"
    assert ok["rendered"].splitlines()[0].endswith(", v2")
    assert client.get("/v1/policies/v2", headers=ANALYST).status_code == 404
    assert client.post("/v1/policies/v2/validate", json={"yaml": text}, headers=MKT).status_code == 403

    data = yaml.safe_load(text)
    data["sections"][0]["hints"] = [r"\btraining fee\b", "(unclosed"]
    data["sections"][5]["hints"] = ["[bad"]
    data["sections"][2]["alone"] = "MAYBE"
    data["sections"][3]["field_hints"] = [{"field": "logo", "empty": True}]
    data["sections"][4]["id"] = "§1"
    del data["decision"]
    bad = yaml.safe_dump(data, sort_keys=False, allow_unicode=True)
    lines = bad.splitlines()
    line_of = lambda needle, nth=0: [i + 1 for i, s in enumerate(lines) if needle in s][nth]
    r = client.post("/v1/policies/v2/validate", json={"yaml": bad}, headers=ANALYST)
    assert r.status_code == 422
    got = {(tuple(e["loc"]), e["type"]): e["line"] for e in r.json()["detail"]}
    assert got == {
        (("sections", 0, "hints", 1), "regex_error"): line_of("(unclosed"),
        (("sections", 5, "hints", 0), "regex_error"): line_of("[bad"),
        (("sections", 2, "alone"), "literal_error"): line_of("MAYBE"),
        (("sections", 3, "field_hints", 0, "field"), "unknown_field"): line_of("field: logo"),
        (("sections", 4, "id"), "duplicate_id"): line_of("id: §1", 1),
        (("decision",), "missing"): 1,
    }
    created = client.post("/v1/policies", json={"version": "v2", "yaml": bad}, headers=ADMIN)
    assert created.status_code == 422 and created.json()["detail"] == r.json()["detail"]

    broken = text.replace("\ntitle: ", "\ntitle: a: b ", 1)
    r = client.post("/v1/policies/v2/validate", json={"yaml": broken}, headers=ANALYST)
    title_line = next(i + 1 for i, s in enumerate(broken.splitlines()) if s.startswith("title: "))
    assert r.status_code == 422 and r.json()["detail"][0]["type"] == "yaml_error" and r.json()["detail"][0]["line"] == title_line

    saved = client.post("/v1/policies", json={"version": "v2", "yaml": text}, headers=ADMIN).json()
    assert saved["content_hash"] == ok["content_hash"]
    again = client.post("/v1/policies/v2/validate", json={"yaml": text}, headers=ANALYST).json()
    assert again["exists"] and again["rendered"] == saved["rendered"]


def test_publish_v2_changes_behaviour_and_relabels_affected(client, worker, db, settings):
    client.post("/v1/postings:batch", json={"postings": [posting("d1", TRIAL), posting("d2", PLAIN), posting("d3", FEE)]}, headers=MKT)
    worker.run_until_idle()
    assert client.get("/v1/postings/d1", headers=MKT).json()["result"]["label"] == "ALLOWED"
    client.post("/v1/policies", json={"parent_version": "v1", "yaml": v2_yaml()}, headers=ADMIN)
    pub = governed_publish(client, worker, "v2", {"since_days": 30, "scope": "affected"}).json()
    assert (pub["selected"], pub["relabel_status"], pub["scope"]) == (0, "selecting", "affected")
    rid = pub["relabel_job_id"]
    relabel.drive(db, worker.queue, settings.governance)
    status = client.get(f"/v1/relabel/{rid}", headers=ANALYST).json()
    assert status["status"] == "running" and status["selected"] == 2
    assert status["selection"]["reasons"] == {"hint_new": 1, "label": 1} and status["chunks_released"] == 1
    worker.run_until_idle()
    status = client.get(f"/v1/relabel/{rid}", headers=ANALYST).json()
    assert (status["status"], status["selected"], status["done"], status["changed"], status["failed"]) == ("done", 2, 2, 1, 0)
    assert status["transitions"] == {"ALLOWED->VIOLATING": 1, "VIOLATING->VIOLATING": 1}
    assert status["sample_changes"][0]["job_id"] == "d1" and status["sample_changes"][0]["new_sections"] == ["§6"]
    d1 = client.get("/v1/postings/d1", headers=MKT).json()
    assert d1["result"]["label"] == "VIOLATING" and d1["result"]["policy_version"] == "v2" and len(d1["history"]) == 2
    d2 = client.get("/v1/postings/d2", headers=MKT).json()
    assert d2["result"]["policy_version"] == "v1"
    assert client.get("/v1/labels", params={"policy_version": "v2"}, headers=ANALYST).json()["items"]
    assert [j["id"] for j in client.get("/v1/relabel", headers=ANALYST).json()] == [rid]


def test_rollback_relabel_restores_the_earlier_labels(client, worker, db):
    client.post("/v1/postings:batch", json={"postings": [posting("d1", TRIAL), posting("d3", FEE)]}, headers=MKT)
    worker.run_until_idle()
    v1_d1 = client.get("/v1/postings/d1", headers=ANALYST).json()["history"][0]
    client.post("/v1/policies", json={"parent_version": "v1", "yaml": v2_yaml()}, headers=ADMIN)
    governed_publish(client, worker, "v2")
    worker.run_until_idle()
    assert client.get("/v1/postings/d1", headers=MKT).json()["result"]["policy_sections"] == ["§6"]
    back = governed_publish(client, worker, "v1").json()
    worker.run_until_idle()
    status = client.get(f"/v1/relabel/{back['relabel_job_id']}", headers=ANALYST).json()
    assert (status["status"], status["done"], status["failed"]) == ("done", 2, 0)
    d1 = client.get("/v1/postings/d1", headers=ANALYST).json()
    assert (d1["result"]["label"], d1["result"]["policy_version"], d1["result"]["policy_sections"]) == ("ALLOWED", "v1", [])
    current = d1["history"][0]
    assert current["current"] and current["origin"] == f"reused:{v1_d1['label_id']}"
    epoch = db.conn().execute("SELECT publish_seq FROM policies WHERE version = 'v1'").fetchone()[0]
    assert db.conn().execute("SELECT policy_epoch FROM labels WHERE id = ?", (current["label_id"],)).fetchone()[0] == epoch
    d3 = client.get("/v1/postings/d3", headers=MKT).json()["result"]
    assert (d3["label"], d3["policy_version"]) == ("VIOLATING", "v1")


def test_manual_relabel_requires_published_version(client, worker):
    client.post("/v1/postings", json=posting("m1", PLAIN), headers=MKT)
    worker.run_until_idle()
    client.post("/v1/policies", json={"parent_version": "v1"}, headers=ADMIN)
    assert client.post("/v1/relabel", json={"policy_version": "v2", "since_days": 30, "scope": "all"}, headers=ADMIN).status_code == 409
    r = client.post("/v1/relabel", json={"policy_version": "v1", "since_days": 30, "scope": "all"}, headers=ADMIN)
    assert r.status_code == 202 and r.json()["status"] == "selecting"
    worker.run_until_idle()
    st = client.get(f"/v1/relabel/{r.json()['relabel_job_id']}", headers=ANALYST).json()
    assert st["status"] == "done" and st["selected"] == 1 and st["skipped"] == 1 and st["changed"] == 0
    assert client.post("/v1/relabel", json={"since_days": 3651}, headers=ADMIN).status_code == 422
    assert client.post("/v1/relabel", json={"scope": "all"}, headers=ANALYST).status_code == 403


def _window(db):
    put_label(db, "A", PLAIN, Label.ALLOWED, [])
    put_label(db, "B", FEE, Label.VIOLATING, ["§1"])
    put_label(db, "C", PAY, Label.ALLOWED, [], hints=["§4"])
    put_label(db, "D", TRIAL, Label.ALLOWED, [])
    put_label(db, "E", PLAIN + " About us: tbd.", Label.NEEDS_REVIEW, ["§5"])
    put_label(db, "F", PLAIN + " Old.", Label.ALLOWED, [], hints=["§4"], updated_at=iso_ago(40 * 86400))
    put_label(db, "G", CHAT, Label.ALLOWED, ["§4"])


def _select(db, version, scope="affected", since_days=30):
    c = db.conn()
    return relabel.select(c, policy_from_row(PolicyStore(c).row(version)), since_days, scope)


def test_relabel_selection_affected_vs_all(db):
    _window(db)
    add_draft(db, "v2", v2_yaml(change_section4=True))
    sel = _select(db, "v2")
    picked = {i["job_id"]: i["reason"] for i in sel.items}
    assert picked == {"B": "label", "C": "hint", "D": "hint_new", "E": "label", "G": "cited"}
    assert sel.scope == "affected" and sel.window_total == 6
    assert sel.by_version["v1"]["touched_sections"] == ["§4", "§6"]
    assert {i["job_id"] for i in _select(db, "v2", "all").items} == {"A", "B", "C", "D", "E", "G"}
    assert "F" in {i["job_id"] for i in _select(db, "v2", "all", since_days=60).items}


def test_global_changes_force_all(db):
    _window(db)
    add_draft(db, "v3", v2_yaml(extra_section=False, edge_case="Recruiters asking for a fee via chat are VIOLATING."))
    sel = _select(db, "v3")
    assert sel.scope == "all" and {i["reason"] for i in sel.items} == {"global_change"} and len(sel.items) == 6
    add_draft(db, "v4", v2_yaml(extra_section=False, drop="§3"))
    assert _select(db, "v4").scope == "all"


def test_new_publish_supersedes_running_relabel(client, worker, db):
    client.post("/v1/postings:batch", json={"postings": [posting(f"s{i}", FEE) for i in range(5)]}, headers=MKT)
    worker.run_until_idle()
    client.post("/v1/policies", json={"parent_version": "v1", "yaml": v2_yaml()}, headers=ADMIN)
    first = governed_publish(client, worker, "v2").json()
    worker.run_until_idle(max_jobs=2)
    assert client.get(f"/v1/relabel/{first['relabel_job_id']}", headers=ANALYST).json()["selected"] == 5
    client.post("/v1/policies", json={"parent_version": "v2", "yaml": v2_yaml(change_section4=True)}, headers=ADMIN)
    second = governed_publish(client, worker, "v3").json()
    assert second["superseded_relabels"] == [first["relabel_job_id"]]
    st = client.get(f"/v1/relabel/{first['relabel_job_id']}", headers=ANALYST).json()
    assert st["status"] == "superseded" and st["done"] == 2
    worker.run_until_idle()
    st = client.get(f"/v1/relabel/{second['relabel_job_id']}", headers=ANALYST).json()
    assert st["status"] == "done" and st["selected"] == 5
    versions = {r[0] for r in db.conn().execute("SELECT l.policy_version FROM postings p JOIN labels l ON l.id = p.current_label_id")}
    assert versions == {"v3"}
    cancelled = db.conn().execute("SELECT COUNT(*) FROM queue_jobs WHERE status = 'cancelled'").fetchone()[0]
    assert cancelled == 3


def test_dry_run_recent_and_dev_val(client, worker, monkeypatch):
    client.post("/v1/postings:batch", json={"postings": [posting("r1", TRIAL), posting("r2", PLAIN), posting("r3", FEE)]}, headers=MKT)
    worker.run_until_idle()
    client.post("/v1/policies", json={"parent_version": "v1", "yaml": v2_yaml()}, headers=ADMIN)
    r = client.post("/v1/policies/v2/dry-run", json={"sample": "recent", "limit": 10}, headers=ADMIN)
    assert r.status_code == 202
    run_id = r.json()["dry_run_id"]
    assert client.get(f"/v1/dry-runs/{run_id}", headers=ANALYST).json()["status"] == "running"
    worker.run_until_idle()
    out = client.get(f"/v1/dry-runs/{run_id}", headers=ANALYST).json()
    assert out["status"] == "done" and out["total"] == 3 and out["done"] == 3
    listed = client.get("/v1/dry-runs", params={"policy_version": "v2"}, headers=ANALYST)
    assert listed.status_code == 200, listed.text
    assert [(r["id"], r["sample"], r["limit"], r["status"]) for r in listed.json()] == [(run_id, "recent", 10, "done")]
    assert out["changed"] == [
        {"job_id": "r1", "title": "Job r1", "gold": None, "old_label": "ALLOWED", "new_label": "VIOLATING", "old_sections": [], "new_sections": ["§6"],
         "old_confidence": 0.8, "new_confidence": 0.9}
    ]
    assert out["metrics_old"]["by_label"]["VIOLATING"] == 1 and out["metrics_new"]["by_label"]["VIOLATING"] == 2
    assert client.get("/v1/policies/v2", headers=ANALYST).json()["status"] == "draft"
    assert client.get("/v1/postings/r1", headers=MKT).json()["result"]["label"] == "ALLOWED"
    item = client.get(f"/v1/dry-runs/{run_id}/items/r1", headers=ANALYST).json()
    assert [s["step"] for s in item["new"]["route_steps"]] == ["fake", "injection", "decision"]
    assert item["new"]["route_steps"][-1]["outcome"] == "VIOLATING" and item["old"]["route_steps"][-1]["outcome"] == "ALLOWED"

    import labeler.data

    monkeypatch.setattr(labeler.data, "load_split", lambda name: tiny_split())
    r = client.post("/v1/policies/v2/dry-run", json={"sample": "dev_val", "limit": 50}, headers=ADMIN)
    worker.run_until_idle()
    out = client.get(f"/v1/dry-runs/{r.json()['dry_run_id']}", headers=ANALYST).json()
    assert out["status"] == "done" and out["total"] == 6
    assert out["metrics_new"]["flagged"]["recall"] > out["metrics_old"]["flagged"]["recall"]
    assert "delta_f1_flagged" in out["comparison"] and out["comparison"]["transitions"] == {"ALLOWED->VIOLATING": 1}
    assert client.post("/v1/policies/v2/dry-run", json={"sample": "fixed_eval"}, headers=ADMIN).status_code == 422
    assert client.post("/v1/policies/v2/dry-run", json={"sample": "recent"}, headers=ANALYST).status_code == 403


def test_cli_publish_uses_the_same_transaction(db, settings, monkeypatch, capsys):
    import json

    from labeler.app import cli

    put_label(db, "k1", TRIAL, Label.ALLOWED, [])
    put_label(db, "k2", PLAIN, Label.ALLOWED, [])
    add_draft(db, "v2", v2_yaml())
    monkeypatch.setenv("LABELER_DATABASE_URL", settings.database_url)
    monkeypatch.setenv("LABELER_ENGINE", settings.engine)

    def run(*argv) -> dict:
        try:
            cli.main(list(argv))
        except SystemExit as exc:
            assert exc.code == 1, exc.code
        return json.loads(capsys.readouterr().out)

    with pytest.raises(SystemExit):
        cli.main(["publish", "v2"])
    capsys.readouterr()
    refused = run("publish", "v2", "--as", "pat")["detail"]
    assert refused["code"] == "dry_run_required" and [m["code"] for m in refused["missing"]] == ["dry_run"]
    dry = run("dry-run", "v2", "--as", "pat", "--wait")
    assert (dry["status"], dry["sample"], dry["population"], dry["item_errors"]["items_with_errors"]) == ("done", "relabel", 1, 0)
    gate = run("gate", "v2")
    assert gate["ready"] and gate["dry_run"]["dry_run_id"] == dry["dry_run_id"]
    out = run("publish", "v2", "--as", "pat")
    assert out["previous_version"] == "v1" and out["relabel_status"] == "selecting" and out["relabel_job_id"] is not None
    assert out["dry_run_id"] == dry["dry_run_id"]
    assert PolicyStore(db.conn()).active_row()["version"] == "v2"
