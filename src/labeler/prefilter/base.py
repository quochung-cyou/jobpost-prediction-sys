from __future__ import annotations

from dataclasses import asdict, dataclass, field
from typing import Any, Protocol

from labeler.policy import Policy
from labeler.schemas import Posting


@dataclass
class Signal:
    section: str
    kind: str
    field: str
    detail: str
    start: int = -1
    end: int = -1
    hint_index: int = -1

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass
class PrefilterOutput:
    risk: float
    model_scores: dict[str, float] = field(default_factory=dict)
    signals: list[Signal] = field(default_factory=list)
    latency_ms: float = 0.0

    def sections_hinted(self) -> list[str]:
        return sorted({s.section for s in self.signals})


class Prefilter(Protocol):
    def assess(self, posting: Posting, policy: Policy) -> PrefilterOutput: ...
