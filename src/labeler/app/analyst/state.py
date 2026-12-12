from __future__ import annotations

import json
import time
from collections.abc import Iterable
from typing import Any

from labeler.app.db import Connection, Row, now_iso
from labeler.app.policy_store import policy_from_yaml

QUEUES = ("held", "deferred", "escalated", "disputed")
NO_SLA = "9999-12-31T23:59:59.999Z"
RISK_LOW = 0.02
FINAL = ("VIOLATING", "ALLOWED")

COLUMNS = (
    "job_id", "source", "split", "received_at", "updated_at", "label_id", "model_label", "sections", "confidence",
    "risk_score", "risk_key", "decided_by", "policy_version", "policy_epoch", "labeled_at", "injection", "has_errors",
    "label_stale", "effective_label", "effective_sections", "review_state", "reviewers", "disputed",
    "last_review_id", "last_reviewed_at", "last_reviewer", "review_queue", "sla_due_at", "review_first",
)
CHUNK = 500


def result_sections(result: str | None) -> list[str]:
    return _dedupe(json.loads(result).get("policy_sections") or []) if result else []


_ALONE: dict[tuple[str, str], frozenset[str]] = {}


def review_alone_sections(conn: Connection, version: str, policy_hash: str) -> frozenset[str]:
    key = (version, policy_hash)
    hit = _ALONE.get(key)
    if hit is not None:
        return hit
    row = conn.execute("SELECT yaml, content_hash FROM policies WHERE version = ?", (version,)).fetchone()
    if row is None:
        return frozenset()
    policy = policy_from_yaml(row["yaml"])
    out = frozenset(s.id for s in policy.sections if s.alone == "NEEDS_REVIEW")
    if row["content_hash"] == policy_hash:
        _ALONE[key] = out
    return out


def _chunks(items: list, size: int = CHUNK) -> Iterable[list]:
    for i in range(0, len(items), size):
        yield items[i : i + size]


def _marks(n: int) -> str:
    return ",".join("?" * n)


def _dedupe(xs: Iterable[str]) -> list[str]:
    return list(dict.fromkeys(str(x) for x in xs))


def _row(conn: Connection, p: Row, reviews: list[Row]) -> dict[str, Any]:
    result = json.loads(p["result"])
    sections = _dedupe(result.get("policy_sections") or [])
    injection = bool(result.get("injection_flags"))
    latest = reviews[-1] if reviews else None
    effective_label = latest["decision"] if latest else p["label"]
    effective_sections = json.loads(latest["sections"]) if latest else sections
    per_reviewer = {r["reviewer"]: r for r in reviews}
    finals = {r["decision"] for r in per_reviewer.values() if r["decision"] in FINAL}
    disputed = len(finals) > 1
    queue = None
    if disputed:
        queue = "disputed"
    elif latest is not None and latest["decision"] == "NEEDS_REVIEW":
        queue = "escalated"
    elif latest is None and p["label"] == "NEEDS_REVIEW":
        alone = review_alone_sections(conn, p["policy_version"], p["policy_hash"])
        risk = p["risk_score"]
        deferred = bool(sections) and all(s in alone for s in sections) and risk is not None and risk < RISK_LOW and not injection
        queue = "deferred" if deferred else "held"
    return {
        "job_id": p["job_id"],
        "source": p["source"],
        "split": p["split"],
        "received_at": p["received_at"],
        "updated_at": p["updated_at"],
        "label_id": p["label_id"],
        "model_label": p["label"],
        "sections": json.dumps(sections, ensure_ascii=False),
        "confidence": float(p["confidence"]),
        "risk_score": p["risk_score"],
        "risk_key": float(p["risk_score"]) if p["risk_score"] is not None else -1.0,
        "decided_by": p["decided_by"] or "",
        "policy_version": p["policy_version"],
        "policy_epoch": int(p["policy_epoch"]),
        "labeled_at": p["labeled_at"],
        "injection": int(injection),
        "has_errors": int(bool(result.get("errors"))),
        "label_stale": int(p["l_hash"] != p["p_hash"]),
        "effective_label": effective_label,
        "effective_sections": json.dumps(_dedupe(effective_sections), ensure_ascii=False),
        "review_state": latest["outcome"] if latest else "unreviewed",
        "reviewers": len(per_reviewer),
        "disputed": int(disputed),
        "last_review_id": latest["id"] if latest else None,
        "last_reviewed_at": latest["created_at"] if latest else None,
        "last_reviewer": latest["reviewer"] if latest else None,
        "review_queue": queue,
        "sla_due_at": NO_SLA,
        "review_first": int(p["label"] == "NEEDS_REVIEW"),
    }


def compute(conn: Connection, job_ids: list[str]) -> dict[str, tuple[int, dict[str, Any]] | None]:
    out: dict[str, tuple[int, dict[str, Any]] | None] = {j: None for j in job_ids}
    for chunk in _chunks(list(dict.fromkeys(job_ids))):
        posts = conn.execute(
            "SELECT p.id AS posting_id, p.job_id, p.content_hash AS p_hash, p.source, p.split, p.received_at, p.updated_at, "
            "l.id AS label_id, l.content_hash AS l_hash, l.label, l.confidence, l.risk_score, l.decided_by, l.policy_version, "
            "l.policy_hash, l.policy_epoch, l.labeled_at, l.result "
            f"FROM postings p JOIN labels l ON l.id = p.current_label_id WHERE p.job_id IN ({_marks(len(chunk))})",
            chunk,
        ).fetchall()
        if not posts:
            continue
        label_ids = [p["label_id"] for p in posts]
        reviews: dict[int, list[Row]] = {}
        for r in conn.execute(
            f"SELECT id, label_id, reviewer, decision, sections, outcome, created_at FROM reviews WHERE label_id IN ({_marks(len(label_ids))}) "
            "ORDER BY id",
            label_ids,
        ):
            reviews.setdefault(r["label_id"], []).append(r)
        for p in posts:
            out[p["job_id"]] = (p["posting_id"], _row(conn, p, reviews.get(p["label_id"], [])))
    return out


_INSERT = (
    f"INSERT INTO analyst_items (posting_id, version, changed_at, {', '.join(COLUMNS)}) "
    f"VALUES (:posting_id, 1, :changed_at, {', '.join(':' + c for c in COLUMNS)})"
)


def _write_sections(conn: Connection, posting_id: int, row: dict[str, Any], replace: bool) -> None:
    if replace:
        conn.execute("DELETE FROM analyst_item_sections WHERE posting_id = ?", (posting_id,))
    conn.executemany(
        "INSERT INTO analyst_item_sections (posting_id, section, received_at) VALUES (?, ?, ?)",
        [(posting_id, s, row["received_at"]) for s in json.loads(row["sections"])],
    )


def _apply(conn: Connection, job_id: str, new: tuple[int, dict[str, Any]] | None, old: Row | None) -> bool:
    if new is None:
        if old is None:
            return False
        conn.execute("DELETE FROM analyst_item_sections WHERE posting_id = ?", (old["posting_id"],))
        conn.execute("DELETE FROM analyst_items WHERE posting_id = ?", (old["posting_id"],))
        return True
    posting_id, row = new
    if old is None:
        conn.execute(_INSERT, row | {"posting_id": posting_id, "changed_at": now_iso()})
        _write_sections(conn, posting_id, row, replace=False)
        return True
    changed = [c for c in COLUMNS if old[c] != row[c]]
    if not changed:
        return False
    sets = ", ".join(f"{c} = :{c}" for c in changed)
    conn.execute(
        f"UPDATE analyst_items SET {sets}, version = version + 1, changed_at = :changed_at WHERE posting_id = :posting_id",
        {c: row[c] for c in changed} | {"posting_id": posting_id, "changed_at": now_iso()},
    )
    if "sections" in changed or "received_at" in changed:
        _write_sections(conn, posting_id, row, replace=True)
    return True


def refresh(conn: Connection, job_id: str) -> bool:
    new = compute(conn, [job_id])[job_id]
    old = conn.execute("SELECT * FROM analyst_items WHERE job_id = ?", (job_id,)).fetchone()
    return _apply(conn, job_id, new, old)


def refresh_many(conn: Connection, job_ids: Iterable[str]) -> int:
    ids = list(dict.fromkeys(job_ids))
    n = 0
    for chunk in _chunks(ids):
        new = compute(conn, chunk)
        olds = {r["job_id"]: r for r in conn.execute(f"SELECT * FROM analyst_items WHERE job_id IN ({_marks(len(chunk))})", chunk)}
        n += sum(_apply(conn, j, new[j], olds.get(j)) for j in chunk)
    return n


def rebuild(conn: Connection) -> dict[str, int]:
    labeled = [r[0] for r in conn.execute("SELECT job_id FROM postings WHERE current_label_id IS NOT NULL ORDER BY id")]
    changed = refresh_many(conn, labeled)
    gone = [r[0] for r in conn.execute(
        "SELECT i.job_id FROM analyst_items i LEFT JOIN postings p ON p.id = i.posting_id WHERE p.current_label_id IS NULL"
    )]
    changed += refresh_many(conn, gone)
    return {"rows": len(labeled), "changed": changed}


def rebuild_step(conn: Connection, after: int, limit: int) -> tuple[int | None, int]:
    rows = conn.execute("SELECT id, job_id FROM postings WHERE id > ? ORDER BY id LIMIT ?", (after, limit)).fetchall()
    if not rows:
        return None, 0
    return rows[-1]["id"], refresh_many(conn, [r["job_id"] for r in rows])


def rebuild_batched(db: Any, *, batch: int = 200, duty: float = 0.5) -> dict[str, Any]:
    cursor: int | None = 0
    batches = changed = 0
    longest = 0.0
    while cursor is not None:
        t0 = time.perf_counter()
        with db.write() as c:
            cursor, n = rebuild_step(c, cursor, batch)
        took = time.perf_counter() - t0
        batches, changed, longest = batches + 1, changed + n, max(longest, took)
        if cursor is not None:
            time.sleep(took * (1 - duty) / duty)
    rows = db.conn().execute("SELECT COUNT(*) FROM analyst_items").fetchone()[0]
    return {"rows": rows, "changed": changed, "batches": batches, "longest_batch_ms": round(longest * 1000, 1)}


def check(conn: Connection, limit: int = 100) -> list[dict[str, Any]]:
    problems: list[dict[str, Any]] = []
    jobs = [r[0] for r in conn.execute(
        "SELECT job_id FROM postings WHERE current_label_id IS NOT NULL UNION SELECT job_id FROM analyst_items"
    )]
    for chunk in _chunks(jobs):
        new = compute(conn, chunk)
        olds = {r["job_id"]: r for r in conn.execute(f"SELECT * FROM analyst_items WHERE job_id IN ({_marks(len(chunk))})", chunk)}
        secs: dict[int, set[str]] = {}
        for r in conn.execute(
            f"SELECT s.posting_id, s.section FROM analyst_item_sections s JOIN analyst_items i ON i.posting_id = s.posting_id "
            f"WHERE i.job_id IN ({_marks(len(chunk))})",
            chunk,
        ):
            secs.setdefault(r["posting_id"], set()).add(r["section"])
        for j in chunk:
            n, o = new[j], olds.get(j)
            if (n is None) != (o is None):
                problems.append({"job_id": j, "column": "row", "stored": o is not None, "expected": n is not None})
            elif n is not None:
                for c in COLUMNS:
                    if o[c] != n[1][c]:
                        problems.append({"job_id": j, "column": c, "stored": o[c], "expected": n[1][c]})
                if secs.get(n[0], set()) != set(json.loads(n[1]["sections"])):
                    problems.append({"job_id": j, "column": "analyst_item_sections", "stored": sorted(secs.get(n[0], set())),
                                     "expected": sorted(json.loads(n[1]["sections"]))})
            if len(problems) >= limit:
                return problems
    return problems
