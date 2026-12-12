from __future__ import annotations

import argparse
import datetime as dt
import json
import os
import subprocess
import sys
import threading
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from pathlib import Path
from typing import Any

import numpy as np

from labeler import REPO_ROOT
from labeler.data import load_split, to_postings
from labeler.engine import load_engine
from labeler.external import EXTERNAL_SPLITS
from labeler.metrics import PRED_ORDER, Confusion, paired_bootstrap_delta, summarize
from labeler.policy import load_policy
from labeler.schemas import LabelResult

DEFAULT_RUNS_DIR = REPO_ROOT / "runs"
RUNS_DIR = Path(os.environ.get("LABELER_RUNS_DIR") or DEFAULT_RUNS_DIR)


def git_sha() -> str:
    try:
        sha = subprocess.run(["git", "rev-parse", "--short", "HEAD"], cwd=REPO_ROOT, capture_output=True, text=True, check=False).stdout.strip()
        dirty = subprocess.run(["git", "status", "--porcelain", "--untracked-files=no"], cwd=REPO_ROOT, capture_output=True, text=True, check=False).stdout.strip()
        return sha + ("-dirty" if dirty else "")
    except OSError:
        return "unknown"


def read_predictions(run_dir: Path) -> list[dict]:
    path = run_dir / "predictions.jsonl"
    if not path.exists():
        return []
    return [json.loads(line) for line in path.read_text().splitlines() if line.strip()]


def _lock_run(split: str, run_name: str):
    import fcntl

    from labeler import ARTIFACTS_DIR

    path = ARTIFACTS_DIR / "cache" / "run-locks" / f"{split}--{run_name}.lock"
    path.parent.mkdir(parents=True, exist_ok=True)
    fh = path.open("w")
    try:
        fcntl.flock(fh, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        fh.close()
        sys.exit(f"another process is writing runs/{split}/{run_name}; wait for it or pick a new --run-name")
    return fh


def run(
    engine_spec: str,
    engine_kwargs: dict[str, Any],
    split: str,
    run_name: str,
    policy_version: str,
    concurrency: int,
    limit: int | None,
    reason: str | None,
) -> Path:
    if split == "fixed_eval" and not reason:
        sys.exit("runs on fixed_eval need --reason (they are logged in runs/fixed_eval/LEDGER.md)")
    if split == "fixed_eval" and os.environ.get("LABELER_RUNS_DIR"):
        sys.exit("runs on fixed_eval are written to runs/ next to the ledger; unset LABELER_RUNS_DIR")
    run_dir = RUNS_DIR / split / run_name
    run_dir.mkdir(parents=True, exist_ok=True)
    run_lock = _lock_run(split, run_name)  # noqa: F841
    policy = load_policy(policy_version)
    engine = load_engine(engine_spec, **engine_kwargs)
    meta_path = run_dir / "run.json"
    now = dt.datetime.now(dt.UTC).isoformat(timespec="seconds")
    session = {
        "started_at": now,
        "git_sha": git_sha(),
        "concurrency": concurrency,
        "reason": reason,
        "items_done_before": len(read_predictions(run_dir)),
    }
    meta = {
        "run_name": run_name,
        "split": split,
        "engine_spec": engine_spec,
        "engine_kwargs": engine_kwargs,
        "engine": engine.describe(),
        "policy_version": policy.version,
        "policy_hash": policy.content_hash(),
        "git_sha": session["git_sha"],
        "started_at": now,
        "reason": reason,
        "concurrency": concurrency,
        "sessions": [session],
    }
    if meta_path.exists():
        old = json.loads(meta_path.read_text())
        if (old["engine_spec"], old["engine_kwargs"], old["policy_hash"]) != (engine_spec, engine_kwargs, policy.content_hash()):
            sys.exit(f"{run_dir} exists with a different engine/policy; pick a new --run-name")
        meta |= {k: old[k] for k in ("git_sha", "started_at", "reason", "concurrency") if k in old}
        first = {k: old.get(k) for k in ("started_at", "git_sha", "concurrency", "reason")} | {"items_done_before": 0}
        meta["sessions"] = old.get("sessions", [first]) + [session]
        meta["resumed_at"] = now
    meta_path.write_text(json.dumps(meta, indent=2))
    if split == "fixed_eval":
        ledger = RUNS_DIR / "fixed_eval" / "LEDGER.md"
        if not ledger.exists():
            ledger.write_text("# Looks at the fixed evaluation set\n\n| when (UTC) | run | engine | git | reason |\n|---|---|---|---|---|\n")
        note = f"{reason} (resumed)" if "resumed_at" in meta else reason
        with ledger.open("a") as f:
            f.write(f"| {session['started_at']} | {run_name} | {engine.name} | {session['git_sha']} | {note} |\n")

    df = load_split(split)
    gold = dict(zip(df.job_id, df.fraudulent.astype(int), strict=True))
    postings = to_postings(df)
    if limit:
        postings = postings[:limit]
    done = {row["job_id"] for row in read_predictions(run_dir)}
    todo = [p for p in postings if p.job_id not in done]
    print(f"{run_name}: {len(done)} done, {len(todo)} to label on {split} with {engine.name}")

    lock = threading.Lock()
    out = (run_dir / "predictions.jsonl").open("a")
    failures: list[str] = []

    def one(posting):
        t0 = time.perf_counter()
        result: LabelResult = engine.label(posting, policy)
        if not result.latency_ms:
            result.latency_ms = (time.perf_counter() - t0) * 1000
        return posting.job_id, result

    with ThreadPoolExecutor(max_workers=max(1, concurrency)) as pool:
        futures = {pool.submit(one, p): p.job_id for p in todo}
        for i, fut in enumerate(as_completed(futures), 1):
            job_id = futures[fut]
            try:
                _, result = fut.result()
            except Exception as exc:  # noqa: BLE001
                failures.append(f"{job_id}: {type(exc).__name__}: {exc}")
                continue
            row = result.model_dump(mode="json") | {"gold": int(gold[job_id])}
            with lock:
                out.write(json.dumps(row) + "\n")
                out.flush()
            if i % 25 == 0 or i == len(todo):
                print(f"  {i}/{len(todo)}")
    out.close()
    if failures:
        print(f"{len(failures)} items failed (re-run the same command to resume):", *failures[:10], sep="\n  ")

    score(run_dir)
    return run_dir


def score(run_dir: Path) -> dict:
    rows = read_predictions(run_dir)
    if not rows:
        sys.exit(f"no predictions in {run_dir}")
    m = summarize(
        [r["gold"] for r in rows],
        [r["label"] for r in rows],
        [r.get("cost_usd", 0.0) for r in rows],
        [r.get("latency_ms", 0.0) for r in rows],
    )
    m["decided_by"] = {}
    for r in rows:
        m["decided_by"][r.get("decided_by", "")] = m["decided_by"].get(r.get("decided_by", ""), 0) + 1
    m["errors"] = error_tally(rows)
    meta = json.loads((run_dir / "run.json").read_text())
    expected = len(load_split(meta["split"]))
    m["complete"] = len(rows) >= expected
    (run_dir / "metrics.json").write_text(json.dumps(m, indent=2))
    (run_dir / "summary.md").write_text(render_summary(meta, m))
    print(render_summary(meta, m))
    return m


def error_kind(error: str) -> str:
    parts = error.split(": ")
    head = parts[0] if (" " in parts[0] or len(parts) == 1) else ": ".join(parts[:2])
    return head[:80]


def error_tally(rows: list[dict]) -> dict:
    by_kind: dict[str, int] = {}
    with_errors = 0
    for r in rows:
        kinds = {error_kind(e) for e in r.get("errors") or []}
        with_errors += bool(kinds)
        for k in kinds:
            by_kind[k] = by_kind.get(k, 0) + 1
    return {"items_with_errors": with_errors, "by_kind": dict(sorted(by_kind.items(), key=lambda kv: -kv[1]))}


def render_summary(meta: dict, m: dict) -> str:
    f, s = m["flagged"], m["strict"]
    errors = m.get("errors") or {}
    warning = []
    if errors.get("items_with_errors"):
        kinds = "; ".join(f"{k} ({n})" for k, n in errors["by_kind"].items())
        warning = [f"**WARNING: {errors['items_with_errors']} of {m['n']} items carry errors**: {kinds}", ""]
    conf = Confusion({int(k): v for k, v in m["confusion"].items()}).as_rows()
    lines = [
        f"# {meta['run_name']} on {meta['split']} ({m['n']} items{'' if m['complete'] else ', INCOMPLETE'})",
        "",
        (
            f"engine `{meta['engine_spec']}` {json.dumps(meta['engine_kwargs'])}, policy {meta['policy_version']} "
            f"({meta['policy_hash']}), git {meta['git_sha']}"
        ),
        "",
        *warning,
        "| scoring | precision | recall | F1 | F1 95% CI | precision @4.8% prevalence |",
        "|---|---|---|---|---|---|",
        (
            f"| flagged (NEEDS_REVIEW = positive) | {f['precision']:.3f} | {f['recall']:.3f} | {f['f1']:.3f} | "
            f"{f['ci95']['f1'][0]:.3f}-{f['ci95']['f1'][1]:.3f} | {f['precision_at_prod_prevalence']:.3f} |"
        ),
        (
            f"| strict (only VIOLATING = positive) | {s['precision']:.3f} | {s['recall']:.3f} | {s['f1']:.3f} | "
            f"{s['ci95']['f1'][0]:.3f}-{s['ci95']['f1'][1]:.3f} | {s['precision_at_prod_prevalence']:.3f} |"
        ),
        "",
        "| gold \\ predicted | " + " | ".join(p.value for p in PRED_ORDER) + " |",
        "|---|---|---|---|",
        *("| " + " | ".join(str(c) for c in row) + " |" for row in conf),
        "",
        (
            f"NEEDS_REVIEW rate {m['review_rate']:.1%} (on legit items {m['review_rate_on_legit']:.1%}); "
            f"cost ${m['cost_usd_per_1k']:.3f} per 1,000 postings; latency p50 {m['latency_ms_p50']:.0f} ms, "
            f"p95 {m['latency_ms_p95']:.0f} ms; decided by {m['decided_by']}"
        ),
        "",
    ]
    return "\n".join(lines)


def compare(run_dirs: list[Path], out: Path | None, baseline: int = 0) -> str:
    runs = [(d, {r["job_id"]: r for r in read_predictions(d)}) for d in run_dirs]
    common = sorted(set.intersection(*(set(rows) for _, rows in runs)), key=int)
    if not common:
        sys.exit("the runs share no items")
    gold = np.array([runs[0][1][j]["gold"] for j in common])
    base_pred = np.array([runs[baseline][1][j]["label"] for j in common])
    header = (
        "| run | F1 flagged | P / R flagged | F1 strict | P / R strict | P@4.8% flagged | review rate | $/1k | p50 / p95 ms "
        f"| items with errors | ΔF1 flagged vs {runs[baseline][0].name} (95% CI) | accuracy flagged / strict |"
    )
    lines = [header, "|" + "---|" * 12]
    for d, rows in runs:
        sub = [rows[j] for j in common]
        m = summarize(list(gold), [r["label"] for r in sub], [r.get("cost_usd", 0.0) for r in sub], [r.get("latency_ms", 0.0) for r in sub])
        pred = np.array([r["label"] for r in sub])
        delta = paired_bootstrap_delta(gold, base_pred, pred, "flagged")
        f, s = m["flagged"], m["strict"]
        lines.append(
            f"| {d.name} | {f['f1']:.3f} | {f['precision']:.2f} / {f['recall']:.2f} | {s['f1']:.3f} | "
            f"{s['precision']:.2f} / {s['recall']:.2f} | {f['precision_at_prod_prevalence']:.2f} | {m['review_rate']:.1%} | "
            f"{m['cost_usd_per_1k']:.2f} | {m['latency_ms_p50']:.0f} / {m['latency_ms_p95']:.0f} | "
            f"{error_tally(sub)['items_with_errors']} | {delta['delta']:+.3f} ({delta['ci_low']:+.3f}, {delta['ci_high']:+.3f}) | {f['accuracy']:.3f} / {s['accuracy']:.3f} |"
        )
    text = f"Common items: {len(common)} ({int(gold.sum())} fraud)\n\n" + "\n".join(lines) + "\n"
    if out:
        out.write_text(text)
    print(text)
    return text


def main(argv: list[str] | None = None) -> None:
    ap = argparse.ArgumentParser(prog="labeler evaluate")
    sub = ap.add_subparsers(dest="cmd", required=True)
    r = sub.add_parser("run")
    r.add_argument("--engine", required=True, help="module:factory")
    r.add_argument("--engine-kwargs", default="{}", help="JSON object passed to the factory")
    r.add_argument("--split", default="dev_val", choices=("dev_val", "fixed_eval", "dev_train", *EXTERNAL_SPLITS))
    r.add_argument("--run-name", required=True)
    r.add_argument("--policy", default="v1")
    r.add_argument("--concurrency", type=int, default=4)
    r.add_argument("--limit", type=int)
    r.add_argument("--reason")
    s = sub.add_parser("score")
    s.add_argument("run_dir", type=Path)
    c = sub.add_parser("compare")
    c.add_argument("run_dirs", type=Path, nargs="+")
    c.add_argument("--out", type=Path)
    c.add_argument("--baseline", type=int, default=0, help="index of the baseline run in the list")
    args = ap.parse_args(argv)
    if args.cmd == "run":
        run(args.engine, json.loads(args.engine_kwargs), args.split, args.run_name, args.policy, args.concurrency, args.limit, args.reason)
    elif args.cmd == "score":
        score(args.run_dir)
    else:
        compare(args.run_dirs, args.out, args.baseline)


if __name__ == "__main__":
    main()
