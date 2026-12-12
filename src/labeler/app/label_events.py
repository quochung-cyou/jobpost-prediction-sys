from __future__ import annotations

from typing import Any

from labeler.app import events
from labeler.app.db import Connection, Row
from labeler.schemas import LabelResult

TIERS = ("tier0", "tier1", "tier2")
MODEL_TIERS = ("tier1", "tier2")
LABEL_TYPE = "label.written"
REVIEW_TYPE = "review.written"


def tier_of(decided_by: str | None) -> str:
    return (decided_by or "none").split(":", 1)[0] or "none"


def cause_of(origin: str | None) -> str:
    head = (origin or "").split(":", 1)[0]
    return {"relabel": "relabel", "reused": "reuse", "seed": "seed"}.get(head, "label")


def tier_usage(result: LabelResult) -> dict[str, dict[str, float]]:
    out: dict[str, dict[str, float]] = {}
    for s in result.route_steps:
        tier = s.step.split("-", 1)[0]
        if tier not in TIERS or s.outcome == "unavailable":
            continue
        t = out.setdefault(tier, {"cost_usd": 0.0, "latency_ms": 0.0})
        t["cost_usd"] += float(s.cost_usd)
        t["latency_ms"] += float(s.latency_ms)
    return out


def label_payload(result: LabelResult, *, label_id: int, origin: str, lane: str | None, policy_epoch: int, engine_hash: str,
                  labeled_at: str, queue_wait_ms: float | None, e2e_ms: float | None, posting: Row | None,
                  current: bool, held: bool, effective_label: str | None) -> dict[str, Any]:
    usage = tier_usage(result)
    out: dict[str, Any] = {
        "event_id": f"label:{label_id}",
        "kind": "label",
        "job_id": result.job_id,
        "label_id": label_id,
        "review_id": None,
        "label": result.label.value,
        "policy_sections": list(dict.fromkeys(result.policy_sections)),
        "policy_version": result.policy_version,
        "policy_epoch": int(policy_epoch),
        "decided_by": result.decided_by,
        "tier": tier_of(result.decided_by),
        "confidence": float(result.confidence),
        "risk_score": result.risk_score,
        "cost_usd": float(result.cost_usd),
        "engine_latency_ms": float(result.latency_ms),
        "queue_wait_ms": queue_wait_ms,
        "e2e_latency_ms": e2e_ms,
        "tiers": [t for t in TIERS if t in usage],
        "cause": cause_of(origin),
        "current": bool(current),
        "held": bool(held),
        "effective_label": effective_label,
        "origin": origin,
        "lane": lane,
        "source": posting["source"] if posting is not None else None,
        "submitted_at": posting["received_at"] if posting is not None else None,
        "labeled_at": labeled_at,
        "event_at": labeled_at,
        "engine_hash": engine_hash,
        "verdict": None,
        "overturned": None,
        "note_length": None,
    }
    for t in MODEL_TIERS:
        out[f"{t}_cost_usd"] = usage[t]["cost_usd"] if t in usage else 0.0
    for t in TIERS:
        out[f"{t}_latency_ms"] = usage[t]["latency_ms"] if t in usage else None
    return out


def review_payload(review: dict[str, Any], label_row: Row, posting: Row | None, *, current: bool,
                   effective_label: str | None) -> dict[str, Any]:
    return {
        "event_id": f"review:{review['id']}",
        "kind": "review",
        "job_id": review["job_id"],
        "label_id": int(label_row["id"]),
        "review_id": int(review["id"]),
        "label": label_row["label"],
        "policy_sections": list(review["sections"]),
        "policy_version": label_row["policy_version"],
        "policy_epoch": int(label_row["policy_epoch"] or 0),
        "decided_by": label_row["decided_by"],
        "tier": tier_of(label_row["decided_by"]),
        "confidence": float(label_row["confidence"]),
        "risk_score": label_row["risk_score"],
        "cost_usd": 0.0,
        "tier1_cost_usd": 0.0,
        "tier2_cost_usd": 0.0,
        "tier0_latency_ms": None,
        "tier1_latency_ms": None,
        "tier2_latency_ms": None,
        "engine_latency_ms": None,
        "queue_wait_ms": None,
        "e2e_latency_ms": None,
        "tiers": [],
        "cause": "review",
        "current": bool(current),
        "held": False,
        "effective_label": effective_label,
        "origin": label_row["origin"],
        "lane": label_row["lane"],
        "source": posting["source"] if posting is not None else None,
        "submitted_at": posting["received_at"] if posting is not None else None,
        "labeled_at": label_row["labeled_at"],
        "event_at": review["created_at"],
        "engine_hash": label_row["engine_hash"],
        "verdict": review["decision"],
        "overturned": review["outcome"] == "overturned",
        "note_length": len(review.get("note") or ""),
    }


def _posting(c: Connection, job_id: str) -> Row | None:
    return c.execute("SELECT source, received_at, current_label_id FROM postings WHERE job_id = ?", (job_id,)).fetchone()


def _effective(c: Connection, job_id: str) -> str | None:
    row = c.execute("SELECT l.* FROM postings p JOIN labels l ON l.id = p.current_label_id "
                    "WHERE p.job_id = ? AND l.content_hash = p.content_hash", (job_id,)).fetchone()
    return events.effective_label(c, row) if row is not None else None


def label_written(c: Connection, result: LabelResult, *, current: bool, held: bool, **row: Any) -> int:
    payload = label_payload(result, posting=_posting(c, result.job_id), current=current, held=held,
                            effective_label=_effective(c, result.job_id), **row)
    return events.emit(c, LABEL_TYPE, "posting", result.job_id, payload)


def review_written(c: Connection, review: dict[str, Any], label_row: Row) -> int:
    posting = _posting(c, review["job_id"])
    current = posting is not None and posting["current_label_id"] == label_row["id"]
    payload = review_payload(review, label_row, posting, current=current, effective_label=_effective(c, review["job_id"]))
    return events.emit(c, REVIEW_TYPE, "posting", review["job_id"], payload)
