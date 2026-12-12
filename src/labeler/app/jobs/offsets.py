from __future__ import annotations

import threading
from collections import deque

TopicPartition = tuple[str, int]


class _Partition:
    __slots__ = ("committable", "committed", "done", "pending")

    def __init__(self) -> None:
        self.pending: deque[int] = deque()
        self.done: set[int] = set()
        self.committable: int | None = None
        self.committed: int | None = None


class OffsetTracker:
    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._parts: dict[TopicPartition, _Partition] = {}

    def received(self, tp: TopicPartition, offset: int) -> None:
        with self._lock:
            p = self._parts.setdefault(tp, _Partition())
            if p.pending and offset <= p.pending[-1]:
                raise ValueError(f"{tp}: offset {offset} received after {p.pending[-1]}")
            if p.committable is not None and offset < p.committable:
                raise ValueError(f"{tp}: offset {offset} is below the commit point {p.committable}")
            p.pending.append(offset)

    def completed(self, tp: TopicPartition, offset: int) -> None:
        with self._lock:
            p = self._parts.get(tp)
            if p is None:
                return
            p.done.add(offset)
            while p.pending and p.pending[0] in p.done:
                head = p.pending.popleft()
                p.done.discard(head)
                p.committable = head + 1

    def in_flight(self, tp: TopicPartition | None = None) -> int:
        with self._lock:
            if tp is not None:
                p = self._parts.get(tp)
                return len(p.pending) if p else 0
            return sum(len(p.pending) for p in self._parts.values())

    def to_commit(self) -> dict[TopicPartition, int]:
        with self._lock:
            return {tp: p.committable for tp, p in self._parts.items() if p.committable is not None and p.committable != p.committed}

    def mark_committed(self, offsets: dict[TopicPartition, int]) -> None:
        with self._lock:
            for tp, off in offsets.items():
                p = self._parts.get(tp)
                if p is not None:
                    p.committed = off

    def uncommit(self, tps: list[TopicPartition]) -> None:
        with self._lock:
            for tp in tps:
                p = self._parts.get(tp)
                if p is not None:
                    p.committed = None

    def committable(self, tp: TopicPartition) -> int | None:
        with self._lock:
            p = self._parts.get(tp)
            return p.committable if p else None

    def revoke(self, tps: list[TopicPartition]) -> dict[TopicPartition, int]:
        with self._lock:
            out = {}
            for tp in tps:
                p = self._parts.pop(tp, None)
                if p is not None and p.committable is not None and p.committable != p.committed:
                    out[tp] = p.committable
            return out

    def partitions(self) -> list[TopicPartition]:
        with self._lock:
            return list(self._parts)
