from __future__ import annotations

from typing import Any, Literal

from pydantic import BaseModel, ConfigDict


class _Model(BaseModel):
    model_config = ConfigDict(extra="forbid")


class MarketEvidenceSpan(_Model):
    quote: str
    field: str
    start: int
    end: int
    section: str | None = None


class MarketResult(_Model):
    job_id: str
    label: str
    policy_sections: list[str]
    evidence: list[str]
    evidence_spans: list[MarketEvidenceSpan]
    confidence: float
    risk_score: float | None
    policy_version: str
    labeled_at: str | None
    content_hash: str | None


class MarketReview(_Model):
    decision: str
    sections: list[str]
    outcome: str
    reviewed_at: str


class MarketHistoryItem(_Model):
    label: str
    policy_sections: list[str]
    confidence: float
    policy_version: str
    labeled_at: str | None
    content_hash: str | None
    current: bool


class MarketPosting(_Model):
    job_id: str
    status: str
    posting: dict[str, Any]
    result: MarketResult | None
    final_label: str | None
    label_state: str
    review: MarketReview | None
    reviews: list[MarketReview]
    history: list[MarketHistoryItem]
    content_hash: str
    received_at: str
    updated_at: str


class MarketSubmit(_Model):
    job_id: str
    status: str
    action: str
    content_hash: str
    lane: Literal["live", "backfill"]
    result: MarketResult | None = None


class MarketBatchRejected(_Model):
    index: int
    error: str


class MarketBatch(_Model):
    batch_id: str
    accepted: int
    rejected: list[MarketBatchRejected]
    job_ids: list[str]
    actions: dict[str, int]
    lane: Literal["live", "backfill"]


class MarketBatchStatus(_Model):
    batch_id: str
    total: int
    labeled: int
    failed: int
    pending: int
    rejected: int
    priority: str
    created_at: str


class MarketMe(_Model):
    name: str
    role: str
    kid: str
    auth: bool
    expires_at: float | None


def _pick(model: type[_Model], data: dict[str, Any]) -> dict[str, Any]:
    return model.model_validate({k: data.get(k) for k in model.model_fields}).model_dump(mode="json")


def result_view(result: dict[str, Any] | None) -> dict[str, Any] | None:
    if result is None:
        return None
    spans = [_pick(MarketEvidenceSpan, s) for s in result.get("evidence_spans") or []]
    data = result | {"job_id": str(result.get("job_id", "")), "evidence_spans": spans,
                     "evidence": list(result.get("evidence") or []), "policy_sections": list(result.get("policy_sections") or [])}
    return _pick(MarketResult, data)


def review_view(review: dict[str, Any] | None) -> dict[str, Any] | None:
    if review is None:
        return None
    return _pick(MarketReview, review | {"reviewed_at": review["created_at"]})


def posting_view(body: dict[str, Any]) -> dict[str, Any]:
    history = [_pick(MarketHistoryItem, h | {"policy_sections": list(h.get("policy_sections") or [])}) for h in body.get("history") or []]
    posting = dict(body["posting"])
    out = {
        "job_id": body["job_id"],
        "status": body["status"],
        "posting": posting,
        "result": result_view(body.get("result")),
        "final_label": body.get("final_label"),
        "label_state": body["label_state"],
        "review": review_view(body.get("review")),
        "reviews": [review_view(r) for r in body.get("reviews") or []],
        "history": history,
        "content_hash": body["content_hash"],
        "received_at": body["received_at"],
        "updated_at": body["updated_at"],
    }
    return MarketPosting.model_validate(out).model_dump(mode="json")
