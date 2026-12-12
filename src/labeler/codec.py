from __future__ import annotations

from dataclasses import asdict
from typing import Any

from labeler.agent.reconcile import Decision, SectionResult
from labeler.agent.runtime import AgentRun, Clock
from labeler.agent.schema import AgentOutput, Quote, SectionAssessment
from labeler.agent.verify import QuoteCheck
from labeler.llm.client import CallUsage
from labeler.pipeline import CascadeState, TierCall
from labeler.prefilter.base import PrefilterOutput, Signal
from labeler.schemas import EvidenceSpan, Label, LabelResult, RouteStep
from labeler.security.injection import Hit, InjectionReport


def _span(d: dict | None) -> EvidenceSpan | None:
    return EvidenceSpan.model_validate(d) if d is not None else None


def quote_check_to_dict(c: QuoteCheck) -> dict:
    return {"field": c.field, "quote": c.quote, "section": c.section, "reason": c.reason,
            "span": c.span.model_dump(mode="json") if c.span is not None else None}


def quote_check_from_dict(d: dict) -> QuoteCheck:
    return QuoteCheck(field=d["field"], quote=d["quote"], section=d.get("section"), span=_span(d.get("span")), reason=d.get("reason", ""))


def decision_to_dict(d: Decision) -> dict:
    return {
        "label": d.label.value,
        "rule_label": d.rule_label.value,
        "model_label": d.model_label.value,
        "confidence": d.confidence,
        "rationale": d.rationale,
        "injection_attempt": d.injection_attempt,
        "reasons": list(d.reasons),
        "sections": [
            {
                "section": s.section,
                "model_applies": s.model_applies,
                "applies": s.applies,
                "spans": [sp.model_dump(mode="json") for sp in s.spans],
                "failed": [quote_check_to_dict(c) for c in s.failed],
                "absent_verified": list(s.absent_verified),
                "reasoning": s.reasoning,
            }
            for s in d.sections
        ],
    }


def decision_from_dict(d: dict) -> Decision:
    return Decision(
        label=Label(d["label"]),
        rule_label=Label(d["rule_label"]),
        model_label=Label(d["model_label"]),
        confidence=d["confidence"],
        rationale=d["rationale"],
        injection_attempt=d["injection_attempt"],
        reasons=list(d["reasons"]),
        sections=[
            SectionResult(
                section=s["section"],
                model_applies=s["model_applies"],
                applies=s["applies"],
                spans=[EvidenceSpan.model_validate(sp) for sp in s["spans"]],
                failed=[quote_check_from_dict(c) for c in s["failed"]],
                absent_verified=list(s["absent_verified"]),
                reasoning=s["reasoning"],
            )
            for s in d["sections"]
        ],
    )


def output_to_dict(o: AgentOutput) -> dict:
    return asdict(o)


def output_from_dict(d: dict) -> AgentOutput:
    return AgentOutput(
        sections=[
            SectionAssessment(
                section=s["section"],
                applies=s["applies"],
                evidence=[Quote(**q) for q in s["evidence"]],
                absent_fields=list(s["absent_fields"]),
                reasoning=s["reasoning"],
            )
            for s in d["sections"]
        ],
        label=d["label"],
        rationale=d["rationale"],
        confidence=d["confidence"],
        injection_attempt=d["injection_attempt"],
    )


def run_to_dict(r: AgentRun) -> dict:
    return {
        "role": r.role,
        "model": r.model,
        "status": r.status,
        "decision": decision_to_dict(r.decision) if r.decision is not None else None,
        "output": output_to_dict(r.output) if r.output is not None else None,
        "calls": [c.to_dict() for c in r.calls],
        "errors": list(r.errors),
        "repaired": r.repaired,
        "tool_calls": [dict(t) for t in r.tool_calls],
        "call_tags": list(r.call_tags),
        "call_notes": list(r.call_notes),
    }


def run_from_dict(d: dict) -> AgentRun:
    return AgentRun(
        role=d["role"],
        model=d["model"],
        status=d["status"],
        decision=decision_from_dict(d["decision"]) if d.get("decision") is not None else None,
        output=output_from_dict(d["output"]) if d.get("output") is not None else None,
        calls=[CallUsage(**c) for c in d["calls"]],
        errors=list(d["errors"]),
        repaired=d["repaired"],
        tool_calls=[dict(t) for t in d["tool_calls"]],
        call_tags=list(d["call_tags"]),
        call_notes=list(d["call_notes"]),
    )


def hints_to_dict(h: PrefilterOutput | None) -> dict | None:
    if h is None:
        return None
    return {"risk": h.risk, "model_scores": dict(h.model_scores), "signals": [s.to_dict() for s in h.signals], "latency_ms": h.latency_ms}


def hints_from_dict(d: dict | None) -> PrefilterOutput | None:
    if d is None:
        return None
    return PrefilterOutput(
        risk=d["risk"], model_scores=dict(d["model_scores"]), signals=[Signal(**s) for s in d["signals"]], latency_ms=d["latency_ms"]
    )


def report_to_dict(r: InjectionReport) -> dict:
    return {"hits": [h.to_dict() for h in r.hits], "hidden_chars": dict(r.hidden_chars)}


def report_from_dict(d: dict) -> InjectionReport:
    return InjectionReport(hits=[Hit(**h) for h in d["hits"]], hidden_chars=dict(d["hidden_chars"]))


def call_to_dict(c: TierCall | None) -> dict | None:
    return asdict(c) if c is not None else None


def call_from_dict(d: dict | None) -> TierCall | None:
    return TierCall(**d) if d is not None else None


def state_to_dict(s: CascadeState) -> dict[str, Any]:
    return {
        "clock": s.clock.snapshot(),
        "route": list(s.route),
        "steps": [st.model_dump(mode="json") for st in s.steps],
        "errors": list(s.errors),
        "hints": hints_to_dict(s.hints),
        "report": report_to_dict(s.report),
        "t1": run_to_dict(s.t1) if s.t1 is not None else None,
        "t2": run_to_dict(s.t2) if s.t2 is not None else None,
        "reasons": list(s.reasons),
        "pending": call_to_dict(s.pending),
        "result": s.result.model_dump(mode="json") if s.result is not None else None,
    }


def state_from_dict(d: dict[str, Any], now: float | None = None) -> CascadeState:
    return CascadeState(
        clock=Clock.restore(d["clock"], now=now),
        route=list(d["route"]),
        steps=[RouteStep.model_validate(st) for st in d["steps"]],
        errors=list(d["errors"]),
        hints=hints_from_dict(d.get("hints")),
        report=report_from_dict(d["report"]),
        t1=run_from_dict(d["t1"]) if d.get("t1") is not None else None,
        t2=run_from_dict(d["t2"]) if d.get("t2") is not None else None,
        reasons=list(d["reasons"]),
        pending=call_from_dict(d.get("pending")),
        result=LabelResult.model_validate(d["result"]) if d.get("result") is not None else None,
    )
