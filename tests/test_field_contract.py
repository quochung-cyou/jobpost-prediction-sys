from __future__ import annotations

import datetime as dt
import json

import numpy as np
import pandas as pd
import pytest

from labeler import REPO_ROOT
from labeler.agent import prompt
from labeler.agent.verify import verify_absent
from labeler.policy import FieldHint, load_policy
from labeler.prefilter import features as F
from labeler.prefilter.rules import compile_pack, field_hint_fires
from labeler.schemas import Posting
from labeler.sources import (
    DATASET_CONTRACTS_ENV,
    UnknownSource,
    apply_contract,
    contract,
    contract_of_stored,
    not_provided,
    posting_from_row,
)

MODELS_BUILT = (REPO_ROOT / "models" / "MANIFEST.json").exists()
ATS = {"job_id": "ats-1", "title": "Senior Backend Engineer", "location": "US, CA, San Francisco", "department": "Platform",
       "employment_type": "Full-time", "description": "Acme builds payment software for clinics. You will own our billing "
       "service in Go and Postgres. We offer equity, health cover and a learning budget."}


@pytest.fixture(scope="module")
def v1():
    return load_policy("v1")


def _ats() -> Posting:
    return apply_contract(Posting(**ATS), "ats")


def test_contract_nulls_what_the_source_lacks_and_nothing_else():
    p = _ats()
    assert p.has_company_logo is None and p.company_profile is None and p.industry is None
    assert not_provided(p) == ["company_profile", "requirements", "benefits", "required_experience", "required_education",
                               "industry", "function", "has_company_logo", "has_questions"]
    assert p.salary_range == "" and p.telecommuting is False
    q = apply_contract(Posting(**ATS | {"salary_range": None, "telecommuting": None}), "ats")
    assert q.salary_range == "" and q.telecommuting is False
    r = apply_contract(Posting(**ATS | {"company_profile": "Acme Inc.", "has_company_logo": True, "benefits": "  "}), "ats")
    assert r.company_profile == "Acme Inc." and r.has_company_logo is True and r.benefits is None
    with pytest.raises(UnknownSource):
        contract("careers-page")
    assert contract_of_stored("seed").name == "api" and contract_of_stored("ats").name == "ats" and contract_of_stored(None).name == "api"


def test_default_contract_is_byte_identical_to_before_nulls():
    from labeler.app.repositories import content_hash

    raw = {"job_id": "j1", "title": "Clerk", "company_profile": "", "description": "Type invoices.", "requirements": "",
           "benefits": "", "location": "US, NY, New York", "department": "", "salary_range": "", "employment_type": "",
           "required_experience": "", "required_education": "", "industry": "", "function": "", "telecommuting": False,
           "has_company_logo": False, "has_questions": False}
    p = Posting(**raw)
    assert apply_contract(p, "api") is p and apply_contract(p, None) is p and not_provided(p) == []
    assert p.model_dump_json() == json.dumps(raw, separators=(",", ":"))
    import hashlib

    want = hashlib.sha256(json.dumps(raw, sort_keys=True, ensure_ascii=False).encode()).hexdigest()[:16]
    assert content_hash(p) == want
    meta = ["location: US, NY, New York", *(f"{f}: [empty]" for f in ("department", "salary_range", "employment_type",
            "required_experience", "required_education", "industry", "function")), "telecommuting: no", "has_company_logo: no",
            "has_questions: no"]
    texts = ["<title-t>\nClerk\n</title-t>", "<company_profile-t>[empty]</company_profile-t>",
             "<description-t>\nType invoices.\n</description-t>", "<requirements-t>[empty]</requirements-t>",
             "<benefits-t>[empty]</benefits-t>"]
    assert prompt.render_posting(p, "t") == "\n".join(["<posting-t>", "<meta-t>", *meta, "</meta-t>", *texts, "</posting-t>"])
    from labeler.data import load_split, to_postings

    df = load_split("dev_val").head(20)
    for got, row in zip(to_postings(df), df.to_dict("records"), strict=True):
        assert got.model_dump() == {k: row[k] for k in got.model_dump()}


def test_prompt_says_not_provided_apart_from_empty():
    text = prompt.render_posting(_ats(), "t")
    assert "has_company_logo: [not provided by this source]" in text and "industry: [not provided by this source]" in text
    assert "<company_profile-t>[not provided by this source]</company_profile-t>" in text
    assert "salary_range: [empty]" in text and "telecommuting: no" in text


def test_ats_posting_without_has_company_logo_the_field_hint_does_not_fire(v1):
    logo = FieldHint(field="has_company_logo", equals=False)
    profile = FieldHint(field="company_profile", empty=True)
    ats = _ats()
    assert field_hint_fires(ats, logo)[0] is False and field_hint_fires(ats, profile)[0] is False
    same_on_the_form = Posting(**ATS)
    assert field_hint_fires(same_on_the_form, logo)[0] is True and field_hint_fires(same_on_the_form, profile)[0] is True
    field_signals = [s for s in compile_pack(v1).scan(ats) if s.kind == "field"]
    assert field_signals == []
    assert {s.field for s in compile_pack(v1).scan(same_on_the_form) if s.kind == "field"} == {"has_company_logo", "company_profile"}
    assert not verify_absent(ats, "company_logo") and not verify_absent(ats, "company_profile")
    assert verify_absent(same_on_the_form, "company_logo") and verify_absent(same_on_the_form, "company_profile")
    from labeler.app.relabel import hint_sections

    assert hint_sections(v1, {"§5"}, ats) == set() and hint_sections(v1, {"§5"}, same_on_the_form) == {"§5"}


@pytest.mark.skipif(not MODELS_BUILT, reason="models/ not built")
def test_ats_posting_through_the_served_tier0_prefilter(v1):
    from labeler.prefilter.ensemble import TierZeroPrefilter

    pre = TierZeroPrefilter(encoder="off")
    out = pre.assess(_ats(), v1)
    assert [s for s in out.signals if s.kind == "field"] == []
    form = pre.assess(Posting(**ATS), v1)
    assert {s.field for s in form.signals if s.kind == "field"} == {"has_company_logo", "company_profile"}
    assert out.model_scores["tabular"] < form.model_scores["tabular"]
    assert out.risk < form.risk


def test_text_views_leave_out_what_the_source_lacks():
    ats = _ats()
    text = F.model_text(ats)
    assert "[company_profile]" not in text and "[requirements]" not in text and "[title] Senior Backend Engineer" in text
    assert "[company_profile] (empty)" in F.model_text(Posting(**ATS))
    assert [f for f, _ in F.encoder_field_texts(ats)] == ["title", "description"]
    assert [f for f, _ in F.encoder_field_texts(Posting(**ATS))] == list(F.ENCODER_FIELDS)


def test_encoder_ids_skip_missing_fields():
    class Tok:
        def token_to_id(self, t):
            return {"[CLS]": 1, "[SEP]": 2}[t]

        def encode(self, text, add_special_tokens=False):
            return type("E", (), {"ids": [10 + len(w) for w in text.split()]})()

    ids = F.encoder_ids(_ats(), Tok(), 64)
    assert ids[0] == 1 and ids.count(2) == 2 and len(ids) <= 64
    assert F.encoder_ids(Posting(**ATS), Tok(), 64).count(2) == 4


def test_engineered_from_parts_matches_the_joined_text():
    from labeler.data import load_split

    for p in F.postings_of(load_split("dev_val")):
        assert F.engineered(p, F.text_parts(p)) == F.engineered(p), p.job_id


@pytest.mark.skipif(not MODELS_BUILT, reason="models/ not built")
def test_tabular_integrates_not_provided_fields_over_a_fixed_background():
    from labeler.prefilter.tabular import BACKGROUND_SIZE, TabularModel, background_postings

    tab = TabularModel()
    posts, _, _ = tab.background()
    assert len(posts) == BACKGROUND_SIZE and posts == background_postings(BACKGROUND_SIZE)
    assert [p.job_id for p in background_postings(8)] == [p.job_id for p in posts[:8]]
    ats = _ats()
    rows = tab.hybrid_rows(ats)
    assert len(rows) == BACKGROUND_SIZE
    assert {r["description_len_log"] for r in rows} == {F.engineered(ats)["description_len_log"]}
    assert {r["title_words"] for r in rows} == {F.engineered(ats)["title_words"]}
    assert len({(r["has_company_logo"], r["company_profile_empty"], r["industry"]) for r in rows}) > 1
    tf = np.array([0.02])
    a, b = tab.meta["platt"]
    x = tab._matrix(rows, np.full(len(rows), F.logit(tf)[0]))
    want = float(np.mean(F.sigmoid(a * tab.booster.predict(x, raw_score=True, num_iteration=tab.meta["n_iter"]) + b)))
    assert tab.proba([ats], tf)[0] == pytest.approx(want, abs=1e-12)
    full = Posting(**ATS)
    both = tab.proba([full, ats], np.array([0.02, 0.02]))
    assert both[0] == tab.proba([full], np.array([0.02]))[0] and both[1] == pytest.approx(want, abs=1e-12)


def _same(a, b) -> bool:
    return a == b or (isinstance(a, float) and isinstance(b, float) and np.isnan(a) and np.isnan(b))


def test_feature_fields_cover_what_each_feature_reads():
    from labeler.data import load_split
    from labeler.sources import FIELDS

    posts = F.postings_of(load_split("dev_val"))[:80]

    def feats(p):
        return F.engineered(p) | F.categoricals(p)

    assert set(feats(posts[0])) == set(F.FEATURE_FIELDS)
    for p, q in zip(posts[::2], posts[1::2], strict=True):
        base = feats(p)
        for f in FIELDS:
            got = feats(p.model_copy(update={f: getattr(q, f)}))
            moved = {k for k in base if not _same(base[k], got[k])}
            assert all(f in F.FEATURE_FIELDS[k] for k in moved), (f, moved)


@pytest.mark.skipif(not MODELS_BUILT, reason="models/ not built")
def test_hybrid_matrix_matches_the_hybrid_rows():
    from labeler.data import load_split
    from labeler.prefilter.tabular import TabularModel

    tab = TabularModel(background_size=24)
    assert tab._plan is not None
    omissions = [contract("ats").omits, contract("text_only").omits, {"company_profile"}, {"location", "has_company_logo"},
                 {"description", "requirements"}]
    for p in F.postings_of(load_split("dev_val"))[:40]:
        for omit in omissions:
            h = p.model_copy(update=dict.fromkeys(omit))
            want = tab._matrix(tab.hybrid_rows(h), np.full(24, 0.37))
            assert np.array_equal(tab.hybrid_matrix(h, None, 0.37), want, equal_nan=True), (p.job_id, sorted(omit))


def test_dataset_rows_get_their_source_contract_and_the_switch_restores_the_old_reading(monkeypatch):
    row = {"job_id": "ats9-00001", "title": "Engineer", "description": "Build things.", "company_profile": "",
           "has_company_logo": False, "telecommuting": True, "source": "ats9", "group": "acme"}
    p = posting_from_row(row)
    assert p.company_profile is None and p.has_company_logo is None and p.telecommuting is True
    scam = posting_from_row({"job_id": "techscams-0001", "description": "Pay for the laptop first.", "title": "",
                             "location": "", "source": "techscams"})
    assert scam.title is None and scam.location is None and scam.description == "Pay for the laptop first."
    assert posting_from_row({k: v for k, v in row.items() if k != "source"}).company_profile == ""
    from labeler.data import to_postings

    df = pd.DataFrame([row])
    assert to_postings(df)[0].has_company_logo is None and F.postings_of(df)[0].has_company_logo is None
    monkeypatch.setenv(DATASET_CONTRACTS_ENV, "off")
    assert posting_from_row(row).company_profile == "" and posting_from_row(row).has_company_logo is False


NOW = dt.datetime(2026, 12, 9, 12, 0, tzinfo=dt.UTC)


def _posting(db, posting: Posting, source: str) -> str:
    from labeler.app.repositories import PostingRepo

    with db.write() as c:
        row, _ = PostingRepo(c).upsert(posting, source=source)
    return row["content_hash"]


def _labels(db, job_id: str, content_hash: str, at: dt.datetime, n: int = 1, violating: int = 0) -> None:
    from labeler.app.repositories import LabelRepo
    from labeler.schemas import Label, LabelResult

    with db.write() as c:
        repo = LabelRepo(c)
        engine = repo.ensure_engine({"name": "field-contract-test"})
        for i in range(n):
            label = Label.VIOLATING if i < violating else Label.ALLOWED
            result = LabelResult(job_id=job_id, label=label, confidence=0.8, policy_version="v1", risk_score=0.01,
                                 decided_by="tier1:haiku")
            repo.insert(result, content_hash=content_hash, policy_hash="h", policy_epoch=1, engine_hash=engine, origin="live",
                        labeled_at=(at + dt.timedelta(seconds=i)).isoformat(timespec="milliseconds").replace("+00:00", "Z"))


def test_drift_counts_not_provided_apart_from_empty_and_filters_by_source(db):
    from labeler.app import drift

    for i in range(4):
        api = Posting(**ATS | {"job_id": f"api-{i}", "company_profile": "Acme" if i else ""})
        _labels(db, api.job_id, _posting(db, api, "api"), NOW - dt.timedelta(hours=2))
        ats = apply_contract(Posting(**ATS | {"job_id": f"ats-{i}"}), "ats")
        _labels(db, ats.job_id, _posting(db, ats, "ats"), NOW - dt.timedelta(hours=2))
    out = drift.drift(db.conn(), window_days=1, baseline_days=28, now=NOW)
    assert out["missingness"]["company_profile"]["window"] == 0.125
    assert out["not_provided"]["company_profile"]["window"] == 0.5 and out["not_provided"]["has_company_logo"]["window"] == 0.5
    assert out["missingness"]["no_company_logo"]["window"] == 0.5
    ats = drift.drift(db.conn(), window_days=1, baseline_days=28, now=NOW, source="ats")
    assert ats["source"] == "ats" and ats["window"]["labels"] == 4
    assert ats["missingness"]["company_profile"]["window"] == 0.0 and ats["not_provided"]["company_profile"]["window"] == 1.0
    api = drift.drift(db.conn(), window_days=1, baseline_days=28, now=NOW, source="api")
    assert api["not_provided"]["has_company_logo"]["window"] == 0.0 and api["missingness"]["company_profile"]["window"] == 0.25


def test_a_text_only_posting_without_a_title_is_stored_labeled_and_shown_as_a_precedent(client, worker, db):
    from labeler.agent.precedents import PrecedentIndex
    from labeler.agent.tier2 import render_precedents
    from tests.test_app_support import MKT, posting

    r = client.post("/v1/postings", json=posting("txt-1", "Earn money fast from home, pay the starter fee first.", title="", company_profile=None,
                                                  source="text_only"), headers=MKT)
    assert r.status_code == 202, r.text
    worker.run_until_idle()
    row = db.conn().execute("SELECT title, content, status FROM postings WHERE job_id = 'txt-1'").fetchone()
    assert row["title"] == "" and json.loads(row["content"])["title"] is None and row["status"] == "labeled"
    p = Posting.model_validate_json(row["content"])
    other = Posting(job_id="txt-2", title="Clerk", description="Records clerk, work from home, weekly pay.")
    hits = PrecedentIndex([p, other], {"txt-1": 1, "txt-2": 0}, min_df=1, max_df=1.0).search("earn money from home fee", k=2)
    assert [h["job_id"] for h in hits] == ["txt-1", "txt-2"] and hits[0]["title"] == ""
    assert hits[0]["company_profile_empty"] is None and hits[1]["company_profile_empty"] is True
    shown = render_precedents(hits, "t").splitlines()
    assert "company profile not provided by its source" in shown[2] and "company profile empty;" in shown[3]
