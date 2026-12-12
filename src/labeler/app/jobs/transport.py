from __future__ import annotations

import os
import socket
import time
from typing import Any

from labeler.app.db import Connection, Database, Row, xact_lock
from labeler.app.jobs.envelope import DEFAULT_MAX_BYTES, Envelope
from labeler.app.jobs.topics import TopicNames
from labeler.app.queue import LANES, DbQueue, Job, NewJob, _job_from_row


def producer_info(service: str, engine_hash: str | None = None) -> dict[str, Any]:
    out: dict[str, Any] = {"service": service, "instance": f"{socket.gethostname()}-{os.getpid()}"}
    if engine_hash:
        out["engine_hash"] = engine_hash
    return out


class Outbox:
    def __init__(self, names: TopicNames, max_bytes: int = DEFAULT_MAX_BYTES, clock=time.time):
        self.names = names
        self.max_bytes = max_bytes
        self.clock = clock

    def add(self, c: Connection, topic: str, env: Envelope) -> int:
        data = env.encode(self.max_bytes)
        cur = c.execute(
            "INSERT INTO outbox_commands (topic, msg_key, envelope, created_at) VALUES (?, ?, ?, ?) RETURNING id",
            (topic, env.key, data.decode(), self.clock()),
        )
        return int(cur.fetchone()[0])

    def send(self, c: Connection, topic: str, env: Envelope, *, delay_s: float = 0.0) -> int:
        if delay_s > 0:
            via, _level = self.names.retry_for(delay_s)
            return self.add(c, via, env.evolve(target=topic, not_before=self.clock() + delay_s))
        return self.add(c, topic, env)

    def pending(self, c: Connection, limit: int = 500) -> list[Row]:
        return c.execute("SELECT * FROM outbox_commands WHERE published_at IS NULL ORDER BY id LIMIT ?", (limit,)).fetchall()


def label_request(row: Row | dict, reason: str, producer: dict[str, Any], trace_id: str | None = None) -> Envelope:
    payload = {
        "queue_job_id": row["id"],
        "kind": row["kind"],
        "lane": row["lane"],
        "ref_id": row["ref_id"],
        "content_hash": row["content_hash"],
        "reason": reason,
    }
    kw = {"trace_id": trace_id} if trace_id else {}
    return Envelope(type="label_request", job_id=str(row["job_id"]), payload=payload, producer=producer, **kw)


class KafkaQueue(DbQueue):
    transport = "kafka"

    def __init__(self, db: Database, *, names: TopicNames, max_bytes: int = DEFAULT_MAX_BYTES, service: str = "api",
                 admit_window: Any = None, **kwargs: Any):
        super().__init__(db, **kwargs)
        self.names = names
        self.outbox = Outbox(names, max_bytes, self.clock)
        self.producer = producer_info(service)
        if callable(admit_window):
            self.admit_window = admit_window
        else:
            self.admit_window = lambda _lane, n=int(admit_window or 0): n

    def enqueue(self, conn: Connection, jobs: list[NewJob]) -> list[int]:
        ids = super().enqueue(conn, jobs)
        rows = [conn.execute("SELECT * FROM queue_jobs WHERE id = ?", (qid,)).fetchone() for qid in ids]
        for lane in LANES:
            mine = [r for r in rows if r["lane"] == lane]
            if not mine:
                continue
            window = self.admit_window(lane)
            if window <= 0:
                for r in mine:
                    self.announce(conn, r, "enqueued")
                continue
            xact_lock(conn, f"admit:{lane}")
            room = 0 if self._waiting(conn, lane, exclude=ids) else window - (self._in_flight(conn, lane) - len(mine))
            for i, r in enumerate(mine):
                if i < room:
                    self.announce(conn, r, "enqueued")
                else:
                    conn.execute("UPDATE queue_jobs SET admitted = 0 WHERE id = ?", (r["id"],))
            if room < len(mine):
                self.admit(conn, lanes=(lane,))
        return ids

    def _in_flight(self, c: Connection, lane: str) -> int:
        return int(c.execute("SELECT COUNT(*) FROM queue_jobs WHERE lane = ? AND admitted = 1 AND status IN ('queued', 'leased')",
                             (lane,)).fetchone()[0])

    def _waiting(self, c: Connection, lane: str, exclude: list[int] = ()) -> bool:
        marks = ",".join("?" * len(exclude))
        sql = "SELECT 1 FROM queue_jobs WHERE status = 'queued' AND admitted = 0 AND lane = ?"
        if exclude:
            sql += f" AND id NOT IN ({marks})"
        return c.execute(sql + " LIMIT 1", (lane, *exclude)).fetchone() is not None

    def _next_waiting(self, c: Connection, lane: str) -> Row | None:
        return c.execute("SELECT * FROM queue_jobs WHERE status = 'queued' AND admitted = 0 AND lane = ? ORDER BY priority DESC, id LIMIT 1",
                         (lane,)).fetchone()

    def admit(self, c: Connection, lanes: tuple[str, ...] = LANES) -> int:
        n = 0
        for lane in lanes:
            window = self.admit_window(lane)
            if window > 0:
                xact_lock(c, f"admit:{lane}")
            room = window - self._in_flight(c, lane) if window > 0 else 1 << 30
            while room > 0:
                row = self._next_waiting(c, lane)
                if row is None:
                    break
                c.execute("UPDATE queue_jobs SET admitted = 1 WHERE id = ?", (row["id"],))
                self.announce(c, row, "admitted")
                room -= 1
                n += 1
        return n

    def admit_all(self) -> int:
        c = self.db.conn()
        if c.execute("SELECT 1 FROM queue_jobs WHERE status = 'queued' AND admitted = 0 LIMIT 1").fetchone() is None:
            return 0
        with self.db.write() as w:
            return self.admit(w)

    def complete(self, conn: Connection, job: Job) -> bool:
        ok = super().complete(conn, job)
        if ok:
            self.admit(conn, lanes=(job.lane,))
        return ok

    def announce(self, conn: Connection, row: Row, reason: str, delay_s: float = 0.0) -> int:
        return self.outbox.send(conn, self.names.label_requests(row["lane"]), label_request(row, reason, self.producer), delay_s=delay_s)

    def _requeued(self, c: Connection, row: Row, available_at: float) -> None:
        self.announce(c, row, "requeued", delay_s=max(0.0, available_at - self.clock()))

    def cancel(self, conn: Connection, kind: str, ref_ids: list[int]) -> int:
        n = super().cancel(conn, kind, ref_ids)
        if not n:
            return 0
        self.admit(conn)
        marks = ",".join("?" * len(ref_ids))
        now = self.clock()
        runs = [r["id"] for r in conn.execute(
            f"SELECT r.id FROM label_runs r JOIN queue_jobs q ON q.id = r.queue_job_id WHERE q.kind = ? AND q.ref_id IN ({marks}) "
            "AND q.status = 'cancelled' AND r.status IN ('running', 'waiting')",
            (kind, *ref_ids),
        )]
        for run_id in runs:
            conn.execute("UPDATE label_runs SET status = 'cancelled', outcome = 'cancelled', finished_at = ?, updated_at = ?, due_at = NULL "
                         "WHERE id = ? AND status IN ('running', 'waiting')", (now, now, run_id))
            for row in conn.execute("SELECT * FROM queue_jobs WHERE coalesced_into = ? AND status = 'leased'", (run_id,)).fetchall():
                conn.execute("UPDATE queue_jobs SET coalesced_into = NULL WHERE id = ?", (row["id"],))
                self.release(conn, _job_from_row(row), "the run it waited for was cancelled")
        return n

    def claim(self, worker_id: str, allow_backfill: bool = True) -> Job | None:
        return None

    def extend(self, worker_id: str, job_ids: list[int]) -> int:
        return 0

    def claim_for_run(self, c: Connection, row: Row, owner: str, pinned: str | None) -> Job | None:
        now = self.clock()
        cur = c.execute(
            "UPDATE queue_jobs SET status = 'leased', attempts = attempts + 1, lease_owner = ?, lease_expires_at = NULL, "
            "claimed_at = ?, pinned_policy_version = ? WHERE id = ? AND status = 'queued'",
            (owner, now, pinned, row["id"]),
        )
        if cur.rowcount != 1:
            return None
        return job_of(c.execute("SELECT * FROM queue_jobs WHERE id = ?", (row["id"],)).fetchone())

    def fail_in(self, c: Connection, job: Job, error: str, *, permanent: bool = False) -> str:
        row = c.execute(
            "SELECT * FROM queue_jobs WHERE id = ? AND status = 'leased' AND lease_owner = ? FOR UPDATE", (job.id, job.lease_owner)
        ).fetchone()
        if row is None:
            return "lost"
        outcome = self._fail_row(c, row, error, self.clock(), permanent)
        if outcome == "retry":
            fresh = c.execute("SELECT * FROM queue_jobs WHERE id = ?", (job.id,)).fetchone()
            self.announce(c, fresh, "retry", delay_s=max(0.0, fresh["available_at"] - self.clock()))
        elif outcome == "dead":
            self.admit(c, lanes=(job.lane,))
        return outcome

    def fail(self, job: Job, error: str, permanent: bool = False) -> str:
        with self.db.write() as c:
            return self.fail_in(c, job, error, permanent=permanent)

    def release(self, c: Connection, job: Job, reason: str, delay_s: float = 0.0) -> bool:
        cur = c.execute(
            "UPDATE queue_jobs SET status = 'queued', attempts = GREATEST(0, attempts - 1), lease_owner = NULL, available_at = ? "
            "WHERE id = ? AND status = 'leased' AND lease_owner = ?",
            (self.clock() + delay_s, job.id, job.lease_owner),
        )
        if cur.rowcount != 1:
            return False
        row = c.execute("SELECT * FROM queue_jobs WHERE id = ?", (job.id,)).fetchone()
        self.announce(c, row, reason, delay_s=delay_s)
        return True


def job_of(row: Row) -> Job:
    job = _job_from_row(row)
    job.claimed_at = row["claimed_at"] or job.enqueued_at
    return job
