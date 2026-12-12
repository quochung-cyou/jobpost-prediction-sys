from __future__ import annotations

from labeler.llm.cache import canonical
from labeler.llm.config import RoleConfig, context_tokens, input_budget_tokens

REQUEST_KEYS = ("system", "messages", "tools", "output_config", "tool_choice")


def estimate_tokens(body: dict) -> int:
    return len(canonical({k: body[k] for k in REQUEST_KEYS if k in body}).encode("utf-8"))


def input_budget(cfg: RoleConfig) -> int | None:
    budget, ctx = input_budget_tokens(cfg.role), context_tokens(cfg.model)
    limits = [x for x in (budget, None if ctx is None else ctx - cfg.max_tokens) if x is not None]
    return min(limits) if limits else None


def over_budget(cfg: RoleConfig, body: dict) -> str | None:
    limit = input_budget(cfg)
    if limit is None:
        return None
    est = estimate_tokens(body)
    if est <= limit:
        return None
    return f"{cfg.role}: request not sent: estimated {est:,} input tokens, over the {limit:,}-token budget"
