from __future__ import annotations

import argparse
import datetime as dt
import hashlib
import json
import math
import re
import sys
from pathlib import Path
from typing import Any

import yaml

from labeler import REPO_ROOT
from labeler.data import fixed_eval_ids, load_split, to_postings
from labeler.policy import Policy, diff, dump_policy, load_policy
from labeler.schemas import META_FIELDS, TEXT_FIELDS, EvidenceSpan, LabelResult, Posting
from tests.ui.shoot import CURATED_DIR

CASES_FILE = Path(__file__).with_name("mock_cases.yaml")
MOCK_DIR = REPO_ROOT / "web" / "public" / "mock"


def hint_signals(posting: Posting, policy: Policy) -> list[dict[str, Any]]:
    out: list[dict[str, Any]] = []
    for section in policy.sections:
        for i, pattern in enumerate(section.hints):
            rx = re.compile(pattern, re.IGNORECASE)
            for fname in TEXT_FIELDS:
                for m in rx.finditer(posting.text_of(fname)):
                    if m.end() > m.start():
                        out.append(
                            {"section": section.id, "kind": "pattern", "field": fname, "detail": m.group(0),
                             "start": m.start(), "end": m.end(), "hint_index": i}
                        )
        for i, fh in enumerate(section.field_hints):
            value = getattr(posting, fh.field, None)
            hit = (fh.empty is True and not str(value or "").strip()) or (fh.equals is not None and value == fh.equals)
            if hit:
                what = "is empty" if fh.empty else f"is {str(fh.equals).lower()}"
                out.append(
                    {"section": section.id, "kind": "field", "field": fh.field, "detail": f"{fh.field} {what}",
                     "start": -1, "end": -1, "hint_index": i}
                )
    return out


def dev_postings() -> dict[str, tuple[Posting, int]]:
    df = load_split("dev_train")
    banned = set(fixed_eval_ids())
    rows = {}
    for posting, fraud in zip(to_postings(df), df["fraudulent"].tolist(), strict=True):
        if posting.job_id not in banned:
            rows[posting.job_id] = (posting, int(fraud))
    return rows


def locate(posting: Posting, field: str, quote: str, occurrence: int = 1) -> EvidenceSpan:
    text = posting.text_of(field)
    start = -1
    for _ in range(occurrence):
        start = text.find(quote, start + 1)
        if start < 0:
            raise SystemExit(f"job {posting.job_id}: quote not found in {field}: {quote!r}")
    span = EvidenceSpan(quote=quote, field=field, start=start, end=start + len(quote))
    assert text[span.start : span.end] == quote
    return span


def iso(ts: str, seconds: float = 0.0) -> str:
    t = dt.datetime.fromisoformat(ts) + dt.timedelta(seconds=seconds)
    return t.strftime("%Y-%m-%dT%H:%M:%SZ")


def short_hash(*parts: Any) -> str:
    return hashlib.sha256(json.dumps(parts, sort_keys=True, default=str).encode()).hexdigest()[:16]


def build_policies(spec: dict[str, Any]) -> dict[str, Policy]:
    base = load_policy("v1")
    out: dict[str, Policy] = {}
    for entry in spec["policies"]:
        parent = out.get(entry.get("parent_version") or "", base)
        data = parent.model_dump(mode="json")
        for key in ("status", "created_at", "published_at", "changelog", "parent_version", "decision"):
            if key in entry:
                data[key] = entry[key]
        data["version"] = entry["version"]
        sections = {s["id"]: s for s in data["sections"]}
        for sid, patch in (entry.get("change_sections") or {}).items():
            sections[sid].update(patch)
        for new in entry.get("add_sections") or []:
            sections[new["id"]] = new
        for sid in entry.get("remove_sections") or []:
            sections.pop(sid)
        data["sections"] = list(sections.values())
        if "edge_cases" in entry:
            data["edge_cases"] = entry["edge_cases"]
        out[entry["version"]] = Policy.model_validate(data)
    return out


def policy_meta(p: Policy, entry: dict[str, Any]) -> dict[str, Any]:
    archived = entry.get("archived_at")
    return {
        "updated_at": iso((p.published_at or p.created_at) + "T09:00:00Z"),
        "archived_at": archived,
        "created_by": entry.get("created_by", "admin"),
        "updated_by": entry.get("created_by", "admin"),
    }


def build_result(posting: Posting, entry: dict[str, Any], policy: Policy, label_id: int) -> dict[str, Any]:
    spans = []
    for ev in entry.get("evidence") or []:
        span = locate(posting, ev["field"], ev["quote"], ev.get("occurrence", 1))
        span.section = ev.get("section")
        spans.append(span)
    steps = [dict(s) for s in entry.get("route_steps") or []]
    for step in steps:
        if step["step"].startswith("tier0") and "outcome" not in step:
            hinted = sorted({s["section"] for s in hint_signals(posting, policy)})
            step["outcome"] = f"risk {entry.get('risk', 0):.2f}, hints {' '.join(hinted) or 'none'}"
    sections = entry.get("sections") if entry.get("sections") is not None else sorted({s.section for s in spans if s.section})
    for sid in sections:
        policy.section(sid)
    result = LabelResult(
        job_id=posting.job_id,
        label=entry["label"],
        policy_sections=sections,
        evidence=[s.quote for s in spans],
        rationale=entry.get("rationale", "").strip(),
        confidence=entry["confidence"],
        policy_version=policy.version,
        evidence_spans=spans,
        decided_by=entry.get("decided_by", steps[-1]["step"] if steps else ""),
        route=[s["step"] for s in steps],
        route_steps=steps,
        risk_score=entry.get("risk"),
        signals=hint_signals(posting, policy),
        injection_flags=entry.get("injection_flags") or [],
        cost_usd=round(sum(s.get("cost_usd", 0.0) for s in steps), 6),
        latency_ms=round(sum(s.get("latency_ms", 0.0) for s in steps), 1),
        input_tokens=entry.get("input_tokens", 0),
        output_tokens=entry.get("output_tokens", 0),
        cache_read_tokens=entry.get("cache_read_tokens", 0),
        errors=entry.get("errors") or [],
    )
    return provenance(result.model_dump(mode="json"), posting, entry, policy, label_id)


def provenance(out: dict[str, Any], posting: Posting, entry: dict[str, Any], policy: Policy, label_id: int) -> dict[str, Any]:
    return out | {
        "label_id": label_id,
        "labeled_at": entry["labeled_at"],
        "origin": entry.get("origin", "live"),
        "lane": entry.get("lane", "live"),
        "engine_hash": short_hash("engine", out["decided_by"]),
        "policy_hash": short_hash("policy", policy.content_hash()),
        "content_hash": short_hash("posting", posting.model_dump(mode="json")),
    }


def company_of(posting: Posting) -> str:
    first = (posting.company_profile or "").strip().splitlines()[0] if posting.company_profile.strip() else ""
    return first[:80]


def build(_: argparse.Namespace) -> None:
    spec = yaml.safe_load(CASES_FILE.read_text())
    policies = build_policies(spec)
    entries = {e["version"]: e for e in spec["policies"]}
    rows = dev_postings()
    postings: dict[str, Any] = {}
    labels: list[dict[str, Any]] = []
    label_id = 1000
    review_id = 500
    for case in spec["cases"]:
        jid = str(case["job_id"])
        gold: int | None
        if case.get("posting"):
            posting, gold, source, split = Posting(**case["posting"]), 1, "api", None
        elif jid in rows:
            (posting, gold), source, split = rows[jid], "seed", "dev_train"
        else:
            raise SystemExit(f"job {jid} is not in dev_train")
        first = (case.get("history") or [case])[0]
        received_at = iso(first["labeled_at"], -(sum(s.get("latency_ms", 0) for s in first.get("route_steps") or []) / 1000 + 0.4))
        results = []
        for k, entry in enumerate([*(case.get("history") or []), case]):
            label_id += 1
            entry = {**entry, "risk": case.get("risk"), "labeled_at": entry.get("labeled_at", case["labeled_at"])}
            if k > 0:
                entry.setdefault("origin", "relabel:42")
                entry.setdefault("lane", "backfill")
            results.append(build_result(posting, entry, policies[entry.get("policy_version", "v2")], label_id))
        current = results[-1]
        reviews = []
        if case.get("review"):
            review_id += 1
            r = case["review"]
            reviews.append({
                "id": review_id, "job_id": jid, "label_id": current["label_id"], "model_label": current["label"],
                "decision": r["decision"], "sections": r.get("sections", []), "note": r.get("note", ""),
                "outcome": "confirmed" if r["decision"] == current["label"] else "overturned",
                "reviewer": r.get("reviewer", "analyst"), "created_at": r["created_at"],
            })
        review = reviews[0] if reviews else None
        history = [r | {"current": r is current} for r in results][::-1]
        wait = 400.0 if current["lane"] == "live" else 41_800.0
        e2e = wait + current["latency_ms"]
        postings[jid] = {
            "job_id": jid,
            "posting": posting.model_dump(mode="json"),
            "status": "labeled",
            "result": current,
            "final_label": review["decision"] if review else current["label"],
            "review": review,
            "reviews": reviews,
            "history": history,
            "timing": {
                "received_at": received_at, "labeled_at": current["labeled_at"], "lane": current["lane"],
                "queue_wait_ms": round(max(0.0, e2e - current["latency_ms"]), 1), "e2e_ms": round(e2e, 1),
                "engine_latency_ms": current["latency_ms"],
            },
            "content_hash": current["content_hash"],
            "source": source,
            "split": split,
            "gold": gold,
            "received_at": received_at,
            "updated_at": received_at,
        }
        labels.append({
            "job_id": jid,
            "title": posting.title,
            "company": company_of(posting),
            "label": current["label"],
            "label_id": current["label_id"],
            "policy_sections": current["policy_sections"],
            "confidence": current["confidence"],
            "risk_score": current["risk_score"],
            "decided_by": current["decided_by"],
            "policy_version": current["policy_version"],
            "labeled_at": current["labeled_at"],
            "received_at": received_at,
            "review_status": review["outcome"] if review else "unreviewed",
            "effective_label": review["decision"] if review else current["label"],
            "effective_sections": list(dict.fromkeys(review["sections"])) if review else current["policy_sections"],
            "last_reviewed_at": review["created_at"] if review else None,
            "injection": bool(current["injection_flags"]),
            "errors": bool(current["errors"]),
            "source": source,
        })
    labels.sort(key=lambda r: (r["received_at"], r["job_id"]), reverse=True)

    relabel = relabel_fixture(spec.get("relabel") or {})
    full, summaries = {}, []
    for v, p in policies.items():
        meta = policy_meta(p, entries[v])
        full[v] = p.model_dump(mode="json") | {"rendered": p.render(), "yaml": dump_policy(p), "content_hash": p.content_hash(),
                                               "updated_at": meta["updated_at"], "archived_at": meta["archived_at"]}
        summaries.append({
            "version": v, "status": p.status, "parent_version": p.parent_version, "created_at": p.created_at,
            "published_at": p.published_at, "changelog": p.changelog, "content_hash": p.content_hash(),
            "sections": p.section_ids, "title": p.title, **meta,
        })
    diffs = {v: diff(policies[p.parent_version], p).model_dump(mode="json") | {"global_change": diff(policies[p.parent_version], p).global_change}
             for v, p in policies.items() if p.parent_version}

    active = next(v for v, p in policies.items() if p.status == "published")
    draft = [v for v, p in policies.items() if p.status == "draft"][-1]
    out = CURATED_DIR
    out.mkdir(parents=True, exist_ok=True)
    write(out / "labels.json", {"items": labels, "next_cursor": None, "sort": "newest", "stable": True})
    write(out / "postings.json", postings)
    write(out / "policies.json", summaries[::-1])
    write(out / "policy_versions.json", full)
    write(out / "policy_diffs.json", diffs)
    write(out / "stats.json", stats(labels, postings, spec))
    write(out / "health.json", health(active))
    write(out / "drift.json", None)
    write(out / "relabel.json", relabel)
    write(out / "dry_runs.json", dry_runs(spec, postings, policies[draft], policies[active]))
    write(out / "meta.json", {
        "kind": "curated",
        "source": f"{CASES_FILE.relative_to(REPO_ROOT)}: hand-written labels, reviews, a paused re-label and a dry run over real "
                  "dev_train postings, for the browser tests' edge states (never the public demo)",
        "tool": "python -m tests.ui.mockdata build",
        "reviews": sum(len(p["reviews"]) for p in postings.values()),
    })
    print(f"wrote {len(labels)} cases, {len(policies)} policy versions to {out.relative_to(REPO_ROOT)}")


def health(active: str) -> dict[str, Any]:
    engine = "offline sample (bundled outcomes)"
    worker = {"worker_id": "offline", "engine": engine, "engine_status": "ok", "engine_error": None, "engine_attempts": 1, "threads": 1,
              "in_flight": 0, "last_seen_s": 0}
    return {"status": "ok", "reason": None, "ok": True, "db": "ok", "queue_depth": 0, "engine": engine, "engine_status": "ok",
            "engine_error": None, "workers": [worker], "active_policy": active}


def over_error_cap(n: int, item_errors: int, share: float) -> bool:
    return n >= math.ceil(1 / share) and item_errors > share * n


def relabel_fixture(r: dict[str, Any]) -> dict[str, Any]:
    if not r:
        return {}
    r = dict(r)
    share = r.pop("error_max_share")
    chunk = r.pop("breaker_chunk", None)
    paused_at = r.pop("paused_at", None)
    paused = r["status"] == "paused"
    detail = None
    if chunk:
        n, errors = chunk["n"], chunk["item_errors"]
        if over_error_cap(n, errors, share) != paused:
            raise SystemExit("mock_cases.yaml: a re-label is paused exactly when its chunk is over the item-error cap")
        detail = {"chunk": chunk["chunk"], "n": n, "item_errors": errors, "share": round(errors / n, 4), "from_chunk": 1}
    elif paused:
        raise SystemExit("mock_cases.yaml: a paused re-label needs the chunk that tripped its breaker (breaker_chunk)")
    r["breaker"] = {"error_max_share": share, "trips": int(paused), "from_chunk": 1, "paused_at": paused_at if paused else None,
                    "paused_reason": "breaker" if paused else None, "detail": detail if paused else None}
    return r


def percentiles(values: list[float]) -> dict[str, float | int]:
    v = sorted(values)
    if not v:
        return {"p50": 0.0, "p95": 0.0, "n": 0}
    pick = lambda q: v[min(len(v) - 1, round(q * (len(v) - 1)))]
    return {"p50": round(pick(0.5), 1), "p95": round(pick(0.95), 1), "n": len(v)}


def stats(labels: list[dict[str, Any]], postings: dict[str, Any], spec: dict[str, Any]) -> dict[str, Any]:
    by_label: dict[str, int] = {}
    by_section: dict[str, int] = {}
    by_decided: dict[str, int] = {}
    for r in labels:
        by_label[r["label"]] = by_label.get(r["label"], 0) + 1
        for s in r["policy_sections"]:
            by_section[s] = by_section.get(s, 0) + 1
        by_decided[r["decided_by"]] = by_decided.get(r["decided_by"], 0) + 1
    cost = sum(p["result"]["cost_usd"] for p in postings.values())
    live = [p["timing"]["e2e_ms"] for p in postings.values() if p["timing"]["lane"] == "live"]
    engine = [p["timing"]["engine_latency_ms"] for p in postings.values()]
    reviewed = [r for r in labels if r["review_status"] != "unreviewed"]
    queue = spec.get("stats", {}).get("queue", {"live": 0, "backfill": 0, "failed": 0})
    return {
        "by_label": by_label,
        "by_section": dict(sorted(by_section.items())),
        "by_decided_by": by_decided,
        "queue": queue | {"oldest_live_wait_s": 0.4, "detail": {
            "live": {"queued": queue["live"], "leased": 0, "dead": 0},
            "backfill": {"queued": queue["backfill"], "leased": 0, "dead": queue.get("failed", 0)},
        }},
        "cost_usd_24h": round(cost, 6),
        "labels_24h": len(labels),
        "cost_per_1k_usd": round(cost / len(labels) * 1000, 4) if labels else None,
        "latency_ms": percentiles(live),
        "within_60s_share": round(sum(1 for x in live if x <= 60_000) / len(live), 4) if live else None,
        "engine_latency_ms": percentiles(engine),
        "review_rate": round(by_label.get("NEEDS_REVIEW", 0) / len(labels), 4),
        "reviewed": len(reviewed),
        "overturn_rate": round(sum(1 for r in reviewed if r["review_status"] == "overturned") / max(1, len(reviewed)), 4),
        "postings": len(labels),
    }


def label_metrics(labels: list[str], gold: list[int]) -> dict[str, Any]:
    import numpy as np

    from labeler.metrics import Confusion, binary_scores

    counts = {k: labels.count(k) for k in ("VIOLATING", "NEEDS_REVIEW", "ALLOWED")}
    g, p = np.array(gold), np.array(labels)
    return {
        "n": len(labels),
        "by_label": counts,
        "review_rate": round(counts["NEEDS_REVIEW"] / len(labels), 4),
        "n_gold": len(gold),
        "flagged": {k: round(v, 4) for k, v in binary_scores(g, p, "flagged").items()},
        "strict": {k: round(v, 4) for k, v in binary_scores(g, p, "strict").items()},
        "confusion": {str(k): v for k, v in Confusion.build(gold, labels).counts.items()},
    }


def dry_runs(spec: dict[str, Any], postings: dict[str, Any], draft: Policy, active: Policy) -> dict[str, Any]:
    t = spec.get("dry_run") or {}
    outcome = dry_run_outcome(spec, postings)
    run_id = int(t.get("id", 6))
    zero = {k: 0 for k in ("tier0", "tier1", "tier2", "other")}
    run = {
        "id": run_id, "dry_run_id": run_id, "policy_version": draft.version, "policy_hash": draft.content_hash(),
        "baseline_version": active.version, "baseline": "rerun", "sample": "dev_val", "limit": 200, "status": "done",
        "total": outcome["total"], "done": outcome["total"], "failed": 0, "cost_usd": outcome["cost_usd"],
        "created_at": t.get("created_at", "2026-12-09T08:00:00Z"), "finished_at": t.get("finished_at", "2026-12-09T08:01:12Z"),
        "changed": outcome["changed"], "changed_total": outcome["changed_total"], "metrics_old": outcome["metrics_old"],
        "metrics_new": outcome["metrics_new"], "comparison": outcome["comparison"], "kind": "policy", "lane": "backfill",
        "cancelled_by": None, "item_errors": {"new": zero, "old": zero, "items_with_errors": 0, "failed": 0},
        "population": outcome["total"], "relabel_spec": None, "baseline_hash": active.content_hash(), "created_by": "admin",
    }
    items = {}
    for c in outcome["changed"]:
        p = postings[c["job_id"]]
        items[c["job_id"]] = {"job_id": c["job_id"], "status": "done", "gold": p["gold"], "old": p["result"],
                              "new": p["result"] | {"label": c["new_label"], "policy_sections": c["new_sections"],
                                                    "policy_version": draft.version}}
    return {"runs": [run], "items": {str(run_id): items}}


def dry_run_outcome(spec: dict[str, Any], postings: dict[str, Any]) -> dict[str, Any]:
    import numpy as np

    from labeler.metrics import paired_bootstrap_delta

    t = spec.get("dry_run") or {}
    moved = {c["job_id"]: c for c in t.get("changed", [])}
    ids = sorted(postings, key=lambda j: (len(j), j))
    old = [postings[j]["result"]["label"] for j in ids]
    new = [moved[j]["new_label"] if j in moved else postings[j]["result"]["label"] for j in ids]
    gold = [int(postings[j]["gold"]) for j in ids]
    comparison: dict[str, Any] = {
        "n": len(ids),
        "changed": len(moved),
        "transitions": {f"{a}->{b}": sum(1 for x, y in zip(old, new, strict=True) if (x, y) == (a, b))
                        for a, b in {(x, y) for x, y in zip(old, new, strict=True) if x != y}},
    }
    for mode in ("flagged", "strict"):
        d = paired_bootstrap_delta(np.array(gold), np.array(old), np.array(new), mode)
        comparison[f"delta_f1_{mode}"] = {k: round(v, 4) for k, v in d.items()}
    changed = [c | {"title": postings[c["job_id"]]["posting"]["title"], "gold": postings[c["job_id"]]["gold"]} for c in t.get("changed", [])]
    return {
        "changed": changed,
        "changed_total": len(changed),
        "total": len(ids),
        "metrics_old": label_metrics(old, gold),
        "metrics_new": label_metrics(new, gold),
        "comparison": comparison,
        "cost_usd": t.get("cost_usd", 0.0),
    }


def write(path: Path, data: Any) -> None:
    path.write_text(json.dumps(data, indent=1, ensure_ascii=False) + "\n")


def candidates(args: argparse.Namespace) -> None:
    policy = load_policy("v1")
    rows = dev_postings()
    shown = 0
    for jid, (posting, fraud) in rows.items():
        if args.fraud and not fraud:
            continue
        if args.benign and fraud:
            continue
        sigs = [s for s in hint_signals(posting, policy) if s["kind"] == "pattern"]
        secs = sorted({s["section"] for s in sigs})
        if args.section and args.section not in secs:
            continue
        if len(secs) < args.min_sections:
            continue
        if args.grep and not re.search(args.grep, posting.full_text(), re.IGNORECASE):
            continue
        n = len(posting.full_text())
        if n > args.max_chars:
            continue
        print(f"{jid:>6} fraud={fraud} chars={n:>5} secs={','.join(secs) or '-':<14} {posting.title[:60]}")
        for s in sigs[:4]:
            print(f"         {s['section']} {s['field']}: {s['detail'][:90]!r}")
        shown += 1
        if shown >= args.limit:
            break


def show(args: argparse.Namespace) -> None:
    posting, fraud = dev_postings()[str(args.job_id)]
    print(f"job {posting.job_id} fraud={fraud}")
    for f in (*TEXT_FIELDS, *META_FIELDS):
        print(f"--- {f}: {posting.text_of(f)}")


def main(argv: list[str] | None = None) -> None:
    ap = argparse.ArgumentParser(prog="python -m tests.ui.mockdata")
    sub = ap.add_subparsers(dest="cmd", required=True)
    c = sub.add_parser("candidates")
    c.add_argument("--fraud", action="store_true")
    c.add_argument("--benign", action="store_true")
    c.add_argument("--section")
    c.add_argument("--grep")
    c.add_argument("--min-sections", type=int, default=0)
    c.add_argument("--max-chars", type=int, default=4000)
    c.add_argument("--limit", type=int, default=20)
    s = sub.add_parser("show")
    s.add_argument("job_id")
    sub.add_parser("build")
    args = ap.parse_args(argv)
    {"candidates": candidates, "show": show, "build": build}[args.cmd](args)


if __name__ == "__main__":
    sys.exit(main())
