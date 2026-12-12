from __future__ import annotations

import argparse
import hashlib
import sys
import urllib.request
from pathlib import Path

import numpy as np
import pandas as pd

from labeler import DATA_DIR, EVALUATION_DIR
from labeler.schemas import TEXT_FIELDS, Posting

HF_REPO = "victor/real-or-fake-fake-jobposting-prediction"
HF_REVISION = "a751f55136a26da3c36e26aa207a9e187ca24b45"
CSV_URL = f"https://huggingface.co/datasets/{HF_REPO}/resolve/{HF_REVISION}/fake_job_postings.csv"
RAW_CSV = DATA_DIR / "raw" / "fake_job_postings.csv"
SPLITS_DIR = DATA_DIR / "splits"
FIXED_EVAL_IDS = EVALUATION_DIR / "fixed_eval_ids.txt"
SPLIT_SEED = 20261209
SPLIT_NAMES = ("fixed_eval", "dev_val", "dev_train")
EXPECTED = {
    "all": (17880, 866),
    "fixed_eval": (400, 100),
    "dev_val": (400, 100),
    "dev_train": (17080, 666),
}
CSV_SHA256 = "59253295129d8b6a27607f9904f7d4ddf4dbb0ee35e079c7eb51b58b5e62bf60"


def sha256_of(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as f:
        for chunk in iter(lambda: f.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def fetch(force: bool = False) -> Path:
    RAW_CSV.parent.mkdir(parents=True, exist_ok=True)
    if RAW_CSV.exists() and not force:
        print(f"exists: {RAW_CSV} sha256={sha256_of(RAW_CSV)}")
        return RAW_CSV
    tmp = RAW_CSV.with_suffix(".part")
    print(f"downloading {CSV_URL}")
    with urllib.request.urlopen(CSV_URL, timeout=120) as r, tmp.open("wb") as f:
        while chunk := r.read(1 << 20):
            f.write(chunk)
    got = sha256_of(tmp)
    if got != CSV_SHA256:
        tmp.unlink()
        sys.exit(f"sha256 mismatch for {CSV_URL}: got {got}, want {CSV_SHA256}")
    tmp.replace(RAW_CSV)
    print(f"saved {RAW_CSV} ({RAW_CSV.stat().st_size} bytes) sha256 ok")
    return RAW_CSV


def load_raw() -> pd.DataFrame:
    if not RAW_CSV.exists():
        fetch()
    df = pd.read_csv(RAW_CSV, dtype=str, keep_default_na=False)
    df["job_id"] = df["job_id"].astype(str)
    df["fraudulent"] = df["fraudulent"].astype(int)
    for col in ("telecommuting", "has_company_logo", "has_questions"):
        df[col] = df[col].astype(int).astype(bool)
    return df


def fixed_eval_ids() -> list[str]:
    return [line.strip() for line in FIXED_EVAL_IDS.read_text().splitlines() if line.strip()]


def build_splits() -> dict[str, pd.DataFrame]:
    df = load_raw()
    eval_ids = set(fixed_eval_ids())
    fixed = df[df["job_id"].isin(eval_ids)].copy()
    dev = df[~df["job_id"].isin(eval_ids)].copy()
    rng = np.random.default_rng(SPLIT_SEED)
    fraud_ids = sorted(dev.loc[dev.fraudulent == 1, "job_id"], key=int)
    legit_ids = sorted(dev.loc[dev.fraudulent == 0, "job_id"], key=int)
    val_ids = set(rng.choice(fraud_ids, 100, replace=False)) | set(rng.choice(legit_ids, 300, replace=False))
    splits = {
        "fixed_eval": fixed,
        "dev_val": dev[dev["job_id"].isin(val_ids)].copy(),
        "dev_train": dev[~dev["job_id"].isin(val_ids)].copy(),
    }
    SPLITS_DIR.mkdir(parents=True, exist_ok=True)
    for name, part in splits.items():
        part = part.sort_values("job_id", key=lambda s: s.astype(int)).reset_index(drop=True)
        part.to_parquet(SPLITS_DIR / f"{name}.parquet", index=False)
        splits[name] = part
    check(splits)
    return splits


def load_split(name: str) -> pd.DataFrame:
    if name.startswith("ext_"):
        from labeler.external import load_split as load_external

        return load_external(name)
    if name not in SPLIT_NAMES:
        raise ValueError(f"unknown split {name!r}; choose from {SPLIT_NAMES}")
    path = SPLITS_DIR / f"{name}.parquet"
    if not path.exists():
        build_splits()
    return pd.read_parquet(path)


def to_postings(df: pd.DataFrame) -> list[Posting]:
    from labeler.sources import posting_from_row

    return [posting_from_row(row) for row in df.to_dict("records")]


def check(splits: dict[str, pd.DataFrame] | None = None) -> None:
    splits = splits or {n: load_split(n) for n in SPLIT_NAMES}
    total = sum(len(p) for p in splits.values())
    fraud = sum(int(p.fraudulent.sum()) for p in splits.values())
    problems = []
    if (total, fraud) != EXPECTED["all"]:
        problems.append(f"all: got {(total, fraud)} want {EXPECTED['all']}")
    for name, part in splits.items():
        got = (len(part), int(part.fraudulent.sum()))
        if got != EXPECTED[name]:
            problems.append(f"{name}: got {got} want {EXPECTED[name]}")
    ids = [set(p.job_id) for p in splits.values()]
    if any(a & b for i, a in enumerate(ids) for b in ids[i + 1 :]):
        problems.append("splits overlap")
    if set(splits["fixed_eval"].job_id) != set(fixed_eval_ids()):
        problems.append("fixed_eval ids differ from evaluation/fixed_eval_ids.txt")
    if problems:
        sys.exit("split check FAILED:\n  " + "\n  ".join(problems))
    print("split check ok: " + ", ".join(f"{n}={len(p)}/{int(p.fraudulent.sum())}" for n, p in splits.items()))


def profile(near_dup_threshold: float) -> None:
    from sklearn.feature_extraction.text import TfidfVectorizer

    splits = {n: load_split(n) for n in SPLIT_NAMES}
    df = pd.concat(splits.values(), ignore_index=True)
    text = df[list(TEXT_FIELDS)].agg("\n\n".join, axis=1)
    chars = text.str.len()
    print(f"rows={len(df)} fraud={int(df.fraudulent.sum())}")
    print(
        "chars per posting (all text fields): "
        + " ".join(f"p{q}={int(chars.quantile(q / 100))}" for q in (50, 90, 95, 99))
        + f" max={chars.max()}"
    )
    for label, part in (("fraud", df[df.fraudulent == 1]), ("legit", df[df.fraudulent == 0])):
        empty = {f: round(float((part[f].str.strip() == "").mean()), 3) for f in TEXT_FIELDS + ("salary_range",)}
        print(f"{label}: empty-field share {empty}")
        print(
            f"{label}: has_company_logo={part.has_company_logo.mean():.3f} "
            f"telecommuting={part.telecommuting.mean():.3f} has_questions={part.has_questions.mean():.3f}"
        )
    for token in ("#EMAIL_", "#PHONE_", "#URL_"):
        hit = text.str.contains(token, regex=False)
        print(f"{token}: share fraud={hit[df.fraudulent == 1].mean():.3f} legit={hit[df.fraudulent == 0].mean():.3f}")

    ev, tr = splits["fixed_eval"], splits["dev_train"]
    vec = TfidfVectorizer(min_df=2, sublinear_tf=True).fit(pd.concat([ev, tr])[["description"]].agg("".join, axis=1))
    a = vec.transform(ev[list(TEXT_FIELDS)].agg("\n".join, axis=1))
    b = vec.transform(tr[list(TEXT_FIELDS)].agg("\n".join, axis=1))
    best = (a @ b.T).max(axis=1).toarray().ravel()
    for label, mask in (("fraud", ev.fraudulent.values == 1), ("legit", ev.fraudulent.values == 0)):
        share = float((best[mask] >= near_dup_threshold).mean())
        print(f"fixed_eval {label}: share with a dev_train neighbour at cosine >= {near_dup_threshold}: {share:.2f}")


def main(argv: list[str] | None = None) -> None:
    ap = argparse.ArgumentParser(prog="labeler data")
    sub = ap.add_subparsers(dest="cmd", required=True)
    f = sub.add_parser("fetch")
    f.add_argument("--force", action="store_true")
    sub.add_parser("splits")
    sub.add_parser("check")
    p = sub.add_parser("profile")
    p.add_argument("--near-dup-threshold", type=float, default=0.9)
    args = ap.parse_args(argv)
    if args.cmd == "fetch":
        fetch(args.force)
    elif args.cmd == "splits":
        build_splits()
    elif args.cmd == "profile":
        profile(args.near_dup_threshold)
    else:
        check()


if __name__ == "__main__":
    main()
