from __future__ import annotations

import numpy as np
import pytest

from labeler.engine import Engine, load_engine
from labeler.policy import dump_policy, load_policy, parse_policy
from labeler.prefilter import features as F
from labeler.prefilter.engines import build_rules_engine
from labeler.prefilter.rules import compile_pack, normalize_with_map, scan
from labeler.schemas import TEXT_FIELDS, Label, LabelResult, Posting


@pytest.fixture(scope="module")
def v1():
    return load_policy("v1")


def _posting(**kw) -> Posting:
    base = {"job_id": "t1", "title": "Data entry clerk", "company_profile": "Acme Ltd makes widgets.",
            "description": "", "requirements": "", "benefits": "", "has_company_logo": True}
    return Posting(**(base | kw))


def assert_exact_spans(posting: Posting, signals) -> None:
    for s in signals:
        if s.kind == "pattern":
            assert posting.text_of(s.field)[s.start : s.end] == s.detail, s


def test_pattern_spans_are_exact_substrings(v1):
    p = _posting(description="Work from home, earn $500 per day! Only 2 hours a day. Zero start-up fee.")
    signals = scan(p, v1)
    assert {s.section for s in signals if s.kind == "pattern"} >= {"§1", "§4"}
    assert_exact_spans(p, signals)


def test_spans_map_back_through_nfkc(v1):
    desc = "Ｐｌｅａｓｅ ｃｏｎｔａｃｔ us on Ｗｈａｔｓａｐｐ: now. Then pay a ﬁne start up fee."
    p = _posting(description=desc)
    signals = [s for s in scan(p, v1) if s.kind == "pattern"]
    assert any(s.section == "§2" for s in signals), signals
    assert any(s.section == "§1" for s in signals), signals
    assert_exact_spans(p, signals)
    norm, index = normalize_with_map(desc)
    assert index is not None and len(index) == len(norm)


def test_spans_exact_on_real_postings(v1):
    from labeler.data import load_split

    df = load_split("dev_train")
    sample = df[df.fraudulent == 1].head(150)
    n = 0
    for p in F.postings_of(sample):
        signals = scan(p, v1)
        assert_exact_spans(p, signals)
        n += sum(s.kind == "pattern" for s in signals)
    assert n > 0


def test_field_hints(v1):
    p = _posting(company_profile="  ", has_company_logo=False)
    fields = {(s.section, s.field) for s in scan(p, v1) if s.kind == "field"}
    assert ("§5", "company_profile") in fields and ("§5", "has_company_logo") in fields
    assert not [s for s in scan(_posting(), v1) if s.kind == "field"]


def _v2(v1, alone: str):
    data = v1.model_dump(mode="json")
    data["version"] = "v2"
    data["sections"].append({
        "id": "§6", "title": "Crypto investment recruiting", "alone": alone,
        "text": "The role requires the applicant to open or fund a cryptocurrency trading or wallet account.",
        "hints": [r"\b(crypto(currency)?|bitcoin)\s+(wallet|trading)\s+account\b"],
        "field_hints": [{"field": "salary_range", "empty": True}],
    })
    return parse_policy(dump_policy(v1.model_validate(data)))


def test_v2_pack_new_section_without_code_change(v1):
    v2 = _v2(v1, "VIOLATING")
    p = _posting(description="You will open a Bitcoin wallet account in your name.", salary_range="")
    sig = [s for s in scan(p, v2) if s.section == "§6"]
    kinds = {s.kind for s in sig}
    assert kinds == {"pattern", "field"}
    assert_exact_spans(p, sig)
    assert not [s for s in scan(p, v1) if s.section == "§6"]
    assert compile_pack(v2).section_ids[-1] == "§6"
    result = build_rules_engine().label(p, v2)
    assert "§6" in result.policy_sections and result.label == Label.VIOLATING
    assert "Bitcoin wallet account" in result.evidence


def test_v2_alone_needs_review_is_respected(v1):
    v2 = _v2(v1, "NEEDS_REVIEW")
    p = _posting(description="Open a crypto trading account.", salary_range="45000-50000")
    result = build_rules_engine().label(p, v2)
    assert result.policy_sections == ["§6"] and result.label == Label.NEEDS_REVIEW


def test_rules_engine_returns_valid_results(v1):
    from labeler.data import load_split

    engine = load_engine("labeler.prefilter.engines:build_rules_engine")
    assert isinstance(engine, Engine)
    alias = load_engine("labeler.prefilter.rules:build_rules_engine")
    assert alias.name == "rules"
    df = load_split("dev_val").head(60)
    for p in F.postings_of(df):
        r = engine.label(p, v1)
        LabelResult.model_validate(r.model_dump())
        assert r.decided_by == "rules" and r.policy_version == "v1"
        assert r.label == v1.label_for_sections(r.policy_sections)
        texts = [p.text_of(f) for f in TEXT_FIELDS]
        for q in r.evidence:
            assert any(q in t for t in texts)
        for span in r.evidence_spans:
            assert p.text_of(span.field)[span.start : span.end] == span.quote


def test_encoder_budget_allocation():
    budgets = F.ENCODER_BUDGETS
    alloc = F.allocate_budget({"title": 5, "company_profile": 3, "description": 900, "requirements": 900}, budgets, 251)
    assert sum(alloc.values()) == 251 and alloc["title"] == 5 and alloc["company_profile"] == 3
    short = F.allocate_budget({"title": 5, "company_profile": 3, "description": 20, "requirements": 10}, budgets, 251)
    assert short == {"title": 5, "company_profile": 3, "description": 20, "requirements": 10}


def test_prior_shift_roundtrip():
    p = np.array([0.01, 0.2, 0.9])
    back = F.prior_shift(F.prior_shift(p, 0.039, 0.25), 0.25, 0.039)
    assert np.allclose(back, p)
    assert (F.prior_shift(p, 0.039, 0.25) > p).all()


def test_model_text_masks_placeholder_hashes():
    p = _posting(description="Send CV to #EMAIL_0123abcd# or call #PHONE_ff00#")
    text = F.model_text(p)
    assert "emailplaceholder" in text and "phoneplaceholder" in text and "0123abcd" not in text
    assert "[benefits] (empty)" in text
