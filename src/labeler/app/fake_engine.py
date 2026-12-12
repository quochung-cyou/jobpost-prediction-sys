from __future__ import annotations

import threading
import time
from typing import Any

from labeler.policy import Policy
from labeler.schemas import TEXT_FIELDS, EvidenceSpan, Label, LabelResult, Posting, RouteStep
from labeler.security.injection import detect
from labeler.textmatch import compile_hint, hint_subject, map_span


class FakeEngineError(RuntimeError):
    ...


class FakeEngine:
    name = "fake-hints"

    def __init__(self, latency_ms: float = 0.0, fail_job_ids: list[str] | None = None, fail_first: int = 0):
        self.latency_ms = float(latency_ms)
        self.fail_job_ids = set(fail_job_ids or [])
        self.fail_first = int(fail_first)
        self._calls = 0
        self._lock = threading.Lock()

    def describe(self) -> dict[str, Any]:
        return {"name": self.name, "latency_ms": self.latency_ms}

    def label(self, posting: Posting, policy: Policy) -> LabelResult:
        t0 = time.perf_counter()
        with self._lock:
            self._calls += 1
            calls = self._calls
        if self.latency_ms:
            time.sleep(self.latency_ms / 1000)
        if posting.job_id in self.fail_job_ids or calls <= self.fail_first:
            raise FakeEngineError(f"simulated engine failure for {posting.job_id}")
        spans: list[EvidenceSpan] = []
        signals: list[dict[str, Any]] = []
        for section in policy.sections:
            for i, pattern in enumerate(section.hints):
                rx = compile_hint(pattern)
                for field in TEXT_FIELDS:
                    text = posting.text_of(field)
                    subject, index = hint_subject(text)
                    m = rx.search(subject)
                    if m is None:
                        continue
                    start, end = map_span(index, m.start(), m.end())
                    quote = text[start:end]
                    if quote.strip():
                        spans.append(EvidenceSpan(quote=quote, field=field, start=start, end=end, section=section.id))
                        signals.append(
                            {"section": section.id, "kind": "pattern", "field": field, "detail": quote,
                             "start": start, "end": end, "hint_index": i}
                        )
                        break
        t_hints = time.perf_counter()
        applied = sorted({s.section for s in spans if s.section}, key=policy.section_ids.index)
        label = policy.label_for_sections(applied)
        flags = detect(posting).flags
        notes = ""
        if flags and label == Label.ALLOWED:
            label, notes = Label.NEEDS_REVIEW, " (held: possible injection)"
        t_end = time.perf_counter()
        confidence = 0.6 if label == Label.NEEDS_REVIEW else (0.9 if applied else 0.8)
        steps = [
            RouteStep(step="fake", outcome=f"{len(applied)} section(s) matched", latency_ms=round((t_hints - t0) * 1000, 3)),
            RouteStep(step="injection", outcome="flagged" if flags else "clean", latency_ms=round((t_end - t_hints) * 1000, 3)),
            RouteStep(step="decision", outcome=label.value + notes),
        ]
        return LabelResult(
            job_id=posting.job_id,
            label=label,
            policy_sections=applied,
            evidence=[s.quote for s in spans[:5]],
            evidence_spans=spans[:5],
            rationale=(f"Policy hints matched {', '.join(applied)}." if applied else "No policy hint matched."),
            confidence=confidence,
            policy_version=policy.version,
            decided_by="fake:hints",
            route=["fake"],
            route_steps=steps,
            risk_score=round(min(1.0, 0.1 + 0.3 * len(applied)), 3),
            signals=signals,
            injection_flags=flags,
            latency_ms=(time.perf_counter() - t0) * 1000,
        )


def build_fake_engine(**kwargs: Any) -> FakeEngine:
    return FakeEngine(**kwargs)
