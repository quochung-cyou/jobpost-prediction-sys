from __future__ import annotations

import argparse
import json
import math
from pathlib import Path

from labeler.evaluate import read_predictions
from labeler.metrics import PROD_PREVALENCE as P

RATES = (0.005, 0.01, 0.02, 0.05, 0.10, 0.25, 1.0)


def _poisson_ci(k: float) -> tuple[float, float]:
    if k <= 0:
        return 0.0, 3.69
    lo = k * (1 - 1 / (9 * k) - 1.96 / (3 * math.sqrt(k))) ** 3
    k1 = k + 1
    hi = k1 * (1 - 1 / (9 * k1) + 1.96 / (3 * math.sqrt(k1))) ** 3
    return max(0.0, lo), hi


def deferred_read(gated_run: Path, read_run: Path, per_day: int, out: Path | None) -> dict:
    gated = {r["job_id"]: r for r in read_predictions(gated_run)}
    read = {r["job_id"]: r for r in read_predictions(read_run)}
    common = set(gated) & set(read)
    n = {g: sum(1 for j in common if gated[j]["gold"] == g) for g in (0, 1)}
    unread = [j for j in common if (gated[j].get("decided_by") or "").startswith("tier0")]
    by = {g: [j for j in unread if gated[j]["gold"] == g] for g in (0, 1)}
    w = {1: P, 0: 1 - P}
    share = {g: len(by[g]) / max(1, n[g]) for g in (0, 1)}
    gated_prod = sum(w[g] * share[g] for g in (0, 1))

    def prod_mean(f) -> float:
        num = sum(w[g] * share[g] * (sum(f(j) for j in by[g]) / max(1, len(by[g]))) for g in (0, 1))
        return num / gated_prod if gated_prod else 0.0

    cost = prod_mean(lambda j: read[j].get("cost_usd") or 0.0)
    disagree = prod_mean(lambda j: read[j]["label"] != "ALLOWED")
    violating = prod_mean(lambda j: read[j]["label"] == "VIOLATING")
    fraud_share = w[1] * share[1] / gated_prod if gated_prod else 0.0
    caught = sum(1 for j in by[1] if read[j]["label"] != "ALLOWED") / max(1, len(by[1]))
    gated_day = per_day * gated_prod
    rows = []
    for a in RATES:
        sampled = a * gated_day
        frauds_week = 7 * sampled * fraud_share
        flagged_frauds_week = frauds_week * caught
        lo, hi = _poisson_ci(flagged_frauds_week)
        rows.append(
            {
                "rate": a,
                "reads_per_day": round(sampled),
                "usd_per_day": round(sampled * cost, 2),
                "usd_per_1k_postings": round(sampled * cost / per_day * 1000, 3),
                "new_review_items_per_day": round(sampled * disagree),
                "violating_per_day": round(sampled * violating, 1),
                "frauds_in_sample_per_week": round(frauds_week, 1),
                "frauds_flagged_per_week": round(flagged_frauds_week, 1),
                "frauds_flagged_per_week_95ci_if_observed": [round(lo, 1), round(hi, 1)],
                "relative_se_of_weekly_miss_rate": (
                    round(1 / math.sqrt(flagged_frauds_week), 2) if flagged_frauds_week else None
                ),
            }
        )
    doc = {
        "gated_run": str(gated_run),
        "read_run": str(read_run),
        "per_day": per_day,
        "prod_prevalence": P,
        "gated_items_dev": {"fraud": len(by[1]), "legit": len(by[0])},
        "items_dev": {"fraud": n[1], "legit": n[0]},
        "gated_share_at_prod": gated_prod,
        "gated_per_day": round(gated_day),
        "fraud_share_among_gated_at_prod": fraud_share,
        "frauds_gated_per_day": round(per_day * w[1] * share[1], 1),
        "read_cost_usd_per_gated_item": cost,
        "agent_not_allowed_share_among_gated_at_prod": disagree,
        "agent_violating_share_among_gated_at_prod": violating,
        "gated_frauds_flagged_by_the_read": caught,
        "rates": rows,
    }
    lines = [
        (
            f"Gate from `{gated_run}`, deferred read = `{read_run}` on the same items. At the {P:.2%} "
            f"production base rate the gate passes {gated_prod:.2%} of traffic ({doc['gated_per_day']:,} of "
            f"{per_day:,} postings/day), of which {fraud_share:.3%} are fraudulent "
            f"({doc['frauds_gated_per_day']} frauds/day; dev_val: {len(by[1])} of {n[1]} frauds gated). A read "
            f"costs ${cost:.5f} per gated posting; the agent does not ALLOW {disagree:.1%} of them "
            f"(VIOLATING {violating:.2%})."
        ),
        "",
        "| read rate | reads/day | $/day | $/1k postings | new review items/day | frauds in the sample/week | of them flagged by the read | relative SE of a weekly miss-rate estimate |",
        "|---|---|---|---|---|---|---|---|",
    ]
    for r in rows:
        se = f"{r['relative_se_of_weekly_miss_rate']:.0%}" if r["relative_se_of_weekly_miss_rate"] else "-"
        lines.append(
            f"| {r['rate']:.1%} | {r['reads_per_day']:,} | {r['usd_per_day']:,.2f} | {r['usd_per_1k_postings']:.3f} | "
            f"{r['new_review_items_per_day']:,} | {r['frauds_in_sample_per_week']} | {r['frauds_flagged_per_week']} | {se} |"
        )
    text = "\n".join(lines) + "\n"
    if out:
        out.parent.mkdir(parents=True, exist_ok=True)
        out.write_text(text)
        out.with_suffix(".json").write_text(json.dumps(doc, indent=2) + "\n")
    print(text)
    return doc


def main(argv: list[str] | None = None) -> None:
    ap = argparse.ArgumentParser(prog="labeler redteam deferred-read")
    ap.add_argument("--gated", type=Path, required=True, help="run with the gate on")
    ap.add_argument("--read", type=Path, required=True, help="the agent on the same items, no gate")
    ap.add_argument("--per-day", type=int, default=200_000)
    ap.add_argument("--out", type=Path)
    args = ap.parse_args(argv)
    deferred_read(args.gated, args.read, args.per_day, args.out)


if __name__ == "__main__":
    main()
