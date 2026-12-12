from __future__ import annotations

import json
import re
from functools import lru_cache
from typing import Any

import yaml
from pydantic import ValidationError

from labeler.app import events
from labeler.app.db import Connection, Row, now_iso
from labeler.policy import Policy, dump_policy
from labeler.schemas import Posting
from labeler.textmatch import HintPatternError, compile_hint

POLICY_LOCK = "policies"
VERSION_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,31}$")
META_KEYS = ("version", "status", "parent_version", "created_at", "published_at")


class PolicyError(Exception):
    status_code = 400

    def __init__(self, message: str, errors: list[dict] | None = None):
        super().__init__(message)
        self.message = message
        self.errors = errors or [{"loc": [], "msg": message, "type": "policy_error"}]


class PolicyInvalid(PolicyError):
    status_code = 422


class PolicyConflict(PolicyError):
    status_code = 409


class PolicyNotFound(PolicyError):
    status_code = 404


def _pydantic_errors(e: ValidationError) -> list[dict]:
    return [{"loc": list(err["loc"]), "msg": err["msg"], "type": err["type"]} for err in e.errors(include_url=False)]


def check(data: Any) -> tuple[Policy | None, list[dict]]:
    if not isinstance(data, dict):
        return None, [{"loc": [], "msg": "a policy must be a mapping of keys to values", "type": "type_error"}]
    errors: list[dict] = []
    regex_sections: set[int] = set()
    sections = data.get("sections")
    if isinstance(sections, list):
        if not sections:
            errors.append({"loc": ["sections"], "msg": "a policy needs at least one section", "type": "too_short"})
        first_at: dict[str, int] = {}
        for i, s in enumerate(sections):
            if not isinstance(s, dict):
                continue
            hints = s.get("hints")
            for j, pattern in enumerate(hints if isinstance(hints, list) else []):
                try:
                    compile_hint(str(pattern))
                except HintPatternError as exc:
                    regex_sections.add(i)
                    errors.append({"loc": ["sections", i, "hints", j], "msg": f"invalid hint pattern: {exc}", "type": "regex_error"})
            field_hints = s.get("field_hints")
            for j, fh in enumerate(field_hints if isinstance(field_hints, list) else []):
                name = fh.get("field") if isinstance(fh, dict) else None
                if isinstance(name, str) and name not in Posting.model_fields:
                    errors.append(
                        {"loc": ["sections", i, "field_hints", j, "field"], "msg": f"postings have no field {name!r}", "type": "unknown_field"}
                    )
            sid = s.get("id")
            if isinstance(sid, str):
                if sid in first_at:
                    errors.append(
                        {"loc": ["sections", i, "id"], "msg": f"duplicate section id {sid!r} (also sections[{first_at[sid]}])", "type": "duplicate_id"}
                    )
                else:
                    first_at[sid] = i
    try:
        policy = Policy.model_validate(data)
    except ValidationError as e:
        policy = None
        for err in _pydantic_errors(e):
            loc = err["loc"]
            if len(loc) >= 3 and loc[0] == "sections" and loc[2] == "hints" and loc[1] in regex_sections:
                continue
            if "duplicate section ids" in err["msg"] and any(x["type"] == "duplicate_id" for x in errors):
                continue
            if any(x["type"] == "unknown_field" and x["loc"] == list(loc) for x in errors):
                continue
            errors.append(err)
    return (policy if not errors else None), errors


def _line_of(root: yaml.Node | None, loc: list) -> int | None:
    if root is None:
        return None
    node, line = root, root.start_mark.line + 1
    for part in loc:
        nxt = None
        if isinstance(node, yaml.MappingNode):
            nxt = next((v for k, v in node.value if isinstance(k, yaml.ScalarNode) and k.value == str(part)), None)
        elif isinstance(node, yaml.SequenceNode) and isinstance(part, int) and 0 <= part < len(node.value):
            nxt = node.value[part]
        if nxt is None:
            break
        node, line = nxt, nxt.start_mark.line + 1
    return line


def with_lines(text: str, errors: list[dict]) -> list[dict]:
    try:
        root = yaml.compose(text)
    except yaml.YAMLError:
        root = None
    return [e | {"line": _line_of(root, e["loc"])} for e in errors]


def validate_data(data: Any) -> Policy:
    policy, errors = check(data)
    if errors or policy is None:
        raise PolicyInvalid("policy validation failed", errors)
    return policy


def parse_yaml_text(text: str) -> tuple[Policy, dict]:
    try:
        data = yaml.safe_load(text)
    except yaml.YAMLError as exc:
        mark = getattr(exc, "problem_mark", None) or getattr(exc, "context_mark", None)
        line = mark.line + 1 if mark is not None else None
        raise PolicyInvalid("invalid YAML", [{"loc": ["yaml"], "msg": str(exc), "type": "yaml_error", "line": line}]) from None
    policy, errors = check(data)
    if errors or policy is None:
        raise PolicyInvalid("policy validation failed", with_lines(text, errors))
    return policy, data


def _yaml_scalar(value: Any) -> str:
    return "null" if value is None else json.dumps(value, ensure_ascii=False)


def set_metadata(text: str, meta: dict[str, Any]) -> str:
    out = text
    for key, value in meta.items():
        line = f"{key}: {_yaml_scalar(value)}"
        pattern = re.compile(rf"^{re.escape(key)}:[^\n]*$", re.MULTILINE)
        if pattern.search(out):
            out = pattern.sub(lambda _m, line=line: line, out, count=1)
        else:
            out = out.rstrip("\n") + "\n" + line + "\n"
    try:
        data = yaml.safe_load(out)
        if isinstance(data, dict) and all(data.get(k) == v for k, v in meta.items()):
            return out
    except yaml.YAMLError:
        pass
    data = yaml.safe_load(text) or {}
    data.update(meta)
    return dump_policy(validate_data(data))


@lru_cache(maxsize=256)
def _parse_cached(text: str) -> Policy:
    return Policy.model_validate(yaml.safe_load(text))


def policy_from_row(row: Row) -> Policy:
    p = _parse_cached(row["yaml"])
    return p.model_copy(
        update={
            "version": row["version"],
            "status": row["status"],
            "parent_version": row["parent_version"],
            "created_at": row["created_at"],
            "published_at": row["published_at"],
        }
    )


def policy_from_yaml(text: str) -> Policy:
    return _parse_cached(text)


def natural_key(version: str) -> tuple:
    return tuple(int(t) if t.isdigit() else t for t in re.split(r"(\d+)", version))


def published_version(conn: Connection) -> str | None:
    r = conn.execute("SELECT version FROM policies WHERE status = 'published'").fetchone()
    return r["version"] if r is not None else None


def authors_of(row: Row) -> list[str]:
    try:
        authors = json.loads(row["authors"] or "[]")
    except (IndexError, KeyError):
        authors = []
    return authors or ([row["created_by"]] if row["created_by"] else [])


class PolicyStore:
    def __init__(self, conn: Connection):
        self.c = conn

    def row(self, version: str) -> Row:
        r = self.c.execute("SELECT * FROM policies WHERE version = ?", (version,)).fetchone()
        if r is None:
            raise PolicyNotFound(f"policy {version!r} not found")
        return r

    def maybe_row(self, version: str) -> Row | None:
        return self.c.execute("SELECT * FROM policies WHERE version = ?", (version,)).fetchone()

    def active_row(self) -> Row | None:
        return self.c.execute("SELECT * FROM policies WHERE status = 'published'").fetchone()

    def get(self, version: str) -> Policy:
        return policy_from_row(self.row(version))

    def active(self) -> Policy | None:
        r = self.active_row()
        return policy_from_row(r) if r else None

    def list(self) -> list[dict]:
        rows = self.c.execute("SELECT * FROM policies").fetchall()
        out = []
        for r in sorted(rows, key=lambda r: natural_key(r["version"])):
            p = policy_from_row(r)
            out.append(
                {
                    "version": r["version"],
                    "status": r["status"],
                    "parent_version": r["parent_version"],
                    "created_at": r["created_at"],
                    "updated_at": r["updated_at"],
                    "published_at": r["published_at"],
                    "archived_at": r["archived_at"],
                    "changelog": p.changelog,
                    "content_hash": r["content_hash"],
                    "sections": p.section_ids,
                    "title": p.title,
                    "created_by": r["created_by"],
                    "updated_by": r["updated_by"],
                    "authors": authors_of(r),
                }
            )
        return out

    def next_version(self) -> str:
        nums = [int(m.group(1)) for (v,) in self.c.execute("SELECT version FROM policies") if (m := re.fullmatch(r"v(\d+)", v))]
        return f"v{max(nums, default=0) + 1}"

    def _content(self, yaml_text: str | None, policy: dict | None, fallback_yaml: str | None) -> str:
        if yaml_text is not None and policy is not None:
            raise PolicyInvalid("give either yaml or policy, not both")
        if yaml_text is not None:
            parse_yaml_text(yaml_text)
            return yaml_text
        if policy is not None:
            return dump_policy(validate_data(dict(policy)))
        if fallback_yaml is None:
            raise PolicyInvalid("yaml or policy is required")
        return fallback_yaml

    def create(
        self,
        *,
        parent_version: str | None,
        version: str | None,
        yaml_text: str | None,
        policy: dict | None,
        actor: str,
    ) -> Row:
        parent = self.row(parent_version) if parent_version else None
        version = version or self.next_version()
        if not VERSION_RE.match(version):
            raise PolicyInvalid(f"invalid version {version!r}", [{"loc": ["version"], "msg": "use letters, digits, . _ -", "type": "value_error"}])
        if self.maybe_row(version) is not None:
            raise PolicyConflict(f"policy {version!r} already exists")
        text = self._content(yaml_text, policy, parent["yaml"] if parent else None)
        now = now_iso()
        meta = {"version": version, "status": "draft", "parent_version": parent_version, "created_at": now, "published_at": None}
        text = set_metadata(text, meta)
        p, _ = parse_yaml_text(text)
        self.c.execute(
            "INSERT INTO policies (version, policy_id, status, parent_version, yaml, content_hash, changelog, created_at, "
            "updated_at, created_by, updated_by, authors) VALUES (?, ?, 'draft', ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (version, p.policy_id, parent_version, text, p.content_hash(), p.changelog, now, now, actor, actor, json.dumps([actor])),
        )
        return self.row(version)

    def validate(self, version: str, *, yaml_text: str | None, policy: dict | None) -> dict:
        r = self.maybe_row(version)
        if r is None and not VERSION_RE.match(version):
            raise PolicyInvalid(f"invalid version {version!r}", [{"loc": ["version"], "msg": "use letters, digits, . _ -", "type": "value_error"}])
        text = self._content(yaml_text, policy, None)
        if r is not None:
            meta = {k: r[k] for k in META_KEYS}
        else:
            active = self.active_row()
            meta = {"version": version, "status": "draft", "parent_version": active["version"] if active else None}
        p = policy_from_yaml(text).model_copy(update=meta)
        return {
            "ok": True,
            "version": version,
            "status": meta["status"],
            "exists": r is not None,
            "rendered": p.render(),
            "content_hash": p.content_hash(),
            "sections": p.section_ids,
        }

    def update(self, version: str, *, yaml_text: str | None, policy: dict | None, actor: str = "") -> Row:
        r = self.row(version)
        if r["status"] != "draft":
            raise PolicyConflict(f"policy {version} is {r['status']}; only drafts can be edited (create a new draft)")
        text = self._content(yaml_text, policy, None)
        meta = {k: r[k] for k in META_KEYS}
        text = set_metadata(text, meta)
        p, _ = parse_yaml_text(text)
        authors = authors_of(r)
        if actor and actor not in authors:
            authors.append(actor)
        self.c.execute(
            "UPDATE policies SET yaml = ?, content_hash = ?, changelog = ?, policy_id = ?, updated_at = ?, updated_by = ?, authors = ? "
            "WHERE version = ?",
            (text, p.content_hash(), p.changelog, p.policy_id, now_iso(), actor or r["updated_by"], json.dumps(authors), version),
        )
        return self.row(version)

    def insert_seed(self, policy: Policy, text: str, status: str, actor: str = "seed") -> Row:
        now = now_iso()
        published_at = (policy.published_at or now) if status in ("published", "archived") else None
        meta = {
            "version": policy.version,
            "status": status,
            "parent_version": policy.parent_version,
            "created_at": policy.created_at or now,
            "published_at": published_at,
        }
        text = set_metadata(text, meta)
        seq = None
        if status == "published":
            seq = self.c.execute("SELECT COALESCE(MAX(publish_seq), 0) + 1 FROM policies").fetchone()[0]
        self.c.execute(
            "INSERT INTO policies (version, policy_id, status, parent_version, yaml, content_hash, changelog, publish_seq, "
            "created_at, updated_at, published_at, created_by, updated_by, authors) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (
                policy.version,
                policy.policy_id,
                status,
                policy.parent_version,
                text,
                policy.content_hash(),
                policy.changelog,
                seq,
                meta["created_at"],
                now,
                published_at,
                actor,
                actor,
                json.dumps([actor]),
            ),
        )
        return self.row(policy.version)

    def publish(self, version: str) -> tuple[Row, Row | None]:
        r = self.row(version)
        if r["status"] == "published":
            raise PolicyConflict(f"policy {version} is already published")
        rollback = r["status"] == "archived"
        previous = self.active_row()
        now = now_iso()
        if previous is not None:
            meta = {k: previous[k] for k in META_KEYS} | {"status": "archived"}
            self.c.execute(
                "UPDATE policies SET status = 'archived', archived_at = ?, updated_at = ?, yaml = ? WHERE version = ?",
                (now, now, set_metadata(previous["yaml"], meta), previous["version"]),
            )
        seq = self.c.execute("SELECT COALESCE(MAX(publish_seq), 0) + 1 FROM policies").fetchone()[0]
        meta = {k: r[k] for k in META_KEYS} | {"status": "published", "published_at": now}
        self.c.execute(
            "UPDATE policies SET status = 'published', published_at = ?, archived_at = NULL, publish_seq = ?, updated_at = ?, "
            "yaml = ? WHERE version = ?",
            (now, seq, now, set_metadata(r["yaml"], meta), version),
        )
        events.emit(
            self.c,
            "policy.published",
            "policy",
            version,
            {
                "version": version,
                "publish_seq": seq,
                "content_hash": r["content_hash"],
                "previous_version": previous["version"] if previous is not None else None,
                "rollback": rollback,
            },
        )
        return self.row(version), previous
