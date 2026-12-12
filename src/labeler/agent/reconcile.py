from __future__ import annotations

from dataclasses import dataclass, field

from labeler.agent.schema import AgentOutput
from labeler.agent.verify import QuoteCheck, verify_absent, verify_quote
from labeler.policy import Policy, Section
from labeler.schemas import EvidenceSpan, Label, Posting


@dataclass
class SectionResult:
    section: str
    model_applies: str
    applies: str
    spans: list[EvidenceSpan] = field(default_factory=list)
    failed: list[QuoteCheck] = field(default_factory=list)
    absent_verified: list[str] = field(default_factory=list)
    reasoning: str = ""

    def to_dict(self) -> dict:
        return {
            "section": self.section,
            "model_applies": self.model_applies,
            "applies": self.applies,
            "verified_quotes": len(self.spans),
            "failed_quotes": [
                {"field": c.field, "quote": c.quote[:200], "reason": c.reason} for c in self.failed
            ],
            "absent_fields": self.absent_verified,
            "reasoning": self.reasoning,
        }


@dataclass
class Decision:
    label: Label
    rule_label: Label
    model_label: Label
    confidence: float
    rationale: str
    sections: list[SectionResult]
    injection_attempt: bool
    reasons: list[str] = field(default_factory=list)

    @property
    def applied(self) -> list[str]:
        return [s.section for s in self.sections if s.applies == "yes"]

    @property
    def unclear(self) -> list[str]:
        return [s.section for s in self.sections if s.applies == "unclear"]

    @property
    def failed_quotes(self) -> list[QuoteCheck]:
        return [c for s in self.sections for c in s.failed]

    def evidence_spans(self) -> list[EvidenceSpan]:
        order = {"yes": 0, "unclear": 1}
        keep = [s for s in self.sections if s.applies in order]
        keep.sort(key=lambda s: order[s.applies])
        out, seen = [], set()
        for s in keep:
            for sp in s.spans:
                k = (sp.field, sp.start, sp.end)
                if k not in seen:
                    seen.add(k)
                    out.append(sp)
        return out

    def summary(self) -> dict:
        return {
            "label": self.label.value,
            "rule_label": self.rule_label.value,
            "model_label": self.model_label.value,
            "confidence": round(self.confidence, 4),
            "applied": self.applied,
            "unclear": self.unclear,
            "reasons": self.reasons,
            "sections": [s.to_dict() for s in self.sections],
        }


def check_quotes(output: AgentOutput, posting: Posting) -> dict[str, list[QuoteCheck]]:
    out: dict[str, list[QuoteCheck]] = {}
    for s in output.sections:
        if s.applies == "no":
            out[s.section] = []
            continue
        out[s.section] = [verify_quote(posting, q.field, q.quote, s.section) for q in s.evidence]
    return out


def absence_fields(section: Section) -> set[str]:
    out = set()
    for fh in section.field_hints:
        if fh.empty:
            out.add(fh.field)
        if fh.field == "has_company_logo" and fh.equals is False:
            out.add("company_logo")
    return out


def reconcile(
    policy: Policy, output: AgentOutput, posting: Posting, checks: dict[str, list[QuoteCheck]] | None = None
) -> Decision:
    checks = checks if checks is not None else check_quotes(output, posting)
    results: list[SectionResult] = []
    for s in output.sections:
        cs = checks.get(s.section, [])
        spans = [c.span for c in cs if c.ok]
        failed = [c for c in cs if not c.ok]
        absent = [f for f in s.absent_fields if verify_absent(posting, f)]
        applies = s.applies
        if applies == "yes":
            sec = policy.section(s.section)
            absence_counts = sec.alone == "NEEDS_REVIEW" and bool(set(absent) & absence_fields(sec))
            if not spans and not absence_counts:
                applies = "unclear"
        results.append(SectionResult(s.section, s.applies, applies, spans, failed, absent, s.reasoning))

    applied = [r.section for r in results if r.applies == "yes"]
    rule = policy.label_for_sections(applied)
    if rule == Label.ALLOWED and any(
        policy.section(r.section).alone == "VIOLATING" for r in results if r.applies == "unclear"
    ):
        rule = Label.NEEDS_REVIEW
    if rule == Label.VIOLATING and not any(r.spans for r in results if r.applies == "yes"):
        rule = Label.NEEDS_REVIEW
    model = Label(output.label)
    reasons = []
    if any(r.model_applies == "yes" and r.applies != "yes" for r in results):
        reasons.append("unverified_evidence")
    label = rule
    if model != rule:
        reasons.append("label_disagreement")
        label = Label.NEEDS_REVIEW
    if output.injection_attempt:
        reasons.append("injection_reported")
    return Decision(
        label=label,
        rule_label=rule,
        model_label=model,
        confidence=output.confidence,
        rationale=output.rationale,
        sections=results,
        injection_attempt=output.injection_attempt,
        reasons=reasons,
    )
