from __future__ import annotations

from typing import Any

from labeler.policy import Policy
from labeler.prefilter.base import Signal
from labeler.prefilter.rules import compile_pack
from labeler.schemas import EvidenceSpan, Label, LabelResult, Posting

MAX_EVIDENCE = 8
CLASSIFIER_MODELS = ("tfidf", "tabular", "transformer", "ensemble")


def evidence_from(signals: list[Signal]) -> tuple[list[str], list[EvidenceSpan]]:
    quotes: list[str] = []
    spans: list[EvidenceSpan] = []
    seen: set[str] = set()
    for s in signals:
        if s.kind != "pattern" or s.detail in seen:
            continue
        seen.add(s.detail)
        quotes.append(s.detail)
        spans.append(EvidenceSpan(quote=s.detail, field=s.field, start=s.start, end=s.end, section=s.section))
        if len(quotes) >= MAX_EVIDENCE:
            break
    return quotes, spans


def describe_signals(signals: list[Signal]) -> str:
    by_section: dict[str, list[str]] = {}
    for s in signals:
        by_section.setdefault(s.section, []).append(f'"{s.detail}"' if s.kind == "pattern" else s.detail)
    return "; ".join(f"{sid}: {', '.join(dict.fromkeys(v))}" for sid, v in sorted(by_section.items())) or "none"


class RulesEngine:
    name = "rules"

    def label(self, posting: Posting, policy: Policy) -> LabelResult:
        signals = compile_pack(policy).scan(posting)
        sections = sorted({s.section for s in signals})
        label = policy.label_for_sections(sections)
        quotes, spans = evidence_from(signals)
        return LabelResult(
            job_id=posting.job_id,
            label=label,
            policy_sections=sections,
            evidence=quotes,
            evidence_spans=spans,
            rationale=(f"Rules baseline: policy-pack hints matched ({describe_signals(signals)}); label from the "
                       "section combination rule, not from reading the policy."),
            confidence=0.5,
            policy_version=policy.version,
            decided_by="rules",
            route=["tier0:rules"],
            signals=[s.to_dict() for s in signals],
        )

    def describe(self) -> dict[str, Any]:
        return {"name": self.name, "kind": "tier0 baseline", "confidence": "constant 0.5 (uncalibrated)"}


class ClassifierEngine:
    def __init__(self, model: str, t_low: float, t_high: float, encoder: str = "auto") -> None:
        from labeler.prefilter.ensemble import load_prefilter

        if model not in CLASSIFIER_MODELS:
            raise ValueError(f"model must be one of {CLASSIFIER_MODELS}, got {model!r}")
        if not 0.0 <= t_low <= t_high <= 1.0:
            raise ValueError(f"need 0 <= t_low <= t_high <= 1, got {t_low}, {t_high}")
        if model == "transformer" and encoder == "off":
            raise ValueError("the transformer model needs encoder=on")
        self.model = model
        self.t_low, self.t_high = float(t_low), float(t_high)
        self.prefilter = load_prefilter(encoder="on" if model == "transformer" else encoder)
        self.score_key = self.prefilter.risk_key if model == "ensemble" else model
        self.name = f"tier0-{self.score_key}"

    def label(self, posting: Posting, policy: Policy) -> LabelResult:
        out = self.prefilter.assess(posting, policy)
        p = out.model_scores[self.score_key]
        if p >= self.t_high:
            label = Label.VIOLATING
        elif p >= self.t_low:
            label = Label.NEEDS_REVIEW
        else:
            label = Label.ALLOWED
        flagged = label != Label.ALLOWED
        quotes, spans = evidence_from(out.signals) if flagged else ([], [])
        sections = sorted({s.section for s in out.signals}) if flagged else []
        band = {Label.VIOLATING: f">= t_high {self.t_high:.4f}", Label.NEEDS_REVIEW: f"in [t_low {self.t_low:.4f}, t_high {self.t_high:.4f})",
                Label.ALLOWED: f"< t_low {self.t_low:.4f}"}[label]
        return LabelResult(
            job_id=posting.job_id,
            label=label,
            policy_sections=sections,
            evidence=quotes,
            evidence_spans=spans,
            rationale=(f"{self.score_key} P(fraud) {p:.4f} (production prior) {band}. Sections are the rules hints "
                       f"({describe_signals(out.signals) if flagged else 'not shown for ALLOWED'}), not a policy reading."),
            confidence=float(p if flagged else 1.0 - p),
            policy_version=policy.version,
            decided_by="ensemble" if self.model == "ensemble" else self.model,
            route=["tier0:rules", f"tier0:{self.score_key}"],
            risk_score=out.risk,
            signals=[s.to_dict() for s in out.signals],
            latency_ms=out.latency_ms,
        )

    def describe(self) -> dict[str, Any]:
        manifest = self.prefilter.manifest or {}
        return {"name": self.name, "model": self.model, "score_key": self.score_key, "t_low": self.t_low,
                "t_high": self.t_high, "scale": "P(fraud) at the 4.84% production prior",
                "models_manifest_created_at": manifest.get("created_at")}


def build_rules_engine() -> RulesEngine:
    return RulesEngine()


def build_classifier_engine(model: str = "ensemble", t_low: float = 0.5, t_high: float = 0.5, encoder: str = "auto") -> ClassifierEngine:
    return ClassifierEngine(model=model, t_low=t_low, t_high=t_high, encoder=encoder)
