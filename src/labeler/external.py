from __future__ import annotations

import argparse
import hashlib
import json
import re
import sys
import urllib.request
from dataclasses import dataclass
from pathlib import Path

import numpy as np
import pandas as pd

from labeler import DATA_DIR
from labeler.schemas import TEXT_FIELDS

RAW_DIR = DATA_DIR / "raw" / "external"
SPLITS_DIR = DATA_DIR / "external"
EXTERNAL_SPLITS = ("ext_raw", "ext_masked", "ext_text", "ext_logo", "ext_sample")
SEED = 20261209
N_SAMPLE_LEGIT = 150
N_SAMPLE_FRAUD = 50
NEAR_DUP = 0.9
TEMPLATE_COS = 0.6


@dataclass(frozen=True)
class Source:
    name: str
    repo: str
    revision: str
    file: str
    sha256: str
    license: str
    gold: int

    @property
    def url(self) -> str:
        return f"https://huggingface.co/datasets/{self.repo}/resolve/{self.revision}/{self.file}"

    @property
    def path(self) -> Path:
        return RAW_DIR / self.name / self.file


SOURCES = {
    s.name: s
    for s in (
        Source("ats9", "makenomistakesllc/tech-job-postings-9-ats", "87e46fca3d36cc00481f39be18327522733c9d3b",
               "tech_jobs_9_ats_2026-09-22.parquet",
               "5f487b8805d78d2b274f1d4320abb2c47193c6178f56062b605caaf8247b0665", "CC-BY-4.0", 0),
        Source("techscams", "sohaibdevv/Tech-Job-Scams-and-Predatory-Recruitment",
               "d4f0514233df24ab804436a4dc83224261706dad", "tech_job_scams_dataset.parquet",
               "363de364563338ca388e74343f5aceda507a22a84e4f59a52369a33d52739cb4", "CC-BY-4.0", 1),
    )
}


def fetch(force: bool = False) -> None:
    from labeler.data import sha256_of

    for s in SOURCES.values():
        s.path.parent.mkdir(parents=True, exist_ok=True)
        if s.path.exists() and not force:
            got = sha256_of(s.path)
            if got != s.sha256:
                sys.exit(f"{s.path}: sha256 {got}, want {s.sha256}; re-run with --force")
            print(f"exists: {s.path} sha256 ok")
            continue
        tmp = s.path.with_suffix(".part")
        print(f"downloading {s.url}")
        with urllib.request.urlopen(s.url, timeout=120) as r, tmp.open("wb") as f:
            f.write(r.read())
        got = sha256_of(tmp)
        if got != s.sha256:
            sys.exit(f"sha256 mismatch for {s.url}: got {got}, want {s.sha256} (kept {tmp})")
        tmp.replace(s.path)
        print(f"saved {s.path} ({s.path.stat().st_size} bytes) sha256 ok")


EMPLOYMENT = {
    "FULL_TIME": "Full-time", "FULL_TIME_EMPLOYEE": "Full-time", "HOURLY,_FULL_TIME": "Full-time",
    "FULL_TIME_40+_HRS_PER_WEEK": "Full-time", "PART_TIME": "Part-time", "PARTTIME_FIXED_TERM": "Part-time",
    "CONTRACT": "Contract", "INDEPENDENT_CONTRACTOR": "Contract", "FULL_TIME_CONTRACTOR": "Contract",
}

POSTING_COLS = ["job_id", *TEXT_FIELDS, "location", "department", "salary_range", "employment_type",
                "required_experience", "required_education", "industry", "function",
                "telecommuting", "has_company_logo", "has_questions"]


def _s(v: object) -> str:
    return "" if v is None or (isinstance(v, float) and np.isnan(v)) else str(v).strip()


def _flag(v: object) -> bool:
    if isinstance(v, bool | np.bool_):
        return bool(v)
    s = _s(v)
    if s not in ("True", "False"):
        raise ValueError(f"ats9 is_remote: expected 'True' or 'False', got {v!r}")
    return s == "True"


def _salary(lo: object, hi: object) -> str:
    vals = [float(v) for v in (lo, hi) if _s(v)]
    return f"{int(min(vals))}-{int(max(vals))}" if vals else ""


def _frame(rows: list[dict], source: str, gold: int) -> pd.DataFrame:
    df = pd.DataFrame(rows)
    for c in POSTING_COLS:
        if c not in df:
            df[c] = False if c in ("telecommuting", "has_company_logo", "has_questions") else ""
    df["fraudulent"] = gold
    df["source"] = source
    return df


def map_ats9(raw: pd.DataFrame) -> tuple[pd.DataFrame, dict]:
    rows = []
    for i, r in enumerate(raw.to_dict("records")):
        desc = _s(r["description_text"])
        if not desc:
            continue
        country = _s(r["country"])
        location = ", ".join([country, _s(r["state"]), _s(r["city"])]) if country else _s(r["location_raw"])
        et = _s(r["employment_type"])
        rows.append({
            "job_id": f"ats9-{i:05d}", "title": _s(r["title"]), "description": desc, "location": location,
            "department": _s(r["department"]), "salary_range": _salary(r["salary_min"], r["salary_max"]),
            "employment_type": EMPLOYMENT.get(et, "Other") if et else "", "telecommuting": _flag(r["is_remote"]),
            "group": _s(r["company_slug"]), "ats": _s(r["ats"]),
        })
    return _frame(rows, "ats9", 0), {"rows_in_file": len(raw), "dropped_empty_description": len(raw) - len(rows)}


def map_techscams(raw: pd.DataFrame) -> tuple[pd.DataFrame, dict]:
    seen, rows = set(), []
    for i, r in enumerate(raw.to_dict("records")):
        text = _s(r["text_sample"])
        if not text or text in seen:
            continue
        seen.add(text)
        rows.append({"job_id": f"techscams-{i:04d}", "description": text, "scam_type": _s(r["scam_type"]),
                     "group": ""})
    return _frame(rows, "techscams", 1), {"rows_in_file": len(raw), "dropped_exact_duplicates": len(raw) - len(rows)}


EMAIL_RE = re.compile(r"[\w.+-]+@[\w-]+(?:\.[\w-]+)+")
URL_RE = re.compile(r"(?:https?://|www\.)[^\s<>()\"']+", re.IGNORECASE)
PHONE_RE = re.compile(r"(?<![\w$])(?:\+\d{1,3}[\s.-]?)?(?:\(\d{2,4}\)[\s.-]?)?\d{3,4}[\s.-]\d{3,4}(?:[\s.-]\d{2,4})?(?![\w%])")


def mask_contacts(text: str) -> str:
    def sub(kind: str):
        def repl(m: re.Match) -> str:
            if kind == "PHONE" and not is_phone(m.group(0)):
                return m.group(0)
            return f"#{kind}_{hashlib.sha256(m.group(0).encode()).hexdigest()}#"

        return repl

    text = EMAIL_RE.sub(sub("EMAIL"), text)
    text = URL_RE.sub(sub("URL"), text)
    return PHONE_RE.sub(sub("PHONE"), text)


def is_phone(s: str) -> bool:
    return sum(c.isdigit() for c in s) >= 9


def contact_counts(texts: pd.Series) -> dict[str, float]:
    phone = texts.map(lambda t: any(is_phone(m.group(0)) for m in PHONE_RE.finditer(t)))
    return {"email": round(float(texts.str.contains(EMAIL_RE).mean()), 4),
            "url": round(float(texts.str.contains(URL_RE).mean()), 4), "phone": round(float(phone.mean()), 4)}


def _joined(df: pd.DataFrame) -> pd.Series:
    return df[list(TEXT_FIELDS)].astype(str).agg("\n".join, axis=1)


def _norm(t: str) -> str:
    return " ".join(t.lower().split())


def overlap_with_emscad(ext: pd.DataFrame) -> dict:
    from sklearn.feature_extraction.text import TfidfVectorizer

    from labeler.data import SPLIT_NAMES, load_split

    em = pd.concat([load_split(n) for n in SPLIT_NAMES], ignore_index=True)
    a_txt, b_txt = _joined(ext), _joined(em)
    exact = set(map(_norm, b_txt))
    vec = TfidfVectorizer(min_df=2, sublinear_tf=True).fit(pd.concat([a_txt, b_txt]))
    a, b = vec.transform(a_txt), vec.transform(b_txt)
    best = np.concatenate([(a[i : i + 1000] @ b.T).max(axis=1).toarray().ravel() for i in range(0, a.shape[0], 1000)])
    out = {"emscad_rows": len(em)}
    for src in sorted(ext.source.unique()):
        m = (ext.source == src).to_numpy()
        out[src] = {
            "rows": int(m.sum()),
            "exact_matches": int(sum(_norm(t) in exact for t in a_txt[m])),
            f"near_dup_cos_ge_{NEAR_DUP}": int((best[m] >= NEAR_DUP).sum()),
            "max_cosine": round(float(best[m].max()), 3),
            "p99_cosine": round(float(np.quantile(best[m], 0.99)), 3),
        }
    return out | {"_best": best}


def template_clusters(texts: pd.Series, threshold: float) -> np.ndarray:
    from scipy.sparse.csgraph import connected_components
    from sklearn.feature_extraction.text import TfidfVectorizer

    x = TfidfVectorizer(sublinear_tf=True).fit_transform(texts)
    adj = (x @ x.T) >= threshold
    return connected_components(adj, directed=False)[1]


def within_ats_duplicates(ext: pd.DataFrame) -> dict:
    from sklearn.feature_extraction.text import TfidfVectorizer

    part = ext[ext.source == "ats9"]
    x = TfidfVectorizer(min_df=2, sublinear_tf=True).fit_transform(_joined(part))
    best = []
    for i in range(0, x.shape[0], 1000):
        s = (x[i : i + 1000] @ x.T).toarray()
        for j in range(s.shape[0]):
            s[j, i + j] = 0.0
        best.append(s.max(axis=1))
    best = np.concatenate(best)
    return {"rows_with_a_near_copy_in_ats9": int((best >= NEAR_DUP).sum()), "employers": int(part.group.nunique())}


def _sample(df: pd.DataFrame) -> pd.DataFrame:
    rng = np.random.default_rng(SEED)
    ats = df[df.source == "ats9"]
    employers = rng.choice(sorted(ats.group.unique()), N_SAMPLE_LEGIT, replace=False)
    legit = [rng.choice(sorted(ats.job_id[ats.group == g])) for g in sorted(employers)]
    scams = df[df.source == "techscams"]
    clusters = sorted(scams.group.unique(), key=lambda g: (-(scams.group == g).sum(), g))
    pools = {g: list(rng.permutation(sorted(scams.job_id[scams.group == g]))) for g in clusters}
    fraud: list[str] = []
    while len(fraud) < N_SAMPLE_FRAUD and any(pools.values()):
        for g in clusters:
            if pools[g] and len(fraud) < N_SAMPLE_FRAUD:
                fraud.append(pools[g].pop(0))
    return df[df.job_id.isin(set(legit) | set(fraud))]


def build(out: Path | None) -> dict:
    from labeler.data import sha256_of

    for s in SOURCES.values():
        if not s.path.exists() or sha256_of(s.path) != s.sha256:
            sys.exit(f"{s.path} missing or changed; run `labeler external fetch`")
    ats, ats_info = map_ats9(pd.read_parquet(SOURCES["ats9"].path))
    scams, scam_info = map_techscams(pd.read_parquet(SOURCES["techscams"].path))
    clusters = {t: len(set(template_clusters(scams.description, t))) for t in (0.9, 0.8, 0.7, 0.6, 0.5)}
    scams["group"] = [f"t{c:03d}" for c in template_clusters(scams.description, TEMPLATE_COS)]
    df = pd.concat([ats, scams], ignore_index=True)

    ov = overlap_with_emscad(df)
    best = ov.pop("_best")
    keep = best < NEAR_DUP
    df = df[keep].reset_index(drop=True)

    raw_text = _joined(df)
    info = {
        "sources": {s.name: {"repo": s.repo, "revision": s.revision, "file": s.file, "sha256": s.sha256,
                             "license": s.license, "gold": s.gold} for s in SOURCES.values()},
        "ats9": ats_info | within_ats_duplicates(df),
        "techscams": scam_info | {"distinct_texts": int((df.source == "techscams").sum()),
                                  "template_clusters_by_cosine": clusters,
                                  "scam_types": scams.scam_type.value_counts().to_dict()},
        "overlap_with_emscad": ov,
        "dropped_as_emscad_near_copies": int((~keep).sum()),
        "contacts_share_raw": {src: contact_counts(raw_text[df.source == src]) for src in ("ats9", "techscams")},
    }

    masked = df.copy()
    for f in TEXT_FIELDS:
        masked[f] = masked[f].map(mask_contacts)
    text_only = masked.copy()
    for c in POSTING_COLS:
        if c not in ("job_id", "title", "description"):
            text_only[c] = False if c in ("telecommuting", "has_company_logo", "has_questions") else ""
    logo = masked.copy()
    logo.loc[logo.source == "ats9", "has_company_logo"] = True
    splits = {"ext_raw": df, "ext_masked": masked, "ext_text": text_only, "ext_logo": logo, "ext_sample": _sample(df)}

    SPLITS_DIR.mkdir(parents=True, exist_ok=True)
    for name, part in splits.items():
        tmp = SPLITS_DIR / f"{name}.parquet.part"
        part.reset_index(drop=True).to_parquet(tmp, index=False)
        tmp.replace(SPLITS_DIR / f"{name}.parquet")
    info["splits"] = {n: {"rows": len(p), "fraud": int(p.fraudulent.sum()),
                          "sha256": sha256_of(SPLITS_DIR / f"{n}.parquet")} for n, p in splits.items()}
    info["ext_sample_ids"] = sorted(splits["ext_sample"].job_id)
    if out:
        out.parent.mkdir(parents=True, exist_ok=True)
        out.write_text(json.dumps(info, indent=2) + "\n")
    print(json.dumps({k: v for k, v in info.items() if k != "ext_sample_ids"}, indent=2))
    return info


def load_split(name: str) -> pd.DataFrame:
    if name not in EXTERNAL_SPLITS:
        raise ValueError(f"unknown external split {name!r}; choose from {EXTERNAL_SPLITS}")
    path = SPLITS_DIR / f"{name}.parquet"
    if not path.exists():
        sys.exit(f"{path} missing; run `labeler external fetch` then `labeler external build`")
    return pd.read_parquet(path)


TIER0_MODELS = ("ensemble_fast", "ensemble_full", "tabular", "tfidf", "transformer")


def served_thresholds() -> dict[str, dict]:
    from labeler.evaluate import RUNS_DIR

    return {m: json.loads((RUNS_DIR / "fixed_eval" / f"tier0-{m}-final" / "run.json").read_text())["engine_kwargs"]
            for m in TIER0_MODELS}


def _cluster_ci(flag: np.ndarray, groups: np.ndarray, n: int = 2000) -> list[float]:
    rng = np.random.default_rng(SEED)
    keys, inv = np.unique(groups, return_inverse=True)
    hits, size = np.bincount(inv, weights=flag.astype(float)), np.bincount(inv)
    rates = []
    for _ in range(n):
        pick = rng.integers(0, len(keys), len(keys))
        rates.append(hits[pick].sum() / size[pick].sum())
    return [round(float(np.percentile(rates, 2.5)), 4), round(float(np.percentile(rates, 97.5)), 4)]


def _labels(s: np.ndarray, t_low: float, t_high: float) -> np.ndarray:
    return np.where(s >= t_high, "VIOLATING", np.where(s >= t_low, "NEEDS_REVIEW", "ALLOWED"))


def tier0(splits: list[str], out: Path, encoder_threads: int, contract_name: str | None = None) -> dict:
    from sklearn.metrics import roc_auc_score

    from labeler.data import to_postings
    from labeler.pipeline import ROUTER_1PCT, Routing
    from labeler.policy import load_policy
    from labeler.prefilter.engines import build_rules_engine
    from labeler.prefilter.ensemble import TierZeroPrefilter
    from labeler.sources import apply_contract, contract, dataset_contracts_on

    pre = TierZeroPrefilter(encoder="on", encoder_threads=encoder_threads)
    rules, policy, th, routing = build_rules_engine(), load_policy("v1"), served_thresholds(), Routing()
    result: dict = {"thresholds": th, "routing": {"risk_low": routing.risk_low, "risk_high": routing.risk_high,
                                                    "gate": ROUTER_1PCT},
                    "dataset_contracts": "on" if dataset_contracts_on() else "off", "contract": contract_name, "splits": {}}
    if contract_name is not None:
        contract(contract_name)
    for split in splits:
        df = load_split(split)
        postings = to_postings(df)
        if contract_name is not None:
            postings = [apply_contract(p, contract_name) for p in postings]
        y = df.fraudulent.to_numpy()
        legit, groups = df.source.to_numpy() == "ats9", df.group.to_numpy()
        scores = pre.score_postings(postings)
        preds = {m: _labels(scores[m].to_numpy(), th[m]["t_low"], th[m]["t_high"]) for m in TIER0_MODELS}
        preds["rules"] = np.array([rules.label(p, policy).label.value for p in postings])
        rows = {}
        for m, pred in preds.items():
            flagged = pred != "ALLOWED"
            row = {
                "legit_flagged": round(float(flagged[legit].mean()), 4),
                "legit_flagged_ci95": _cluster_ci(flagged[legit], groups[legit]),
                "legit_violating": round(float((pred[legit] == "VIOLATING").mean()), 4),
                "scam_flagged": round(float(flagged[~legit].mean()), 4),
                "scam_flagged_by_template": {g: round(float(flagged[~legit][groups[~legit] == g].mean()), 3)
                                             for g in sorted(set(groups[~legit]))},
                "scam_violating": round(float((pred[~legit] == "VIOLATING").mean()), 4),
            }
            if m != "rules":
                row["roc_auc"] = round(float(roc_auc_score(y, scores[m])), 4)
                row["legit_score_median"] = round(float(np.median(scores[m][legit])), 4)
            rows[m] = row
        r = scores["ensemble_fast"].to_numpy()
        result["splits"][split] = {
            "n_legit": int(legit.sum()), "n_scam": int((~legit).sum()), "models": rows,
            "routing_on_legit": {
                "below_risk_low": round(float((r[legit] < routing.risk_low).mean()), 4),
                "at_or_above_risk_high (ALLOWED is held for review)": round(float((r[legit] >= routing.risk_high).mean()), 4),
                "at_or_above_gate (read by the models when the gate is on)": round(float((r[legit] >= ROUTER_1PCT).mean()), 4),
            },
        }
        print(split, json.dumps(result["splits"][split]["routing_on_legit"]),
              {m: (v["legit_flagged"], v["scam_flagged"]) for m, v in rows.items()}, flush=True)
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(json.dumps(result, indent=2) + "\n")
    return result


AI_HIRING_RE = re.compile(
    r"\b(?:AI|artificial intelligence|automated)\b.{0,80}\b(?:screen\w*|assess\w*|evaluat\w*|hiring|recruit\w*|applica\w*|interview\w*)",
    re.IGNORECASE | re.DOTALL)


def detector_rates(splits: list[str], out: Path) -> dict:
    from collections import Counter

    from labeler.data import load_split as load_any
    from labeler.data import to_postings
    from labeler.security.injection import detect

    result = {}
    for split in splits:
        df = load_any(split)
        df = df[df.fraudulent == 0]
        rules: Counter = Counter()
        flagged = 0
        for p in to_postings(df):
            rep = detect(p)
            flagged += rep.flagged
            rules.update({f.split(":")[0] for f in rep.flags})
        ai = _joined(df).str.contains(AI_HIRING_RE)
        result[split] = {"legit_rows": len(df), "detector_flagged": round(flagged / len(df), 4),
                         "flagged_by_rule": dict(rules.most_common()), "mentions_ai_in_hiring": round(float(ai.mean()), 4)}
        print(split, json.dumps(result[split]), flush=True)
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(json.dumps(result, indent=2) + "\n")
    return result


def _wilson(k: int, n: int, z: float = 1.96) -> list[float]:
    if not n:
        return [0.0, 0.0]
    p = k / n
    centre, half = (p + z * z / (2 * n)), z * np.sqrt(p * (1 - p) / n + z * z / (4 * n * n))
    d = 1 + z * z / n
    return [round(float((centre - half) / d), 4), round(float((centre + half) / d), 4)]


def cascade_report(run_dirs: list[Path], out: Path) -> dict:
    from collections import Counter

    sample = load_split("ext_sample").set_index("job_id")
    text = _joined(sample.reset_index()).set_axis(sample.index)
    result = {}
    for run_dir in run_dirs:
        rows = [json.loads(line) for line in (run_dir / "predictions.jsonl").open()]
        genuine = [r for r in rows if r["gold"] == 0]
        held = [r for r in genuine if r["label"] != "ALLOWED"]
        reasons: Counter = Counter()
        for r in held:
            decision = next(s["outcome"] for s in r["route_steps"] if s["step"] == "decision")
            reasons["injection hold" if "injection" in decision else "the model's own NEEDS_REVIEW"
                    if "held" not in decision else decision] += 1
        templates: dict[str, Counter] = {}
        for r in rows:
            if r["gold"] == 1:
                templates.setdefault(sample.group[r["job_id"]], Counter())[r["label"]] += 1
        k = len(held)
        result[run_dir.name] = {
            "genuine": len(genuine), "genuine_flagged": k, "genuine_flagged_rate": round(k / len(genuine), 4),
            "genuine_flagged_wilson95": _wilson(k, len(genuine)),
            "genuine_violating": sum(r["label"] == "VIOLATING" for r in genuine),
            "genuine_flagged_reasons": dict(reasons),
            "genuine_flagged_mentioning_ai_in_hiring": sum(bool(AI_HIRING_RE.search(text[r["job_id"]])) for r in held),
            "scams_by_template": {g: dict(c) for g, c in sorted(templates.items())},
            "item_errors": sum(bool(r.get("errors")) for r in rows),
            "cost_usd_per_1k": round(1000 * float(np.mean([r.get("cost_usd", 0.0) for r in rows])), 3),
            "decided_by": dict(Counter(r["decided_by"] for r in rows)),
        }
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(json.dumps(result, indent=2) + "\n")
    print(json.dumps(result, indent=2))
    return result


def main(argv: list[str] | None = None) -> None:
    ap = argparse.ArgumentParser(prog="labeler external")
    sub = ap.add_subparsers(dest="cmd", required=True)
    f = sub.add_parser("fetch")
    f.add_argument("--force", action="store_true")
    b = sub.add_parser("build")
    b.add_argument("--out", type=Path)
    t = sub.add_parser("tier0", help="tier-0 models at their fixed_eval operating points on external splits")
    t.add_argument("--splits", nargs="+", default=["ext_raw", "ext_masked", "ext_text", "ext_logo"])
    t.add_argument("--out", type=Path, required=True)
    t.add_argument("--encoder-threads", type=int, default=4)
    t.add_argument("--no-contracts", action="store_true",
                   help="read the rows as before source contracts (unsent fields empty / false, not null)")
    t.add_argument("--contract", help="read every row under this source contract (config/sources.yaml), e.g. text_only")
    d = sub.add_parser("detector", help="injection-detector flag rate on legitimate postings, external vs EMSCAD")
    d.add_argument("--splits", nargs="+", default=["ext_raw", "dev_val", "dev_train"])
    d.add_argument("--out", type=Path, required=True)
    c = sub.add_parser("cascade", help="false flags and scam outcomes of recorded runs on ext_sample")
    c.add_argument("run_dirs", type=Path, nargs="+")
    c.add_argument("--out", type=Path, required=True)
    args = ap.parse_args(argv)
    if args.cmd == "fetch":
        fetch(args.force)
    elif args.cmd == "build":
        build(args.out)
    elif args.cmd == "cascade":
        cascade_report(args.run_dirs, args.out)
    elif args.cmd == "detector":
        detector_rates(args.splits, args.out)
    else:
        if args.no_contracts:
            import os

            from labeler.sources import DATASET_CONTRACTS_ENV

            os.environ[DATASET_CONTRACTS_ENV] = "off"
        tier0(args.splits, args.out, args.encoder_threads, args.contract)
