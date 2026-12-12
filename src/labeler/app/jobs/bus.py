from __future__ import annotations

import threading
import time
import zlib
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Any, Protocol

TopicPartition = tuple[str, int]
AssignCallback = Callable[[list[TopicPartition]], None]


@dataclass(frozen=True)
class Record:
    topic: str
    partition: int
    offset: int
    key: str | None
    value: bytes
    headers: dict[str, str] = field(default_factory=dict)
    timestamp: float = 0.0

    @property
    def tp(self) -> TopicPartition:
        return (self.topic, self.partition)


@dataclass(frozen=True)
class OutRecord:
    topic: str
    key: str | None
    value: bytes
    headers: dict[str, str] = field(default_factory=dict)


class DeliveryError(Exception):
    ...


class Producer(Protocol):
    def send(self, records: list[OutRecord], timeout: float = 30.0) -> None: ...
    def close(self) -> None: ...


class Consumer(Protocol):
    def subscribe(
        self, topics: list[str], on_assign: AssignCallback | None = None, on_revoke: AssignCallback | None = None,
        on_lost: AssignCallback | None = None,
    ) -> None: ...
    def poll(self, timeout: float) -> Record | None: ...
    def pause(self, tps: list[TopicPartition]) -> None: ...
    def resume(self, tps: list[TopicPartition]) -> None: ...
    def seek(self, tp: TopicPartition, offset: int) -> None: ...
    def commit(self, offsets: dict[TopicPartition, int], *, asynchronous: bool = False) -> None:
        ...

    def failed_commits(self) -> list[TopicPartition]:
        ...

    def assignment(self) -> list[TopicPartition]: ...
    def lag(self) -> dict[TopicPartition, int]:
        ...

    def close(self) -> None: ...


class TopicAdmin(Protocol):
    def describe(self, names: list[str]) -> dict[str, dict[str, Any]]: ...
    def create(self, specs: list[Any]) -> None: ...
    def add_partitions(self, name: str, total: int) -> None: ...
    def set_config(self, name: str, config: dict[str, str]) -> None: ...


class Bus(Protocol):
    kind: str

    def producer(self, name: str = "") -> Producer: ...
    def consumer(self, group: str, name: str = "") -> Consumer: ...
    def admin(self) -> TopicAdmin: ...
    def group_lag(self, group: str, topics: list[str]) -> dict[TopicPartition, int]: ...


def partition_for(key: str | None, partitions: int, counter: int = 0) -> int:
    if key is None:
        return counter % partitions
    return zlib.crc32(key.encode()) % partitions


class _Group:
    def __init__(self, name: str):
        self.name = name
        self.members: list[MemoryConsumer] = []
        self.committed: dict[TopicPartition, int] = {}
        self.owner: dict[TopicPartition, MemoryConsumer] = {}
        self.target: dict[TopicPartition, MemoryConsumer] = {}


class InProcessBus:
    kind = "memory"

    def __init__(self, default_partitions: int = 3):
        self.default_partitions = default_partitions
        self._lock = threading.RLock()
        self._cond = threading.Condition(self._lock)
        self.logs: dict[str, list[list[Record]]] = {}
        self.configs: dict[str, dict[str, str]] = {}
        self.groups: dict[str, _Group] = {}
        self._rr = 0

    def ensure_topic(self, name: str, partitions: int | None = None) -> None:
        with self._lock:
            n = partitions or self.default_partitions
            parts = self.logs.setdefault(name, [])
            while len(parts) < n:
                parts.append([])
            self.configs.setdefault(name, {})
            for g in self.groups.values():
                self._rebalance(g)
            self._cond.notify_all()

    def append(self, rec: OutRecord) -> Record:
        with self._lock:
            if rec.topic not in self.logs:
                self.ensure_topic(rec.topic)
            parts = self.logs[rec.topic]
            self._rr += 1
            p = partition_for(rec.key, len(parts), self._rr)
            stored = Record(rec.topic, p, len(parts[p]), rec.key, rec.value, dict(rec.headers), time.time())
            parts[p].append(stored)
            self._cond.notify_all()
            return stored

    def end_offset(self, tp: TopicPartition) -> int:
        with self._lock:
            parts = self.logs.get(tp[0], [])
            return len(parts[tp[1]]) if tp[1] < len(parts) else 0

    def records(self, topic: str) -> list[Record]:
        with self._lock:
            return [r for part in self.logs.get(topic, []) for r in part]

    def group_lag(self, group: str, topics: list[str]) -> dict[TopicPartition, int]:
        with self._lock:
            g = self.groups.get(group)
            out = {}
            for t in topics:
                for p, part in enumerate(self.logs.get(t, [])):
                    out[(t, p)] = len(part) - (g.committed.get((t, p), 0) if g else 0)
            return out

    def _join(self, member: MemoryConsumer) -> None:
        g = self.groups.setdefault(member.group, _Group(member.group))
        if member not in g.members:
            g.members.append(member)
        for t in member.topics:
            if t not in self.logs:
                self.ensure_topic(t)
        self._rebalance(g)

    def _leave(self, member: MemoryConsumer, crashed: bool = False) -> None:
        g = self.groups.get(member.group)
        if g is None or member not in g.members:
            return
        g.members.remove(member)
        for tp, owner in list(g.owner.items()):
            if owner is member:
                del g.owner[tp]
        self._rebalance(g)

    def _rebalance(self, g: _Group) -> None:
        g.target = {}
        for t in sorted({t for m in g.members for t in m.topics}):
            subs = [m for m in g.members if t in m.topics]
            for p in range(len(self.logs.get(t, []))):
                if subs:
                    g.target[(t, p)] = subs[p % len(subs)]
        for tp, owner in list(g.owner.items()):
            if owner not in g.members:
                del g.owner[tp]
        self._cond.notify_all()

    def producer(self, name: str = "") -> MemoryProducer:
        return MemoryProducer(self)

    def consumer(self, group: str, name: str = "") -> MemoryConsumer:
        return MemoryConsumer(self, group, name)

    def admin(self) -> MemoryAdmin:
        return MemoryAdmin(self)


class MemoryProducer:
    def __init__(self, bus: InProcessBus):
        self.bus = bus
        self.closed = False

    def send(self, records: list[OutRecord], timeout: float = 30.0) -> None:
        if self.closed:
            raise DeliveryError("producer closed")
        for r in records:
            self.bus.append(r)

    def close(self) -> None:
        self.closed = True


class MemoryConsumer:
    def __init__(self, bus: InProcessBus, group: str, name: str = ""):
        self.bus = bus
        self.group = group
        self.name = name or f"{group}-member"
        self.topics: list[str] = []
        self.on_assign: AssignCallback | None = None
        self.on_revoke: AssignCallback | None = None
        self.assigned: set[TopicPartition] = set()
        self.positions: dict[TopicPartition, int] = {}
        self.paused: set[TopicPartition] = set()
        self._rr = 0
        self.closed = False

    def subscribe(
        self, topics: list[str], on_assign: AssignCallback | None = None, on_revoke: AssignCallback | None = None,
        on_lost: AssignCallback | None = None,
    ) -> None:
        with self.bus._lock:
            self.topics = list(topics)
            self.on_assign, self.on_revoke = on_assign, on_revoke
            self.bus._join(self)

    def _sync_assignment(self) -> None:
        with self.bus._lock:
            g = self.bus.groups[self.group]
            revoke = sorted(tp for tp in self.assigned if g.target.get(tp) is not self)
        if revoke:
            if self.on_revoke:
                self.on_revoke(revoke)
            with self.bus._lock:
                for tp in revoke:
                    self.assigned.discard(tp)
                    self.positions.pop(tp, None)
                    self.paused.discard(tp)
                    if g.owner.get(tp) is self:
                        del g.owner[tp]
                self.bus._cond.notify_all()
        with self.bus._lock:
            gain = sorted(tp for tp, m in g.target.items() if m is self and tp not in self.assigned and g.owner.get(tp) in (None, self))
            for tp in gain:
                g.owner[tp] = self
                self.assigned.add(tp)
                self.positions[tp] = g.committed.get(tp, 0)
        if gain and self.on_assign:
            self.on_assign(gain)

    def poll(self, timeout: float) -> Record | None:
        if self.closed:
            raise RuntimeError("consumer closed")
        deadline = time.monotonic() + max(0.0, timeout)
        while True:
            self._sync_assignment()
            with self.bus._lock:
                tps = sorted(self.assigned - self.paused)
                for i in range(len(tps)):
                    tp = tps[(self._rr + i) % len(tps)]
                    pos = self.positions.get(tp, 0)
                    if pos < self.bus.end_offset(tp):
                        self._rr = (self._rr + i + 1) % max(1, len(tps))
                        self.positions[tp] = pos + 1
                        return self.bus.logs[tp[0]][tp[1]][pos]
                left = deadline - time.monotonic()
                if left <= 0:
                    return None
                self.bus._cond.wait(min(left, 0.05))

    def pause(self, tps: list[TopicPartition]) -> None:
        with self.bus._lock:
            self.paused |= set(tps) & self.assigned

    def resume(self, tps: list[TopicPartition]) -> None:
        with self.bus._lock:
            self.paused -= set(tps)
            self.bus._cond.notify_all()

    def seek(self, tp: TopicPartition, offset: int) -> None:
        with self.bus._lock:
            if tp in self.assigned:
                self.positions[tp] = offset

    def commit(self, offsets: dict[TopicPartition, int], *, asynchronous: bool = False) -> None:
        with self.bus._lock:
            g = self.bus.groups[self.group]
            for tp, off in offsets.items():
                if g.owner.get(tp) is self:
                    g.committed[tp] = off

    def failed_commits(self) -> list[TopicPartition]:
        return []

    def assignment(self) -> list[TopicPartition]:
        with self.bus._lock:
            return sorted(self.assigned)

    def lag(self) -> dict[TopicPartition, int]:
        with self.bus._lock:
            g = self.bus.groups[self.group]
            return {tp: self.bus.end_offset(tp) - g.committed.get(tp, 0) for tp in self.assigned}

    def close(self) -> None:
        if self.closed:
            return
        with self.bus._lock:
            owned = sorted(self.assigned)
        if owned and self.on_revoke:
            self.on_revoke(owned)
        with self.bus._lock:
            self.assigned.clear()
            self.closed = True
            self.bus._leave(self)

    def crash(self) -> None:
        with self.bus._lock:
            self.assigned.clear()
            self.closed = True
            self.bus._leave(self, crashed=True)


class MemoryAdmin:
    def __init__(self, bus: InProcessBus):
        self.bus = bus

    def describe(self, names: list[str]) -> dict[str, dict[str, Any]]:
        with self.bus._lock:
            return {n: {"partitions": len(self.bus.logs[n]), "config": dict(self.bus.configs.get(n, {}))} for n in names if n in self.bus.logs}

    def create(self, specs: list[Any]) -> None:
        for s in specs:
            self.bus.ensure_topic(s.name, s.partitions)
            self.bus.configs[s.name] = dict(s.config)

    def add_partitions(self, name: str, total: int) -> None:
        self.bus.ensure_topic(name, total)

    def set_config(self, name: str, config: dict[str, str]) -> None:
        with self.bus._lock:
            self.bus.configs[name] = dict(self.bus.configs.get(name, {})) | dict(config)
