from __future__ import annotations

import json
from collections.abc import Sequence
from typing import Any

from labeler.app.db import Connection, Row, now_iso, xact_lock

TYPES: dict[str, str] = {
    "posting.labeled": "marketplace",
    "label.changed": "marketplace",
    "review.completed": "marketplace",
    "policy.published": "internal",
    "relabel.finished": "internal",
    "queue.dead_lettered": "internal",
    "relabel.paused": "internal",
    "relabel.resumed": "internal",
    "label.written": "internal",
    "review.written": "internal",
}
AUDIENCES = ("marketplace", "internal")


def emit(
    conn: Connection, type_: str, entity_type: str, entity_id: str, payload: dict[str, Any], audience: str | None = None
) -> int:
    if type_ not in TYPES:
        raise ValueError(f"unknown event type {type_!r}")
    audience = audience or TYPES[type_]
    if audience not in AUDIENCES:
        raise ValueError(f"unknown audience {audience!r}")
    xact_lock(conn, "events")
    cur = conn.execute(
        "INSERT INTO events (type, entity_type, entity_id, audience, payload, created_at) VALUES (?, ?, ?, ?, ?, ?) RETURNING id",
        (type_, entity_type, str(entity_id), audience, json.dumps(payload, ensure_ascii=False, sort_keys=True), now_iso()),
    )
    event_id = int(cur.fetchone()[0])
    return event_id


def event_dict(r: Row) -> dict[str, Any]:
    return {
        "id": r["id"],
        "type": r["type"],
        "entity_type": r["entity_type"],
        "entity_id": r["entity_id"],
        "created_at": r["created_at"],
        "payload": json.loads(r["payload"]),
    }


def read(
    conn: Connection, *, after: int = 0, limit: int = 100, types: Sequence[str] = ()) -> list[dict[str, Any]]:
    where, args = ["id > ?"], [after]
    if types:
        where.append(f"type IN ({','.join('?' * len(types))})")
        args += list(types)
    sql = f"SELECT * FROM events WHERE {' AND '.join(where)} ORDER BY id LIMIT ?"
    return [event_dict(r) for r in conn.execute(sql, (*args, limit))]


def effective_label(conn: Connection, label_row: Row) -> str:
    r = conn.execute(
        "SELECT decision FROM reviews WHERE label_id = ? AND reverted_at IS NULL ORDER BY id DESC LIMIT 1", (label_row["id"],)
    ).fetchone()
    return r["decision"] if r else label_row["label"]


def policy_relabel_of(conn: Connection, label_row: Row) -> int | None:
    origin = label_row["origin"] or ""
    relabel_id: int | None = None
    if origin.startswith("relabel:") and origin[8:].isdigit():
        relabel_id = int(origin[8:])
    elif label_row["queue_job_id"] is not None:
        q = conn.execute("SELECT kind, ref_id FROM queue_jobs WHERE id = ?", (label_row["queue_job_id"],)).fetchone()
        relabel_id = q["ref_id"] if q is not None and q["kind"] == "relabel" else None
    if relabel_id is None:
        return None
    r = conn.execute("SELECT kind FROM relabel_jobs WHERE id = ?", (relabel_id,)).fetchone()
    return relabel_id if r is not None and r["kind"] == "policy" else None


def label_promoted(conn: Connection, job_id: str, previous_id: int | None, label_id: int, cause: str = "label",
                   review_id: int | None = None) -> None:
    new = conn.execute("SELECT * FROM labels WHERE id = ?", (label_id,)).fetchone()
    old = conn.execute("SELECT * FROM labels WHERE id = ?", (previous_id,)).fetchone() if previous_id is not None else None
    sections = json.loads(new["result"]).get("policy_sections", [])
    new_effective = effective_label(conn, new)
    old_effective = effective_label(conn, old) if old is not None else None
    relabel_id = policy_relabel_of(conn, new) if cause == "label" else None
    emit(
        conn,
        "posting.labeled",
        "posting",
        job_id,
        {
            "job_id": job_id,
            "label_id": new["id"],
            "label": new["label"],
            "effective_label": new_effective,
            "policy_sections": sections,
            "policy_version": new["policy_version"],
            "policy_epoch": new["policy_epoch"],
            "content_hash": new["content_hash"],
            "decided_by": new["decided_by"],
            "origin": new["origin"],
            "previous_label_id": old["id"] if old is not None else None,
            "previous_label": old["label"] if old is not None else None,
            "content_changed": old is None or old["content_hash"] != new["content_hash"],
        },
    )
    if old is not None and old_effective != new_effective:
        emit(
            conn,
            "label.changed",
            "posting",
            job_id,
            {
                "job_id": job_id,
                "cause": cause,
                "label": new_effective,
                "previous_label": old_effective,
                "label_id": new["id"],
                "review_id": review_id,
                "policy_version": new["policy_version"],
                "policy_epoch": new["policy_epoch"],
                "content_hash": new["content_hash"],
                "relabel_id": relabel_id,
            },
        )


def review_recorded(conn: Connection, review: dict[str, Any], label_row: Row, previous_effective: str) -> None:
    emit(
        conn,
        "review.completed",
        "posting",
        review["job_id"],
        {
            "review_id": review["id"],
            "job_id": review["job_id"],
            "label_id": label_row["id"],
            "model_label": review["model_label"],
            "decision": review["decision"],
            "outcome": review["outcome"],
            "sections": review["sections"],
            "policy_version": label_row["policy_version"],
            "policy_epoch": label_row["policy_epoch"],
            "content_hash": label_row["content_hash"],
        },
    )
    current = conn.execute("SELECT current_label_id FROM postings WHERE job_id = ?", (review["job_id"],)).fetchone()
    if current is not None and current["current_label_id"] == label_row["id"] and review["decision"] != previous_effective:
        emit(
            conn,
            "label.changed",
            "posting",
            review["job_id"],
            {
                "job_id": review["job_id"],
                "cause": "review",
                "label": review["decision"],
                "previous_label": previous_effective,
                "label_id": label_row["id"],
                "review_id": review["id"],
                "policy_version": label_row["policy_version"],
                "policy_epoch": label_row["policy_epoch"],
                "content_hash": label_row["content_hash"],
                "relabel_id": None,
            },
        )


def effective_changed(conn: Connection, job_id: str, label_row: Row, previous: str, current: str, cause: str) -> None:
    if previous == current:
        return
    emit(
        conn,
        "label.changed",
        "posting",
        job_id,
        {
            "job_id": job_id,
            "cause": cause,
            "label": current,
            "previous_label": previous,
            "label_id": label_row["id"],
            "review_id": None,
            "policy_version": label_row["policy_version"],
            "policy_epoch": label_row["policy_epoch"],
            "content_hash": label_row["content_hash"],
            "relabel_id": None,
        },
    )


def relabel_finished(conn: Connection, relabel_id: int) -> None:
    r = conn.execute("SELECT * FROM relabel_jobs WHERE id = ?", (relabel_id,)).fetchone()
    emit(
        conn,
        "relabel.finished",
        "relabel",
        str(relabel_id),
        {"relabel_id": relabel_id} | {k: r[k] for k in ("policy_version", "status", "selected", "done", "changed", "failed", "skipped",
                                                        "held", "trigger", "trips")},
    )
