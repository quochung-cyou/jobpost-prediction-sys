from __future__ import annotations

import numpy as np
import pandas as pd
import pytest

from labeler import external as X
from labeler.prefilter.features import PLACEHOLDER_RE, model_text
from labeler.schemas import Posting


def test_masking_matches_the_emscad_placeholder_form_and_spares_numbers():
    text = ("Write to jobs@acme.example or see https://acme.example/careers?id=7 and www.acme.example; "
            "call +1 (415) 555-0199. Salary 130000-180000, 2014-2015, start 2026-09-22, 9:00-17:00.")
    out = X.mask_contacts(text)
    kinds = [m.group(1) for m in PLACEHOLDER_RE.finditer(out)]
    assert sorted(kinds) == ["EMAIL", "PHONE", "URL", "URL"]
    for keep in ("130000-180000", "2014-2015", "2026-09-22", "9:00-17:00"):
        assert keep in out
    assert "jobs@acme" not in out and "555-0199" not in out
    mt = model_text(Posting(job_id="x", description=out))
    assert "emailplaceholder" in mt and "urlplaceholder" in mt and "phoneplaceholder" in mt
    assert X.mask_contacts("no contacts here") == "no contacts here"


def _ats_raw() -> pd.DataFrame:
    base = {"company": "Acme", "company_slug": "acme", "ats": "greenhouse", "job_id": "1", "title": "Engineer",
            "department": "R&D", "team": None, "location_raw": "NYC", "city": "New York", "state": "NY",
            "country": "US", "is_remote": "False", "employment_type": "FULL_TIME", "salary_min": "100000.0",
            "salary_max": "150000.0", "salary_currency": "USD", "salary_period": "YEAR", "posted_at": "2026-09-01",
            "updated_at": None, "apply_url": "", "description_text": "Build things.", "description_excerpt": None,
            "source_url": ""}
    rows = [base,
            base | {"job_id": "2", "country": "", "location_raw": "Remote", "is_remote": "True",
                    "employment_type": "INTERNSHIP", "salary_min": None, "salary_max": "90000.0"},
            base | {"job_id": "3", "description_text": ""}]
    return pd.DataFrame(rows, dtype="str")


def test_ats_mapping_follows_emscad_formats_and_drops_cut_descriptions():
    df, info = X.map_ats9(_ats_raw())
    assert info == {"rows_in_file": 3, "dropped_empty_description": 1}
    a, b = df.to_dict("records")
    assert a["location"] == "US, NY, New York" and b["location"] == "Remote"
    assert a["salary_range"] == "100000-150000" and b["salary_range"] == "90000-90000"
    assert a["employment_type"] == "Full-time" and b["employment_type"] == "Other"
    assert a["telecommuting"] is False and b["telecommuting"] is True and a["has_company_logo"] is False
    assert a["company_profile"] == "" and a["fraudulent"] == 0 and a["group"] == "acme"
    Posting(**{c: a[c] for c in X.POSTING_COLS})


def test_ats_is_remote_is_the_string_true_or_false():
    raw = _ats_raw().iloc[:2]
    assert raw["is_remote"].tolist() == ["False", "True"] and bool("False") is True
    assert X.map_ats9(raw)[0]["telecommuting"].tolist() == [False, True]
    assert [X._flag(v) for v in ("True", "False", " True ", True, False, np.bool_(True))] == [True, False, True, True, False, True]
    for bad in ("", None, "yes", "1", "false"):
        with pytest.raises(ValueError, match="is_remote"):
            X._flag(bad)


def test_scam_mapping_keeps_one_copy_of_each_text():
    raw = pd.DataFrame({"case_id": ["a", "b", "c"], "text_sample": ["pay a fee", "pay a fee", "send your ID"],
                        "scam_type": ["x", "x", "y"], "risk_level": "High", "red_flags": ""})
    df, info = X.map_techscams(raw)
    assert list(df.description) == ["pay a fee", "send your ID"] and info["dropped_exact_duplicates"] == 1
    assert (df.fraudulent == 1).all() and (df.title == "").all()


def test_sample_is_one_posting_per_employer_spread_over_templates(monkeypatch):
    monkeypatch.setattr(X, "N_SAMPLE_LEGIT", 3)
    monkeypatch.setattr(X, "N_SAMPLE_FRAUD", 4)
    legit = pd.DataFrame({"job_id": [f"l{i}" for i in range(12)], "source": "ats9",
                          "group": [f"e{i % 5}" for i in range(12)], "fraudulent": 0})
    scams = pd.DataFrame({"job_id": [f"s{i}" for i in range(9)], "source": "techscams",
                          "group": ["t0"] * 6 + ["t1"] * 2 + ["t2"], "fraudulent": 1})
    df = pd.concat([legit, scams], ignore_index=True)
    s1, s2 = X._sample(df), X._sample(df)
    assert list(s1.job_id) == list(s2.job_id)
    picked_legit = s1[s1.source == "ats9"]
    assert len(picked_legit) == 3 and picked_legit.group.nunique() == 3
    picked_scam = s1[s1.source == "techscams"]
    assert len(picked_scam) == 4 and set(picked_scam.group) == {"t0", "t1", "t2"}


def test_cluster_ci_resamples_whole_employers():
    flag = np.array([1, 1, 1, 1, 0, 0, 0, 0, 0, 0])
    groups = np.array(["a", "a", "a", "a", "b", "b", "c", "c", "d", "d"])
    lo, hi = X._cluster_ci(flag, groups, n=500)
    assert lo <= flag.mean() <= hi
    assert lo == 0.0


def test_external_split_names_are_checked():
    from labeler.data import load_split

    with pytest.raises(ValueError):
        load_split("ext_nope")
