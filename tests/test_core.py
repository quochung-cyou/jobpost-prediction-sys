from __future__ import annotations

import json

import numpy as np
import pytest

from labeler import evaluate
from labeler.metrics import Confusion, binary_scores, summarize
from labeler.policy import diff, dump_policy, load_policy, parse_policy
from labeler.schemas import Label, LabelResult, Posting


@pytest.fixture(scope="module")
def v1():
    return load_policy("v1")


def test_policy_v1_matches_brief(v1):
    assert v1.section_ids == ["§1", "§2", "§3", "§4", "§5"]
    text = v1.render()
    assert "On its own, §5 yields\nNEEDS_REVIEW" not in text
    assert "On its own, §5 yields NEEDS_REVIEW, not VIOLATING, unless combined with another section." in text
    assert "Remote work alone is not a signal." in text
    assert "hints" not in text and "\\b" not in text


def test_render_is_deterministic(v1):
    assert v1.render() == load_policy("v1").render()
    assert v1.content_hash() == load_policy("v1").content_hash()


@pytest.mark.parametrize(
    ("applied", "expected"),
    [
        ([], Label.ALLOWED),
        (["§1"], Label.VIOLATING),
        (["§5"], Label.NEEDS_REVIEW),
        (["§5", "§4"], Label.VIOLATING),
        (["§9"], Label.ALLOWED),
    ],
)
def test_combination_rule(v1, applied, expected):
    assert v1.label_for_sections(applied) == expected


def test_bad_hint_regex_is_a_validation_error(v1):
    from pydantic import ValidationError

    data = v1.model_dump(mode="json")
    data["sections"][0]["hints"] = ["(unclosed"]
    with pytest.raises(ValidationError, match="not a valid regular expression"):
        v1.model_validate(data)


def test_field_hint_on_unknown_field_is_rejected(v1):
    from pydantic import ValidationError

    data = v1.model_dump(mode="json")
    data["sections"][4]["field_hints"] = [{"field": "company_profle", "empty": True}]
    with pytest.raises(ValidationError, match="unknown posting field"):
        v1.model_validate(data)


def test_diff_detects_added_and_changed(v1):
    data = v1.model_dump(mode="json")
    data["version"] = "v2"
    data["sections"][3]["text"] += " Extra clause."
    data["sections"].append({"id": "§6", "title": "New", "text": "New section.", "alone": "VIOLATING"})
    v2 = parse_policy(dump_policy(v1.model_validate(data)))
    d = diff(v1, v2)
    assert d.added == ["§6"] and d.changed == ["§4"] and not d.removed and not d.global_change


def test_metrics_hand_computed():
    gold = np.array([1, 1, 1, 1, 0, 0, 0, 0])
    pred = np.array(["VIOLATING", "NEEDS_REVIEW", "ALLOWED", "VIOLATING", "ALLOWED", "NEEDS_REVIEW", "VIOLATING", "ALLOWED"])
    flagged = binary_scores(gold, pred, "flagged")
    assert flagged["precision"] == pytest.approx(3 / 5) and flagged["recall"] == pytest.approx(3 / 4)
    strict = binary_scores(gold, pred, "strict")
    assert strict["precision"] == pytest.approx(2 / 3) and strict["recall"] == pytest.approx(2 / 4)
    c = Confusion.build(list(gold), list(pred))
    assert c.as_rows() == [["gold fraudulent", 2, 1, 1], ["gold legitimate", 1, 1, 2]]
    s = summarize(list(gold), list(pred), [0.001] * 8, [10.0] * 8)
    assert s["review_rate"] == pytest.approx(2 / 8) and s["cost_usd_per_1k"] == pytest.approx(1.0)


class _KeywordEngine:
    name = "keyword-test"

    def label(self, posting: Posting, policy):
        hit = "fee" in posting.description.lower()
        return LabelResult(
            job_id=posting.job_id,
            label=Label.VIOLATING if hit else Label.ALLOWED,
            policy_sections=["§1"] if hit else [],
            confidence=0.5,
            policy_version=policy.version,
            decided_by="keyword-test",
        )

    def describe(self):
        return {"name": self.name}


def build_keyword_engine():
    return _KeywordEngine()


def test_runner_end_to_end_and_resume(tmp_path, monkeypatch):
    monkeypatch.setattr(evaluate, "RUNS_DIR", tmp_path)
    run_dir = evaluate.run("tests.test_core:build_keyword_engine", {}, "dev_val", "kw", "v1", 2, 20, None)
    rows = evaluate.read_predictions(run_dir)
    assert len(rows) == 20 and all("gold" in r for r in rows)
    metrics = json.loads((run_dir / "metrics.json").read_text())
    assert metrics["n"] == 20 and not metrics["complete"]
    first = json.loads((run_dir / "run.json").read_text())
    monkeypatch.setattr(evaluate, "git_sha", lambda: "later-sha")
    evaluate.run("tests.test_core:build_keyword_engine", {}, "dev_val", "kw", "v1", 3, 20, None)
    assert len(evaluate.read_predictions(run_dir)) == 20
    meta = json.loads((run_dir / "run.json").read_text())
    assert meta["git_sha"] == first["git_sha"] and meta["started_at"] == first["started_at"]
    assert [(s["git_sha"], s["concurrency"], s["items_done_before"]) for s in meta["sessions"]] == [
        (first["git_sha"], 2, 0),
        ("later-sha", 3, 20),
    ]
    with pytest.raises(SystemExit):
        evaluate.run("tests.test_core:build_keyword_engine", {}, "fixed_eval", "kw", "v1", 2, 5, None)


def test_item_errors_are_counted_and_flagged_in_the_summary():
    rows = [
        {"errors": ["tier2: request rejected: m: HTTP 400: grammar too large", "tier2: request rejected: m: HTTP 400: x"]},
        {"errors": ["tier1 unavailable: timeout"]},
        {"errors": []},
        {},
    ]
    tally = evaluate.error_tally(rows)
    assert tally == {"items_with_errors": 2, "by_kind": {"tier2: request rejected": 1, "tier1 unavailable": 1}}
    m = summarize([1, 0], ["NEEDS_REVIEW", "ALLOWED"], [0.0, 0.0], [1.0, 1.0]) | {"complete": True, "decided_by": {}, "errors": tally}
    meta = {"run_name": "r", "split": "dev_val", "engine_spec": "e", "engine_kwargs": {}, "policy_version": "v1", "policy_hash": "h", "git_sha": "g"}
    assert "WARNING: 2 of 2 items carry errors**: tier2: request rejected (1)" in evaluate.render_summary(meta, m)
    assert "WARNING" not in evaluate.render_summary(meta, m | {"errors": evaluate.error_tally([{}])})


def test_a_run_directory_has_one_writer():
    held = evaluate._lock_run("dev_val", "lock-test")
    try:
        with pytest.raises(SystemExit, match="another process is writing"):
            evaluate._lock_run("dev_val", "lock-test")
    finally:
        held.close()
    evaluate._lock_run("dev_val", "lock-test").close()


class _BrokenEngine(_KeywordEngine):
    name = "broken-test"

    def label(self, posting: Posting, policy):
        raise RuntimeError("model endpoint down")


def build_broken_engine():
    return _BrokenEngine()


def test_fixed_eval_look_is_logged_before_labeling(tmp_path, monkeypatch):
    monkeypatch.setattr(evaluate, "RUNS_DIR", tmp_path)
    with pytest.raises(SystemExit):
        evaluate.run("tests.test_core:build_broken_engine", {}, "fixed_eval", "look", "v1", 1, 2, "ledger test")
    rows = [r for r in (tmp_path / "fixed_eval" / "LEDGER.md").read_text().splitlines() if "| look |" in r]
    assert len(rows) == 1 and rows[0].endswith("| ledger test |")
    evaluate.run("tests.test_core:build_keyword_engine", {}, "fixed_eval", "look2", "v1", 1, 2, "ledger test")
    evaluate.run("tests.test_core:build_keyword_engine", {}, "fixed_eval", "look2", "v1", 1, 2, "ledger test")
    rows = [r for r in (tmp_path / "fixed_eval" / "LEDGER.md").read_text().splitlines() if "| look2 |" in r]
    assert [r.endswith("| ledger test (resumed) |") for r in rows] == [False, True]
