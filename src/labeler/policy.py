from __future__ import annotations

import argparse
import hashlib
import json
from pathlib import Path
from typing import Literal

import yaml
from pydantic import BaseModel, Field, field_validator, model_validator

from labeler import POLICIES_DIR
from labeler.schemas import Label, Posting
from labeler.textmatch import HintPatternError, compile_hint


class FieldHint(BaseModel):
    field: str
    empty: bool | None = None
    equals: bool | str | None = None

    @field_validator("field")
    @classmethod
    def _known_field(cls, v: str) -> str:
        if v not in Posting.model_fields or v == "job_id":
            raise ValueError(f"field hint on unknown posting field {v!r}")
        return v


class Section(BaseModel):
    id: str
    title: str
    text: str
    alone: Literal["VIOLATING", "NEEDS_REVIEW"] = "VIOLATING"
    hints: list[str] = Field(default_factory=list)
    field_hints: list[FieldHint] = Field(default_factory=list)

    @field_validator("hints")
    @classmethod
    def _compile(cls, v: list[str]) -> list[str]:
        for i, pattern in enumerate(v):
            try:
                compile_hint(pattern)
            except HintPatternError as exc:
                raise ValueError(f"hint {i}: {exc}") from None
        return v


class Policy(BaseModel):
    policy_id: str
    version: str
    parent_version: str | None = None
    title: str
    status: Literal["draft", "published", "archived"] = "draft"
    created_at: str | None = None
    published_at: str | None = None
    changelog: str = ""
    decision: str
    sections: list[Section]
    edge_cases: list[str] = Field(default_factory=list)

    @model_validator(mode="after")
    def _unique_ids(self) -> Policy:
        ids = [s.id for s in self.sections]
        if len(ids) != len(set(ids)):
            raise ValueError(f"duplicate section ids in {self.version}: {ids}")
        return self

    @property
    def section_ids(self) -> list[str]:
        return [s.id for s in self.sections]

    def section(self, sid: str) -> Section:
        for s in self.sections:
            if s.id == sid:
                return s
        raise KeyError(sid)

    def render(self) -> str:
        lines = [f"{self.title.upper()}, {self.version}", "", self.decision.strip(), ""]
        for s in self.sections:
            lines += [f"{s.id} {s.title}", s.text.strip(), ""]
        if self.edge_cases:
            lines.append("Edge cases")
            lines += [f"- {e.strip()}" for e in self.edge_cases]
        return "\n".join(lines).strip() + "\n"

    def content_hash(self) -> str:
        payload = self.model_dump(include={"decision", "sections", "edge_cases"}, mode="json")
        return hashlib.sha256(json.dumps(payload, sort_keys=True).encode()).hexdigest()[:16]

    def label_for_sections(self, applied: list[str] | set[str]) -> Label:
        applied = [sid for sid in applied if sid in self.section_ids]
        if not applied:
            return Label.ALLOWED
        if any(self.section(sid).alone == "VIOLATING" for sid in applied) or len(set(applied)) >= 2:
            return Label.VIOLATING
        return Label.NEEDS_REVIEW


class PolicyDiff(BaseModel):
    old: str
    new: str
    added: list[str]
    removed: list[str]
    changed: list[str]
    decision_changed: bool
    edge_cases_changed: bool

    @property
    def global_change(self) -> bool:
        return self.decision_changed or self.edge_cases_changed or bool(self.removed)


def diff(old: Policy, new: Policy) -> PolicyDiff:
    o = {s.id: s for s in old.sections}
    n = {s.id: s for s in new.sections}
    return PolicyDiff(
        old=old.version,
        new=new.version,
        added=[sid for sid in n if sid not in o],
        removed=[sid for sid in o if sid not in n],
        changed=[sid for sid in n if sid in o and n[sid].model_dump() != o[sid].model_dump()],
        decision_changed=old.decision.strip() != new.decision.strip(),
        edge_cases_changed=[e.strip() for e in old.edge_cases] != [e.strip() for e in new.edge_cases],
    )


def load_policy(version_or_path: str | Path) -> Policy:
    path = Path(version_or_path)
    if not path.suffix:
        path = POLICIES_DIR / f"{version_or_path}.yaml"
    return Policy.model_validate(yaml.safe_load(path.read_text()))


def parse_policy(text: str) -> Policy:
    return Policy.model_validate(yaml.safe_load(text))


def dump_policy(policy: Policy) -> str:
    return yaml.safe_dump(policy.model_dump(mode="json", exclude_none=False), sort_keys=False, allow_unicode=True)


def available_versions() -> list[str]:
    return sorted(p.stem for p in POLICIES_DIR.glob("*.yaml"))


def main(argv: list[str] | None = None) -> None:
    ap = argparse.ArgumentParser(prog="labeler policy")
    sub = ap.add_subparsers(dest="cmd", required=True)
    s = sub.add_parser("show")
    s.add_argument("version")
    d = sub.add_parser("diff")
    d.add_argument("old")
    d.add_argument("new")
    sub.add_parser("check")
    args = ap.parse_args(argv)
    if args.cmd == "show":
        p = load_policy(args.version)
        print(p.render())
        print(f"# content_hash={p.content_hash()}")
    elif args.cmd == "diff":
        print(diff(load_policy(args.old), load_policy(args.new)).model_dump_json(indent=2))
    else:
        for v in available_versions():
            p = load_policy(v)
            print(f"ok {v}: {len(p.sections)} sections, status={p.status}, hash={p.content_hash()}")


if __name__ == "__main__":
    main()
