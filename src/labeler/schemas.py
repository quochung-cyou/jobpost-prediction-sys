from __future__ import annotations

import re
from enum import StrEnum
from typing import Any

from pydantic import BaseModel, ConfigDict, Field, field_validator

TEXT_FIELDS: tuple[str, ...] = ("title", "company_profile", "description", "requirements", "benefits")
META_FIELDS: tuple[str, ...] = (
    "location",
    "department",
    "salary_range",
    "employment_type",
    "required_experience",
    "required_education",
    "industry",
    "function",
    "telecommuting",
    "has_company_logo",
    "has_questions",
)


JOB_ID_PATTERN = r"^[A-Za-z0-9_.:-]{1,128}$"
FIELD_CAPS: dict[str, int] = {
    "title": 1_000,
    "company_profile": 50_000,
    "description": 100_000,
    "requirements": 50_000,
    "benefits": 50_000,
    "location": 1_000,
    "department": 1_000,
    "salary_range": 200,
    "employment_type": 200,
    "required_experience": 200,
    "required_education": 200,
    "industry": 200,
    "function": 200,
}
_JOB_ID_RE = re.compile(JOB_ID_PATTERN)


class Label(StrEnum):
    VIOLATING = "VIOLATING"
    ALLOWED = "ALLOWED"
    NEEDS_REVIEW = "NEEDS_REVIEW"


class Posting(BaseModel):
    model_config = ConfigDict(extra="ignore")

    job_id: str
    title: str | None = Field("", max_length=FIELD_CAPS["title"])
    company_profile: str | None = Field("", max_length=FIELD_CAPS["company_profile"])
    description: str | None = Field("", max_length=FIELD_CAPS["description"])
    requirements: str | None = Field("", max_length=FIELD_CAPS["requirements"])
    benefits: str | None = Field("", max_length=FIELD_CAPS["benefits"])
    location: str | None = Field("", max_length=FIELD_CAPS["location"])
    department: str | None = Field("", max_length=FIELD_CAPS["department"])
    salary_range: str | None = Field("", max_length=FIELD_CAPS["salary_range"])
    employment_type: str | None = Field("", max_length=FIELD_CAPS["employment_type"])
    required_experience: str | None = Field("", max_length=FIELD_CAPS["required_experience"])
    required_education: str | None = Field("", max_length=FIELD_CAPS["required_education"])
    industry: str | None = Field("", max_length=FIELD_CAPS["industry"])
    function: str | None = Field("", max_length=FIELD_CAPS["function"])
    telecommuting: bool | None = False
    has_company_logo: bool | None = False
    has_questions: bool | None = False

    @field_validator("job_id")
    @classmethod
    def _job_id_charset(cls, v: str) -> str:
        if not _JOB_ID_RE.fullmatch(v):
            raise ValueError("job_id must be 1 to 128 characters, each a letter, digit or one of - _ . : (ASCII)")
        return v

    def text_of(self, field: str) -> str:
        return str(getattr(self, field, "") or "")

    def full_text(self) -> str:
        return "\n\n".join(self.text_of(f) for f in TEXT_FIELDS if self.text_of(f))


class EvidenceSpan(BaseModel):
    quote: str
    field: str
    start: int
    end: int
    section: str | None = None


class RouteStep(BaseModel):
    step: str
    outcome: str = ""
    cost_usd: float = 0.0
    latency_ms: float = 0.0


class LabelResult(BaseModel):
    job_id: str
    label: Label
    policy_sections: list[str] = Field(default_factory=list)
    evidence: list[str] = Field(default_factory=list)
    rationale: str = ""
    confidence: float = Field(ge=0.0, le=1.0)
    policy_version: str
    evidence_spans: list[EvidenceSpan] = Field(default_factory=list)
    decided_by: str = ""
    route: list[str] = Field(default_factory=list)
    route_steps: list[RouteStep] = Field(default_factory=list)
    risk_score: float | None = None
    signals: list[dict[str, Any]] = Field(default_factory=list)
    injection_flags: list[str] = Field(default_factory=list)
    cost_usd: float = 0.0
    latency_ms: float = 0.0
    input_tokens: int = 0
    output_tokens: int = 0
    cache_read_tokens: int = 0
    errors: list[str] = Field(default_factory=list)

    def contract(self) -> dict[str, Any]:
        return self.model_dump(
            include={
                "job_id",
                "label",
                "policy_sections",
                "evidence",
                "rationale",
                "confidence",
                "policy_version",
            },
            mode="json",
        )
