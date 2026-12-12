from __future__ import annotations

import json
import logging
import os
import threading
import time
from collections.abc import Callable, Sequence
from pathlib import Path
from typing import Any, Protocol

from labeler.app import events
from labeler.app.db import Database, now_iso

log = logging.getLogger("labeler.relay")


class DeliveryError(Exception):
    ...


class PermanentDeliveryError(DeliveryError):
    ...


class Sink(Protocol):
    name: str

    def send(self, batch: list[dict[str, Any]]) -> None: ...


class JsonlSink:
    def __init__(self, path: Path | str):
        self.path = Path(path)
        self.name = f"jsonl:{self.path}"

    def send(self, batch: list[dict[str, Any]]) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        try:
            with self.path.open("a", encoding="utf-8") as f:
                for e in batch:
                    f.write(json.dumps(e, ensure_ascii=False, sort_keys=True) + "\n")
                f.flush()
                os.fsync(f.fileno())
        except OSError as exc:
            raise DeliveryError(f"{type(exc).__name__}: {exc}") from exc


class KafkaSink:
    def __init__(self, bus: Any, topic: str, *, max_bytes: int = 900_000):
        from labeler.app.jobs.transport import producer_info

        self.bus = bus
        self.topic = topic
        self.max_bytes = max_bytes
        self.name = f"kafka:{topic}"
        self.producer = bus.producer("event-relay")
        self.info = producer_info("event-relay")

    def _record(self, e: dict[str, Any]) -> Any:
        from labeler.app.jobs.bus import OutRecord
        from labeler.app.jobs.envelope import Envelope, EnvelopeTooLarge

        job = e["payload"].get("job_id") or e.get("entity_id")
        key = str(job or e["id"])
        env = Envelope(type="label_event", job_id=key, payload=e, producer=self.info, message_id=f"event-{e['id']}")
        try:
            return OutRecord(self.topic, env.key, env.encode(self.max_bytes), env.headers())
        except EnvelopeTooLarge as exc:
            raise PermanentDeliveryError(str(exc)) from exc

    def send(self, batch: list[dict[str, Any]]) -> None:
        records = [self._record(e) for e in batch]
        try:
            self.producer.send(records, timeout=30.0)
        except Exception as exc:
            raise DeliveryError(f"{type(exc).__name__}: {exc}") from exc


def build_sink(spec: str, *, bus: Any = None) -> Sink:
    kind, sep, target = spec.partition(":")
    if not sep or not target:
        raise ValueError(f"sink must be jsonl:PATH or kafka:TOPIC, got {spec!r}")
    if kind == "jsonl":
        return JsonlSink(target)
    if kind == "kafka":
        if bus is None:
            raise ValueError("a kafka sink needs LABELER_TRANSPORT=kafka and LABELER_KAFKA_BOOTSTRAP")
        return KafkaSink(bus, target)
    raise ValueError(f"unknown sink kind {kind!r} (jsonl, kafka)")


class Relay:
    def __init__(
        self,
        db: Database,
        sink: Sink,
        *,
        name: str | None = None,
        types: Sequence[str] = (),
        batch_size: int = 100,
        max_attempts: int = 5,
        backoff_base: float = 1.0,
        backoff_max: float = 60.0,
        sleep: Callable[[float], None] = time.sleep,
        max_parked_in_row: int = 10,
    ):
        unknown = set(types) - set(events.TYPES)
        if unknown:
            raise ValueError(f"unknown event types {sorted(unknown)}")
        self.db = db
        self.sink = sink
        self.name = name or sink.name
        self.types = tuple(types)
        self.batch_size = batch_size
        self.max_attempts = max(1, max_attempts)
        self.backoff_base = backoff_base
        self.backoff_max = backoff_max
        self.sleep = sleep
        self.max_parked_in_row = max_parked_in_row
        self.parked = 0

    def cursor(self) -> int:
        r = self.db.conn().execute("SELECT last_id FROM event_cursors WHERE sink = ?", (self.name,)).fetchone()
        return int(r["last_id"]) if r else 0

    def backoff(self, attempt: int) -> float:
        return min(self.backoff_max, self.backoff_base * 2 ** (attempt - 1))

    def _record(self, last_id: int | None, delivered: int, error: str | None) -> None:
        with self.db.write() as c:
            c.execute(
                "INSERT INTO event_cursors (sink, last_id, delivered, failures, last_error, updated_at) VALUES (?, 0, 0, 0, NULL, ?) "
                "ON CONFLICT (sink) DO NOTHING",
                (self.name, now_iso()),
            )
            if error is not None:
                c.execute(
                    "UPDATE event_cursors SET failures = failures + 1, last_error = ?, updated_at = ? WHERE sink = ?",
                    (error[:500], now_iso(), self.name),
                )
            else:
                c.execute(
                    "UPDATE event_cursors SET last_id = ?, delivered = delivered + ?, last_error = NULL, updated_at = ? "
                    "WHERE sink = ? AND last_id < ?",
                    (last_id, delivered, now_iso(), self.name, last_id),
                )

    def run_once(self) -> int:
        c = self.db.conn()
        after = self.cursor()
        batch = events.read(c, after=after, limit=self.batch_size, types=self.types)
        if not batch:
            return 0
        for attempt in range(1, self.max_attempts + 1):
            try:
                self.sink.send(batch)
            except PermanentDeliveryError as exc:
                log.warning("relay %s: batch of %d events rejected for good (%s); delivering one by one", self.name, len(batch), exc)
                return self._one_by_one(batch)
            except DeliveryError as exc:
                self._record(None, 0, str(exc))
                log.warning("relay %s: delivery of %d events failed (attempt %d/%d): %s", self.name, len(batch), attempt, self.max_attempts, exc)
                if attempt == self.max_attempts:
                    raise
                self.sleep(self.backoff(attempt))
            else:
                self._record(batch[-1]["id"], len(batch), None)
                return len(batch)
        return 0

    def _one_by_one(self, batch: list[dict[str, Any]]) -> int:
        done, in_row = 0, 0
        for e in batch:
            try:
                self.sink.send([e])
            except PermanentDeliveryError as exc:
                in_row += 1
                if in_row > self.max_parked_in_row:
                    raise DeliveryError(f"{in_row} events in a row rejected for good: treated as a sink outage ({exc})") from exc
                self._park(e, str(exc))
                done += 1
                continue
            except DeliveryError as exc:
                self._record(None, 0, str(exc))
                if done == 0:
                    raise
                return done
            in_row = 0
            self._record(e["id"], 1, None)
            done += 1
        return done

    def _park(self, e: dict[str, Any], error: str) -> None:
        with self.db.write() as c:
            c.execute(
                "INSERT INTO event_dead_letters (sink, event_id, error, parked_at) VALUES (?, ?, ?, ?) ON CONFLICT DO NOTHING",
                (self.name, e["id"], error[:1000], now_iso()),
            )
            c.execute(
                "INSERT INTO event_cursors (sink, last_id, delivered, failures, last_error, updated_at) VALUES (?, 0, 0, 0, NULL, ?) "
                "ON CONFLICT (sink) DO NOTHING",
                (self.name, now_iso()),
            )
            c.execute("UPDATE event_cursors SET last_id = ?, last_error = ?, updated_at = ? WHERE sink = ? AND last_id < ?",
                      (e["id"], f"parked event {e['id']}: {error}"[:500], now_iso(), self.name, e["id"]))
        self.parked += 1
        log.error("relay %s: event %s parked (rejected for good): %s", self.name, e["id"], error)

    def drain(self) -> int:
        total = 0
        while n := self.run_once():
            total += n
        return total

    def run_forever(self, stop: threading.Event, poll_seconds: float = 1.0) -> None:
        while not stop.is_set():
            try:
                n = self.run_once()
            except DeliveryError:
                stop.wait(self.backoff_max)
                continue
            if n == 0:
                stop.wait(poll_seconds)
