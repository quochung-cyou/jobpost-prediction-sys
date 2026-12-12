from __future__ import annotations

import logging
import threading
import time
from typing import Any

from confluent_kafka import Consumer as _Consumer
from confluent_kafka import KafkaError, KafkaException
from confluent_kafka import Producer as _Producer
from confluent_kafka import TopicPartition as _TP
from confluent_kafka.admin import (
    AdminClient,
    AlterConfigOpType,
    ConfigEntry,
    ConfigResource,
    NewPartitions,
    NewTopic,
)

from labeler.app.jobs.bus import AssignCallback, DeliveryError, OutRecord, Record, TopicPartition

log = logging.getLogger("labeler.kafka")


class KafkaBus:
    kind = "kafka"

    def __init__(self, bootstrap: str, *, client_id: str = "labeler", max_message_bytes: int = 1_048_588,
                 session_timeout_ms: int = 10_000, extra: dict[str, Any] | None = None):
        self.bootstrap = bootstrap
        self.client_id = client_id
        self.max_message_bytes = max_message_bytes
        self.session_timeout_ms = session_timeout_ms
        self.extra = dict(extra or {})

    def _base(self, name: str) -> dict[str, Any]:
        return {"bootstrap.servers": self.bootstrap, "client.id": f"{self.client_id}-{name}" if name else self.client_id} | self.extra

    def producer(self, name: str = "") -> KafkaProducer:
        conf = self._base(name) | {
            "enable.idempotence": True,
            "acks": "all",
            "linger.ms": 5,
            "compression.type": "lz4",
            "message.max.bytes": self.max_message_bytes,
            "delivery.timeout.ms": 120_000,
        }
        return KafkaProducer(conf)

    def consumer(self, group: str, name: str = "") -> KafkaConsumer:
        conf = self._base(name) | {
            "group.id": group,
            "enable.auto.commit": False,
            "enable.auto.offset.store": False,
            "auto.offset.reset": "earliest",
            "partition.assignment.strategy": "cooperative-sticky",
            "session.timeout.ms": self.session_timeout_ms,
            "heartbeat.interval.ms": max(1000, self.session_timeout_ms // 4),
            "max.poll.interval.ms": 300_000,
            "fetch.max.bytes": max(self.max_message_bytes * 4, 4_194_304),
        }
        return KafkaConsumer(conf)

    def admin(self) -> KafkaAdmin:
        return KafkaAdmin(AdminClient(self._base("admin")))

    def group_lag(self, group: str, topics: list[str]) -> dict[TopicPartition, int]:
        c = _Consumer(self._base("lag") | {"group.id": group, "enable.auto.commit": False})
        try:
            meta = c.list_topics(timeout=10)
            parts = [_TP(t, p) for t in topics if t in meta.topics for p in sorted(meta.topics[t].partitions)]
            if not parts:
                return {}
            committed = {(p.topic, p.partition): p.offset for p in c.committed(parts, timeout=10)}
            out: dict[TopicPartition, int] = {}
            for p in parts:
                lo, hi = c.get_watermark_offsets(p, timeout=10, cached=False)
                done = committed.get((p.topic, p.partition), -1)
                out[(p.topic, p.partition)] = hi - (done if done >= 0 else lo)
            return out
        finally:
            c.close()


class _Pending:
    def __init__(self, n: int):
        self.left = n
        self.errors: list[str] = []
        self.lock = threading.Lock()
        self.done = threading.Event()
        if n == 0:
            self.done.set()

    def callback(self, err, msg) -> None:
        with self.lock:
            if err is not None:
                self.errors.append(f"{msg.topic() if msg is not None else '?'}: {err}")
            self.left -= 1
            if self.left <= 0:
                self.done.set()


class KafkaProducer:
    def __init__(self, conf: dict[str, Any]):
        self.p = _Producer(conf)

    def send(self, records: list[OutRecord], timeout: float = 30.0) -> None:
        pending = _Pending(len(records))
        deadline = time.monotonic() + timeout
        for r in records:
            while True:
                try:
                    self.p.produce(r.topic, value=r.value, key=r.key, headers=list(r.headers.items()), on_delivery=pending.callback)
                    break
                except BufferError:
                    self.p.poll(0.05)
                    if time.monotonic() > deadline:
                        raise DeliveryError("producer queue full") from None
                except KafkaException as exc:
                    raise DeliveryError(str(exc)) from exc
        while not pending.done.is_set():
            left = deadline - time.monotonic()
            if left <= 0:
                raise DeliveryError(f"{pending.left} of {len(records)} records not acknowledged within {timeout} s")
            self.p.poll(min(0.05, left))
        if pending.errors:
            raise DeliveryError("; ".join(pending.errors[:5]))

    def close(self) -> None:
        self.p.flush(10)


class KafkaConsumer:
    def __init__(self, conf: dict[str, Any]):
        self._failed: list[TopicPartition] = []
        self.group = conf["group.id"]
        self.c = _Consumer(conf | {"on_commit": self._on_commit})

    def subscribe(
        self,
        topics: list[str],
        on_assign: AssignCallback | None = None,
        on_revoke: AssignCallback | None = None,
        on_lost: AssignCallback | None = None,
    ) -> None:
        def _tps(parts) -> list[TopicPartition]:
            return [(p.topic, p.partition) for p in parts]

        def assigned(_c, parts):
            if on_assign:
                on_assign(_tps(parts))

        def revoked(_c, parts):
            if on_revoke:
                on_revoke(_tps(parts))

        def lost(_c, parts):
            log.warning("consumer group %s: assignment lost for %s (no commit)", self.group, _tps(parts))
            if on_lost:
                on_lost(_tps(parts))
            elif on_revoke:
                on_revoke(_tps(parts))

        self.c.subscribe(topics, on_assign=assigned, on_revoke=revoked, on_lost=lost)

    def poll(self, timeout: float) -> Record | None:
        m = self.c.poll(timeout)
        if m is None:
            return None
        if m.error():
            if m.error().code() != KafkaError._PARTITION_EOF:
                log.warning("consumer %s: %s", self.group, m.error())
            return None
        key = m.key()
        headers = {k: (v.decode() if isinstance(v, bytes) else str(v)) for k, v in (m.headers() or [])}
        _, ts = m.timestamp()
        return Record(m.topic(), m.partition(), m.offset(), key.decode() if isinstance(key, bytes) else key, m.value(), headers, ts / 1000 if ts else 0.0)

    def pause(self, tps: list[TopicPartition]) -> None:
        if tps:
            self.c.pause([_TP(t, p) for t, p in tps])

    def resume(self, tps: list[TopicPartition]) -> None:
        if tps:
            self.c.resume([_TP(t, p) for t, p in tps])

    def seek(self, tp: TopicPartition, offset: int) -> None:
        try:
            self.c.seek(_TP(tp[0], tp[1], offset))
        except KafkaException as exc:
            log.info("seek %s to %d skipped: %s", tp, offset, exc)

    def commit(self, offsets: dict[TopicPartition, int], *, asynchronous: bool = False) -> None:
        if not offsets:
            return
        try:
            self.c.commit(offsets=[_TP(t, p, o) for (t, p), o in offsets.items()], asynchronous=asynchronous)
        except KafkaException as exc:
            log.warning("commit of %s failed: %s", offsets, exc)
            raise

    def _on_commit(self, err, partitions) -> None:
        bad = [(p.topic, p.partition) for p in partitions or [] if err is not None or p.error is not None]
        if bad:
            log.warning("consumer group %s: commit failed for %s: %s", self.group, bad, err)
            self._failed.extend(bad)

    def failed_commits(self) -> list[TopicPartition]:
        out, self._failed = self._failed, []
        return out

    def assignment(self) -> list[TopicPartition]:
        return sorted((p.topic, p.partition) for p in self.c.assignment())

    def lag(self) -> dict[TopicPartition, int]:
        try:
            parts = self.c.position(self.c.assignment())
        except KafkaException:
            return {}
        out = {}
        for p in parts:
            try:
                lo, hi = self.c.get_watermark_offsets(p, cached=True)
            except KafkaException:
                continue
            if hi < 0:
                continue
            pos = p.offset if p.offset >= 0 else lo
            if pos >= 0:
                out[(p.topic, p.partition)] = max(0, hi - pos)
        return out

    def close(self) -> None:
        self.c.close()


class KafkaAdmin:
    def __init__(self, admin: AdminClient):
        self.a = admin

    def describe(self, names: list[str]) -> dict[str, dict[str, Any]]:
        md = self.a.list_topics(timeout=10)
        present = [n for n in names if n in md.topics and md.topics[n].error is None]
        out = {n: {"partitions": len(md.topics[n].partitions), "config": {}} for n in present}
        if present:
            futures = self.a.describe_configs([ConfigResource(ConfigResource.Type.TOPIC, n) for n in present])
            for res, fut in futures.items():
                entries = fut.result(timeout=10)
                out[res.name]["config"] = {k: e.value for k, e in entries.items()}
        return out

    def create(self, specs: list[Any]) -> None:
        if not specs:
            return
        new = [NewTopic(s.name, num_partitions=s.partitions, replication_factor=s.replication_factor, config=dict(s.config)) for s in specs]
        for name, fut in self.a.create_topics(new, request_timeout=30).items():
            try:
                fut.result(timeout=30)
            except KafkaException as exc:
                if exc.args[0].code() != KafkaError.TOPIC_ALREADY_EXISTS:
                    raise
                log.info("topic %s already exists", name)

    def add_partitions(self, name: str, total: int) -> None:
        for fut in self.a.create_partitions([NewPartitions(name, total)], request_timeout=30).values():
            fut.result(timeout=30)

    def set_config(self, name: str, config: dict[str, str]) -> None:
        entries = [ConfigEntry(k, v, incremental_operation=AlterConfigOpType.SET) for k, v in config.items()]
        res = ConfigResource(ConfigResource.Type.TOPIC, name, incremental_configs=entries)
        for fut in self.a.incremental_alter_configs([res]).values():
            fut.result(timeout=30)
