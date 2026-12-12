from __future__ import annotations

import time
from dataclasses import dataclass, field

from labeler.agent.budget import over_budget
from labeler.agent.reconcile import Decision, check_quotes, reconcile
from labeler.agent.schema import AgentOutput, MalformedOutput, output_schema, parse_output
from labeler.agent.verify import QuoteCheck
from labeler.llm.client import CallUsage, LLMBadRequest, LLMClient, LLMResponse, LLMUnavailable
from labeler.llm.config import RoleConfig
from labeler.policy import Policy
from labeler.schemas import Posting


class Clock:
    def __init__(self, deadline_s: float):
        self.t0 = time.perf_counter()
        self.deadline_s = deadline_s
        self._wall = 0.0
        self._measured = 0.0

    def add(self, usage: CallUsage) -> None:
        if usage.replayed:
            self._wall += usage.wall_ms
            self._measured += usage.latency_ms

    def elapsed_ms(self) -> float:
        return (time.perf_counter() - self.t0) * 1000 - self._wall + self._measured

    def remaining_s(self) -> float:
        return self.deadline_s - self.elapsed_ms() / 1000

    def snapshot(self) -> dict:
        return {"deadline_s": self.deadline_s, "elapsed_ms": self.elapsed_ms(), "at": time.time()}

    @classmethod
    def restore(cls, snap: dict, now: float | None = None) -> Clock:
        clock = cls(float(snap["deadline_s"]))
        transit_s = max(0.0, (time.time() if now is None else now) - float(snap["at"]))
        clock.t0 = time.perf_counter() - float(snap["elapsed_ms"]) / 1000 - transit_s
        return clock

    def deadline_at(self) -> float:
        return time.time() + self.remaining_s()


@dataclass
class AgentRun:
    role: str
    model: str
    status: str = "ok"
    decision: Decision | None = None
    output: AgentOutput | None = None
    calls: list[CallUsage] = field(default_factory=list)
    errors: list[str] = field(default_factory=list)
    repaired: bool = False
    tool_calls: list[dict] = field(default_factory=list)
    call_tags: list[str] = field(default_factory=list)
    call_notes: list[str] = field(default_factory=list)

    @property
    def ok(self) -> bool:
        return self.status == "ok" and self.decision is not None

    def note(self, text: str) -> None:
        if self.call_notes:
            self.call_notes[-1] = text

    def totals(self) -> dict:
        return {
            "input_tokens": sum(c.input_tokens + c.cache_write_tokens for c in self.calls),
            "output_tokens": sum(c.output_tokens for c in self.calls),
            "cache_read_tokens": sum(c.cache_read_tokens for c in self.calls),
            "cost_usd": sum(c.cost_usd for c in self.calls),
        }

    def usage(self) -> dict:
        out = {
            "calls": len(self.calls),
            "tool_calls": len(self.tool_calls),
            "input_tokens": sum(c.input_tokens for c in self.calls),
            "cache_write_tokens": sum(c.cache_write_tokens for c in self.calls),
            "cache_read_tokens": sum(c.cache_read_tokens for c in self.calls),
            "output_tokens": sum(c.output_tokens for c in self.calls),
            "cost_usd": sum(c.cost_usd for c in self.calls),
            "model_ms": sum(c.latency_ms for c in self.calls),
        }
        served = sorted({c.served_model for c in self.calls if c.served_model})
        if served:
            out["served_models"] = served
            out["request_ids"] = [c.request_id for c in self.calls if c.request_id]
        return out


MIN_CALL_S = 4.0


def repair_text(failed: list[QuoteCheck]) -> str:
    lines = [
        "Some quotes in your assessment are not exact text of the posting, so they cannot be shown to an analyst:"
    ]
    for c in failed:
        lines.append(f'- {c.section} ({c.field}): "{c.quote[:200]}" ({c.reason})')
    lines.append(
        "For each one, copy the passage exactly as it appears in the named field (same characters, one "
        "contiguous span, no ellipses), or remove the quote. A section left with no exact quote should be "
        "marked unclear. Return the complete corrected assessment as JSON in the required format."
    )
    return "\n".join(lines)


class AgentBase:
    def __init__(self, cfg: RoleConfig, client: LLMClient, method: str = "m1"):
        self.cfg = cfg
        self.client = client
        self.method = method

    def _format(self, policy: Policy) -> dict:
        return {"effort": self.cfg.effort, "format": {"type": "json_schema", "schema": output_schema(policy)}}

    def _call(self, run: AgentRun, body: dict, clock: Clock, tag: str) -> LLMResponse | None:
        if error := over_budget(self.cfg, body):
            run.status = "over_budget"
            run.errors.append(f"{error} ({tag})")
            return None
        remaining = clock.remaining_s()
        if remaining < MIN_CALL_S:
            run.status = "deadline"
            run.errors.append(f"{self.cfg.role}: item deadline reached before {tag}")
            return None
        try:
            resp = self.client.create(
                self.cfg.model, body, timeout_s=min(self.cfg.timeout_s, remaining), tag=tag
            )
        except LLMBadRequest as exc:
            run.status = "rejected"
            run.errors.append(f"{self.cfg.role}: request rejected: {str(exc)[:300]}")
            return None
        except LLMUnavailable as exc:
            if run.calls and getattr(exc, "partial_run", None) is None:
                exc.partial_run = run
            raise
        run.calls.append(resp.usage)
        run.call_tags.append(tag)
        run.call_notes.append("")
        clock.add(resp.usage)
        if resp.stop_reason == "refusal":
            run.status = "refusal"
            run.errors.append(f"{self.cfg.role}: model refused ({tag})")
            run.note("refused")
            return None
        return resp

    def _parse(self, run: AgentRun, resp: LLMResponse, policy: Policy) -> AgentOutput | None:
        if resp.stop_reason == "max_tokens":
            run.status = "malformed"
            run.errors.append(f"{self.cfg.role}: output cut off at max_tokens")
            run.note("output cut off")
            return None
        try:
            out = parse_output(resp.text(), policy)
        except MalformedOutput as exc:
            run.status = "malformed"
            run.errors.append(f"{self.cfg.role}: malformed output: {exc}")
            run.note("malformed output")
            return None
        run.note(f"{out.label} {out.confidence:.2f}")
        return out

    def _finish(
        self,
        run: AgentRun,
        policy: Policy,
        posting: Posting,
        body: dict,
        resp: LLMResponse,
        clock: Clock,
        repair_overrides: dict | None = None,
    ) -> AgentRun:
        output = self._parse(run, resp, policy)
        if output is None:
            return run
        checks = check_quotes(output, posting)
        failed = [c for cs in checks.values() for c in cs if not c.ok]
        if failed:
            messages = [
                *body["messages"],
                {"role": "assistant", "content": resp.assistant_content()},
                {"role": "user", "content": [{"type": "text", "text": repair_text(failed)}]},
            ]
            repair_body = {**body, **(repair_overrides or {}), "messages": messages}
            try:
                r2 = self._call(run, repair_body, clock, f"{self.cfg.role}-repair")
            except LLMUnavailable as exc:
                run.errors.append(f"{self.cfg.role}: repair call unavailable: {str(exc)[:200]}")
                r2 = None
            if r2 is not None:
                out2 = self._parse(run, r2, policy)
                if out2 is not None:
                    output, checks, run.repaired = out2, check_quotes(out2, posting), True
                    left = sum(1 for cs in checks.values() for c in cs if not c.ok)
                    run.note(
                        f"repair: {len(failed)} quote(s) not found; "
                        + (f"{left} still unverified, dropped" if left else "fixed")
                        + f"; {out2.label} {out2.confidence:.2f}"
                    )
            if run.status != "ok":
                run.errors.append(
                    f"{self.cfg.role}: repair turn failed ({run.status}); unverified quotes dropped"
                )
                run.status = "ok"
        run.output = output
        run.decision = reconcile(policy, output, posting, checks)
        return run
