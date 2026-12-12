from __future__ import annotations

import importlib
from typing import Any, Protocol, runtime_checkable

from labeler.policy import Policy
from labeler.schemas import LabelResult, Posting


@runtime_checkable
class Engine(Protocol):
    name: str

    def label(self, posting: Posting, policy: Policy) -> LabelResult:
        ...

    def describe(self) -> dict[str, Any]:
        ...


def load_engine(spec: str, **kwargs: Any) -> Engine:
    module_name, _, attr = spec.partition(":")
    if not attr:
        raise ValueError(f"engine spec must be 'module:factory', got {spec!r}")
    factory = getattr(importlib.import_module(module_name), attr)
    engine = factory(**kwargs)
    if not isinstance(engine, Engine):
        raise TypeError(f"{spec} did not return an Engine")
    return engine
