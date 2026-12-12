from __future__ import annotations

import datetime as dt
import json
import math
from collections import Counter
from typing import Any

from labeler.app.db import Connection, Row
from labeler.app.repositories import _percentiles
from labeler.schemas import TEXT_FIELDS, Posting
from labeler.sources import FIELDS, STRING_FIELDS

RISK_EDGES = (0.0, 0.01, 0.02, 0.05, 0.1, 0.2, 0.3, 0.5, 0.7, 1.0)
CONFIDENCE_EDGES = tuple(round(i / 10, 1) for i in range(11))
PSI_FLOOR = 1e-4
NOT_STORED = {
    "language": "no language detection is stored with a posting",
    "link_domains": "links are not fetched (and EMSCAD masks URLs); no domain or redirect host is stored",
    "templated_share": "postings are not fingerprinted into template clusters",
}


def _iso(t: dt.datetime) -> str:
    return t.astimezone(dt.UTC).isoformat(timespec="milliseconds").replace("+00:00", "Z")


def histogram(values: list[float], edges: tuple[float, ...]) -> list[float]:
    counts = [0] * (len(edges) - 1)
    for v in values:
        for i in range(len(counts)):
            if v < edges[i + 1] or i == len(counts) - 1:
                counts[i] += 1
                break
    n = len(values)
    return [c / n for c in counts] if n else [0.0] * len(counts)


def psi(window: list[float], baseline: list[float]) -> float:
    total = 0.0
    for w, b in zip(window, baseline, strict=True):
        w, b = max(w, PSI_FLOOR), max(b, PSI_FLOOR)
        total += (w - b) * math.log(w / b)
    return total


def _rows(c: Connection, start: str, end: str, source: str | None = None) -> list[Row]:
    where, args = "", [start, end]
    if source is not None:
        where = " AND p.source = ?"
        args.append(source)
    return c.execute(
        "SELECT l.label, l.decided_by, l.risk_score, l.confidence, l.cost_usd, l.engine_latency_ms, l.result, l.labeled_at, "
        "CASE WHEN p.content_hash = l.content_hash THEN p.content END AS content "
        "FROM labels l LEFT JOIN postings p ON p.job_id = l.job_id "
        "WHERE l.labeled_at > ? AND l.labeled_at <= ? AND l.origin NOT LIKE 'relabel:%' AND l.origin NOT LIKE 'reused:%'" + where,
        args,
    ).fetchall()


def _summarise(rows: list[Row]) -> dict[str, Any]:
    s: dict[str, Any] = {
        "n": len(rows),
        "labels": Counter(),
        "decided_by": Counter(),
        "sections": Counter(),
        "reasons": Counter(),
        "tier2": 0,
        "escalated": 0,
        "repaired": 0,
        "injection": 0,
        "errors": 0,
        "risk": [],
        "confidence": [],
        "cost": [],
        "tokens": [],
        "engine_ms": [],
        "chars": [],
        "missing": Counter(),
        "not_provided": Counter(),
        "with_content": 0,
    }
    for r in rows:
        res = json.loads(r["result"])
        route = res.get("route", [])
        s["labels"][r["label"]] += 1
        s["decided_by"][(r["decided_by"] or "unknown").split(":", 1)[0]] += 1
        s["sections"].update(set(res.get("policy_sections", [])))
        s["tier2"] += any(x.startswith("tier2") for x in route)
        esc = [x for x in route if x.startswith("escalate:")]
        s["escalated"] += bool(esc)
        s["reasons"].update({reason for x in esc for reason in x.split(":", 1)[1].split(",") if reason})
        s["repaired"] += any(x.endswith(":repaired") or ":repaired:" in x for x in route)
        s["injection"] += bool(res.get("injection_flags"))
        s["errors"] += bool(res.get("errors"))
        if r["risk_score"] is not None:
            s["risk"].append(float(r["risk_score"]))
        s["confidence"].append(float(r["confidence"]))
        s["cost"].append(float(r["cost_usd"]))
        s["tokens"].append(int(res.get("input_tokens", 0)) + int(res.get("output_tokens", 0)) + int(res.get("cache_read_tokens", 0)))
        s["engine_ms"].append(float(r["engine_latency_ms"]))
        if r["content"]:
            p = Posting.model_validate_json(r["content"])
            s["with_content"] += 1
            s["chars"].append(float(sum(len(p.text_of(f)) for f in TEXT_FIELDS)))
            s["not_provided"].update(f for f in FIELDS if getattr(p, f) is None)
            s["missing"].update(f for f in STRING_FIELDS if getattr(p, f) is not None and not p.text_of(f).strip())
            s["missing"]["no_company_logo"] += p.has_company_logo is False
    return s


def _share(part: float, n: int) -> float | None:
    return round(part / n, 4) if n else None


def _cmp(w: float | None, b: float | None) -> dict[str, float | None]:
    return {"window": w, "baseline": b, "delta": round(w - b, 4) if w is not None and b is not None else None}


def _mix(w: dict, b: dict, key: str, keys: list[str] | None = None) -> dict[str, dict]:
    names = keys or sorted(set(w[key]) | set(b[key]))
    return {k: _cmp(_share(w[key][k], w["n"]), _share(b[key][k], b["n"])) for k in names}


def _mean(v: list[float]) -> float | None:
    return round(sum(v) / len(v), 6) if v else None


def _distribution(w: list[float], b: list[float], edges: tuple[float, ...]) -> dict[str, Any]:
    hw, hb = histogram(w, edges), histogram(b, edges)
    return {
        "edges": list(edges),
        "window": [round(x, 4) for x in hw],
        "baseline": [round(x, 4) for x in hb],
        "psi": round(psi(hw, hb), 4) if w and b else None,
        "n": {"window": len(w), "baseline": len(b)},
    }


def drift(c: Connection, *, window_days: float = 1.0, baseline_days: float = 28.0, now: dt.datetime | None = None,
          source: str | None = None) -> dict[str, Any]:
    if window_days <= 0 or baseline_days <= 0:
        raise ValueError("window_days and baseline_days must be positive")
    end = now or dt.datetime.now(dt.UTC)
    w_from = end - dt.timedelta(days=window_days)
    b_from = w_from - dt.timedelta(days=baseline_days)
    w = _summarise(_rows(c, _iso(w_from), _iso(end), source))
    b = _summarise(_rows(c, _iso(b_from), _iso(w_from), source))
    wn, bn = w["n"], b["n"]
    return {
        "window": {"from": _iso(w_from), "to": _iso(end), "labels": wn},
        "baseline": {"from": _iso(b_from), "to": _iso(w_from), "labels": bn},
        "source": source,
        "population": "labels of new content (live, backfill, seed); re-label rows and re-stored copies excluded",
        "label_mix": _mix(w, b, "labels", ["VIOLATING", "ALLOWED", "NEEDS_REVIEW"]),
        "needs_review_rate": _cmp(_share(w["labels"]["NEEDS_REVIEW"], wn), _share(b["labels"]["NEEDS_REVIEW"], bn)),
        "decided_by": _mix(w, b, "decided_by"),
        "tier2_rate": _cmp(_share(w["tier2"], wn), _share(b["tier2"], bn)),
        "escalation_rate": _cmp(_share(w["escalated"], wn), _share(b["escalated"], bn)),
        "escalation_reasons": _mix(w, b, "reasons"),
        "repair_rate": _cmp(_share(w["repaired"], wn), _share(b["repaired"], bn)),
        "section_hit_rates": _mix(w, b, "sections"),
        "injection_flag_rate": _cmp(_share(w["injection"], wn), _share(b["injection"], bn)),
        "item_error_rate": _cmp(_share(w["errors"], wn), _share(b["errors"], bn)),
        "risk": _distribution(w["risk"], b["risk"], RISK_EDGES)
        | {"missing": _cmp(_share(wn - len(w["risk"]), wn), _share(bn - len(b["risk"]), bn))},
        "confidence": _distribution(w["confidence"], b["confidence"], CONFIDENCE_EDGES),
        "posting_chars": {"window": _percentiles(w["chars"]), "baseline": _percentiles(b["chars"])},
        "missingness": {
            k: _cmp(_share(w["missing"][k], w["with_content"]), _share(b["missing"][k], b["with_content"]))
            for k in (*STRING_FIELDS, "no_company_logo")
        },
        "not_provided": {
            k: _cmp(_share(w["not_provided"][k], w["with_content"]), _share(b["not_provided"][k], b["with_content"]))
            for k in FIELDS
        },
        "content_unavailable": {"window": wn - w["with_content"], "baseline": bn - b["with_content"]},
        "model": {
            "cost_per_label_usd": _cmp(_mean(w["cost"]), _mean(b["cost"])),
            "tokens_per_label": _cmp(_mean(w["tokens"]), _mean(b["tokens"])),
            "engine_latency_ms": {"window": _percentiles(w["engine_ms"]), "baseline": _percentiles(b["engine_ms"])},
        },
        "not_available": NOT_STORED,
    }
