from __future__ import annotations

import hashlib
import json
from typing import Any

from labeler.app import events, label_events
from labeler.app.analyst import state as analyst_state
from labeler.app.db import Connection, Row, iso_ago, now_iso
from labeler.schemas import LabelResult, Posting


def content_hash(posting: Posting) -> str:
    payload = json.dumps(posting.model_dump(mode="json"), sort_keys=True, ensure_ascii=False)
    return hashlib.sha256(payload.encode()).hexdigest()[:16]


def company_of(posting: Posting) -> str:
    first = (posting.company_profile or "").strip().splitlines()[0:1]
    text = first[0].strip() if first else ""
    return text if len(text) <= 80 else text[:79].rstrip() + "…"


def _json(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False, sort_keys=True)


class PostingRepo:
    def __init__(self, conn: Connection):
        self.c = conn

    def get(self, job_id: str) -> Row | None:
        return self.c.execute("SELECT * FROM postings WHERE job_id = ?", (job_id,)).fetchone()

    @staticmethod
    def posting(row: Row) -> Posting:
        return Posting.model_validate_json(row["content"])

    def upsert(
        self,
        posting: Posting,
        *,
        status: str = "queued",
        source: str = "api",
        split: str | None = None,
        gold: int | None = None,
        received_at: str | None = None,
    ) -> tuple[Row, str]:
        h = content_hash(posting)
        now = now_iso()
        old = self.c.execute("SELECT * FROM postings WHERE job_id = ? FOR UPDATE", (posting.job_id,)).fetchone()
        if old is not None and old["content_hash"] == h:
            return old, "unchanged"
        fields = dict(
            content=posting.model_dump_json(),
            content_hash=h,
            title=posting.text_of("title").strip()[:300],
            company=company_of(posting),
            status=status,
            updated_at=now,
        )
        if old is None:
            inserted = self.c.execute(
                "INSERT INTO postings (job_id, content, content_hash, title, company, source, split, gold, status, "
                "received_at, updated_at) VALUES (:job_id, :content, :content_hash, :title, :company, :source, "
                ":split, :gold, :status, :received_at, :updated_at) ON CONFLICT (job_id) DO NOTHING RETURNING id",
                fields
                | dict(job_id=posting.job_id, source=source, split=split, gold=gold,
                       received_at=received_at or now)
                | dict(updated_at=received_at or now),
            ).fetchone()
            if inserted is None:
                return self.upsert(posting, status=status, source=source, split=split, gold=gold, received_at=received_at)
            action = "new"
        else:
            self.c.execute(
                "UPDATE postings SET content = :content, content_hash = :content_hash, title = :title, company = :company, "
                "status = :status, updated_at = :updated_at WHERE job_id = :job_id",
                fields | dict(job_id=posting.job_id),
            )
            self.c.execute("DELETE FROM postings_fts WHERE posting_id = ?", (old["id"],))
            action = "edited"
        row = self.get(posting.job_id)
        self.c.execute(
            "INSERT INTO postings_fts (posting_id, document) VALUES (?, to_tsvector('english', concat_ws(' ', ?::text, ?::text, ?::text)))",
            (row["id"], posting.title, posting.company_profile, posting.description),
        )
        if action == "edited":
            analyst_state.refresh(self.c, posting.job_id)
        return row, action

    def set_status(self, job_id: str, status: str, only_from: tuple[str, ...] = ()) -> None:
        if only_from:
            marks = ",".join("?" * len(only_from))
            self.c.execute(
                f"UPDATE postings SET status = ? WHERE job_id = ? AND status IN ({marks})", (status, job_id, *only_from)
            )
        else:
            self.c.execute("UPDATE postings SET status = ? WHERE job_id = ?", (status, job_id))

    def mark_failed_if_unlabeled(self, job_id: str) -> None:
        self.c.execute(
            "UPDATE postings SET status = 'failed' WHERE job_id = ? AND (current_label_id IS NULL OR "
            "(SELECT content_hash FROM labels WHERE id = postings.current_label_id) != postings.content_hash)",
            (job_id,),
        )


class LabelRepo:
    def __init__(self, conn: Connection):
        self.c = conn
        self._unannounced: dict[int, dict[str, Any]] = {}

    def ensure_engine(self, description: dict[str, Any], spec: str = "", deployed: bool = False) -> str:
        desc = _json(description)
        h = hashlib.sha256((spec + "\n" + desc).encode()).hexdigest()[:16]
        now = now_iso()
        self.c.execute(
            "INSERT INTO engines (hash, name, spec, description, first_seen_at, deployed_at) VALUES (?, ?, ?, ?, ?, ?) "
            "ON CONFLICT (hash) DO " + ("UPDATE SET deployed_at = excluded.deployed_at" if deployed else "NOTHING"),
            (h, str(description.get("name", spec)), spec, desc, now, now if deployed else None),
        )
        return h

    def insert(
        self,
        result: LabelResult,
        *,
        content_hash: str,
        policy_hash: str,
        policy_epoch: int,
        engine_hash: str,
        origin: str,
        lane: str | None = None,
        queue_job_id: int | None = None,
        queue_wait_ms: float | None = None,
        e2e_ms: float | None = None,
        labeled_at: str | None = None,
    ) -> int | None:
        labeled_at = labeled_at or now_iso()
        cur = self.c.execute(
            "INSERT INTO labels (job_id, content_hash, policy_version, policy_hash, policy_epoch, engine_hash, label, "
            "confidence, risk_score, decided_by, cost_usd, engine_latency_ms, queue_wait_ms, e2e_ms, lane, origin, "
            "queue_job_id, result, labeled_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?) "
            "ON CONFLICT (queue_job_id) DO NOTHING RETURNING id",
            (
                result.job_id,
                content_hash,
                result.policy_version,
                policy_hash,
                policy_epoch,
                engine_hash,
                result.label.value,
                float(result.confidence),
                result.risk_score,
                result.decided_by,
                float(result.cost_usd),
                float(result.latency_ms),
                queue_wait_ms,
                e2e_ms,
                lane,
                origin,
                queue_job_id,
                result.model_dump_json(),
                labeled_at,
            ),
        )
        row = cur.fetchone()
        if row is None:
            return None
        label_id = int(row[0])
        hint_sections = {str(s.get("section")) for s in result.signals if isinstance(s, dict) and s.get("section")}
        rows = [(label_id, s, "cited") for s in dict.fromkeys(result.policy_sections)]
        rows += [(label_id, s, "hint") for s in sorted(hint_sections)]
        self.c.executemany("INSERT INTO label_sections (label_id, section, kind) VALUES (?, ?, ?) ON CONFLICT DO NOTHING", rows)
        self._unannounced[label_id] = dict(result=result, label_id=label_id, origin=origin, lane=lane, policy_epoch=policy_epoch,
                                           engine_hash=engine_hash, labeled_at=labeled_at, queue_wait_ms=queue_wait_ms, e2e_ms=e2e_ms)
        return label_id

    def promote(self, job_id: str, label_id: int, content_hash: str, policy_epoch: int) -> bool:
        promoted, held = self._move(job_id, label_id, content_hash, policy_epoch)
        written = self._unannounced.pop(label_id, None)
        if written is not None:
            label_events.label_written(self.c, current=promoted, held=held, **written)
        return promoted

    def _move(self, job_id: str, label_id: int, content_hash: str, policy_epoch: int) -> tuple[bool, bool]:
        before = self.c.execute(
            "SELECT current_label_id, content_hash FROM postings WHERE job_id = ? FOR UPDATE", (job_id,)
        ).fetchone()
        previous_id = before["current_label_id"] if before is not None else None
        if previous_id is not None and previous_id != label_id and self.c.execute(
            "SELECT 1 FROM labels l JOIN reviews r ON r.label_id = l.id WHERE l.id = ? AND l.content_hash = ? AND r.reverted_at IS NULL "
            "LIMIT 1", (previous_id, content_hash)
        ).fetchone():
            self.c.execute(
                "UPDATE postings SET status = 'labeled' WHERE job_id = ? AND status = 'processing' AND current_label_id IS NOT NULL",
                (job_id,),
            )
            return False, True
        cur = self.c.execute(
            "UPDATE postings SET current_label_id = :lid, status = 'labeled' WHERE job_id = :job AND content_hash = :h AND ("
            "  current_label_id IS NULL"
            "  OR (SELECT content_hash FROM labels WHERE id = postings.current_label_id) != :h"
            "  OR (SELECT policy_epoch FROM labels WHERE id = postings.current_label_id) < :epoch"
            "  OR ((SELECT policy_epoch FROM labels WHERE id = postings.current_label_id) = :epoch AND NOT COALESCE("
            "    (SELECT e.deployed_at FROM labels l JOIN engines e ON e.hash = l.engine_hash WHERE l.id = postings.current_label_id)"
            "    > (SELECT e.deployed_at FROM labels l JOIN engines e ON e.hash = l.engine_hash WHERE l.id = :lid), false)))",
            dict(lid=label_id, job=job_id, h=content_hash, epoch=policy_epoch),
        )
        if cur.rowcount == 1:
            if previous_id != label_id:
                events.label_promoted(self.c, job_id, previous_id, label_id)
            analyst_state.refresh(self.c, job_id)
            return True, False
        self.c.execute(
            "UPDATE postings SET status = 'labeled' WHERE job_id = ? AND status = 'processing' AND current_label_id IS NOT NULL "
            "AND (SELECT content_hash FROM labels WHERE id = postings.current_label_id) = postings.content_hash",
            (job_id,),
        )
        return False, False

    def get(self, label_id: int) -> Row | None:
        return self.c.execute("SELECT * FROM labels WHERE id = ?", (label_id,)).fetchone()

    def find_same(self, job_id: str, content_hash: str, policy_version: str, engine_hash: str) -> Row | None:
        return self.c.execute(
            "SELECT * FROM labels WHERE job_id = ? AND content_hash = ? AND policy_version = ? AND engine_hash = ? "
            "ORDER BY id DESC LIMIT 1",
            (job_id, content_hash, policy_version, engine_hash),
        ).fetchone()

    def history(self, job_id: str, current_id: int | None) -> list[dict[str, Any]]:
        out = []
        for r in self.c.execute("SELECT * FROM labels WHERE job_id = ? ORDER BY id DESC", (job_id,)):
            out.append(label_dict(r) | {"current": r["id"] == current_id})
        return out


def label_dict(row: Row) -> dict[str, Any]:
    return json.loads(row["result"]) | {
        "label_id": row["id"],
        "labeled_at": row["labeled_at"],
        "origin": row["origin"],
        "lane": row["lane"],
        "engine_hash": row["engine_hash"],
        "policy_hash": row["policy_hash"],
        "content_hash": row["content_hash"],
    }


class ReviewRepo:
    def __init__(self, conn: Connection):
        self.c = conn

    def add(self, *, job_id: str, label_row: Row, decision: str, sections: list[str], note: str, reviewer: str) -> dict:
        outcome = "confirmed" if decision == label_row["label"] else "overturned"
        previous_effective = events.effective_label(self.c, label_row)
        cur = self.c.execute(
            "INSERT INTO reviews (job_id, label_id, model_label, decision, sections, note, outcome, reviewer, created_at) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?) RETURNING id",
            (job_id, label_row["id"], label_row["label"], decision, _json(sections), note, outcome, reviewer, now_iso()),
        )
        review = self.get(int(cur.fetchone()[0]))
        events.review_recorded(self.c, review, label_row, previous_effective)
        label_events.review_written(self.c, review, label_row)
        analyst_state.refresh(self.c, job_id)
        return review

    def get(self, review_id: int) -> dict:
        r = self.c.execute("SELECT * FROM reviews WHERE id = ?", (review_id,)).fetchone()
        return review_dict(r)

    def for_job(self, job_id: str) -> list[dict]:
        return [review_dict(r) for r in self.c.execute("SELECT * FROM reviews WHERE job_id = ? ORDER BY id DESC", (job_id,))]

    def latest_for_label(self, label_id: int) -> dict | None:
        r = self.c.execute(
            "SELECT * FROM reviews WHERE label_id = ? AND reverted_at IS NULL ORDER BY id DESC LIMIT 1", (label_id,)
        ).fetchone()
        return review_dict(r) if r else None


def review_dict(r: Row) -> dict:
    return {
        "id": r["id"],
        "job_id": r["job_id"],
        "label_id": r["label_id"],
        "model_label": r["model_label"],
        "decision": r["decision"],
        "sections": json.loads(r["sections"]),
        "note": r["note"],
        "outcome": r["outcome"],
        "reviewer": r["reviewer"],
        "created_at": r["created_at"],
    }


class BatchRepo:
    def __init__(self, conn: Connection):
        self.c = conn

    def create(self, batch_id: str, priority: str, items: list[tuple[int, str, str]], rejected: int, actor: str) -> None:
        self.c.execute(
            "INSERT INTO batches (batch_id, priority, total, rejected, created_at, created_by) VALUES (?, ?, ?, ?, ?, ?)",
            (batch_id, priority, len(items), rejected, now_iso(), actor),
        )
        self.c.executemany(
            "INSERT INTO batch_items (batch_id, idx, job_id, content_hash) VALUES (?, ?, ?, ?)",
            [(batch_id, idx, job_id, h) for idx, job_id, h in items],
        )

    def status(self, batch_id: str) -> dict | None:
        b = self.c.execute("SELECT * FROM batches WHERE batch_id = ?", (batch_id,)).fetchone()
        if b is None:
            return None
        counts = {
            r["status"]: r["n"]
            for r in self.c.execute(
                "SELECT p.status, COUNT(*) AS n FROM batch_items i JOIN postings p ON p.job_id = i.job_id "
                "WHERE i.batch_id = ? GROUP BY p.status",
                (batch_id,),
            )
        }
        labeled, failed = counts.get("labeled", 0), counts.get("failed", 0)
        return {
            "batch_id": batch_id,
            "total": b["total"],
            "labeled": labeled,
            "failed": failed,
            "pending": b["total"] - labeled - failed,
            "rejected": b["rejected"],
            "priority": b["priority"],
            "created_at": b["created_at"],
        }


def _percentiles(values: list[float]) -> dict[str, float | None]:
    if not values:
        return {"p50": None, "p95": None, "n": 0}
    v = sorted(values)

    def pct(q: float) -> float:
        pos = (len(v) - 1) * q
        lo = int(pos)
        hi = min(lo + 1, len(v) - 1)
        return v[lo] + (v[hi] - v[lo]) * (pos - lo)

    return {"p50": round(pct(0.50), 1), "p95": round(pct(0.95), 1), "n": len(v)}


def stats(c: Connection, queue_depth: dict[str, dict[str, int]], oldest_live_s: float) -> dict[str, Any]:
    by_label = {r["label"]: r["n"] for r in c.execute("SELECT label, COUNT(*) AS n FROM current_labels GROUP BY label")}
    by_section = {
        r["section"]: r["n"]
        for r in c.execute(
            "SELECT s.section, COUNT(*) AS n FROM postings p JOIN label_sections s ON s.label_id = p.current_label_id "
            "WHERE s.kind = 'cited' GROUP BY s.section ORDER BY s.section"
        )
    }
    by_decided_by = {
        r["decided_by"]: r["n"] for r in c.execute("SELECT decided_by, COUNT(*) AS n FROM current_labels GROUP BY decided_by")
    }
    since = iso_ago(24 * 3600)
    cost = c.execute("SELECT COALESCE(SUM(cost_usd), 0) AS s, COUNT(*) AS n FROM labels WHERE labeled_at >= ?", (since,)).fetchone()
    live = [r[0] for r in c.execute("SELECT e2e_ms FROM labels WHERE labeled_at >= ? AND lane = 'live' AND e2e_ms IS NOT NULL", (since,))]
    engine_ms = [r[0] for r in c.execute("SELECT engine_latency_ms FROM labels WHERE labeled_at >= ? AND queue_job_id IS NOT NULL", (since,))]
    total = sum(by_label.values())
    reviews = c.execute(
        "SELECT COUNT(*) AS n, COALESCE(SUM(CASE WHEN r.outcome = 'overturned' THEN 1 ELSE 0 END), 0) AS o FROM reviews r "
        "WHERE r.id = (SELECT MAX(r2.id) FROM reviews r2 WHERE r2.label_id = r.label_id AND r2.reverted_at IS NULL) "
        "AND r.label_id IN (SELECT current_label_id FROM postings)"
    ).fetchone()
    return {
        "by_label": by_label,
        "by_section": by_section,
        "by_decided_by": by_decided_by,
        "queue": {
            "live": queue_depth["live"]["queued"] + queue_depth["live"]["leased"],
            "backfill": queue_depth["backfill"]["queued"] + queue_depth["backfill"]["leased"],
            "failed": queue_depth["live"]["dead"] + queue_depth["backfill"]["dead"],
            "oldest_live_wait_s": round(oldest_live_s, 2),
            "detail": queue_depth,
        },
        "cost_usd_24h": round(float(cost["s"]), 6),
        "labels_24h": cost["n"],
        "cost_per_1k_usd": round(float(cost["s"]) / cost["n"] * 1000, 4) if cost["n"] else None,
        "latency_ms": _percentiles(live),
        "within_60s_share": (round(sum(1 for x in live if x <= 60_000) / len(live), 4) if live else None),
        "engine_latency_ms": _percentiles(engine_ms),
        "review_rate": round(by_label.get("NEEDS_REVIEW", 0) / total, 4) if total else 0.0,
        "reviewed": reviews["n"],
        "overturn_rate": round(reviews["o"] / reviews["n"], 4) if reviews["n"] else 0.0,
        "postings": c.execute("SELECT COUNT(*) FROM postings").fetchone()[0],
    }
