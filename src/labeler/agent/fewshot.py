from __future__ import annotations

import json
from dataclasses import dataclass, field
from functools import lru_cache
from pathlib import Path

import yaml

from labeler.agent.schema import AgentOutput, Quote, SectionAssessment
from labeler.agent.verify import locate, normalize
from labeler.policy import Policy
from labeler.schemas import Posting

FEWSHOT_PATH = Path(__file__).with_name("fewshot.yaml")
TRIM = "[...]"
NO_MATCH = "Nothing in the posting matches this section."


@dataclass
class Example:
    job_id: str
    teaches: str
    posting: Posting
    annotations: dict
    rationale: str
    confidence: float
    injection_attempt: bool
    with_section: dict = field(default_factory=dict)

    def text_for(self, policy: Policy, key: str):
        value = getattr(self, key)
        for sid, over in self.with_section.items():
            if sid in policy.section_ids and key in over:
                value = over[key]
        return value

    def output(self, policy: Policy) -> AgentOutput:
        sections = []
        for sid in policy.section_ids:
            a = self.annotations.get(sid)
            if a is None:
                sections.append(SectionAssessment(sid, "no", [], [], NO_MATCH))
                continue
            sections.append(
                SectionAssessment(
                    sid,
                    str(a["applies"]),
                    [Quote(q["field"], q["quote"]) for q in a.get("evidence", [])],
                    list(a.get("absent_fields", [])),
                    a["reasoning"],
                )
            )
        applied = [s.section for s in sections if s.applies == "yes"]
        return AgentOutput(
            sections=sections,
            label=policy.label_for_sections(applied).value,
            rationale=self.text_for(policy, "rationale"),
            confidence=float(self.text_for(policy, "confidence")),
            injection_attempt=self.injection_attempt,
        )


@lru_cache(maxsize=1)
def load_examples(path: Path = FEWSHOT_PATH) -> tuple[Example, ...]:
    out = []
    for raw in yaml.safe_load(path.read_text()):
        fields = {
            k: (v if not isinstance(v, str) else " ".join(v.split()) if "\n" in v else v)
            for k, v in raw["posting"].items()
        }
        a = raw["assessment"]
        out.append(
            Example(
                job_id=str(raw["job_id"]),
                teaches=raw.get("teaches", ""),
                posting=Posting(job_id=str(raw["job_id"]), **fields),
                annotations=a["sections"],
                rationale=" ".join(str(a["rationale"]).split()),
                confidence=float(a["confidence"]),
                injection_attempt=bool(a.get("injection_attempt", False)),
                with_section={
                    sid: {k: (" ".join(v.split()) if isinstance(v, str) else v) for k, v in over.items()}
                    for sid, over in (raw.get("with_section") or {}).items()
                },
            )
        )
    return tuple(out)


def check(examples: tuple[Example, ...], dev_train: dict[str, Posting], policy: Policy) -> list[str]:
    problems = []
    for ex in examples:
        src = dev_train.get(ex.job_id)
        if src is None:
            problems.append(f"{ex.job_id}: not a dev_train job_id")
            continue
        for f, value in ex.posting.model_dump().items():
            if f == "job_id" or not isinstance(value, str) or not value:
                continue
            original = normalize(src.text_of(f))
            for piece in (p.strip() for p in value.split(TRIM)):
                if piece and normalize(piece) not in original:
                    problems.append(
                        f"{ex.job_id}.{f}: excerpt piece not verbatim in dev_train: {piece[:60]!r}"
                    )
        for sid, a in ex.annotations.items():
            if sid not in policy.section_ids:
                continue
            for q in a.get("evidence", []):
                if not locate(ex.posting.text_of(q["field"]), q["quote"]):
                    problems.append(
                        f"{ex.job_id} {sid}: quote not in excerpt {q['field']}: {q['quote'][:60]!r}"
                    )
            for f in a.get("absent_fields", []):
                empty = (
                    (not ex.posting.has_company_logo)
                    if f == "company_logo"
                    else not ex.posting.text_of(f).strip()
                )
                if not empty:
                    problems.append(f"{ex.job_id} {sid}: absent field {f} is not empty")
    return problems


def render_block(policy: Policy, render_posting) -> str:
    parts = [
        (
            "Worked examples. These are excerpts of past postings (long fields shortened with [...]) with the "
            "assessment an experienced analyst wrote. They show the method and the output format; they are not "
            "part of the posting you will label."
        ),
    ]
    for i, ex in enumerate(load_examples(), 1):
        out = ex.output(policy).to_json(policy)
        parts.append(
            f"Example {i} ({ex.text_for(policy, 'teaches')}):\n{render_posting(ex.posting, f'example{i}')}\nAssessment:\n{json.dumps(out, ensure_ascii=False)}"
        )
    return "\n\n".join(parts)
