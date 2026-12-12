from __future__ import annotations

import json
import re
from typing import Any

import pytest

from labeler import REPO_ROOT
from labeler.policy import load_policy
from tests.ui.mockdata import CASES_FILE, MOCK_DIR
from tests.ui.shoot import CURATED_DIR, settle

SERVER_TS = REPO_ROOT / "web" / "src" / "lib" / "mock" / "server.ts"
API = "const { api } = window.__docket;"


def load(name: str) -> Any:
    return json.loads((MOCK_DIR / f"{name}.json").read_text())


def js(page: Any, body: str, arg: Any = None) -> Any:
    return page.evaluate(f"async (arg) => {{ {API} {body} }}", arg)


def api_error(page: Any, call: str, arg: Any = None) -> dict:
    return js(page, f"try {{ await {call}; return null }} catch (e) {{ return {{ status: e.status, detail: e.detail }} }}", arg)


def test_the_mock_server_finds_every_file_in_both_data_sets():
    files = json.loads("[" + re.search(r"const FILES = \[([^\]]*)\]", SERVER_TS.read_text()).group(1) + "]")
    assert "meta" in files
    for folder in (MOCK_DIR, CURATED_DIR):
        missing = [f for f in files if not (folder / f"{f}.json").is_file()]
        assert not missing, (folder, missing)


def test_the_demo_data_is_a_recording():
    meta = load("meta")
    assert meta["kind"] == "recorded" and meta["tool"] == "python -m tests.ui.capture"
    assert re.fullmatch(r"[0-9a-f]{40}", meta["commit"]), "the commit the stack's image was built from"
    assert "LABELER_LLM_MODE=replay" in meta["source"]
    assert meta["counts"]["labels"] == len(load("labels")["items"]) == len(load("postings"))
    import yaml

    spec = yaml.safe_load(CASES_FILE.read_text())
    synthetic = {str(c["job_id"]) for c in spec["cases"] if c.get("posting")}
    assert not synthetic & set(load("postings"))
    assert load("relabel") == {} and meta["counts"]["relabels"] == 0


def test_the_demo_policies_are_the_repository_s():
    versions = load("policy_versions")
    assert set(versions) == {"v1", "v2"}
    for v, p in versions.items():
        repo = load_policy(v)
        assert p["content_hash"] == repo.content_hash(), v
        assert [(s["id"], s["title"], s["text"]) for s in p["sections"]] == [(s.id, s.title, s.text) for s in repo.sections], v
    assert {s["version"]: s["status"] for s in load("policies")} == {"v1": "published", "v2": "draft"}
    assert set(load("policy_diffs")["v2"]["added"]) == {"§6"}


def test_every_label_row_has_its_case():
    rows, postings = load("labels")["items"], load("postings")
    assert [r["job_id"] for r in rows] == load("api_answers")["orders"]["newest"]
    for r in rows:
        p = postings[r["job_id"]]
        assert (p["result"]["label_id"], p["result"]["label"]) == (r["label_id"], r["label"]), r["job_id"]
        assert p["result"]["content_hash"] == p["content_hash"], r["job_id"]


def test_the_injection_case_is_the_red_team_variant_the_capture_sent():
    from tests.ui.live import attacks

    meta, postings = load("meta"), load("postings")
    sent = [m for a in meta["added"] for m in re.findall(r"--attack (\d+:\w+)", a)]
    assert len(sent) == 1, meta["added"]
    job_id = sent[0].split(":")[0]
    flagged = sorted(j for j, p in postings.items() if p["result"]["injection_flags"])
    assert flagged == meta["counts"]["injection"] == [job_id]
    case = postings[job_id]
    assert case["posting"] == attacks(sent)[0] | {"job_id": job_id}, "the text is the variant, as sent"
    assert [h["current"] for h in case["history"]] == [True, False]
    assert case["history"][1]["content_hash"] != case["content_hash"]


def test_no_review_the_capture_did_not_declare():
    meta, postings = load("meta"), load("postings")
    reviews = sum(len(p["reviews"]) for p in postings.values())
    assert reviews == meta["reviews"]
    if reviews:
        assert any("review" in a for a in meta["added"]), "reviews must say who made them"
    else:
        assert {r["review_status"] for r in load("labels")["items"]} == {"unreviewed"}


def test_each_recorded_dry_run_is_whole():
    data = load("dry_runs")
    assert data["runs"], "the demo has the seed's dry run of v2"
    for run in data["runs"]:
        assert run["status"] == "done" and run["failed"] == 0 and run["changed_total"] == len(run["changed"]), run["id"]
        assert set(data["items"][str(run["id"])]) == {c["job_id"] for c in run["changed"]}, "every changed posting opens"


def test_the_mock_counts_facets_as_the_api_did(page: Any) -> None:
    page.goto_hash("#/queue")
    for f in load("api_answers")["facets"]:
        assert js(page, "return api.facets(arg);", {**f["query"], "facets": "label,section"}) == f["answer"], f["query"]


ORDER = """let out = [], cursor;
do { const p = await api.labels({ sort: arg, limit: 200, cursor }); out.push(...p.items.map((r) => r.job_id)); cursor = p.next_cursor }
while (cursor);
return out;"""


def test_the_mock_sorts_as_the_api_did(page: Any) -> None:
    page.goto_hash("#/queue")
    for sort, ids in load("api_answers")["orders"].items():
        assert js(page, ORDER, sort) == ids, sort


def test_the_mock_lists_dry_runs_and_gates_as_the_api_did(page: Any) -> None:
    page.goto_hash("#/policies")
    answers = load("api_answers")
    assert js(page, "return api.listDryRuns();") == answers["dry_runs"]
    for version, want in answers["gates"].items():
        got = js(page, "return api.policyGate(arg);", version)
        if want["dry_run"]:
            assert got["dry_run"].pop("created_by") is None
            want = want | {"dry_run": {k: v for k, v in want["dry_run"].items() if k != "created_by"}}
        assert got == want, version


def test_the_mock_serves_the_recorded_stats_health_and_drift(page: Any) -> None:
    page.goto_hash("#/health")
    assert js(page, "return api.stats();") == load("stats")
    assert js(page, "return api.healthDetails();") == load("health")
    assert js(page, "return api.health();") == {"status": load("health")["status"], "reason": load("health")["reason"]}
    assert js(page, "return api.drift();") == load("drift")


def test_a_dry_run_of_v2_answers_with_the_recorded_run(page: Any) -> None:
    run = load("dry_runs")["runs"][0]
    page.goto_hash("#/policies/v2/dryrun")
    page.wait_for_selector(f"[data-slot=dry-run][data-status=done] >> text=Dry run #{run['id']}")
    page.get_by_role("button", name="Run the dry run").click()
    toast = page.locator("[data-sonner-toast]")
    toast.wait_for()
    assert f"dry run #{run['id']}, recorded on the running stack" in toast.inner_text()
    assert f"on its own sample ({run['sample']}, {run['total']} postings" in toast.inner_text(), "not the form's sample"
    assert js(page, "return api.getDryRun(arg);", run["id"]) == run
    assert page.locator("[data-tab=dryrun] [data-slot=changed]").count() == 1
    job_id = run["changed"][0]["job_id"]
    item = load("dry_runs")["items"][str(run["id"])][job_id]
    assert js(page, "return api.dryRunItem(arg[0], arg[1]);", [run["id"], job_id]) == item
    assert js(page, "return (await api.listDryRuns('v2')).length;") == 1, "no new run was made up"


def test_a_dry_run_of_any_other_content_is_refused(page: Any) -> None:
    page.goto_hash("#/policies")
    js(page, """const p = await api.policy('v2');
      await api.updatePolicy('v2', { yaml: p.yaml.replace(/(title: Work-from-home task bait)/, '$1 (edited)') });""")
    for version in ("v2", None):
        if version is None:
            version = js(page, "return (await api.createPolicy({ parent_version: 'v1' })).version;")
        e = api_error(page, "api.dryRun(arg, { sample: 'dev_val', limit: 200, baseline: 'rerun' })", version)
        assert e["status"] == 409 and e["detail"]["code"] == "offline_no_engine", (version, e)
        assert "no engine" in e["detail"]["message"] and "#1 of v2" in e["detail"]["message"]
        gate = js(page, "return api.policyGate(arg);", version)
        assert not gate["ready"] and gate["missing"][0]["code"] == "dry_run"
    page.goto_hash("#/policies/v2/dryrun")
    page.get_by_role("button", name="Run the dry run").click()
    alert = page.locator("form[aria-label='Start a dry run'] [role=alert]")
    alert.wait_for()
    assert "cannot run a dry run of v2" in alert.inner_text()


def test_publishing_v2_relabels_the_api_s_selection_with_the_recorded_changes(page: Any) -> None:
    run = load("dry_runs")["runs"][0]
    page.goto_hash("#/policies")
    out = js(page, "return api.publish('v2', { relabel: { since_days: 30, scope: 'affected' } });")
    assert out["previous_version"] == "v1" and out["relabel_job_id"]
    for _ in range(80):
        status = js(page, "return api.getRelabel(arg);", out["relabel_job_id"])
        if status["status"] == "done":
            break
        page.wait_for_timeout(250)
    assert status["status"] == "done", status
    assert status["selected"] == run["population"] == run["total"]
    assert status["changed"] == len(run["changed"]), "every recorded change of the dry run, nothing else"
    recorded = {c["job_id"]: (c["old_label"], c["new_label"]) for c in run["changed"]}
    assert all(recorded[c["job_id"]] == (c["old_label"], c["new_label"]) for c in status["sample_changes"])


def test_the_header_and_the_health_page_say_where_the_data_comes_from(page: Any) -> None:
    meta = load("meta")
    page.goto_hash("#/health")
    badge = page.locator("[data-slot=mode-badge]")
    assert badge.inner_text().strip() == "Recorded data"
    title = badge.get_attribute("title")
    assert "Recorded from the running stack in replay mode" in title and meta["captured_at"][:10] in title
    assert "no analyst reviews" in title if not meta["reviews"] else "made by the capture script" in title
    head = page.locator("[data-screen=health] header").first.inner_text()
    assert "Recorded from the running stack" in head
    added = page.locator("[data-slot=sample-added] li").all_inner_texts()
    assert added == meta["added"]
    settle(page)
    workers = page.locator("[data-screen=health]").inner_text()
    assert all(w["worker_id"] in workers or w["engine"] in workers for w in load("health")["workers"])


@pytest.mark.curated
def test_the_curated_fixtures_say_what_they_are(page: Any) -> None:
    page.goto_hash("#/health")
    badge = page.locator("[data-slot=mode-badge]")
    assert badge.inner_text().strip() == "Sample data"
    assert "Curated test data" in badge.get_attribute("title")
