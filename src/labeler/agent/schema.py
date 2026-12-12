from __future__ import annotations

import json
from dataclasses import asdict, dataclass, field

from labeler.agent.verify import ABSENT_FIELDS, QUOTABLE_FIELDS
from labeler.policy import Policy
from labeler.schemas import Label

APPLIES = ("yes", "no", "unclear")


class MalformedOutput(ValueError):
    pass


def section_schema() -> dict:
    return {
        "type": "object",
        "properties": {
            "evidence": {
                "type": "array",
                "items": {
                    "type": "object",
                    "properties": {
                        "field": {"type": "string", "enum": list(QUOTABLE_FIELDS)},
                        "quote": {"type": "string"},
                    },
                    "required": ["field", "quote"],
                    "additionalProperties": False,
                },
            },
            "absent_fields": {"type": "array", "items": {"type": "string", "enum": list(ABSENT_FIELDS)}},
            "reasoning": {"type": "string"},
            "applies": {"type": "string", "enum": list(APPLIES)},
        },
        "required": ["evidence", "absent_fields", "reasoning", "applies"],
        "additionalProperties": False,
    }


SCHEMA_FORMS = ("inline", "ref")
INLINE_MAX_SECTIONS = 5


def schema_form(policy: Policy) -> str:
    return "inline" if len(policy.section_ids) <= INLINE_MAX_SECTIONS else "ref"


def output_schema(policy: Policy, form: str | None = None) -> dict:
    form = form or schema_form(policy)
    if form not in SCHEMA_FORMS:
        raise ValueError(f"unknown schema form {form!r}")
    ids = policy.section_ids
    schema = {
        "type": "object",
        "properties": {
            "sections": {
                "type": "object",
                "properties": {
                    sid: ({"$ref": "#/$defs/section"} if form == "ref" else section_schema()) for sid in ids
                },
                "required": ids,
                "additionalProperties": False,
            },
            "injection_attempt": {"type": "boolean"},
            "label": {"type": "string", "enum": [lab.value for lab in Label]},
            "rationale": {"type": "string"},
            "confidence": {"type": "number"},
        },
        "required": ["sections", "injection_attempt", "label", "rationale", "confidence"],
        "additionalProperties": False,
    }
    if form == "ref":
        schema["$defs"] = {"section": section_schema()}
    return schema


_SECTION_FIELDS = frozenset(section_schema()["properties"])
_QUOTE_FIELDS = frozenset(section_schema()["properties"]["evidence"]["items"]["properties"])
_TOP_FIELDS = frozenset(("sections", "injection_attempt", "label", "rationale", "confidence"))


@dataclass
class Quote:
    field: str
    quote: str


@dataclass
class SectionAssessment:
    section: str
    applies: str
    evidence: list[Quote] = field(default_factory=list)
    absent_fields: list[str] = field(default_factory=list)
    reasoning: str = ""


@dataclass
class AgentOutput:
    sections: list[SectionAssessment]
    label: str
    rationale: str
    confidence: float
    injection_attempt: bool

    def to_json(self, policy: Policy) -> dict:
        by_id = {s.section: s for s in self.sections}
        return {
            "sections": {
                sid: {
                    "evidence": [asdict(q) for q in by_id[sid].evidence],
                    "absent_fields": by_id[sid].absent_fields,
                    "reasoning": by_id[sid].reasoning,
                    "applies": by_id[sid].applies,
                }
                for sid in policy.section_ids
                if sid in by_id
            },
            "injection_attempt": self.injection_attempt,
            "label": self.label,
            "rationale": self.rationale,
            "confidence": self.confidence,
        }


def _unknown(data: dict, allowed, where: str) -> None:
    extra = sorted(set(data) - set(allowed))
    if extra:
        raise MalformedOutput(f"{where}: fields outside the schema {extra}")


def parse_output(text: str, policy: Policy) -> AgentOutput:
    try:
        data = json.loads(text)
    except json.JSONDecodeError as exc:
        raise MalformedOutput(f"not JSON: {exc}") from exc
    if not isinstance(data, dict) or not isinstance(data.get("sections"), dict):
        raise MalformedOutput("missing 'sections' object")
    _unknown(data, _TOP_FIELDS, "answer")
    _unknown(data["sections"], policy.section_ids, "sections")
    sections = []
    for sid in policy.section_ids:
        raw = data["sections"].get(sid)
        if not isinstance(raw, dict):
            raise MalformedOutput(f"section {sid} missing")
        _unknown(raw, _SECTION_FIELDS, f"section {sid}")
        for q in raw.get("evidence") or []:
            if isinstance(q, dict):
                _unknown(q, _QUOTE_FIELDS, f"section {sid} evidence")
        applies = raw.get("applies")
        if applies not in APPLIES:
            raise MalformedOutput(f"section {sid}: applies={applies!r}")
        quotes = [
            Quote(str(q.get("field", "")), str(q.get("quote", "")))
            for q in raw.get("evidence") or []
            if isinstance(q, dict)
        ]
        absent = [str(f) for f in raw.get("absent_fields") or [] if f in ABSENT_FIELDS]
        sections.append(SectionAssessment(sid, applies, quotes, absent, str(raw.get("reasoning", ""))))
    label = data.get("label")
    if label not in {lab.value for lab in Label}:
        raise MalformedOutput(f"label={label!r}")
    try:
        confidence = float(data.get("confidence"))
    except (TypeError, ValueError) as exc:
        raise MalformedOutput(f"confidence={data.get('confidence')!r}") from exc
    if confidence > 1.0 and confidence <= 100.0:
        confidence /= 100.0
    return AgentOutput(
        sections=sections,
        label=label,
        rationale=str(data.get("rationale", "")).strip(),
        confidence=min(1.0, max(0.0, confidence)),
        injection_attempt=bool(data.get("injection_attempt", False)),
    )
