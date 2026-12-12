from __future__ import annotations

import json
from typing import Any

from labeler.agent.precedents import PrecedentIndex
from labeler.agent.verify import QUOTABLE_FIELDS, verify_quote
from labeler.policy import Policy
from labeler.schemas import Posting

VERIFY_QUOTE = {
    "name": "verify_quote",
    "description": (
        "Check that a quote is verbatim text of one field of the posting under review. Returns the exact "
        "matching text (whitespace and quote marks as in the original) or why it does not match. Call it "
        "for any quote you are not certain is copied exactly."
    ),
    "strict": True,
    "input_schema": {
        "type": "object",
        "properties": {
            "field": {"type": "string", "enum": list(QUOTABLE_FIELDS)},
            "quote": {"type": "string", "description": "the passage, copied from the field"},
        },
        "required": ["field", "quote"],
        "additionalProperties": False,
    },
}
SEARCH_PRECEDENTS = {
    "name": "search_precedents",
    "description": (
        "Find the most similar past postings (from the historical, labelled set) to a piece of text, with "
        "their recorded outcome (fraudulent or legitimate in the historical data; not a policy decision). "
        "Call it when the decision turns on whether a pattern, template or recruiter is typical of scams. "
        "A similar past posting is context, never evidence: evidence must be quotes from this posting."
    ),
    "strict": True,
    "input_schema": {
        "type": "object",
        "properties": {"text": {"type": "string", "description": "a passage or summary to search for"}},
        "required": ["text"],
        "additionalProperties": False,
    },
}
GET_SECTION = {
    "name": "get_section",
    "description": "Return the full text of one policy section by id (for example the id of the section you are weighing).",
    "strict": True,
    "input_schema": {
        "type": "object",
        "properties": {"section_id": {"type": "string"}},
        "required": ["section_id"],
        "additionalProperties": False,
    },
}


def tool_definitions(use_precedents: bool) -> list[dict]:
    tools = [GET_SECTION, *([SEARCH_PRECEDENTS] if use_precedents else []), VERIFY_QUOTE]
    return sorted(tools, key=lambda t: t["name"])


class ToolBox:
    def __init__(self, posting: Posting, policy: Policy, index: PrecedentIndex | None, k: int = 3):
        self.posting = posting
        self.policy = policy
        self.index = index
        self.k = k

    def run(self, name: str, args: dict[str, Any]) -> tuple[str, bool]:
        if name == "verify_quote":
            c = verify_quote(self.posting, str(args.get("field", "")), str(args.get("quote", "")))
            if c.ok:
                return json.dumps(
                    {"verified": True, "field": c.span.field, "exact_text": c.span.quote, "note": c.reason},
                    ensure_ascii=False,
                ), False
            return json.dumps({"verified": False, "reason": c.reason}, ensure_ascii=False), False
        if name == "search_precedents":
            if self.index is None:
                return "precedent search is not available in this configuration", True
            hits = self.index.search(str(args.get("text", ""))[:4000], k=self.k, exclude=self.posting)
            return json.dumps({"precedents": hits}, ensure_ascii=False), False
        if name == "get_section":
            sid = str(args.get("section_id", "")).strip()
            if not sid.startswith("§") and sid:
                sid = "§" + sid
            try:
                s = self.policy.section(sid)
            except KeyError:
                return f"no section {sid!r}; sections are {self.policy.section_ids}", True
            return json.dumps(
                {"id": s.id, "title": s.title, "text": s.text, "on_its_own_yields": s.alone},
                ensure_ascii=False,
            ), False
        return f"unknown tool {name!r}", True
