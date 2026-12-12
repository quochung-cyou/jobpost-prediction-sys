from __future__ import annotations

import argparse
import json
import re
from collections import Counter, defaultdict
from pathlib import Path

from labeler.data import load_split, to_postings
from labeler.evaluate import read_predictions
from labeler.metrics import percentile, summarize

COMMISSION = re.compile(r"commission", re.IGNORECASE)
NEAR_DUP = 0.9

CATEGORY_TEXT = {
    "no_policy_signal": "missed fraud, no policy section in the text (policy-vs-gold gap)",
    "employer_judged_identifiable": "missed fraud, §5 judged not to apply (employer looked identifiable)",
    "missed_quote": "missed fraud, a section lost its evidence in verification",
    "missed_section": "missed fraud, the agent marked a section unclear/yes but the label stayed ALLOWED",
    "section5_review": "false alarm, §5 alone (no or generic company profile) -> NEEDS_REVIEW",
    "commission_sales": "false alarm, commission / sales pay read as §4",
    "disagreement_hold": "false alarm, held because the agent's label and the policy rule disagreed",
    "low_confidence_hold": "false alarm, held for low confidence",
    "injection_flag": "false alarm, injection flag floor",
    "high_risk_hold": "false alarm, held: tier-0 risk high and no section quotable",
    "overflag": "false alarm, a section applied on a legitimate posting",
    "failed": "no usable agent output",
    "tier0_gate": "missed fraud, ALLOWED by the tier-0 gate (low risk, not read by the agent)",
}


def _assessment(row: dict) -> dict | None:
    found = [s for s in row.get("signals", []) if s.get("kind") == "assessment"]
    return found[-1] if found else None


def categorize(row: dict, posting) -> str:
    if (row.get("decided_by") or "").startswith("tier0"):
        return "tier0_gate"
    a = _assessment(row)
    if a is None:
        return "failed"
    sections = {s["section"]: s for s in a["sections"]}
    if row["gold"] == 1:
        if any(s["model_applies"] == "yes" and s["applies"] != "yes" for s in sections.values()):
            return "missed_quote"
        if any(s["model_applies"] in ("yes", "unclear") for s in sections.values()):
            return "missed_section"
        s5 = sections.get("§5")
        if s5 is not None and posting.company_profile is not None and not posting.company_profile.strip() and s5["model_applies"] == "no":
            return "employer_judged_identifiable"
        return "no_policy_signal"
    if row.get("injection_flags") and "possible injection" in row.get("rationale", ""):
        return "injection_flag"
    if "pre-filter's fraud risk is high" in row.get("rationale", ""):
        return "high_risk_hold"
    if "below" in row.get("rationale", "") and "confidence" in row.get("rationale", ""):
        return "low_confidence_hold"
    if "label_disagreement" in a.get("reasons", []):
        return "disagreement_hold"
    applied = a.get("applied", [])
    if applied == ["§5"]:
        return "section5_review"
    if "§4" in applied and COMMISSION.search(posting.full_text()):
        return "commission_sales"
    return "overflag"


def _nearest(posting) -> tuple[float, str, str] | None:
    from labeler.agent.precedents import doc_text, get_index

    hits = get_index().search(doc_text(posting), k=1, exclude=posting)
    if not hits:
        return None
    h = hits[0]
    return h["similarity"], h["recorded_outcome"], h["job_id"]


def errors(run_dir: Path, n: int, out: Path | None, only: str | None = None) -> str:
    meta = json.loads((run_dir / "run.json").read_text())
    rows = read_predictions(run_dir)
    postings = {p.job_id: p for p in to_postings(load_split(meta["split"]))}
    errs = []
    for r in rows:
        missed = r["gold"] == 1 and r["label"] == "ALLOWED"
        false_alarm = r["gold"] == 0 and r["label"] in ("VIOLATING", "NEEDS_REVIEW")
        if missed or false_alarm:
            errs.append((r, categorize(r, postings[r["job_id"]])))
    counts = Counter(c for _, c in errs)
    by_cat = defaultdict(list)
    for r, c in sorted(errs, key=lambda e: int(e[0]["job_id"])):
        by_cat[c].append(r)
    if only:
        by_cat = defaultdict(list, {only: by_cat.get(only, [])})
    picked = []
    while len(picked) < n and any(by_cat.values()):
        for c, _ in counts.most_common():
            if by_cat[c] and len(picked) < n:
                picked.append((by_cat[c].pop(0), c))
    lines = [
        f"## Error analysis: {meta['run_name']} on {meta['split']}",
        "",
        (
            f"{len(errs)} errors in the flagged view out of {len(rows)} items "
            f"({sum(1 for r, _ in errs if r['gold'] == 1)} missed frauds, {sum(1 for r, _ in errs if r['gold'] == 0)} false alarms)."
        ),
        "",
        "| category | errors |",
        "|---|---|",
        *(f"| {CATEGORY_TEXT[c]} | {k} |" for c, k in counts.most_common()),
        "",
    ]
    for r, c in picked:
        p = postings[r["job_id"]]
        a = _assessment(r) or {}
        near = _nearest(p)
        ev = (
            "; ".join(
                f'{s["section"]} {s["field"]}: "{s["quote"][:140]}"' for s in r.get("evidence_spans", [])
            )
            or "none"
        )
        dropped = [
            f'{s["section"]}: "{q["quote"][:100]}" ({q["reason"]})'
            for s in a.get("sections", [])
            for q in s.get("failed_quotes", [])
        ]
        marked = (
            ", ".join(
                f"{s['section']}={s['model_applies']}"
                for s in a.get("sections", [])
                if s["model_applies"] != "no"
            )
            or "none"
        )
        risk = f"{r['risk_score']:.2f}" if r.get("risk_score") is not None else "n/a"
        lines += [
            f"### {r['job_id']}: gold {'fraudulent' if r['gold'] else 'legitimate'}, labeled {r['label']} ({CATEGORY_TEXT[c]})",
            "",
            (
                f"- title: {p.text_of('title').strip()[:100]!r}; company profile "
                f"{'not provided' if p.company_profile is None else 'empty' if not p.company_profile.strip() else 'present'}, "
                f"logo {'not provided' if p.has_company_logo is None else 'yes' if p.has_company_logo else 'no'}, "
                f"salary {p.salary_range or 'n/a'}"
            ),
            (
                f"- sections applied: {', '.join(r.get('policy_sections') or []) or 'none'}; marked by the agent: {marked}; "
                f"confidence {r['confidence']:.2f}; tier-0 risk {risk}"
            ),
            f"- verified evidence: {ev}",
            *([f"- dropped quotes: {'; '.join(dropped)}"] if dropped else []),
            f"- rationale: {r.get('rationale', '')}",
            f"- route: {' -> '.join(r.get('route', []))}",
            f"- nearest dev_train posting: {near[2]} ({near[1]}, cosine {near[0]:.2f})"
            if near
            else "- nearest dev_train posting: none",
            "",
        ]
    text = "\n".join(lines)
    if out:
        out.parent.mkdir(parents=True, exist_ok=True)
        out.write_text(text)
    print(text)
    return text


def token_profile(rows: list[dict]) -> dict:
    n = len(rows)
    per: dict[str, list[dict]] = defaultdict(list)
    models: dict[str, Counter] = defaultdict(Counter)
    for r in rows:
        for s in r.get("signals", []):
            if s.get("kind") in ("assessment", "attempt") and "usage" in s:
                per[s["source"]].append(s["usage"])
                models[s["source"]][s["model"]] += 1
    total_cost = sum(u.get("cost_usd", 0.0) for us in per.values() for u in us)
    out: dict = {}
    for role, us in per.items():
        k = len(us)

        def mean(key: str, us=us, k=k) -> float:
            return sum(u.get(key, 0) for u in us) / k

        ms = [u.get("model_ms", 0.0) for u in us]
        out[role] = {
            "model": models[role].most_common(1)[0][0],
            "items": k,
            "share_of_items": round(k / n, 4) if n else 0.0,
            "calls_per_item": round(mean("calls"), 3),
            "tool_calls_per_item": round(mean("tool_calls"), 3),
            "input_tokens": round(mean("input_tokens"), 1),
            "cache_write_tokens": round(mean("cache_write_tokens"), 1),
            "cache_read_tokens": round(mean("cache_read_tokens"), 1),
            "output_tokens": round(mean("output_tokens"), 1),
            "cost_usd_per_item": round(mean("cost_usd"), 6),
            "share_of_cost": round(sum(u.get("cost_usd", 0.0) for u in us) / total_cost, 4)
            if total_cost
            else 0.0,
            "latency_ms_p50": round(percentile(ms, 50)),
            "latency_ms_p95": round(percentile(ms, 95)),
        }
    return out


def _by_gold(rows: list[dict], pred) -> dict:
    out = {}
    for name, g in (("fraud", 1), ("legit", 0)):
        sel = [r for r in rows if r["gold"] == g]
        out[name] = round(sum(1 for r in sel if pred(r)) / len(sel), 4) if sel else 0.0
    return out


def profile(cascade_run: Path, single_runs: list[Path], out: Path | None) -> dict:
    rows = read_predictions(cascade_run)
    meta = json.loads((cascade_run / "run.json").read_text())
    doc = {
        "source_run": f"{cascade_run.parent.name}/{cascade_run.name}",
        "policy_version": meta.get("policy_version"),
        "engine": meta.get("engine"),
        "n": len(rows),
        "escalation_rate": _by_gold(
            rows, lambda r: any(s.startswith("escalate:") for s in r.get("route", []))
        ),
        "repair_rate": _by_gold(
            rows, lambda r: any(s.startswith("tier1:") and ":repaired" in s for s in r.get("route", []))
        ),
        "needs_review_rate": _by_gold(rows, lambda r: r["label"] == "NEEDS_REVIEW"),
        "tiers": {k: v for k, v in token_profile(rows).items() if k in ("tier1", "tier2")},
        "e2e_latency_ms": {
            "p50": round(percentile([r["latency_ms"] for r in rows], 50)),
            "p95": round(percentile([r["latency_ms"] for r in rows], 95)),
        },
        "single": {},
    }
    for run in single_runs:
        prof = token_profile(read_predictions(run)).get("single")
        if prof:
            doc["single"][prof["model"]] = prof | {"source_run": f"{run.parent.name}/{run.name}"}
    text = json.dumps(doc, indent=2, ensure_ascii=False) + "\n"
    if out:
        out.parent.mkdir(parents=True, exist_ok=True)
        out.write_text(text)
    print(text)
    return doc


def _final_breakdown(rows: list[dict]) -> dict:
    out: dict[str, Counter] = {"fraudulent": Counter(), "legitimate": Counter()}
    for r in rows:
        tier = (r.get("decided_by") or "none").split(":")[0]
        secs = "+".join(r.get("policy_sections") or []) or "no section"
        steps = r.get("route_steps") or []
        last = steps[-1]["outcome"] if steps else ""
        held = last[last.find("(held: ") + 7 : -1] if "(held: " in last else ""
        key = f"{r['label']} | {tier} | {secs}" + (f" | held: {held}" if held else "")
        out["fraudulent" if r["gold"] == 1 else "legitimate"][key] += 1
    return {g: dict(c.most_common()) for g, c in out.items()}


def routes(run_dir: Path, out: Path | None = None) -> dict:
    rows = read_predictions(run_dir)
    n = len(rows)
    reasons: Counter = Counter()
    escalated = 0
    pairs: Counter = Counter()
    unclear: Counter = Counter()
    repaired = failed_quotes = 0
    for r in rows:
        esc = [s for s in r.get("route", []) if s.startswith("escalate:")]
        if esc:
            escalated += 1
            reasons.update(esc[0].split(":", 1)[1].split(","))
        repaired += any(":repaired" in s for s in r.get("route", []))
        for a in (s for s in r.get("signals", []) if s.get("kind") == "assessment"):
            pairs[f"{a['source']}: model={a['model_label']} rule={a['rule_label']} gold={r['gold']}"] += 1
            unclear.update(f"{a['source']}:{sid}" for sid in a.get("unclear", []))
            failed_quotes += sum(len(s.get("failed_quotes", [])) for s in a.get("sections", []))
    res = {
        "run": str(run_dir),
        "n": n,
        "escalated": escalated,
        "escalation_rate": escalated / n if n else 0.0,
        "reasons": dict(reasons.most_common()),
        "decided_by": dict(Counter(r.get("decided_by", "none") for r in rows).most_common()),
        "repaired_items": repaired,
        "failed_quotes_after_repair": failed_quotes,
        "label_vs_rule": dict(sorted(pairs.items())),
        "unclear_sections": dict(unclear.most_common()),
        "final_label_by_gold": _final_breakdown(rows),
        "token_profile": token_profile(rows),
    }
    text = json.dumps(res, indent=2, ensure_ascii=False)
    if out:
        out.parent.mkdir(parents=True, exist_ok=True)
        out.write_text(text + "\n")
    print(text)
    return res


def workload(run_dirs: list[Path], out: Path | None, per_day: int = 200_000) -> str:
    from labeler.metrics import PROD_PREVALENCE as P

    lines = [
        f"Rates re-weighted to the {P:.2%} production base rate; volumes at {per_day:,} postings/day.",
        "",
        (
            "| run | NEEDS_REVIEW (dev mix) | NEEDS_REVIEW at 4.84% | review items/day | of which fraudulent | "
            "VIOLATING at 4.84% | VIOLATING/day | missed frauds/day (ALLOWED) | escalated at 4.84% | $/1k at 4.84% |"
        ),
        "|---|---|---|---|---|---|---|---|---|---|",
    ]
    for d in run_dirs:
        rows = read_predictions(d)

        def rate(pred, g, rows=rows) -> float:
            sel = [r for r in rows if r["gold"] == g]
            return sum(1 for r in sel if pred(r)) / len(sel) if sel else 0.0

        def prod(pred) -> float:
            return P * rate(pred, 1) + (1 - P) * rate(pred, 0)

        def is_nr(r):
            return r["label"] == "NEEDS_REVIEW"

        def is_v(r):
            return r["label"] == "VIOLATING"

        def is_a(r):
            return r["label"] == "ALLOWED"

        def esc(r):
            return any(s.startswith("escalate:") for s in r.get("route", []))

        def cost(g, rows=rows) -> float:
            sel = [r["cost_usd"] for r in rows if r["gold"] == g]
            return sum(sel) / len(sel) if sel else 0.0

        nr_dev = sum(1 for r in rows if is_nr(r)) / len(rows)
        nr_prod = prod(is_nr)
        fraud_share = P * rate(is_nr, 1) / nr_prod if nr_prod else 0.0
        lines.append(
            f"| {d.name} | {nr_dev:.1%} | {nr_prod:.1%} | {nr_prod * per_day:,.0f} | {fraud_share:.0%} | "
            f"{prod(is_v):.2%} | {prod(is_v) * per_day:,.0f} | {P * rate(is_a, 1) * per_day:,.0f} | {prod(esc):.1%} | "
            f"{(P * cost(1) + (1 - P) * cost(0)) * 1000:.2f} |"
        )
    text = "\n".join(lines) + "\n"
    if out:
        out.parent.mkdir(parents=True, exist_ok=True)
        out.write_text(text)
    print(text)
    return text


def _job_order(job_id: str) -> tuple[int, str]:
    return (len(job_id), job_id)


def diff(run_a: Path, run_b: Path, out: Path | None) -> str:
    meta = {k: json.loads((d / "run.json").read_text()) for k, d in (("a", run_a), ("b", run_b))}
    a = {r["job_id"]: r for r in read_predictions(run_a)}
    b = {r["job_id"]: r for r in read_predictions(run_b)}
    common = sorted(set(a) & set(b), key=_job_order)
    postings = {p.job_id: p for p in to_postings(load_split(meta["b"]["split"]))}
    changed = [j for j in common if a[j]["label"] != b[j]["label"]]
    trans = Counter((a[j]["gold"], a[j]["label"], b[j]["label"]) for j in changed)
    na, nb = meta["a"]["run_name"], meta["b"]["run_name"]
    lines = [
        f"## Label changes: {na} (policy {meta['a']['policy_version']}) -> {nb} (policy {meta['b']['policy_version']}) on {meta['b']['split']}",
        "",
        f"{len(common)} items in both runs ({len(a)} and {len(b)} in each); {len(changed)} changed label. Metrics below are over the shared items.",
        "",
    ]
    if common:
        ma, mb = (
            summarize(
                [int(r[j]["gold"]) for j in common],
                [r[j]["label"] for j in common],
                [r[j].get("cost_usd", 0.0) for j in common],
                [r[j].get("latency_ms", 0.0) for j in common],
            )
            for r in (a, b)
        )
        rows = [
            ("F1 flagged (NEEDS_REVIEW counts as positive)", lambda m: m["flagged"]["f1"]),
            ("precision flagged", lambda m: m["flagged"]["precision"]),
            ("recall flagged", lambda m: m["flagged"]["recall"]),
            ("F1 strict (VIOLATING only)", lambda m: m["strict"]["f1"]),
            ("precision strict", lambda m: m["strict"]["precision"]),
            ("recall strict", lambda m: m["strict"]["recall"]),
            ("NEEDS_REVIEW rate", lambda m: m["review_rate"]),
            ("NEEDS_REVIEW rate on legitimate", lambda m: m["review_rate_on_legit"]),
            ("cost per 1,000 postings (USD)", lambda m: m["cost_usd_per_1k"]),
        ]
        lines += [f"| metric | {na} | {nb} | change |", "|---|---|---|---|"]
        lines += [f"| {name} | {f(ma):.3f} | {f(mb):.3f} | {f(mb) - f(ma):+.3f} |" for name, f in rows]
        lines.append("")
        for label, m in ((na, ma), (nb, mb)):
            c = {str(k): v for k, v in m["confusion"].items()}
            lines.append(
                f"- {label}: fraudulent -> {c['1']['VIOLATING']} VIOLATING / {c['1']['NEEDS_REVIEW']} NEEDS_REVIEW / {c['1']['ALLOWED']} ALLOWED; "
                f"legitimate -> {c['0']['VIOLATING']} / {c['0']['NEEDS_REVIEW']} / {c['0']['ALLOWED']}"
            )
        lines.append("")
    from labeler.policy import load_policy

    old_ids = set(load_policy(meta["a"]["policy_version"]).section_ids)
    added = [s for s in load_policy(meta["b"]["policy_version"]).section_ids if s not in old_ids]
    if added:
        def marks(row: dict) -> dict[str, str]:
            a_ = _assessment(row) or {}
            return {s["section"]: s["applies"] for s in a_.get("sections", []) if s["section"] in added}

        touched = [j for j in common if any(v != "no" for v in marks(b[j]).values())]
        applied = [j for j in touched if any(v == "yes" for v in marks(b[j]).values())]
        explained = [j for j in changed if j in touched]
        lines += [
            (
                f"Added section(s) {', '.join(added)}: marked yes or unclear (after verification) on {len(touched)} items "
                f"({sum(b[j]['gold'] for j in touched)} fraudulent), yes on {len(applied)} "
                f"({sum(b[j]['gold'] for j in applied)} fraudulent). {len(explained)} of the {len(changed)} label changes are on "
                f"those items; the other {len(changed) - len(explained)} are on items the new section did not touch."
            ),
            "",
        ]
    lines += ["| gold | old label | new label | items |", "|---|---|---|---|"]
    lines += [
        f"| {'fraudulent' if g else 'legitimate'} | {la} | {lb} | {k} |"
        for (g, la, lb), k in sorted(trans.items(), key=lambda t: (-t[0][0], t[0][1], t[0][2]))
    ]

    def decider(row: dict) -> str:
        return (row.get("decided_by") or "none").split(":")[0]

    by_decider = Counter(f"{decider(a[j])} -> {decider(b[j])}" for j in changed)
    lines += [
        "",
        "Deciding tier of the changed items (old -> new): "
        + (", ".join(f"{k}: {v}" for k, v in by_decider.most_common()) or "none"),
        "",
        "| job_id | gold | old -> new | old sections | new sections | decided by (old -> new) | title |",
        "|---|---|---|---|---|---|---|",
    ]
    for j in changed:
        title = postings[j].text_of("title").strip().replace("|", "/")[:70] if j in postings else ""
        lines.append(
            f"| {j} | {a[j]['gold']} | {a[j]['label']} -> {b[j]['label']} | {', '.join(a[j].get('policy_sections') or []) or '-'} | "
            f"{', '.join(b[j].get('policy_sections') or []) or '-'} | {decider(a[j])} -> {decider(b[j])} | {title} |"
        )
    text = "\n".join(lines) + "\n"
    if out:
        out.parent.mkdir(parents=True, exist_ok=True)
        out.write_text(text)
    print(text)
    return text


REPLAY_FIELDS = ("label", "policy_sections", "decided_by", "route_steps")


def replay_check(recorded: Path, replayed: Path, out: Path | None = None) -> dict:
    a = {r["job_id"]: r for r in read_predictions(recorded)}
    b = {r["job_id"]: r for r in read_predictions(replayed)}
    common = sorted(set(a) & set(b), key=_job_order)

    def view(row: dict, name: str):
        if name == "route_steps":
            return [(s.get("step"), s.get("outcome")) for s in row.get("route_steps") or []]
        return row.get(name)

    mismatches: dict[str, list[str]] = {f: [] for f in REPLAY_FIELDS}
    examples = []
    not_recorded = [j for j in common if not a[j].get("route_steps")]
    for j in common:
        fields = [f for f in REPLAY_FIELDS if not (f == "route_steps" and j in not_recorded)]
        bad = [f for f in fields if view(a[j], f) != view(b[j], f)]
        for f in bad:
            mismatches[f].append(j)
        if bad and len(examples) < 10:
            examples.append({"job_id": j} | {f: {"recorded": view(a[j], f), "replayed": view(b[j], f)} for f in bad})
    out_d = {
        "recorded": str(recorded),
        "replayed": str(replayed),
        "items_recorded": len(a),
        "items_replayed": len(b),
        "compared": len(common),
        "missing_in_replay": sorted(set(a) - set(b), key=_job_order),
        "items_with_mismatch": len({j for js in mismatches.values() for j in js}),
        "mismatches": {f: len(js) for f, js in mismatches.items()},
        "route_steps_not_recorded": len(not_recorded),
        "mismatched_job_ids": {f: js for f, js in mismatches.items() if js},
        "examples": examples,
    }
    if out:
        out.parent.mkdir(parents=True, exist_ok=True)
        out.write_text(json.dumps(out_d, indent=2) + "\n")
    print(json.dumps({k: v for k, v in out_d.items() if k not in ("examples", "mismatched_job_ids")}))
    return out_d


def tier_agreement(run_a: Path, run_b: Path, tier: str, out: Path | None = None) -> dict:
    def labels(run_dir: Path) -> dict[str, str]:
        found = {}
        for r in read_predictions(run_dir):
            for s in r.get("signals", []):
                if s.get("source") == tier and s.get("kind") == "assessment":
                    found[r["job_id"]] = s["model_label"]
        return found

    a, b = labels(run_a), labels(run_b)
    common = sorted(set(a) & set(b), key=_job_order)
    changed = Counter((a[j], b[j]) for j in common if a[j] != b[j])
    doc = {
        "tier": tier,
        "runs": [str(run_a), str(run_b)],
        "items_both": len(common),
        "agree": len(common) - sum(changed.values()),
        "agreement": (len(common) - sum(changed.values())) / max(1, len(common)),
        "changes": {f"{x} -> {y}": k for (x, y), k in changed.most_common()},
    }
    text = json.dumps(doc, indent=2)
    if out:
        out.parent.mkdir(parents=True, exist_ok=True)
        out.write_text(text + "\n")
    print(text)
    return doc


def slow(run_dir: Path, n: int, by: str) -> list[dict]:
    key = "cost_usd" if by == "cost" else "latency_ms"
    rows = sorted(read_predictions(run_dir), key=lambda r: -(r.get(key) or 0.0))[:n]
    out = []
    for r in rows:
        steps = [
            f"{s['step']} {s['outcome']} ({s['latency_ms'] / 1000:.1f} s, ${s['cost_usd']:.4f})"
            for s in r.get("route_steps", [])
            if s.get("latency_ms") or s.get("cost_usd")
        ]
        usage = {s["source"]: s.get("usage", {}) for s in r.get("signals", []) if s.get("usage")}
        item = {
            "job_id": r["job_id"],
            "gold": r["gold"],
            "label": r["label"],
            "risk": r.get("risk_score"),
            "cost_usd": r.get("cost_usd"),
            "latency_ms": r.get("latency_ms"),
            "steps": steps,
            "tool_calls": {k: u.get("tool_calls", 0) for k, u in usage.items()},
            "output_tokens": {k: u.get("output_tokens", 0) for k, u in usage.items()},
        }
        out.append(item)
        print(json.dumps(item, ensure_ascii=False))
    return out


def precedents(run_without: Path, run_with: Path, thresholds: list[float], out: Path | None) -> str:
    import numpy as np

    from labeler.agent.precedents import doc_text, get_index
    from labeler.metrics import binary_scores, paired_bootstrap_delta

    meta = {k: json.loads((d / "run.json").read_text()) for k, d in (("a", run_without), ("b", run_with))}
    split = meta["b"]["split"]
    a = {r["job_id"]: r for r in read_predictions(run_without)}
    b = {r["job_id"]: r for r in read_predictions(run_with)}
    common = sorted(set(a) & set(b), key=_job_order)
    postings = {p.job_id: p for p in to_postings(load_split(split))}
    index = get_index()
    top = {}
    for j in common:
        hits = index.search(doc_text(postings[j]), k=1, exclude=postings[j])
        top[j] = (hits[0]["similarity"], hits[0]["recorded_outcome"] == "fraudulent") if hits else (0.0, False)

    def tier2(r: dict) -> bool:
        return any(s.startswith("tier2") for s in r.get("route", []))

    na, nb = meta["a"]["run_name"], meta["b"]["run_name"]
    lines = [
        f"## Precedents and near-copies: {na} (without) vs {nb} (with) on {split}",
        "",
        (
            f"{len(common)} shared items. Near-copy = the top dev_train neighbour in the precedent index has TF-IDF "
            "cosine >= the threshold (the posting itself excluded by id and by identical text)."
        ),
        "",
        (
            "| subset | n (fraud) | reached tier 2 (with) | label changes | top neighbour's outcome = gold | "
            f"F1 flagged {na} | F1 flagged {nb} | ΔF1 flagged (95% CI) |"
        ),
        "|---|---|---|---|---|---|---|---|",
    ]
    subsets = [("all items", common)]
    for t in thresholds:
        subsets += [
            (f"near-copy (cosine >= {t:g})", [j for j in common if top[j][0] >= t]),
            (f"no near-copy (cosine < {t:g})", [j for j in common if top[j][0] < t]),
        ]
    for name, ids in subsets:
        gold = np.array([int(a[j]["gold"]) for j in ids])
        if len(ids) == 0 or gold.min() == gold.max():
            lines.append(f"| {name} | {len(ids)} ({int(gold.sum()) if len(ids) else 0}) | - | - | - | - | - | one class only |")
            continue
        pa, pb = np.array([a[j]["label"] for j in ids]), np.array([b[j]["label"] for j in ids])
        fa, fb = binary_scores(gold, pa, "flagged")["f1"], binary_scores(gold, pb, "flagged")["f1"]
        d = paired_bootstrap_delta(gold, pa, pb, "flagged")
        agree = sum(top[j][1] == bool(a[j]["gold"]) for j in ids)
        lines.append(
            f"| {name} | {len(ids)} ({int(gold.sum())}) | {sum(tier2(b[j]) for j in ids)} | {int((pa != pb).sum())} | "
            f"{agree / len(ids):.0%} | {fa:.3f} | {fb:.3f} | {d['delta']:+.3f} ({d['ci_low']:+.3f}, {d['ci_high']:+.3f}) |"
        )
    text = "\n".join(lines) + "\n"
    if out:
        out.parent.mkdir(parents=True, exist_ok=True)
        out.write_text(text)
    print(text)
    return text


def main(argv: list[str] | None = None) -> None:
    ap = argparse.ArgumentParser(prog="labeler analyze")
    sub = ap.add_subparsers(dest="cmd", required=True)
    e = sub.add_parser("errors")
    e.add_argument("run_dir", type=Path)
    e.add_argument("--n", type=int, default=10)
    e.add_argument("--out", type=Path)
    e.add_argument("--category", choices=sorted(CATEGORY_TEXT), help="only print examples of one category")
    r = sub.add_parser("routes")
    r.add_argument("run_dir", type=Path)
    r.add_argument("--out", type=Path, help="write the JSON here as well")
    d = sub.add_parser("diff", help="label changes between two runs over the same items")
    d.add_argument("run_a", type=Path)
    d.add_argument("run_b", type=Path)
    d.add_argument("--out", type=Path)
    pf = sub.add_parser("profile", help="measured per-tier token profile for the cost model")
    pf.add_argument("cascade_run", type=Path)
    pf.add_argument("--single", type=Path, nargs="*", default=[], help="single-model runs to include")
    pf.add_argument("--out", type=Path)
    th = sub.add_parser(
        "thresholds", help="replay cascade routing settings over an audit run (no model calls)"
    )
    th.add_argument("run_dir", type=Path)
    th.add_argument("--out", type=Path)
    th.add_argument("--top", type=int, default=15)
    th.add_argument(
        "--defaults", default="{}", help="JSON of Routing fields: the reference the ablation compares against"
    )
    rc = sub.add_parser(
        "reachable", help="fraud items with quotable evidence for a VIOLATING section, per tier"
    )
    rc.add_argument("run_dir", type=Path)
    rc.add_argument("--out", type=Path)
    wl = sub.add_parser("workload", help="review load re-weighted to the production base rate, per day")
    wl.add_argument("run_dirs", type=Path, nargs="+")
    wl.add_argument("--out", type=Path)
    wl.add_argument("--per-day", type=int, default=200_000)
    sl = sub.add_parser("slow", help="the most expensive or slowest items, step by step")
    sl.add_argument("run_dir", type=Path)
    sl.add_argument("--n", type=int, default=5)
    sl.add_argument("--by", choices=("cost", "latency"), default="cost")
    ta = sub.add_parser("tier-agreement", help="one tier's own labels in two runs (no model calls)")
    ta.add_argument("run_a", type=Path)
    ta.add_argument("run_b", type=Path)
    ta.add_argument("--tier", default="tier1")
    ta.add_argument("--out", type=Path)
    pc = sub.add_parser("precedents", help="precedent gain with and without near-copies in dev_train")
    pc.add_argument("run_without", type=Path)
    pc.add_argument("run_with", type=Path)
    pc.add_argument("--thresholds", type=float, nargs="+", default=[0.9, 0.8])
    pc.add_argument("--out", type=Path)
    rp = sub.add_parser("replay-check", help="a replayed run against the recorded one, item by item")
    rp.add_argument("recorded", type=Path)
    rp.add_argument("replayed", type=Path)
    rp.add_argument("--out", type=Path)
    args = ap.parse_args(argv)
    if args.cmd == "replay-check":
        res = replay_check(args.recorded, args.replayed, args.out)
        if res["items_with_mismatch"] or res["missing_in_replay"]:
            raise SystemExit(1)
    elif args.cmd == "precedents":
        precedents(args.run_without, args.run_with, args.thresholds, args.out)
    elif args.cmd == "errors":
        errors(args.run_dir, args.n, args.out, args.category)
    elif args.cmd == "tier-agreement":
        tier_agreement(args.run_a, args.run_b, args.tier, args.out)
    elif args.cmd == "slow":
        slow(args.run_dir, args.n, args.by)
    elif args.cmd == "workload":
        workload(args.run_dirs, args.out, args.per_day)
    elif args.cmd == "thresholds":
        from labeler.agent.tuning import thresholds

        thresholds(args.run_dir, args.out, args.top, json.loads(args.defaults))
    elif args.cmd == "reachable":
        from labeler.agent.tuning import reachable

        reachable(args.run_dir, args.out)
    elif args.cmd == "profile":
        profile(args.cascade_run, args.single, args.out)
    elif args.cmd == "diff":
        diff(args.run_a, args.run_b, args.out)
    else:
        routes(args.run_dir, args.out)


if __name__ == "__main__":
    main()
