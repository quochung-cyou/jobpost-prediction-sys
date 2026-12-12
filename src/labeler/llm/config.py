from __future__ import annotations

from dataclasses import dataclass, replace
from functools import lru_cache
from pathlib import Path

import yaml

from labeler import REPO_ROOT

MODELS_YAML = REPO_ROOT / "config" / "models.yaml"
PRICING_YAML = REPO_ROOT / "config" / "pricing.yaml"


@dataclass(frozen=True)
class RoleConfig:
    role: str
    model: str
    effort: str = "low"
    max_tokens: int = 6000
    timeout_s: float = 25.0
    max_tool_calls: int = 4

    def with_overrides(self, model: str | None = None, effort: str | None = None, **kw) -> RoleConfig:
        changes = {k: v for k, v in {"model": model, "effort": effort, **kw}.items() if v is not None}
        return replace(self, **changes)


@lru_cache(maxsize=4)
def _models_doc(path: Path = MODELS_YAML) -> dict:
    return yaml.safe_load(path.read_text())


@lru_cache(maxsize=1)
def model_ids() -> dict[str, str]:
    doc = yaml.safe_load(PRICING_YAML.read_text())
    return {k: v["bedrock_model_id"] for k, v in doc["models"].items()}


def role(name: str) -> RoleConfig:
    doc = _models_doc()
    if name not in doc["roles"]:
        raise KeyError(f"unknown role {name!r}; config/models.yaml defines {sorted(doc['roles'])}")
    cfg = RoleConfig(role=name, **doc["roles"][name])
    if cfg.model not in model_ids():
        raise KeyError(f"role {name} uses model {cfg.model!r}, which config/pricing.yaml does not list")
    return cfg


def deadline_s() -> float:
    return float(_models_doc().get("deadline_s", 55))


def context_tokens(model_key: str) -> int | None:
    value = (_models_doc().get("context_tokens") or {}).get(model_key)
    return int(value) if value is not None else None


def input_budget_tokens(role_name: str) -> int | None:
    value = (_models_doc().get("input_budget_tokens") or {}).get(role_name)
    return int(value) if value is not None else None
