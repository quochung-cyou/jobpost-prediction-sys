from __future__ import annotations

import json
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Any

from labeler.llm.client import CallUsage, LLMResponse, LLMUnavailable
from labeler.policy import Policy


def assessment(
    policy: Policy, label: str, confidence: float = 0.9, injection: bool = False, **sections: dict
) -> str:
    out = {}
    for sid in policy.section_ids:
        key = "s" + sid.lstrip("§")
        a = sections.get(key, {})
        out[sid] = {
            "evidence": a.get("evidence", []),
            "absent_fields": a.get("absent_fields", []),
            "reasoning": a.get("reasoning", "test"),
            "applies": a.get("applies", "no"),
        }
    return json.dumps(
        {
            "sections": out,
            "injection_attempt": injection,
            "label": label,
            "rationale": "test rationale",
            "confidence": confidence,
        }
    )


@dataclass
class FakeClient:
    script: dict[str, list[Any]]
    calls: list[tuple[str, dict]] = field(default_factory=list)

    def create(self, model_key: str, body: dict, timeout_s: float = 30.0, tag: str = "", **_route: Any) -> LLMResponse:
        self.calls.append((model_key, body))
        queue = self.script.get(model_key)
        if not queue:
            raise AssertionError(f"unexpected call to {model_key}")
        item = queue.pop(0)
        if isinstance(item, Exception):
            raise item
        stop = "end_turn"
        if callable(item):
            content, stop = item(body)
        elif isinstance(item, tuple):
            content, stop = item
        else:
            content = [{"type": "text", "text": item}]
        usage = CallUsage(
            model=model_key,
            input_tokens=1000,
            output_tokens=200,
            cost_usd=0.001,
            latency_ms=500.0,
            wall_ms=1.0,
        )
        return LLMResponse(
            model_key,
            "k",
            content if isinstance(content, list) else [{"type": "text", "text": content}],
            stop,
            usage,
        )


def down(model: str) -> LLMUnavailable:
    return LLMUnavailable(f"{model} down")


Responder = Callable[[dict], tuple[list[dict], str]]
