from __future__ import annotations

import hashlib
import importlib.metadata
import logging
import time
from dataclasses import asdict, dataclass, field, fields
from functools import lru_cache
from pathlib import Path
from typing import Any

from labeler import REPO_ROOT
from labeler.agent.reconcile import Decision
from labeler.agent.runtime import AgentRun, Clock
from labeler.agent.tier1 import LabelingAgent
from labeler.agent.tier2 import EscalationAgent
from labeler.agent.tier2 import addendum as tier2_addendum
from labeler.llm.client import LLMClient, LLMUnavailable, get_client
from labeler.llm.config import RoleConfig, deadline_s, role
from labeler.policy import Policy
from labeler.prefilter.base import Prefilter, PrefilterOutput
from labeler.schemas import Label, LabelResult, Posting, RouteStep
from labeler.security.injection import InjectionReport, detect
from labeler.security.padding import padding
from labeler.sources import not_provided

log = logging.getLogger(__name__)

ESCALATION_REASONS = (
    "low_confidence",
    "label_disagreement",
    "unverified_evidence",
    "risk_disagreement",
    "injection_flag",
    "injection_reported",
    "refusal",
    "malformed",
    "deadline",
    "tier1_unavailable",
    "review_low_risk",
    "audit",
    "truncated",
    "over_budget",
)


def load_prefilter(spec: Any = "auto") -> tuple[Prefilter | None, str]:
    if spec is None or spec in ("none", False):
        return None, "none"
    if not isinstance(spec, str):
        return spec, type(spec).__name__
    try:
        from labeler.prefilter.ensemble import load_prefilter as load_ensemble
    except ImportError:
        if spec == "auto":
            return None, "none (tier-0 ensemble not installed)"
        raise
    try:
        pf = load_ensemble(encoder="off") if spec == "ensemble-fast" else load_ensemble()
        manifest = getattr(pf, "manifest", None) or {}
        return (
            pf,
            f"ensemble:{getattr(pf, 'risk_key', '?')} (models manifest {manifest.get('created_at', '?')})",
        )
    except Exception as exc:
        if spec == "auto":
            log.warning("tier-0 pre-filter unavailable: %s", exc)
            return None, f"none ({type(exc).__name__})"
        raise


TIERS = ("tier1", "tier2")
HOLD_DECIDED_BY = "hold:model_unavailable"

_DECISION_CODE = ("pipeline.py", "policy.py", "schemas.py", "agent", "prefilter", "security")
_LIBRARIES = ("anthropic", "lightgbm", "numpy", "onnxruntime", "pydantic", "scikit-learn", "scipy")


def _sha(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()[:16]


@lru_cache(maxsize=1)
def _code_and_artifacts() -> dict[str, Any]:
    pkg = Path(__file__).resolve().parent
    h = hashlib.sha256()
    for name in _DECISION_CODE:
        p = pkg / name
        files = sorted(p.rglob("*.py")) if p.is_dir() else [p]
        for f in files:
            h.update(str(f.relative_to(pkg)).encode() + b"\0" + f.read_bytes() + b"\0")
    fewshot = pkg / "agent" / "fewshot.yaml"
    models = REPO_ROOT / "models"
    t0 = hashlib.sha256()
    for f in sorted(p for p in models.glob("*") if p.is_file()) if models.is_dir() else []:
        t0.update(f.name.encode() + b"\0" + f.read_bytes() + b"\0")
    versions = {}
    for lib in _LIBRARIES:
        try:
            versions[lib] = importlib.metadata.version(lib)
        except importlib.metadata.PackageNotFoundError:
            versions[lib] = None
    return {
        "code": h.hexdigest()[:16],
        "fewshot": _sha(fewshot.read_bytes()) if fewshot.exists() else None,
        "tier0_artifacts": t0.hexdigest()[:16],
        "libraries": versions,
    }


def fingerprint(method: str, models: list[str], addendum: str = "") -> dict[str, Any]:
    from labeler.agent import prompt
    from labeler.llm.config import model_ids

    ids = model_ids()
    text = "\n".join([prompt.ROLE, prompt.METHOD, prompt.METHOD_NOTES.get(method, ""), addendum])
    return {"prompt": _sha(text.encode()), "profiles": {m: ids.get(m) for m in sorted(set(models))}} | _code_and_artifacts()


@dataclass
class TierCall:
    tier: str
    role: str
    model: str
    reasons: list[str] = field(default_factory=list)


@dataclass
class CascadeState:
    clock: Clock
    route: list[str] = field(default_factory=list)
    steps: list[RouteStep] = field(default_factory=list)
    errors: list[str] = field(default_factory=list)
    hints: PrefilterOutput | None = None
    report: InjectionReport = field(default_factory=InjectionReport)
    t1: AgentRun | None = None
    t2: AgentRun | None = None
    reasons: list[str] = field(default_factory=list)
    pending: TierCall | None = None
    result: LabelResult | None = None

    @property
    def done(self) -> bool:
        return self.result is not None


class _Base:
    name = "base"

    def __init__(self, prefilter: Any, use_detector: bool, client: LLMClient | None):
        self.prefilter, self.prefilter_desc = load_prefilter(prefilter)
        self.use_detector = use_detector
        self.client = client or get_client()

    def label(self, posting: Posting, policy: Policy) -> LabelResult:
        state = self.start(posting, policy)
        while state.pending is not None:
            try:
                run = self.run_call(state.pending, posting, policy, state)
            except LLMUnavailable as exc:
                state = self.advance(state, posting, policy, None, exc)
            else:
                state = self.advance(state, posting, policy, run, None)
        return state.result

    def start(self, posting: Posting, policy: Policy) -> CascadeState:
        raise NotImplementedError

    def run_call(self, call: TierCall, posting: Posting, policy: Policy, state: CascadeState) -> AgentRun:
        raise NotImplementedError

    def advance(
        self, state: CascadeState, posting: Posting, policy: Policy, run: AgentRun | None, error: LLMUnavailable | None
    ) -> CascadeState:
        raise NotImplementedError

    def hold(self, state: CascadeState, posting: Posting, policy: Policy, note: str) -> LabelResult:
        runs = [r for r in (state.t1, state.t2) if r is not None]
        d = state.t1.decision if (state.t1 is not None and state.t1.ok) else None
        state.pending = None
        state.route.append(HOLD_DECIDED_BY)
        state.result = self._result(
            posting,
            policy,
            Label.NEEDS_REVIEW,
            None,
            d,
            runs,
            state.hints,
            state.report,
            state.route,
            state.clock,
            [note],
            state.errors,
            steps=state.steps,
            decided_by=HOLD_DECIDED_BY,
        )
        return state.result

    def _tier0(
        self, posting: Posting, policy: Policy, route: list[str], steps: list[RouteStep]
    ) -> tuple[PrefilterOutput | None, InjectionReport]:
        t0 = time.perf_counter()
        report = detect(posting) if self.use_detector else InjectionReport()
        if self.use_detector:
            route.append("detector:" + ("flagged" if report.flagged else "clean"))
            outcome = ("flagged: " + ", ".join(report.flags[:3])) if report.flagged else "clean"
            steps.append(
                RouteStep(step="detector", outcome=outcome, latency_ms=(time.perf_counter() - t0) * 1000)
            )
        hints = None
        if self.prefilter is not None:
            t1 = time.perf_counter()
            hints = self.prefilter.assess(posting, policy)
            route.append(f"tier0:risk={hints.risk:.3f},signals={len(hints.signals)}")
            outcome = f"risk {hints.risk:.3f}" + (f", {len(hints.signals)} hints" if hints.signals else "")
            steps.append(
                RouteStep(step="tier0", outcome=outcome, latency_ms=(time.perf_counter() - t1) * 1000)
            )
        return hints, report

    def _result(
        self,
        posting: Posting,
        policy: Policy,
        label: Label,
        decider: AgentRun | None,
        evidence_from: Decision | None,
        runs: list[AgentRun],
        hints: PrefilterOutput | None,
        report: InjectionReport,
        route: list[str],
        clock: Clock,
        notes: list[str],
        errors: list[str],
        steps: list[RouteStep] | None = None,
        decided_by: str | None = None,
    ) -> LabelResult:
        d = evidence_from
        route_steps = _route_steps(steps or [], runs, route, label, notes)
        spans = d.evidence_spans() if d else []
        rationale = d.rationale if d else ""
        if d and label != d.model_label:
            notes.append(
                f"The agent's own label was {d.model_label.value}; the label shown is {label.value}."
            )
        if notes:
            rationale = (rationale + " " if rationale else "") + " ".join(notes)
        signals = [s.to_dict() | {"source": "tier0"} for s in (hints.signals if hints else [])]
        for r in runs:
            if r.decision is not None:
                signals.append(
                    {
                        "source": r.role,
                        "kind": "assessment",
                        "model": r.model,
                        **r.decision.summary(),
                        "usage": r.usage(),
                    }
                )
            else:
                signals.append(
                    {
                        "source": r.role,
                        "kind": "attempt",
                        "model": r.model,
                        "status": r.status,
                        "usage": r.usage(),
                    }
                )
        flags = list(report.flags)
        if any(r.decision is not None and r.decision.injection_attempt for r in runs):
            flags.append("model_reported")
        totals = [r.totals() for r in runs]
        return LabelResult(
            job_id=posting.job_id,
            label=label,
            policy_sections=d.applied if (d and label != Label.ALLOWED) else [],
            evidence=[sp.quote for sp in spans] if label != Label.ALLOWED else [],
            rationale=rationale.strip(),
            confidence=d.confidence if d else 0.0,
            policy_version=policy.version,
            evidence_spans=spans if label != Label.ALLOWED else [],
            decided_by=decided_by or (f"{decider.role}:{decider.model}" if decider else "none"),
            route=route,
            route_steps=route_steps,
            risk_score=hints.risk if hints else None,
            signals=signals,
            injection_flags=flags,
            cost_usd=sum(t["cost_usd"] for t in totals),
            latency_ms=clock.elapsed_ms(),
            input_tokens=sum(t["input_tokens"] for t in totals),
            output_tokens=sum(t["output_tokens"] for t in totals),
            cache_read_tokens=sum(t["cache_read_tokens"] for t in totals),
            errors=errors + [e for r in runs for e in r.errors],
        )


_REASON_SHORT = {
    "low_confidence": "low confidence",
    "label_disagreement": "model vs rule",
    "unverified_evidence": "quote not in posting",
    "risk_disagreement": "risk vs label",
    "injection_flag": "injection flagged",
    "injection_reported": "injection reported",
    "refusal": "refusal",
    "malformed": "unusable output",
    "deadline": "deadline",
    "tier1_unavailable": "tier 1 unavailable",
    "review_low_risk": "review at low risk",
    "audit": "audit",
    "truncated": "field not read in full",
    "over_budget": "request too large",
}


def _short_hold(note: str) -> str:
    for key, text in (
        ("Allowed by the pre-filter", "tier 0 alone: low risk, not read"),
        ("no labeling model answered", "held: model unavailable"),
        ("below", "held: low confidence"),
        ("injection", "held: possible injection"),
        ("fraud risk is high", "held: high risk, nothing quotable"),
        ("unavailable", "held: escalation model unavailable"),
        ("no usable assessment", "held: no usable assessment"),
        ("not read in full", "held: field not read in full"),
    ):
        if key in note:
            return text
    return note[:80]


def _run_steps(run: AgentRun) -> list[RouteStep]:
    out: list[RouteStep] = []
    main = [i for i, t in enumerate(run.call_tags) if not t.endswith("-repair")]
    if main:
        outcome = run.call_notes[main[-1]] or run.status
        if run.tool_calls:
            n = len(run.tool_calls)
            outcome += f" ({n} tool call{'' if n == 1 else 's'})"
        out.append(
            RouteStep(
                step=run.role,
                outcome=outcome,
                cost_usd=sum(run.calls[i].cost_usd for i in main),
                latency_ms=sum(run.calls[i].latency_ms for i in main),
            )
        )
    else:
        out.append(RouteStep(step=run.role, outcome=run.status))
    for i, tag in enumerate(run.call_tags):
        if tag.endswith("-repair"):
            out.append(
                RouteStep(
                    step=tag,
                    outcome=run.call_notes[i] or "repair",
                    cost_usd=run.calls[i].cost_usd,
                    latency_ms=run.calls[i].latency_ms,
                )
            )
    d = run.decision
    if d is not None:
        text = f"rule: {d.rule_label.value}"
        text += f" from sections {', '.join(d.applied)}" if d.applied else ", no section applies"
        if d.unclear:
            text += f"; unclear {', '.join(d.unclear)}"
        if d.model_label != d.rule_label:
            text += f"; model said {d.model_label.value} -> {d.label.value}"
        out.append(RouteStep(step="reconcile", outcome=text))
    return out


def _route_steps(
    steps0: list[RouteStep], runs: list[AgentRun], route: list[str], label: Label, notes: list[str]
) -> list[RouteStep]:
    steps = list(steps0)
    by_role = {r.role: r for r in runs}
    for entry in route:
        head = entry.split(":", 1)[0]
        if head == "escalate":
            reasons = entry.split(":", 1)[1].split(",")
            steps.append(
                RouteStep(
                    step="escalate",
                    outcome="escalate: " + ", ".join(_REASON_SHORT.get(r, r) for r in reasons),
                )
            )
        elif entry == f"{head}:unavailable":
            steps.append(RouteStep(step=head, outcome="unavailable"))
        elif head in by_role:
            steps += _run_steps(by_role[head])
    holds = [_short_hold(n) for n in notes]
    steps.append(
        RouteStep(step="decision", outcome=label.value + (f" ({'; '.join(holds)})" if holds else ""))
    )
    return steps


def _route_step(run: AgentRun) -> str:
    d = run.decision
    s = f"{run.role}:{run.model}:{run.status}"
    if d:
        s += f":label={d.label.value},model={d.model_label.value},conf={d.confidence:.2f}"
    if run.repaired:
        s += ":repaired"
    if run.tool_calls:
        s += ":tools=" + ",".join(t["name"] for t in run.tool_calls)
    return s


class SingleEngine(_Base):
    def __init__(
        self,
        cfg: RoleConfig,
        confidence_threshold: float,
        prefilter: Any,
        use_detector: bool,
        client: LLMClient | None,
        method: str = "m1",
    ):
        super().__init__(prefilter, use_detector, client)
        self.cfg = cfg
        self.threshold = confidence_threshold
        self.method = method
        self.agent = LabelingAgent(cfg, self.client, method)
        self.name = f"single-{cfg.model}-{cfg.effort}" + ("" if method == "m1" else f"-{method}")

    def describe(self) -> dict[str, Any]:
        return {
            "engine": "single",
            "role": self.cfg.__dict__,
            "method": self.method,
            "confidence_threshold": self.threshold,
            "prefilter": self.prefilter_desc,
            "detector": self.use_detector,
            "deadline_s": deadline_s(),
            "fingerprint": fingerprint(self.method, [self.cfg.model]),
        }

    def start(self, posting: Posting, policy: Policy) -> CascadeState:
        state = CascadeState(clock=Clock(deadline_s()))
        state.hints, state.report = self._tier0(posting, policy, state.route, state.steps)
        state.pending = TierCall("tier1", self.cfg.role, self.cfg.model)
        return state

    def run_call(self, call: TierCall, posting: Posting, policy: Policy, state: CascadeState) -> AgentRun:
        return self.agent.run(posting, policy, state.clock, state.hints, state.report)

    def advance(
        self, state: CascadeState, posting: Posting, policy: Policy, run: AgentRun | None, error: LLMUnavailable | None
    ) -> CascadeState:
        state.pending = None
        if error is not None:
            raise error
        hints, report, route, clock, steps = state.hints, state.report, state.route, state.clock, state.steps
        state.t1 = run
        route.append(_route_step(run))
        notes: list[str] = []
        if not run.ok:
            state.result = self._result(
                posting,
                policy,
                Label.NEEDS_REVIEW,
                run,
                None,
                [run],
                hints,
                report,
                route,
                clock,
                [f"Held for review: the agent returned no usable assessment ({run.status})."],
                [],
                steps=steps,
            )
            return state
        d = run.decision
        label = d.label
        if label != Label.NEEDS_REVIEW and d.confidence < self.threshold:
            label = Label.NEEDS_REVIEW
            notes.append(f"Held for review: confidence {d.confidence:.2f} is below {self.threshold:.2f}.")
        if label == Label.ALLOWED and (report.flagged or d.injection_attempt):
            label = Label.NEEDS_REVIEW
            notes.append("Held for review: possible injection attempt in the posting.")
        if label == Label.ALLOWED and "truncated" in d.reasons:
            label = Label.NEEDS_REVIEW
            notes.append("Held for review: a text field was not read in full (truncated).")
        state.result = self._result(
            posting, policy, label, run, d, [run], hints, report, route, clock, notes, [], steps=steps
        )
        return state


ROUTER_1PCT = 0.013457099535259674


def routing_risk(posting: Posting, hints: PrefilterOutput | None) -> float | None:
    if hints is None or not_provided(posting):
        return None
    return hints.risk


@dataclass(frozen=True)
class Routing:
    t1_confidence: float = 0.75
    t2_confidence: float = 0.5
    risk_high: float = 0.3
    risk_low: float = 0.02
    review_high_risk: bool = True
    trust_low_risk_allowed: bool = True
    escalate_review_low_risk: bool = True
    escalate_all: bool = False
    tier0_allow_below: float = 0.0
    padding_skips_gate: bool = False

    def tier0_final(self, risk: float | None, flagged: bool) -> bool:
        return risk is not None and risk < self.tier0_allow_below and not flagged and not self.escalate_all

    def reasons(
        self,
        t1_status: str | None,
        t1_label: Label | None,
        t1_confidence: float,
        t1_reasons: list[str],
        risk: float | None,
        flagged: bool,
    ) -> list[str]:
        if t1_status is None:
            return ["tier1_unavailable"]
        out: list[str] = []
        ok = t1_status == "ok" and t1_label is not None
        if not ok:
            out.append(t1_status if t1_status in ESCALATION_REASONS else "malformed")
        if flagged:
            out.append("injection_flag")
        if ok:
            out += [r for r in t1_reasons if r in ESCALATION_REASONS]
            low_risk = risk is not None and risk < self.risk_low
            trusted = t1_label == Label.ALLOWED and low_risk and self.trust_low_risk_allowed
            if t1_label != Label.NEEDS_REVIEW and t1_confidence < self.t1_confidence and not trusted:
                out.append("low_confidence")
            if risk is not None and (
                (t1_label == Label.ALLOWED and risk >= self.risk_high)
                or (t1_label == Label.VIOLATING and risk <= self.risk_low)
            ):
                out.append("risk_disagreement")
            if self.escalate_review_low_risk and t1_label == Label.NEEDS_REVIEW and low_risk:
                out.append("review_low_risk")
        if self.escalate_all and not out:
            out.append("audit")
        return list(dict.fromkeys(out))

    def tier2_label(
        self, label: Label, confidence: float, injection: bool, risk: float | None
    ) -> tuple[Label, list[str]]:
        notes: list[str] = []
        if label != Label.NEEDS_REVIEW and confidence < self.t2_confidence:
            label = Label.NEEDS_REVIEW
            notes.append(
                f"Held for review: escalation confidence {confidence:.2f} is below {self.t2_confidence:.2f}."
            )
        if label == Label.ALLOWED and injection:
            label = Label.NEEDS_REVIEW
            notes.append("Held for review: possible injection attempt in the posting.")
        if label == Label.ALLOWED and self.review_high_risk and risk is not None and risk >= self.risk_high:
            label = Label.NEEDS_REVIEW
            notes.append(
                f"Held for review: the pre-filter's fraud risk is high ({risk:.2f}) and no policy section "
                "could be shown with a quote from the posting."
            )
        return label, notes


class CascadeEngine(_Base):
    def __init__(
        self,
        t1: RoleConfig,
        t2: RoleConfig,
        use_precedents: bool,
        routing: Routing,
        prefilter: Any,
        use_detector: bool,
        client: LLMClient | None,
        method: str = "m1",
    ):
        super().__init__(prefilter, use_detector, client)
        self.t1, self.t2 = t1, t2
        self.use_precedents = use_precedents
        self.routing = routing
        self.method = method
        self.tier1 = LabelingAgent(t1, self.client, method)
        self.tier2 = EscalationAgent(t2, self.client, use_precedents=use_precedents, method=method)
        self.name = f"cascade-{t1.model}-{t2.model}-{'prec' if use_precedents else 'noprec'}"

    def describe(self) -> dict[str, Any]:
        return {
            "engine": "cascade",
            "tier1": self.t1.__dict__,
            "tier2": self.t2.__dict__,
            "use_precedents": self.use_precedents,
            "method": self.method,
            "routing": asdict(self.routing),
            "prefilter": self.prefilter_desc,
            "detector": self.use_detector,
            "deadline_s": deadline_s(),
            "fingerprint": fingerprint(
                self.method, [self.t1.model, self.t2.model], tier2_addendum(self.use_precedents, self.t2.max_tool_calls)
            ),
        }

    def escalation_reasons(
        self, run: AgentRun | None, hints: PrefilterOutput | None, report: InjectionReport, posting: Posting
    ) -> list[str]:
        d = run.decision if (run is not None and run.ok) else None
        return self.routing.reasons(
            run.status if run is not None else None,
            d.label if d else None,
            d.confidence if d else 0.0,
            d.reasons if d else [],
            routing_risk(posting, hints),
            report.flagged,
        )

    def start(self, posting: Posting, policy: Policy) -> CascadeState:
        state = CascadeState(clock=Clock(deadline_s()))
        clock, route, steps, errors = state.clock, state.route, state.steps, state.errors
        hints, report = self._tier0(posting, policy, route, steps)
        state.hints, state.report = hints, report
        risk = routing_risk(posting, hints)
        if hints is not None and risk is None:
            route.append("tier0:risk_unused(not_provided)")
        gated = self.routing.tier0_final(risk, report.flagged)
        if gated and self.routing.padding_skips_gate:
            pad = padding(posting)
            if pad.fired:
                gated = False
                route.append("padding:" + ",".join(pad.rules))
                steps.append(RouteStep(step="padding", outcome="legitimacy padding: read by the agent"))
        if gated:
            route.append("tier0:final")
            note = (
                f"Allowed by the pre-filter: fraud risk {hints.risk:.3f} is below "
                f"{self.routing.tier0_allow_below}; the labeling agent did not read this posting."
            )
            state.result = self._result(
                posting,
                policy,
                Label.ALLOWED,
                None,
                None,
                [],
                hints,
                report,
                route,
                clock,
                [note],
                errors,
                steps=steps,
                decided_by="tier0:" + str(self.prefilter_desc).split(" ")[0],
            )
            return state
        state.pending = TierCall("tier1", self.t1.role, self.t1.model)
        return state

    def run_call(self, call: TierCall, posting: Posting, policy: Policy, state: CascadeState) -> AgentRun:
        if call.tier == "tier1":
            return self.tier1.run(posting, policy, state.clock, state.hints, state.report)
        if call.tier == "tier2":
            return self.tier2.run(
                posting, policy, state.clock, state.hints, state.report, tier1=state.t1, reasons=state.reasons
            )
        raise ValueError(f"unknown tier {call.tier!r}")

    def advance(
        self, state: CascadeState, posting: Posting, policy: Policy, run: AgentRun | None, error: LLMUnavailable | None
    ) -> CascadeState:
        call, state.pending = state.pending, None
        if call is None:
            raise RuntimeError("advance() without a pending call")
        if call.tier == "tier1":
            return self._after_tier1(state, posting, policy, run, error)
        return self._after_tier2(state, posting, policy, run, error)

    def _after_tier1(
        self, state: CascadeState, posting: Posting, policy: Policy, t1_run: AgentRun | None, error: LLMUnavailable | None
    ) -> CascadeState:
        clock, route, steps, errors, hints, report = (
            state.clock, state.route, state.steps, state.errors, state.hints, state.report
        )
        if error is None:
            state.t1 = t1_run
            route.append(_route_step(t1_run))
        else:
            t1_run = None
            errors.append(f"tier1 unavailable: {str(error)[:200]}")
            route.append("tier1:unavailable")
        reasons = self.escalation_reasons(t1_run, hints, report, posting)
        runs = [t1_run] if t1_run else []
        if not reasons:
            d = t1_run.decision
            state.result = self._result(
                posting,
                policy,
                d.label,
                t1_run,
                d,
                runs,
                hints,
                report,
                route,
                clock,
                [],
                errors,
                steps=steps,
            )
            return state

        route.append("escalate:" + ",".join(reasons))
        state.reasons = reasons
        state.pending = TierCall("tier2", self.t2.role, self.t2.model, list(reasons))
        return state

    def _after_tier2(
        self, state: CascadeState, posting: Posting, policy: Policy, t2_run: AgentRun | None, error: LLMUnavailable | None
    ) -> CascadeState:
        clock, route, steps, errors, hints, report = (
            state.clock, state.route, state.steps, state.errors, state.hints, state.report
        )
        t1_run = state.t1
        runs = [t1_run] if t1_run else []
        if error is not None:
            if t1_run is None:
                raise error
            errors.append(f"tier2 unavailable: {str(error)[:200]}")
            route.append("tier2:unavailable")
            partial = getattr(error, "partial_run", None)
            if partial is not None and partial.calls:
                runs.append(partial)
            d = t1_run.decision
            state.result = self._result(
                posting,
                policy,
                Label.NEEDS_REVIEW,
                t1_run,
                d,
                runs,
                hints,
                report,
                route,
                clock,
                ["Held for review: escalation was needed but the escalation model was unavailable."],
                errors,
                steps=steps,
            )
            return state
        state.t2 = t2_run
        route.append(_route_step(t2_run))
        runs.append(t2_run)
        if not t2_run.ok:
            d1 = t1_run.decision if (t1_run and t1_run.ok) else None
            state.result = self._result(
                posting,
                policy,
                Label.NEEDS_REVIEW,
                t2_run,
                d1,
                runs,
                hints,
                report,
                route,
                clock,
                [f"Held for review: the escalation review returned no usable assessment ({t2_run.status})."],
                errors,
                steps=steps,
            )
            return state
        d = t2_run.decision
        injection = (
            report.flagged
            or d.injection_attempt
            or (t1_run is not None and t1_run.decision is not None and t1_run.decision.injection_attempt)
        )
        label, notes = self.routing.tier2_label(
            d.label, d.confidence, injection, routing_risk(posting, hints)
        )
        state.result = self._result(
            posting, policy, label, t2_run, d, runs, hints, report, route, clock, notes, errors, steps=steps
        )
        return state


def build_single(
    model: str | None = None,
    effort: str | None = None,
    role_name: str = "single",
    confidence_threshold: float = 0.0,
    prefilter: Any = "auto",
    use_detector: bool = True,
    method: str = "m1",
    client: LLMClient | None = None,
) -> SingleEngine:
    cfg = role(role_name).with_overrides(model=model, effort=effort)
    return SingleEngine(cfg, confidence_threshold, prefilter, use_detector, client, method)


def build_cascade(
    tier1: str | None = None,
    tier2: str | None = None,
    tier1_effort: str | None = None,
    tier2_effort: str | None = None,
    use_precedents: bool = True,
    prefilter: Any = "ensemble-fast",
    use_detector: bool = True,
    method: str = "m1",
    client: LLMClient | None = None,
    **routing: Any,
) -> CascadeEngine:
    unknown = set(routing) - {f.name for f in fields(Routing)}
    if unknown:
        raise TypeError(f"unknown routing option(s): {sorted(unknown)}")
    t1 = role("tier1").with_overrides(model=tier1, effort=tier1_effort)
    t2 = role("tier2").with_overrides(model=tier2, effort=tier2_effort)
    return CascadeEngine(t1, t2, use_precedents, Routing(**routing), prefilter, use_detector, client, method)
