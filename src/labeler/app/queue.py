from __future__ import annotations

import random
import time
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Protocol

from labeler.app.db import Connection, Database, Row

LANES = ("live", "backfill")


@dataclass
class NewJob:
    kind: str
    job_id: str
    lane: str = "live"
    content_hash: str | None = None
    ref_id: int | None = None
    batch_id: str | None = None
    priority: int = 0


@dataclass
class Job:
    id: int
    kind: str
    lane: str
    job_id: str
    content_hash: str | None
    ref_id: int | None
    batch_id: str | None
    attempts: int
    max_attempts: int
    enqueued_at: float
    claimed_at: float
    pinned_policy_version: str | None
    lease_owner: str
    extra: dict = field(default_factory=dict)


class JobQueue(Protocol):
    def enqueue(self, conn: Connection, jobs: list[NewJob]) -> list[int]: ...
    def claim(self, worker_id: str, allow_backfill: bool = True) -> Job | None: ...
    def complete(self, conn: Connection, job: Job) -> bool: ...
    def fail(self, job: Job, error: str, permanent: bool = False) -> str: ...
    def extend(self, worker_id: str, job_ids: list[int]) -> int: ...
    def cancel(self, conn: Connection, kind: str, ref_ids: list[int]) -> int: ...
    def depth(self) -> dict[str, dict[str, int]]: ...


Pinner = Callable[[Connection, Row], str | None]
DeadHook = Callable[[Connection, Job, str], None]


class DbQueue:
    def __init__(
        self,
        db: Database,
        *,
        lease_seconds: float = 120.0,
        max_attempts: int = 5,
        backoff_base: float = 2.0,
        backoff_max: float = 300.0,
        backoff_jitter: float = 0.2,
        backfill_rate: float = 0.0,
        pinner: Pinner | None = None,
        on_dead: DeadHook | None = None,
        clock: Callable[[], float] = time.time,
    ):
        self.db = db
        self.lease_seconds = lease_seconds
        self.max_attempts = max_attempts
        self.backoff_base = backoff_base
        self.backoff_max = backoff_max
        self.backoff_jitter = backoff_jitter
        self.backfill_rate = backfill_rate
        self.pinner = pinner
        self.on_dead = on_dead
        self.clock = clock

    def enqueue(self, conn: Connection, jobs: list[NewJob]) -> list[int]:
        now = self.clock()
        ids = []
        for j in jobs:
            if j.lane not in LANES:
                raise ValueError(f"unknown lane {j.lane!r}")
            cur = conn.execute(
                "INSERT INTO queue_jobs (kind, lane, priority, job_id, content_hash, ref_id, batch_id, status, "
                "max_attempts, available_at, enqueued_at) VALUES (?, ?, ?, ?, ?, ?, ?, 'queued', ?, ?, ?) RETURNING id",
                (j.kind, j.lane, j.priority, j.job_id, j.content_hash, j.ref_id, j.batch_id, self.max_attempts, now, now),
            )
            ids.append(int(cur.fetchone()[0]))
        return ids

    def cancel(self, conn: Connection, kind: str, ref_ids: list[int]) -> int:
        if not ref_ids:
            return 0
        marks = ",".join("?" * len(ref_ids))
        cur = conn.execute(
            f"UPDATE queue_jobs SET status = 'cancelled', finished_at = ?, lease_owner = NULL "
            f"WHERE kind = ? AND ref_id IN ({marks}) AND status IN ('queued', 'leased')",
            (self.clock(), kind, *ref_ids),
        )
        return cur.rowcount

    def _ready(self, conn: Connection, lane: str, now: float) -> Row | None:
        return conn.execute(
            "SELECT * FROM queue_jobs WHERE status = 'queued' AND lane = ? AND available_at <= ? "
            "ORDER BY priority DESC, available_at, id LIMIT 1 FOR UPDATE SKIP LOCKED",
            (lane, now),
        ).fetchone()

    def _anything_to_do(self, now: float, allow_backfill: bool) -> bool:
        c = self.db.conn()
        lanes = LANES if allow_backfill else ("live",)
        for lane in lanes:
            if c.execute(
                "SELECT 1 FROM queue_jobs WHERE status = 'queued' AND lane = ? AND available_at <= ? LIMIT 1", (lane, now)
            ).fetchone():
                return True
        return bool(
            c.execute("SELECT 1 FROM queue_jobs WHERE status = 'leased' AND lease_expires_at < ? LIMIT 1", (now,)).fetchone()
        )

    def claim(self, worker_id: str, allow_backfill: bool = True) -> Job | None:
        now = self.clock()
        if not self._anything_to_do(now, allow_backfill):
            return None
        with self.db.write() as c:
            self._reap_expired(c, now)
            row = self._ready(c, "live", now)
            if row is None and allow_backfill:
                row = self._ready(c, "backfill", now)
                if row is not None and not self._take_token(c, now):
                    row = None
            if row is None:
                return None
            pinned = self.pinner(c, row) if self.pinner else row["pinned_policy_version"]
            c.execute(
                "UPDATE queue_jobs SET status = 'leased', attempts = attempts + 1, lease_owner = ?, "
                "lease_expires_at = ?, claimed_at = ?, pinned_policy_version = ? WHERE id = ?",
                (worker_id, now + self.lease_seconds, now, pinned, row["id"]),
            )
        return Job(
            id=row["id"],
            kind=row["kind"],
            lane=row["lane"],
            job_id=row["job_id"],
            content_hash=row["content_hash"],
            ref_id=row["ref_id"],
            batch_id=row["batch_id"],
            attempts=row["attempts"] + 1,
            max_attempts=row["max_attempts"],
            enqueued_at=row["enqueued_at"],
            claimed_at=now,
            pinned_policy_version=pinned,
            lease_owner=worker_id,
        )

    def complete(self, conn: Connection, job: Job) -> bool:
        cur = conn.execute(
            "UPDATE queue_jobs SET status = 'done', finished_at = ?, lease_owner = NULL, last_error = NULL "
            "WHERE id = ? AND status = 'leased' AND lease_owner = ?",
            (self.clock(), job.id, job.lease_owner),
        )
        return cur.rowcount == 1

    def fail(self, job: Job, error: str, permanent: bool = False) -> str:
        with self.db.write() as c:
            row = c.execute(
                "SELECT * FROM queue_jobs WHERE id = ? AND status = 'leased' AND lease_owner = ? FOR UPDATE", (job.id, job.lease_owner)
            ).fetchone()
            if row is None:
                return "lost"
            return self._fail_row(c, row, error, self.clock(), permanent)

    def extend(self, worker_id: str, job_ids: list[int]) -> int:
        if not job_ids:
            return 0
        marks = ",".join("?" * len(job_ids))
        with self.db.write() as c:
            cur = c.execute(
                f"UPDATE queue_jobs SET lease_expires_at = ? WHERE id IN ({marks}) AND status = 'leased' AND lease_owner = ?",
                (self.clock() + self.lease_seconds, *job_ids, worker_id),
            )
        return cur.rowcount

    def requeue_dead(self, job_ids: list[int] | None = None, *, include_permanent: bool = False) -> int:
        with self.db.write() as c:
            rows = dead_selection(c, job_ids, include_permanent=include_permanent)
            now = self.clock()
            for row in rows:
                c.execute(
                    "UPDATE queue_jobs SET status = 'queued', attempts = 0, available_at = ? WHERE id = ? AND status = 'dead'",
                    (now, row["id"]),
                )
                self._requeued(c, row, now)
            return len(rows)

    def _requeued(self, c: Connection, row: Row, available_at: float) -> None:
        ...

    def depth(self) -> dict[str, dict[str, int]]:
        out = {lane: {"queued": 0, "leased": 0, "dead": 0} for lane in LANES}
        for r in self.db.conn().execute(
            "SELECT lane, status, COUNT(*) AS n FROM queue_jobs WHERE status IN ('queued', 'leased', 'dead') GROUP BY lane, status"
        ):
            out[r["lane"]][r["status"]] = r["n"]
        return out

    def oldest_ready_age(self, lane: str) -> float:
        now = self.clock()
        r = self.db.conn().execute(
            "SELECT MIN(enqueued_at) AS t FROM queue_jobs WHERE status = 'queued' AND lane = ? AND available_at <= ?", (lane, now)
        ).fetchone()
        return max(0.0, now - r["t"]) if r and r["t"] is not None else 0.0

    def backoff(self, attempts: int) -> float:
        delay = min(self.backoff_max, self.backoff_base * (2 ** max(0, attempts - 1)))
        if self.backoff_jitter:
            delay *= 1 + random.uniform(-self.backoff_jitter, self.backoff_jitter)
        return max(0.0, delay)

    def _fail_row(self, c: Connection, row: Row, error: str, now: float, permanent: bool = False) -> str:
        error = error[:2000]
        if permanent or row["attempts"] >= row["max_attempts"]:
            c.execute(
                "UPDATE queue_jobs SET status = 'dead', finished_at = ?, lease_owner = NULL, last_error = ? WHERE id = ?",
                (now, error, row["id"]),
            )
            if self.on_dead:
                self.on_dead(c, _job_from_row(row), error)
            return "dead"
        c.execute(
            "UPDATE queue_jobs SET status = 'queued', available_at = ?, lease_owner = NULL, lease_expires_at = NULL, "
            "last_error = ? WHERE id = ?",
            (now + self.backoff(row["attempts"]), error, row["id"]),
        )
        return "retry"

    def _reap_expired(self, c: Connection, now: float) -> int:
        rows = c.execute(
            "SELECT * FROM queue_jobs WHERE status = 'leased' AND lease_expires_at < ? FOR UPDATE SKIP LOCKED", (now,)
        ).fetchall()
        for row in rows:
            self._fail_row(c, row, f"lease expired (owner {row['lease_owner']})", now)
        return len(rows)

    def _take_token(self, c: Connection, now: float) -> bool:
        if self.backfill_rate <= 0:
            return True
        burst = max(1.0, self.backfill_rate)
        row = c.execute("SELECT tokens, updated_at FROM lane_buckets WHERE lane = 'backfill' FOR UPDATE").fetchone()
        tokens = burst if row is None else min(burst, row["tokens"] + (now - row["updated_at"]) * self.backfill_rate)
        ok = tokens >= 1.0
        if ok:
            tokens -= 1.0
        c.execute(
            "INSERT INTO lane_buckets (lane, tokens, updated_at) VALUES ('backfill', ?, ?) "
            "ON CONFLICT (lane) DO UPDATE SET tokens = excluded.tokens, updated_at = excluded.updated_at",
            (tokens, now),
        )
        return ok


PERMANENT_ERROR_SQL = (
    "(last_error LIKE 'ReplayMiss:%' OR last_error LIKE '%[permanent/%' "
    "OR (kind = 'relabel' AND NOT EXISTS (SELECT 1 FROM relabel_jobs r WHERE r.id = queue_jobs.ref_id AND r.status = 'running')) "
    "OR (kind = 'dry_run' AND NOT EXISTS (SELECT 1 FROM dry_runs d WHERE d.id = queue_jobs.ref_id AND d.status = 'running')))"
)


def dead_selection(c: Connection, job_ids: list[int] | None = None, *, include_permanent: bool = False) -> list[Row]:
    where, args = ["status = 'dead'"], []
    if job_ids:
        where.append(f"id IN ({','.join('?' * len(job_ids))})")
        args += list(job_ids)
    if not include_permanent:
        where.append(f"NOT {PERMANENT_ERROR_SQL}")
    return c.execute("SELECT * FROM queue_jobs WHERE " + " AND ".join(where) + " ORDER BY finished_at, id", args).fetchall()


def _job_from_row(row: Row) -> Job:
    return Job(
        id=row["id"],
        kind=row["kind"],
        lane=row["lane"],
        job_id=row["job_id"],
        content_hash=row["content_hash"],
        ref_id=row["ref_id"],
        batch_id=row["batch_id"],
        attempts=row["attempts"],
        max_attempts=row["max_attempts"],
        enqueued_at=row["enqueued_at"],
        claimed_at=row["claimed_at"] or 0.0,
        pinned_policy_version=row["pinned_policy_version"],
        lease_owner=row["lease_owner"] or "",
    )
