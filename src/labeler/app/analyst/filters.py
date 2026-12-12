from __future__ import annotations

import base64
import datetime as dt
import hashlib
import json
import re
from collections.abc import Iterable, Mapping
from dataclasses import dataclass, fields, replace
from typing import Any

from labeler.app.analyst.state import QUEUES

LABELS = ("VIOLATING", "ALLOWED", "NEEDS_REVIEW")
REVIEW_STATUSES = ("unreviewed", "reviewed", "confirmed", "overturned", "disputed")
QUEUE_VALUES = (*QUEUES, "any", "none")
SECTION_MATCH = ("any", "all")
MAX_VALUES = 50
MAX_JOB_IDS = 1000
MAX_Q = 200
MAX_KEY = 128

SORTS: dict[str, tuple[tuple[str, ...], str]] = {
    "newest": (("received_at", "posting_id"), "DESC"),
    "oldest": (("received_at", "posting_id"), "ASC"),
    "recently_labeled": (("labeled_at", "posting_id"), "DESC"),
    "confidence_asc": (("confidence", "posting_id"), "ASC"),
    "confidence_desc": (("confidence", "posting_id"), "DESC"),
    "risk_desc": (("risk_key", "posting_id"), "DESC"),
    "risk_asc": (("risk_key", "posting_id"), "ASC"),
    "review_first": (("review_first", "received_at", "posting_id"), "DESC"),
}
STABLE_SORTS = ("newest", "oldest")

LIST_KEYS = ("label", "effective_label", "section", "decided_by", "policy_version", "review_status", "queue",
             "source", "job_id")
BOOL_KEYS = ("injection", "errors", "stale")
UNIT_KEYS = ("min_risk", "max_risk", "min_confidence", "max_confidence")
INT_KEYS = ("min_epoch", "max_epoch")
DATE_KEYS = ("received_after", "received_before", "labeled_after", "labeled_before")
FILTER_KEYS = frozenset((*LIST_KEYS, *BOOL_KEYS, *UNIT_KEYS, *INT_KEYS, *DATE_KEYS, "section_match", "q"))
FACET_KEYS = {
    "label": ("label",),
    "effective_label": ("effective_label",),
    "section": ("section", "section_match"),
    "decided_by": ("decided_by",),
    "policy_version": ("policy_version",),
    "review_status": ("review_status",),
    "queue": ("queue",),
    "source": ("source",),
    "injection": ("injection",),
    "errors": ("errors",),
    "stale": ("stale",),
}

_SAFE = re.compile(r"^[^\x00-\x1f,]{1,128}$")


class FilterError(Exception):
    def __init__(self, errors: list[dict[str, Any]]):
        super().__init__("; ".join(e["msg"] for e in errors))
        self.errors = errors


@dataclass(frozen=True)
class Filter:
    label: tuple[str, ...] = ()
    effective_label: tuple[str, ...] = ()
    section: tuple[str, ...] = ()
    section_match: str = "any"
    decided_by: tuple[str, ...] = ()
    min_risk: float | None = None
    max_risk: float | None = None
    min_confidence: float | None = None
    max_confidence: float | None = None
    policy_version: tuple[str, ...] = ()
    min_epoch: int | None = None
    max_epoch: int | None = None
    review_status: tuple[str, ...] = ()
    queue: tuple[str, ...] = ()
    injection: bool | None = None
    errors: bool | None = None
    stale: bool | None = None
    source: tuple[str, ...] = ()
    received_after: str | None = None
    received_before: str | None = None
    labeled_after: str | None = None
    labeled_before: str | None = None
    q: str | None = None
    job_id: tuple[str, ...] = ()

    def canonical(self) -> dict[str, Any]:
        out: dict[str, Any] = {}
        for f in fields(self):
            v = getattr(self, f.name)
            if v is None or v == () or (f.name == "section_match" and (v == "any" or not self.section)):
                continue
            out[f.name] = sorted(v) if isinstance(v, tuple) else v
        return out

    def fingerprint(self) -> str:
        return hashlib.sha256(json.dumps(self.canonical(), sort_keys=True, ensure_ascii=False).encode()).hexdigest()[:16]

    def without(self, keys: Iterable[str]) -> Filter:
        defaults = {f.name: f.default for f in fields(self)}
        return replace(self, **{k: defaults[k] for k in keys})

    def is_empty(self) -> bool:
        return not self.canonical()


def _values(raw: Any) -> list[str]:
    if raw is None:
        return []
    if isinstance(raw, bool):
        return ["true" if raw else "false"]
    if isinstance(raw, int | float):
        return [repr(raw) if isinstance(raw, float) else str(raw)]
    if isinstance(raw, list | tuple):
        out: list[str] = []
        for x in raw:
            out += _values(x) if not isinstance(x, list | tuple) else []
        return out
    return [str(raw)]


def normalize(params: Mapping[str, Any] | Iterable[tuple[str, str]]) -> dict[str, list[str]]:
    items = params.items() if isinstance(params, Mapping) else params
    out: dict[str, list[str]] = {}
    for k, v in items:
        vals = _values(v)
        if k in LIST_KEYS and k != "job_id":
            vals = [part.strip() for x in vals for part in x.split(",")]
        out.setdefault(k, []).extend(x for x in (s.strip() for s in vals) if x != "")
    return out


def _parse_bool(s: str) -> bool | None:
    t = s.strip().lower()
    if t in ("1", "true", "yes", "on"):
        return True
    if t in ("0", "false", "no", "off"):
        return False
    return None


def parse_time(s: str) -> str | None:
    t = s.strip()
    try:
        if re.fullmatch(r"\d{4}-\d{2}-\d{2}", t):
            d = dt.datetime.fromisoformat(t + "T00:00:00+00:00")
        else:
            d = dt.datetime.fromisoformat(t.replace("Z", "+00:00") if t.endswith("Z") else t)
            if d.tzinfo is None:
                d = d.replace(tzinfo=dt.UTC)
    except ValueError:
        return None
    return d.astimezone(dt.UTC).isoformat(timespec="milliseconds").replace("+00:00", "Z")


def parse(
    params: Mapping[str, Any] | Iterable[tuple[str, str]],
    *,
    loc: str = "query",
    allowed_extra: Iterable[str] = (),
    known_sections: set[str] | None = None,
    known_versions: set[str] | None = None,
) -> tuple[Filter, dict[str, list[str]]]:
    data = normalize(params)
    extra = set(allowed_extra)
    errors: list[dict[str, Any]] = []

    def err(key: str, msg: str, type_: str = "value_error") -> None:
        errors.append({"loc": [loc, key], "msg": msg, "type": type_})

    unknown = sorted(k for k in data if k not in FILTER_KEYS and k not in extra)
    for k in unknown:
        err(k, f"unknown parameter {k!r}; filters are {sorted(FILTER_KEYS)}" + (f", plus {sorted(extra)}" if extra else ""),
            "extra_forbidden")
    kw: dict[str, Any] = {}

    def enum_list(key: str, allowed: tuple[str, ...]) -> None:
        vals = list(dict.fromkeys(data.get(key, [])))
        bad = [v for v in vals if v not in allowed]
        if bad:
            err(key, f"{key} must be one of {list(allowed)}; got {bad}", "enum")
        kw[key] = tuple(v for v in vals if v in allowed)

    def free_list(key: str, limit: int = MAX_VALUES) -> None:
        vals = list(dict.fromkeys(data.get(key, [])))
        if len(vals) > limit:
            err(key, f"at most {limit} values for {key}", "too_long")
        bad = [v for v in vals if not _SAFE.match(v)]
        if bad:
            err(key, f"invalid {key} values {bad[:5]} (1-128 characters, no control characters or commas)")
        kw[key] = tuple(v for v in vals if _SAFE.match(v))[:limit]

    def single(key: str) -> str | None:
        vals = data.get(key, [])
        if len(vals) > 1:
            err(key, f"{key} takes one value, got {len(vals)}", "too_long")
        return vals[0] if vals else None

    enum_list("label", LABELS)
    enum_list("effective_label", LABELS)
    enum_list("review_status", REVIEW_STATUSES)
    enum_list("queue", QUEUE_VALUES)
    for key in ("section", "decided_by", "policy_version", "source"):
        free_list(key)
    job_ids = list(dict.fromkeys(data.get("job_id", [])))
    if len(job_ids) > MAX_JOB_IDS:
        err("job_id", f"at most {MAX_JOB_IDS} job ids", "too_long")
    kw["job_id"] = tuple(j for j in job_ids if 0 < len(j) <= MAX_KEY)[:MAX_JOB_IDS]
    if len(kw["job_id"]) != len(job_ids[:MAX_JOB_IDS]):
        err("job_id", f"job ids are 1-{MAX_KEY} characters")

    sm = single("section_match")
    if sm is not None and sm not in SECTION_MATCH:
        err("section_match", f"section_match must be one of {list(SECTION_MATCH)}", "enum")
    kw["section_match"] = sm if sm in SECTION_MATCH else "any"

    for key in BOOL_KEYS:
        s = single(key)
        if s is None:
            continue
        b = _parse_bool(s)
        if b is None:
            err(key, f"{key} must be true or false, got {s!r}", "bool_parsing")
        kw[key] = b
    for key in UNIT_KEYS:
        s = single(key)
        if s is None:
            continue
        try:
            x = float(s)
        except ValueError:
            err(key, f"{key} must be a number, got {s!r}", "float_parsing")
            continue
        if not 0.0 <= x <= 1.0:
            err(key, f"{key} must be between 0 and 1, got {x}", "less_than_equal")
            continue
        kw[key] = x
    for key in INT_KEYS:
        s = single(key)
        if s is None:
            continue
        try:
            n = int(s)
        except ValueError:
            err(key, f"{key} must be an integer, got {s!r}", "int_parsing")
            continue
        if n < 0:
            err(key, f"{key} must be 0 or more", "greater_than_equal")
            continue
        kw[key] = n
    for key in DATE_KEYS:
        s = single(key)
        if s is None:
            continue
        t = parse_time(s)
        if t is None:
            err(key, f"{key} must be an ISO date (2026-12-01) or datetime (2026-12-01T09:30:00Z), got {s!r}", "datetime_parsing")
        kw[key] = t
    q = single("q")
    if q is not None:
        if len(q) > MAX_Q:
            err("q", f"q is at most {MAX_Q} characters", "too_long")
        elif fts_query(q):
            kw["q"] = q.strip()

    for lo, hi in (("min_risk", "max_risk"), ("min_confidence", "max_confidence"), ("min_epoch", "max_epoch")):
        if kw.get(lo) is not None and kw.get(hi) is not None and kw[lo] > kw[hi]:
            err(lo, f"{lo} ({kw[lo]}) is above {hi} ({kw[hi]})")
    for lo, hi in (("received_after", "received_before"), ("labeled_after", "labeled_before")):
        if kw.get(lo) and kw.get(hi) and kw[lo] >= kw[hi]:
            err(lo, f"{lo} must be earlier than {hi}")
    if known_sections is not None:
        bad = [s for s in kw["section"] if s not in known_sections]
        if bad:
            err("section", f"unknown sections {bad}: no stored policy version has them")
    if known_versions is not None:
        bad = [v for v in kw["policy_version"] if v not in known_versions]
        if bad:
            err("policy_version", f"unknown policy versions {bad}")
    if errors:
        raise FilterError(errors)
    return Filter(**{k: v for k, v in kw.items() if v is not None}), {k: data[k] for k in extra if k in data}


def from_canonical(data: dict[str, Any]) -> Filter:
    kw = {k: tuple(v) if isinstance(v, list) else v for k, v in data.items()}
    return Filter(**kw)


def fts_query(q: str) -> str:
    words = re.findall(r"\w+", q.replace("_", " "))
    return " & ".join(f"{w}:*" for w in words)


@dataclass
class Compiled:
    where: list[str]
    params: dict[str, Any]

    def sql(self) -> str:
        return " AND ".join(self.where) if self.where else "1 = 1"


def compile_filter(f: Filter, *, now: str, alias: str = "i", params: dict[str, Any] | None = None) -> Compiled:
    a = alias
    where: list[str] = []
    p: dict[str, Any] = params if params is not None else {}

    def bind(value: Any) -> str:
        name = f"f{len(p)}"
        p[name] = value
        return f":{name}"

    def any_of(column: str, values: tuple[str, ...]) -> None:
        if len(values) == 1:
            where.append(f"{a}.{column} = {bind(values[0])}")
        elif values:
            where.append(f"{a}.{column} IN ({', '.join(bind(v) for v in values)})")

    any_of("model_label", f.label)
    any_of("effective_label", f.effective_label)
    any_of("source", f.source)
    any_of("job_id", f.job_id)
    if f.policy_version:
        any_of("policy_version", f.policy_version)
    if f.section:
        if f.section_match == "all" and len(f.section) > 1:
            for s in f.section:
                where.append(f"EXISTS (SELECT 1 FROM analyst_item_sections s WHERE s.posting_id = {a}.posting_id AND s.section = {bind(s)})")
        else:
            marks = ", ".join(bind(s) for s in f.section)
            where.append(f"{a}.posting_id IN (SELECT s.posting_id FROM analyst_item_sections s WHERE s.section IN ({marks}))")
    if f.decided_by:
        terms = []
        for v in f.decided_by:
            base = v.rstrip(":")
            terms.append(f"{a}.decided_by = {bind(base)}")
            terms.append(f"({a}.decided_by >= {bind(base + ':')} AND {a}.decided_by < {bind(base + ';')})")
        where.append("(" + " OR ".join(terms) + ")")
    if f.min_risk is not None:
        where.append(f"{a}.risk_key >= {bind(f.min_risk)}")
    if f.max_risk is not None:
        where.append(f"{a}.risk_key <= {bind(f.max_risk)}")
        if f.min_risk is None:
            where.append(f"{a}.risk_key >= 0")
    if f.min_confidence is not None:
        where.append(f"{a}.confidence >= {bind(f.min_confidence)}")
    if f.max_confidence is not None:
        where.append(f"{a}.confidence <= {bind(f.max_confidence)}")
    if f.min_epoch is not None:
        where.append(f"{a}.policy_epoch >= {bind(f.min_epoch)}")
    if f.max_epoch is not None:
        where.append(f"{a}.policy_epoch <= {bind(f.max_epoch)}")
    if f.review_status:
        terms = []
        states = [s for s in ("unreviewed", "confirmed", "overturned") if s in f.review_status]
        if "reviewed" in f.review_status:
            states = sorted(set(states) | {"confirmed", "overturned"})
        if len(states) == 1:
            terms.append(f"{a}.review_state = {bind(states[0])}")
        elif states:
            terms.append(f"{a}.review_state IN ({', '.join(bind(s) for s in states)})")
        if "disputed" in f.review_status:
            terms.append(f"{a}.disputed = 1")
        where.append(terms[0] if len(terms) == 1 else "(" + " OR ".join(terms) + ")")
    if f.queue:
        if "any" in f.queue:
            where.append(f"{a}.review_queue IS NOT NULL")
        else:
            named = tuple(q for q in f.queue if q in QUEUES)
            term = None
            if len(named) == 1:
                term = f"{a}.review_queue = {bind(named[0])}"
            elif named:
                term = f"{a}.review_queue IN ({', '.join(bind(q) for q in named)})"
            if "none" in f.queue:
                term = f"({a}.review_queue IS NULL OR {term})" if term else f"{a}.review_queue IS NULL"
            where.append(term)
    for key, column in (("injection", "injection"), ("errors", "has_errors"), ("stale", "label_stale")):
        v = getattr(f, key)
        if v is not None:
            where.append(f"{a}.{column} = {1 if v else 0}")
    if f.received_after:
        where.append(f"{a}.received_at >= {bind(f.received_after)}")
    if f.received_before:
        where.append(f"{a}.received_at < {bind(f.received_before)}")
    if f.labeled_after:
        where.append(f"{a}.labeled_at >= {bind(f.labeled_after)}")
    if f.labeled_before:
        where.append(f"{a}.labeled_at < {bind(f.labeled_before)}")
    if f.q and fts_query(f.q):
        fts = f"{a}.posting_id IN (SELECT posting_id FROM postings_fts WHERE document @@ to_tsquery('english', {bind(fts_query(f.q))}))"
        if len(f.q.split()) == 1:
            fts = f"({fts} OR {a}.job_id = {bind(f.q.strip())})"
        where.append(fts)
    return Compiled(where, p)


def order_sql(sort: str, alias: str = "i") -> str:
    cols, direction = SORTS[sort]
    return ", ".join(f"{alias}.{c} {direction}" for c in cols)


def keyset_sql(sort: str, key: list[Any], params: dict[str, Any], alias: str = "i") -> str:
    cols, direction = SORTS[sort]
    op = "<" if direction == "DESC" else ">"
    names = []
    for i, v in enumerate(key):
        params[f"k{i}"] = v
        names.append(f":k{i}")
    return f"({', '.join(f'{alias}.{c}' for c in cols)}) {op} ({', '.join(names)})"


def sort_key(row: Mapping[str, Any], sort: str) -> list[Any]:
    return [row[c] for c in SORTS[sort][0]]


def encode_cursor(sort: str, fingerprint: str, key: list[Any]) -> str:
    raw = json.dumps({"v": 1, "s": sort, "f": fingerprint, "k": key}, separators=(",", ":"), ensure_ascii=False)
    return base64.urlsafe_b64encode(raw.encode()).decode().rstrip("=")


def decode_cursor(cursor: str, sort: str, fingerprint: str) -> list[Any]:
    def bad(msg: str) -> FilterError:
        return FilterError([{"loc": ["query", "cursor"], "msg": msg, "type": "value_error"}])

    try:
        data = json.loads(base64.urlsafe_b64decode(cursor + "=" * (-len(cursor) % 4)))
    except (ValueError, TypeError):
        raise bad("invalid cursor") from None
    if not isinstance(data, dict) or data.get("v") != 1:
        raise bad("invalid cursor")
    if data.get("s") != sort or data.get("f") != fingerprint:
        raise bad("this cursor belongs to a different sort or filter; start again without a cursor")
    key = data.get("k")
    cols = SORTS[sort][0]
    if not isinstance(key, list) or len(key) != len(cols) or not all(isinstance(x, str | int | float) and not isinstance(x, bool) for x in key):
        raise bad("invalid cursor")
    if not isinstance(key[-1], int):
        raise bad("invalid cursor")
    return key


def describe() -> dict[str, Any]:
    return {
        "keys": sorted(FILTER_KEYS),
        "enums": {"label": list(LABELS), "effective_label": list(LABELS), "review_status": list(REVIEW_STATUSES),
                  "queue": list(QUEUE_VALUES), "section_match": list(SECTION_MATCH)},
        "booleans": list(BOOL_KEYS),
        "ranges": {"unit": list(UNIT_KEYS), "integer": list(INT_KEYS), "time": list(DATE_KEYS)},
        "sorts": list(SORTS),
        "stable_sorts": list(STABLE_SORTS),
        "facets": list(FACET_KEYS),
    }
