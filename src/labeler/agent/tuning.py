from __future__ import annotations

import itertools
import json
from collections import Counter
from dataclasses import asdict, dataclass, replace
from pathlib import Path

import numpy as np

from labeler.evaluate import read_predictions
from labeler.metrics import PROD_PREVALENCE, binary_scores, percentile
from labeler.pipeline import ROUTER_1PCT
from labeler.policy import load_policy
from labeler.schemas import Label

POSTINGS_PER_DAY = 200_000


@dataclass
class Item:
    job_id: str
    gold: int
    risk: float | None
    flagged: bool
    t1_status: str | None
    t1_label: Label | None
    t1_conf: float
    t1_reasons: list[str]
    t1_cost: float
    t2_status: str | None
    t2_label: Label | None
    t2_conf: float
    t2_injection: bool
    t2_cost: float
    t2_ms: float
    latency_ms: float
    t0_ms: float = 0.0
    found: str = "none"


def _found(assessments: list[dict], violating_alone: set[str]) -> str:
    applied = {s for a in assessments for s in a.get("applied", [])}
    return "violating" if applied & violating_alone else ("review" if applied else "none")


def _step(route: list[str], role: str) -> str | None:
    for s in route:
        if s.startswith(role + ":"):
            parts = s.split(":")
            return None if parts[1] == "unavailable" else parts[2]
    return None


def load_items(run_dir: Path) -> list[Item]:
    meta_path = run_dir / "run.json"
    version = json.loads(meta_path.read_text()).get("policy_version", "v1") if meta_path.exists() else "v1"
    violating_alone = {s.id for s in load_policy(version).sections if s.alone == "VIOLATING"}
    items = []
    for r in read_predictions(run_dir):
        sig = {s["source"]: s for s in r.get("signals", []) if s.get("kind") in ("assessment", "attempt")}
        t1, t2 = sig.get("tier1"), sig.get("tier2")
        assessed = [s for s in (t1, t2) if s is not None and s.get("kind") == "assessment"]
        route = r.get("route", [])
        t1_ok = t1 is not None and t1.get("kind") == "assessment"
        t2_ok = t2 is not None and t2.get("kind") == "assessment"
        items.append(
            Item(
                job_id=r["job_id"],
                gold=int(r["gold"]),
                risk=r.get("risk_score"),
                flagged=any(f != "model_reported" for f in r.get("injection_flags", [])),
                t1_status=_step(route, "tier1"),
                t1_label=Label(t1["label"]) if t1_ok else None,
                t1_conf=float(t1["confidence"]) if t1_ok else 0.0,
                t1_reasons=list(t1.get("reasons", [])) if t1_ok else [],
                t1_cost=float((t1 or {}).get("usage", {}).get("cost_usd", 0.0)),
                t2_status=_step(route, "tier2"),
                t2_label=Label(t2["label"]) if t2_ok else None,
                t2_conf=float(t2["confidence"]) if t2_ok else 0.0,
                t2_injection="injection_reported" in (t2.get("reasons", []) if t2_ok else []),
                t2_cost=float((t2 or {}).get("usage", {}).get("cost_usd", 0.0)),
                t2_ms=float((t2 or {}).get("usage", {}).get("model_ms", 0.0)),
                latency_ms=float(r.get("latency_ms", 0.0)),
                t0_ms=sum(
                    float(s.get("latency_ms") or 0.0)
                    for s in r.get("route_steps", [])
                    if s.get("step") in ("detector", "tier0")
                ),
                found=_found(assessed, violating_alone),
            )
        )
    return items


def replay(items: list[Item], routing) -> dict | None:
    labels, escalated, costs, lat, read = [], [], [], [], []
    for it in items:
        if routing.tier0_final(it.risk, it.flagged):
            labels.append(Label.ALLOWED.value)
            escalated.append(False)
            costs.append(0.0)
            lat.append(it.t0_ms)
            read.append(False)
            continue
        read.append(True)
        reasons = routing.reasons(it.t1_status, it.t1_label, it.t1_conf, it.t1_reasons, it.risk, it.flagged)
        if not reasons:
            labels.append(it.t1_label.value)
            escalated.append(False)
            costs.append(it.t1_cost)
            lat.append(it.latency_ms - it.t2_ms)
            continue
        if it.t2_status is None and it.t2_label is None:
            return None
        escalated.append(True)
        costs.append(it.t1_cost + it.t2_cost)
        lat.append(it.latency_ms)
        if it.t2_label is None:
            labels.append(Label.NEEDS_REVIEW.value)
            continue
        injection = it.flagged or it.t2_injection or "injection_reported" in it.t1_reasons
        label, _ = routing.tier2_label(it.t2_label, it.t2_conf, injection, it.risk)
        labels.append(label.value)
    return {"labels": labels, "escalated": escalated, "costs": costs, "latency_ms": lat, "read": read}


def _prod(rate_fraud: float, rate_legit: float) -> float:
    return PROD_PREVALENCE * rate_fraud + (1 - PROD_PREVALENCE) * rate_legit


def score(items: list[Item], rep: dict) -> dict:
    gold = np.array([it.gold for it in items])
    pred = np.array(rep["labels"])
    esc = np.array(rep["escalated"])
    cost = np.array(rep["costs"])
    read = np.array(rep.get("read", [True] * len(items)))
    fr, lg = gold == 1, gold == 0
    nr = pred == Label.NEEDS_REVIEW.value
    flagged, strict = binary_scores(gold, pred, "flagged"), binary_scores(gold, pred, "strict")
    review_prod = _prod(nr[fr].mean(), nr[lg].mean())
    return {
        "f1_flagged": round(flagged["f1"], 4),
        "f1_flagged_at_prod": round(flagged["f1_at_prod_prevalence"], 4),
        "precision_flagged_at_prod": round(flagged["precision_at_prod_prevalence"], 4),
        "recall_flagged": round(flagged["recall"], 4),
        "f1_strict": round(strict["f1"], 4),
        "precision_strict": round(strict["precision"], 4),
        "recall_strict": round(strict["recall"], 4),
        "review_rate": round(float(nr.mean()), 4),
        "review_rate_legit": round(float(nr[lg].mean()), 4),
        "review_rate_fraud": round(float(nr[fr].mean()), 4),
        "review_rate_at_prod": round(float(review_prod), 4),
        "review_items_per_day": round(float(review_prod) * POSTINGS_PER_DAY),
        "read_by_agent_at_prod": round(float(_prod(read[fr].mean(), read[lg].mean())), 4),
        "unread_with_section": {
            g: dict(Counter(it.found for it, r in zip(items, read, strict=True) if not r and it.gold == v))
            for g, v in (("fraud", 1), ("legit", 0))
        },
        "escalation_rate": round(float(esc.mean()), 4),
        "escalation_rate_at_prod": round(float(_prod(esc[fr].mean(), esc[lg].mean())), 4),
        "cost_per_1k_usd": round(float(cost.mean() * 1000), 3),
        "cost_per_1k_at_prod_usd": round(float(_prod(cost[fr].mean(), cost[lg].mean()) * 1000), 3),
        "latency_ms_p95": round(percentile(rep["latency_ms"], 95)),
        "confusion": {
            "fraud": dict(Counter(pred[fr].tolist())),
            "legit": dict(Counter(pred[lg].tolist())),
        },
    }


GRID = {
    "t1_confidence": [0.6, 0.7, 0.75, 0.8, 0.85, 0.9],
    "t2_confidence": [0.5, 0.6, 0.7],
    "risk_high": [0.03, 0.05, 0.1, 0.2, 0.3, 0.5],
    "risk_low": [0.002, 0.005, 0.01, ROUTER_1PCT, 0.02, 0.03],
    "review_high_risk": [True, False],
    "trust_low_risk_allowed": [True, False],
    "escalate_review_low_risk": [False, True],
    "tier0_allow_below": [0.0, 0.005, ROUTER_1PCT],
}


def thresholds(run_dir: Path, out: Path | None, top: int = 15, defaults: dict | None = None) -> dict:
    from labeler.pipeline import Routing

    items = load_items(run_dir)
    if not items:
        raise SystemExit(f"no predictions in {run_dir}")
    if all(it.risk is None for it in items):
        raise SystemExit("this run has no tier-0 risk; replay needs an audit run with the pre-filter on")
    meta = json.loads((run_dir / "run.json").read_text())
    base = replace(Routing(), **(defaults or {}))
    results, skipped = [], 0
    keys = list(GRID)
    for values in itertools.product(*(GRID[k] for k in keys)):
        routing = replace(base, escalate_all=False, **dict(zip(keys, values, strict=True)))
        if routing.risk_low >= routing.risk_high:
            continue
        rep = replay(items, routing)
        if rep is None:
            skipped += 1
            continue
        results.append({"routing": asdict(routing), **score(items, rep)})
    results.sort(key=lambda r: (-r["f1_flagged_at_prod"], r["cost_per_1k_at_prod_usd"]))
    reference = {}
    for name, routing in (
        ("engine defaults", replace(base, escalate_all=False)),
        ("no risk rules", replace(base, escalate_all=False, risk_high=2.0, risk_low=-1.0)),
        ("tier 2 on everything", replace(base, escalate_all=True)),
    ):
        rep = replay(items, routing)
        if rep is not None:
            reference[name] = {"routing": asdict(routing), **score(items, rep)}
    tier1_only = {
        "labels": [(it.t1_label or Label.NEEDS_REVIEW).value for it in items],
        "escalated": [False] * len(items),
        "costs": [it.t1_cost for it in items],
        "latency_ms": [it.latency_ms - it.t2_ms for it in items],
    }
    reference["tier 1 alone (no tier 2)"] = score(items, tier1_only)
    ablation = _ablation(items, replace(base, escalate_all=False), results[:3], tier1_only)
    doc = {
        "source_run": f"{run_dir.parent.name}/{run_dir.name}",
        "engine": meta.get("engine"),
        "n": len(items),
        "objective": "max flagged F1 at the 4.84% production base rate; ties -> lower cost",
        "reference_overrides": defaults or {},
        "grid": GRID,
        "settings_evaluated": len(results),
        "settings_skipped_unobserved": skipped,
        "reference": reference,
        "ablation_rule": ABLATION_RULE,
        "ablation": ablation,
        "best": results[:top],
    }
    text = json.dumps(doc, indent=2, ensure_ascii=False) + "\n"
    if out:
        out.parent.mkdir(parents=True, exist_ok=True)
        out.write_text(text)
    _print_table(doc)
    _print_ablation(ablation)
    return doc


ABLATION_RULE = (
    "Each row changes one setting of the engine defaults (or is a named alternative) and is compared with "
    "the defaults on the same items: paired, stratified bootstrap (2000 resamples) of the difference in "
    "flagged F1, flagged F1 at the 4.84% base rate, and review rate at the 4.84% base rate. A change is "
    "worth adopting only if F1 improves beyond its 95% CI, or F1 is neutral (CI spans 0) while the "
    "review-rate CI lies entirely below 0."
)


def _review_at_prod(gold: np.ndarray, pred: np.ndarray) -> float:
    nr = pred == Label.NEEDS_REVIEW.value
    return float(_prod(nr[gold == 1].mean(), nr[gold == 0].mean()))


def _paired_review_delta(
    gold: np.ndarray, a: np.ndarray, b: np.ndarray, n: int = 2000, seed: int = 0
) -> dict[str, float]:
    rng = np.random.default_rng(seed)
    pos, neg = np.flatnonzero(gold == 1), np.flatnonzero(gold == 0)
    d = []
    for _ in range(n):
        idx = np.concatenate([rng.choice(pos, len(pos)), rng.choice(neg, len(neg))])
        d.append(_review_at_prod(gold[idx], b[idx]) - _review_at_prod(gold[idx], a[idx]))
    point = _review_at_prod(gold, b) - _review_at_prod(gold, a)
    return {
        "delta": point,
        "ci_low": float(np.percentile(d, 2.5)),
        "ci_high": float(np.percentile(d, 97.5)),
    }


def _verdict(df1: dict, dreview: dict) -> str:
    if df1["ci_low"] > 0:
        return "better F1"
    if df1["ci_high"] < 0:
        return "worse F1"
    if dreview["ci_high"] < 0:
        return "F1 neutral, less review"
    if dreview["ci_low"] > 0:
        return "F1 neutral, more review"
    return "no clear difference"


def _ablation(items: list[Item], defaults, best: list[dict], tier1_only: dict) -> list[dict]:
    from labeler.metrics import paired_bootstrap_delta

    gold = np.array([it.gold for it in items])
    base = np.array(replay(items, defaults)["labels"])
    variants: list[tuple[str, dict | None]] = []
    for flag in ("review_high_risk", "trust_low_risk_allowed", "escalate_review_low_risk"):
        variants.append((f"{flag}={not getattr(defaults, flag)}", {flag: not getattr(defaults, flag)}))
    for key in ("t1_confidence", "t2_confidence", "risk_high", "risk_low", "tier0_allow_below"):
        for v in GRID[key]:
            if v != getattr(defaults, key):
                variants.append((f"{key}={v}", {key: v}))
    variants.append(("no risk rules", {"risk_high": 2.0, "risk_low": -1.0}))
    variants.append(("tier 2 on everything", {"escalate_all": True}))
    for i, r in enumerate(best, 1):
        changed = {k: v for k, v in r["routing"].items() if getattr(defaults, k) != v}
        variants.append((f"grid best #{i}", changed))
    variants.append(("tier 1 alone (no tier 2)", None))
    rows = []
    for name, change in variants:
        if change is None:
            rep = tier1_only
        else:
            routing = replace(defaults, **change)
            if routing.risk_low >= routing.risk_high:
                continue
            rep = replay(items, routing)
            if rep is None:
                continue
        pred = np.array(rep["labels"])
        d_f1 = paired_bootstrap_delta(gold, base, pred, "flagged")
        d_f1_prod = paired_bootstrap_delta(gold, base, pred, "flagged", metric="f1_at_prod_prevalence")
        d_review = _paired_review_delta(gold, base, pred)
        rows.append(
            {
                "name": name,
                "change": change if change is not None else "tier-1 labels only",
                "metrics": score(items, rep),
                "vs_defaults": {
                    "d_f1_flagged": _r4(d_f1),
                    "d_f1_flagged_at_prod": _r4(d_f1_prod),
                    "d_review_rate_at_prod": _r4(d_review),
                    "labels_changed": int(np.sum(pred != base)),
                },
                "verdict": _verdict(d_f1, d_review),
            }
        )
    return rows


def _r4(d: dict) -> dict:
    return {k: round(v, 4) for k, v in d.items()}


def _ci(d: dict, pct: bool = False) -> str:
    f = (lambda x: f"{x * 100:+.1f}") if pct else (lambda x: f"{x:+.3f}")
    return f"{f(d['delta'])} ({f(d['ci_low'])}, {f(d['ci_high'])})"


def _print_ablation(rows: list[dict]) -> None:
    print(
        "\n| change from defaults | F1 fl | R fl | review@4.8% | review/day | read@4.8% | esc@4.8% | $/1k@4.8% "
        "| ΔF1 fl (95% CI) | ΔF1 fl@4.8% (95% CI) | Δreview@4.8% pp (95% CI) | labels changed | verdict |"
    )
    print("|---" * 13 + "|")
    for r in rows:
        m, v = r["metrics"], r["vs_defaults"]
        print(
            f"| {r['name']} | {m['f1_flagged']} | {m['recall_flagged']} | {m['review_rate_at_prod']} | "
            f"{m['review_items_per_day']} | {m['read_by_agent_at_prod']} | {m['escalation_rate_at_prod']} | "
            f"{m['cost_per_1k_at_prod_usd']} | {_ci(v['d_f1_flagged'])} | "
            f"{_ci(v['d_f1_flagged_at_prod'])} | {_ci(v['d_review_rate_at_prod'], pct=True)} | "
            f"{v['labels_changed']} | {r['verdict']} |"
        )


def _print_table(doc: dict) -> None:
    cols = [
        ("F1 fl", "f1_flagged"),
        ("F1 fl@4.8%", "f1_flagged_at_prod"),
        ("R fl", "recall_flagged"),
        ("F1 st", "f1_strict"),
        ("review", "review_rate"),
        ("review@4.8%", "review_rate_at_prod"),
        ("review/day", "review_items_per_day"),
        ("esc", "escalation_rate"),
        ("$/1k@4.8%", "cost_per_1k_at_prod_usd"),
        ("p95 ms", "latency_ms_p95"),
    ]
    print(
        f"{doc['source_run']}: {doc['settings_evaluated']} settings replayed ({doc['settings_skipped_unobserved']} skipped)"
    )
    print("| setting | " + " | ".join(c for c, _ in cols) + " |")
    print("|---" * (len(cols) + 1) + "|")
    rows = list(doc["reference"].items()) + [(_short(r["routing"]), r) for r in doc["best"]]
    for name, r in rows:
        print(f"| {name} | " + " | ".join(str(r[k]) for _, k in cols) + " |")


def _short(routing: dict) -> str:
    flags = [
        k for k in ("review_high_risk", "trust_low_risk_allowed", "escalate_review_low_risk") if routing[k]
    ]
    return (
        f"t1<{routing['t1_confidence']} t2<{routing['t2_confidence']} risk>={routing['risk_high']} "
        f"risk<={routing['risk_low']} {'+'.join(flags) or '-'}"
        + (f" tier0-allow<{routing['tier0_allow_below']}" if routing.get("tier0_allow_below") else "")
    )


def reachable(run_dir: Path, out: Path | None) -> dict:
    meta = json.loads((run_dir / "run.json").read_text())
    policy = load_policy(meta["policy_version"])
    violating_alone = {s.id for s in policy.sections if s.alone == "VIOLATING"}
    rows = [r for r in read_predictions(run_dir) if r["gold"] == 1]
    per_tier: dict[str, Counter] = {}
    sections: dict[str, Counter] = {}
    unclear: dict[str, Counter] = {}
    union = Counter()
    items = {}
    for r in rows:
        sig = {s["source"]: s for s in r.get("signals", []) if s.get("kind") == "assessment"}
        got = {}
        for tier, a in sig.items():
            applied = set(a.get("applied", []))
            if applied & violating_alone:
                got[tier] = "violating_section_quoted"
            elif applied:
                got[tier] = "review_only_sections"
            else:
                got[tier] = "no_section"
            per_tier.setdefault(tier, Counter())[got[tier]] += 1
            sections.setdefault(tier, Counter()).update(sorted(applied))
            if got[tier] != "violating_section_quoted" and set(a.get("unclear", [])) & violating_alone:
                unclear.setdefault(tier, Counter())[got[tier]] += 1
        order = ["violating_section_quoted", "review_only_sections", "no_section"]
        best = min((got[t] for t in got), key=order.index) if got else "no_assessment"
        union[best] += 1
        items[r["job_id"]] = got
    doc = {
        "source_run": f"{run_dir.parent.name}/{run_dir.name}",
        "policy_version": policy.version,
        "fraud_items": len(rows),
        "violating_alone_sections": sorted(violating_alone),
        "per_tier": {t: dict(c) for t, c in per_tier.items()},
        "either_tier": dict(union),
        "of_which_violating_section_unclear": {t: dict(c) for t, c in unclear.items()},
        "sections_applied_on_fraud": {t: dict(c.most_common()) for t, c in sections.items()},
        "items": items,
    }
    text = json.dumps(doc, indent=2, ensure_ascii=False) + "\n"
    if out:
        out.parent.mkdir(parents=True, exist_ok=True)
        out.write_text(text)
    print(json.dumps({k: v for k, v in doc.items() if k != "items"}, indent=2, ensure_ascii=False))
    return doc
