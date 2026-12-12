from __future__ import annotations

import json
from typing import Any

from labeler.app.analyst.filters import (
    FACET_KEYS,
    STABLE_SORTS,
    Filter,
    compile_filter,
    decode_cursor,
    encode_cursor,
    keyset_sql,
    order_sql,
    sort_key,
)
from labeler.app.db import Connection, Row

SELECT_ITEMS = "SELECT i.*, p.title, p.company FROM analyst_items i JOIN postings p ON p.id = i.posting_id"
CATEGORICAL = {
    "label": "model_label",
    "effective_label": "effective_label",
    "decided_by": "decided_by",
    "policy_version": "policy_version",
    "source": "source",
    "queue": "review_queue",
}
FLAGS = {"injection": "i.injection = 1", "errors": "i.has_errors = 1", "stale": "i.label_stale = 1"}


def summary(r: Row) -> dict[str, Any]:
    return {
        "job_id": r["job_id"],
        "title": r["title"],
        "company": r["company"],
        "label": r["model_label"],
        "label_id": r["label_id"],
        "policy_sections": json.loads(r["sections"]),
        "confidence": r["confidence"],
        "risk_score": r["risk_score"],
        "decided_by": r["decided_by"],
        "policy_version": r["policy_version"],
        "policy_epoch": r["policy_epoch"],
        "labeled_at": r["labeled_at"],
        "received_at": r["received_at"],
        "review_status": r["review_state"],
        "effective_label": r["effective_label"],
        "effective_sections": json.loads(r["effective_sections"]),
        "reviewers": r["reviewers"],
        "disputed": bool(r["disputed"]),
        "last_reviewed_at": r["last_reviewed_at"],
        "queue": r["review_queue"],
        "injection": bool(r["injection"]),
        "errors": bool(r["has_errors"]),
        "stale": bool(r["label_stale"]),
        "source": r["source"],
        "version": r["version"],
    }


def page_sql(f: Filter, *, sort: str, limit: int, cursor: str | None, now: str) -> tuple[str, dict[str, Any]]:
    compiled = compile_filter(f, now=now)
    where, params = list(compiled.where), compiled.params
    if cursor:
        where.append(keyset_sql(sort, decode_cursor(cursor, sort, f.fingerprint()), params))
    params["lim"] = limit + 1
    sql = SELECT_ITEMS + (" WHERE " + " AND ".join(where) if where else "") + f" ORDER BY {order_sql(sort)} LIMIT :lim"
    return sql, params


def list_items(conn: Connection, f: Filter, *, sort: str, limit: int, cursor: str | None, now: str) -> dict[str, Any]:
    sql, params = page_sql(f, sort=sort, limit=limit, cursor=cursor, now=now)
    rows = conn.execute(sql, params).fetchall()
    page = rows[:limit]
    nxt = encode_cursor(sort, f.fingerprint(), sort_key(page[-1], sort)) if len(rows) > limit else None
    return {"items": [summary(r) for r in page], "next_cursor": nxt, "sort": sort, "stable": sort in STABLE_SORTS}


def item(conn: Connection, job_id: str) -> dict[str, Any] | None:
    r = conn.execute(SELECT_ITEMS + " WHERE i.job_id = ?", (job_id,)).fetchone()
    return summary(r) if r is not None else None


def count(conn: Connection, f: Filter, now: str) -> int:
    c = compile_filter(f, now=now)
    return conn.execute(f"SELECT COUNT(*) FROM analyst_items i WHERE {c.sql()}", c.params).fetchone()[0]


def _group(col: str, filtered: bool) -> str:
    return col


def facet_sql(f: Filter, name: str, now: str) -> list[tuple[str, dict[str, Any]]]:
    base = f.without(FACET_KEYS[name])
    c = compile_filter(base, now=now)
    where = c.sql()
    filtered = bool(c.where)
    if name in CATEGORICAL:
        col = CATEGORICAL[name]
        return [(f"SELECT i.{col} AS v, COUNT(*) AS n FROM analyst_items i WHERE {where} GROUP BY {_group('i.' + col, filtered)}",
                 c.params)]
    if name == "review_status":
        return [
            (f"SELECT i.review_state AS v, COUNT(*) AS n FROM analyst_items i WHERE {where} GROUP BY {_group('i.review_state', filtered)}",
             c.params),
            (f"SELECT 'disputed' AS v, COUNT(*) AS n FROM analyst_items i WHERE {where} AND i.disputed = 1", c.params),
        ]
    if name == "section":
        if base.is_empty():
            return [("SELECT s.section AS v, COUNT(*) AS n FROM analyst_item_sections s GROUP BY s.section", {})]
        sql = (f"SELECT s.section AS v, COUNT(*) AS n FROM analyst_item_sections s JOIN analyst_items i ON i.posting_id = s.posting_id "
               f"WHERE {where} GROUP BY {_group('s.section', True)}")
        return [(sql, c.params)]
    if name in FLAGS:
        return [(f"SELECT 'true' AS v, COUNT(*) AS n FROM analyst_items i WHERE {where} AND {FLAGS[name]}", c.params)]
    raise KeyError(name)


def facets(conn: Connection, f: Filter, names: list[str], now: str) -> dict[str, Any]:
    out: dict[str, Any] = {}
    total = count(conn, f, now)
    for name in names:
        counts: dict[str, int] = {}
        for sql, params in facet_sql(f, name, now):
            for r in conn.execute(sql, params):
                counts["none" if r["v"] is None else str(r["v"])] = r["n"]
        if name == "review_status":
            counts["reviewed"] = counts.get("confirmed", 0) + counts.get("overturned", 0)
            for k in ("unreviewed", "confirmed", "overturned"):
                counts.setdefault(k, 0)
        if name == "queue":
            counts["any"] = sum(n for k, n in counts.items() if k != "none")
        if name == "decided_by":
            tiers: dict[str, int] = {}
            for k, n in counts.items():
                tiers[k.split(":", 1)[0]] = tiers.get(k.split(":", 1)[0], 0) + n
            out["decided_tier"] = dict(sorted(tiers.items()))
        out[name] = dict(sorted(counts.items(), key=lambda kv: (-kv[1], kv[0])))
    return {"total": total, "facets": out}
