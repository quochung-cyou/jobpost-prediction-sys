from __future__ import annotations

import json
import logging
import os
import socket
import threading
import time
import uuid
from typing import Any

from labeler.app.db import Database, DatabaseError, OperationalError
from labeler.app.jobs.bus import Bus, OutRecord, Record
from labeler.app.jobs.consumer import ConsumerLoop, Retry
from labeler.app.jobs.envelope import Envelope, EnvelopeError
from labeler.app.jobs.topics import RETRY_LEVELS, TopicNames
from labeler.app.jobs.transport import producer_info

log = logging.getLogger("labeler.jobs.relays")
OUTBOX_KEEP_S = 3600.0
LEASE_TTL_S = 15.0


class Lease:
    def __init__(self, db: Database, name: str, owner: str, ttl_s: float = LEASE_TTL_S):
        self.db = db
        self.component = f"lease:{name}"
        self.owner = owner
        self.ttl_s = ttl_s

    def acquire(self) -> bool:
        now = time.time()
        with self.db.write() as c:
            c.execute(
                "INSERT INTO component_status (component, role, host, pid, engine_hash, status, detail, started_at, updated_at) "
                "VALUES (?, 'lease', ?, ?, NULL, 'held', '{}', ?, ?) ON CONFLICT (component) DO UPDATE SET host = excluded.host, "
                "pid = excluded.pid, status = 'held', started_at = CASE WHEN component_status.host = excluded.host "
                "THEN component_status.started_at ELSE excluded.started_at END, updated_at = excluded.updated_at "
                "WHERE component_status.host = excluded.host OR component_status.updated_at < ? OR component_status.status != 'held'",
                (self.component, self.owner, os.getpid(), now, now, now - self.ttl_s),
            )
            row = c.execute("SELECT host FROM component_status WHERE component = ?", (self.component,)).fetchone()
        return row is not None and row["host"] == self.owner

    def release(self) -> None:
        try:
            with self.db.write() as c:
                c.execute("UPDATE component_status SET status = 'released', updated_at = ? WHERE component = ? AND host = ?",
                          (time.time(), self.component, self.owner))
        except DatabaseError:
            log.warning("could not release %s", self.component, exc_info=True)


class CommandRelay:
    def __init__(self, db: Database, bus: Bus, *, batch_size: int = 500, owner: str | None = None, clock=time.time):
        self.db = db
        self.bus = bus
        self.batch_size = batch_size
        self.clock = clock
        self.owner = owner or f"relay-{socket.gethostname()}-{os.getpid()}-{uuid.uuid4().hex[:4]}"
        self.lease = Lease(db, "command-relay", self.owner)
        self.producer = bus.producer(self.owner)
        self.published = 0
        self.failures = 0
        self.last_error: str | None = None
        self._held_at = -1e18
        self._cleaned_at = 0.0
        self.wake = threading.Event()

    def holds_lease(self) -> bool:
        now = time.monotonic()
        if now - self._held_at < LEASE_TTL_S / 3:
            return True
        if self.lease.acquire():
            self._held_at = now
            return True
        self._held_at = -1e18
        return False

    def run_once(self) -> int:
        if not self.holds_lease():
            return 0
        rows = self.db.conn().execute(
            "SELECT * FROM outbox_commands WHERE published_at IS NULL ORDER BY id LIMIT ?", (self.batch_size,)
        ).fetchall()
        if not rows:
            self._cleanup()
            return 0
        records = []
        for r in rows:
            data = r["envelope"].encode()
            try:
                headers = Envelope.decode(data).headers()
            except EnvelopeError:
                headers = {}
            records.append(OutRecord(r["topic"], r["msg_key"], data, headers))
        try:
            self.producer.send(records, timeout=30.0)
        except Exception as exc:
            self.failures += 1
            self.last_error = f"{type(exc).__name__}: {exc}"[:500]
            ids = [r["id"] for r in rows]
            with self.db.write() as c:
                c.execute(f"UPDATE outbox_commands SET attempts = attempts + 1, last_error = ? WHERE id IN ({','.join('?' * len(ids))})",
                          (self.last_error, *ids))
            raise
        now = self.clock()
        ids = [r["id"] for r in rows]
        with self.db.write() as c:
            c.execute(f"UPDATE outbox_commands SET published_at = ?, attempts = attempts + 1, last_error = NULL "
                      f"WHERE id IN ({','.join('?' * len(ids))})", (now, *ids))
        self.published += len(rows)
        self.last_error = None
        return len(rows)

    def _cleanup(self) -> None:
        now = time.monotonic()
        if now - self._cleaned_at < 60.0:
            return
        self._cleaned_at = now
        with self.db.write() as c:
            c.execute("DELETE FROM outbox_commands WHERE id IN (SELECT id FROM outbox_commands WHERE published_at IS NOT NULL "
                      "AND published_at < ? ORDER BY id LIMIT 5000)", (self.clock() - OUTBOX_KEEP_S,))

    def run(self, stop: threading.Event, idle_s: float = 0.02, error_backoff_s: float = 1.0) -> None:
        try:
            while not stop.is_set():
                try:
                    n = self.run_once()
                except OperationalError:
                    log.warning("command relay: database busy", exc_info=True)
                    stop.wait(0.2)
                    continue
                except Exception:
                    log.exception("command relay: publish failed; retrying")
                    stop.wait(error_backoff_s)
                    continue
                if n == 0:
                    self.wake.wait(idle_s)
                    self.wake.clear()
            while self.run_once():
                pass
        except Exception:
            log.exception("command relay: final flush failed")
        finally:
            self.lease.release()
            self.producer.close()

    def status(self) -> dict[str, Any]:
        c = self.db.conn()
        pending = c.execute("SELECT COUNT(*) AS n, MIN(created_at) AS oldest FROM outbox_commands WHERE published_at IS NULL").fetchone()
        return {"published": self.published, "failures": self.failures, "last_error": self.last_error, "pending": pending["n"],
                "oldest_pending_s": round(self.clock() - pending["oldest"], 1) if pending["oldest"] else None}


class DelayForwarder:
    def __init__(self, bus: Bus, names: TopicNames, *, max_bytes: int, name: str = "delay-forwarder", max_waiting: int = 20_000,
                 clock=time.time):
        self.bus = bus
        self.names = names
        self.max_bytes = max_bytes
        self.clock = clock
        self.targets = set(names.all())
        self.producer = bus.producer(name)
        self.forwarded = 0
        self.loop = ConsumerLoop(bus, f"{names.prefix}.delay-forwarder", [names.retry(level) for level in RETRY_LEVELS], self.handle,
                                 name=name, max_in_flight=max_waiting, workers=8, on_error=self.on_error)

    def handle(self, rec: Record) -> None:
        env = Envelope.decode(rec.value)
        if not env.target or env.target not in self.targets:
            raise EnvelopeError(f"delayed record without a known target ({env.target!r})")
        wait = (env.not_before or 0.0) - self.clock()
        if wait > 0:
            raise Retry(wait, "not due")
        try:
            self.producer.send([OutRecord(env.target, env.key, env.encode(self.max_bytes), env.headers())], timeout=30.0)
        except Exception as exc:
            raise Retry(1.0, f"forward failed: {exc}") from exc
        self.forwarded += 1

    def on_error(self, rec: Record, exc: BaseException) -> None:
        send_dlq(self.bus, self.producer, self.names, rec, exc, self.max_bytes, "delay-forwarder")


class DlqIngester:
    def __init__(self, db: Database, bus: Bus, names: TopicNames, *, name: str = "dlq-ingester"):
        self.db = db
        self.names = names
        self.ingested = 0
        self.loop = ConsumerLoop(bus, f"{names.prefix}.dlq-ingester", [names.dlq], self.handle, name=name, max_in_flight=64, workers=2)

    def handle(self, rec: Record) -> None:
        try:
            ingest(self.db, rec)
        except OperationalError as exc:
            raise Retry(1.0, f"database: {exc}") from exc
        self.ingested += 1


def ingest(db: Database, rec: Record) -> None:
    try:
        dl = Envelope.decode(rec.value, expect="dlq_record")
        p = dl.payload
        message_id, job_id, call_id = dl.message_id, dl.job_id, dl.call_id
        body = rec.value.decode("utf-8", errors="replace")
    except EnvelopeError as exc:
        p = {"source_topic": rec.topic, "error": {"category": "permanent", "kind": "poison", "error_class": "EnvelopeError", "message": str(exc)}}
        message_id, job_id, call_id = f"raw:{rec.topic}:{rec.partition}:{rec.offset}", rec.key, None
        body = json.dumps({"raw": (rec.value or b"")[:100_000].decode("utf-8", errors="replace")})
    err = p.get("error") or {}
    original = p.get("original") or {}
    with db.write() as c:
        c.execute(
            "INSERT INTO dlq_entries (message_id, source_topic, msg_type, job_id, call_id, run_id, tier, lane, error_category, error_kind, "
            "error_class, error_message, attempts, envelope, created_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?) "
            "ON CONFLICT (message_id) DO NOTHING",
            (message_id, p.get("source_topic") or rec.topic, original.get("type"), job_id, call_id, p.get("run_id"), p.get("tier"),
             p.get("lane"), err.get("category") or "permanent", err.get("kind") or "unknown", err.get("error_class"),
             (err.get("message") or "")[:2000], int(original.get("attempt") or 0), body, time.time()),
        )


def send_dlq(bus: Bus, producer: Any, names: TopicNames, rec: Record, exc: BaseException, max_bytes: int, service: str) -> None:
    from labeler.app.jobs.resilience import classify

    info = classify(exc)
    payload: dict[str, Any] = {"source_topic": rec.topic, "source_partition": rec.partition, "source_offset": rec.offset,
                               "error": info.to_dict(), "worker": service}
    try:
        env = Envelope.decode(rec.value)
        payload["original"] = env.to_dict()
        dl = Envelope(type="dlq_record", job_id=env.job_id, call_id=env.call_id, trace_id=env.trace_id,
                      producer=producer_info(service), payload=payload)
    except EnvelopeError:
        payload["original_raw"] = (rec.value or b"")[:100_000].decode("utf-8", errors="replace")
        dl = Envelope(type="dlq_record", job_id=rec.key or "unknown", producer=producer_info(service), payload=payload)
    try:
        producer.send([OutRecord(names.dlq, dl.key, dl.encode(max_bytes), dl.headers())], timeout=30.0)
    except Exception as send_exc:
        raise Retry(2.0, f"dead letter not published: {send_exc}") from send_exc
