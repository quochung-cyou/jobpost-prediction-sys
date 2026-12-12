from __future__ import annotations

import heapq
import itertools
import logging
import queue
import random
import threading
import time
from collections import deque
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from typing import Any

from labeler.app.jobs.bus import Bus, Record, TopicPartition
from labeler.app.jobs.offsets import OffsetTracker

log = logging.getLogger("labeler.jobs.consumer")
SLOW_STEP_MS = 250.0


class Retry(Exception):
    def __init__(self, delay_s: float, reason: str = ""):
        super().__init__(reason or f"retry in {delay_s:.2f} s")
        self.delay_s = max(0.0, delay_s)
        self.reason = reason


Handler = Callable[[Record], None]
ErrorHandler = Callable[[Record, BaseException], None]


class ConsumerLoop:
    def __init__(
        self,
        bus: Bus,
        group: str,
        topics: list[str],
        handler: Handler,
        *,
        name: str,
        max_in_flight: int = 16,
        gate: Callable[[TopicPartition], bool] | None = None,
        priority: Callable[[TopicPartition], int] | None = None,
        on_error: ErrorHandler | None = None,
        commit_interval_s: float = 1.0,
        gate_interval_s: float = 0.5,
        poll_timeout_s: float = 0.05,
        error_backoff_s: float = 1.0,
        workers: int | None = None,
    ):
        self.bus = bus
        self.group = group
        self.topics = list(topics)
        self.handler = handler
        self.name = name
        self.max_in_flight = max(1, max_in_flight)
        self.low_water = max(0, self.max_in_flight // 2)
        self.workers = max(1, min(workers or self.max_in_flight, self.max_in_flight))
        self.gate = gate
        self.priority = priority
        self.low_cap = max(1, self.max_in_flight // 2)
        self.on_error = on_error
        self.commit_interval_s = commit_interval_s
        self.gate_interval_s = gate_interval_s
        self.poll_timeout_s = poll_timeout_s
        self.error_backoff_s = error_backoff_s
        self.consumer = bus.consumer(group, name)
        self.tracker = OffsetTracker()
        self.pool = ThreadPoolExecutor(self.workers, thread_name_prefix=name)
        self._events: queue.SimpleQueue = queue.SimpleQueue()
        self._retries: list[tuple[float, int, Record, int, int]] = []
        self._seq = itertools.count()
        self._gens = itertools.count(1)
        self.gen: dict[TopicPartition, int] = {}
        self.rank: dict[TopicPartition, int] = {}
        self.ready: dict[int, deque[tuple[Record, int, int]]] = {}
        self.parked: dict[TopicPartition, list[Record]] = {}
        self.gated: set[TopicPartition] = set()
        self.unchecked: set[TopicPartition] = set()
        self.bp_paused = False
        self.bp_low_paused = False
        self.in_flight = 0
        self.held_low = 0
        self.running = 0
        self.draining = False
        self._last_commit = 0.0
        self._last_gate = 0.0
        self._lag: dict[TopicPartition, int] = {}
        self._lag_at = 0.0
        self.stats = {"received": 0, "completed": 0, "retried": 0, "errors": 0, "stale": 0, "commits": 0, "commit_failures": 0,
                      "step_ms_max": 0.0, "slow_steps": 0, "bp_pauses": 0}
        self.stopped = threading.Event()
        self._started: dict[tuple, float] = {}
        self.last_completed_at: float | None = None

    def _rank_of(self, tp: TopicPartition) -> int:
        if self.priority is None:
            return 0
        try:
            return max(0, int(self.priority(tp)))
        except Exception:
            log.exception("%s: priority failed for %s", self.name, tp)
            return 0

    def _held_back(self, tp: TopicPartition) -> bool:
        return self.bp_paused or self.draining or (self.bp_low_paused and self.rank.get(tp, 0) > 0)

    def _on_assign(self, tps: list[TopicPartition]) -> None:
        for tp in tps:
            self.gen[tp] = next(self._gens)
            self.rank[tp] = self._rank_of(tp)
            self.parked.pop(tp, None)
            self.gated.discard(tp)
            if self.gate is not None:
                self.unchecked.add(tp)
        held = [tp for tp in tps if self._held_back(tp)]
        if held:
            self.consumer.pause(held)
        log.info("%s: assigned %s", self.name, tps)

    def _release(self, tp: TopicPartition, n: int = 1) -> None:
        self.in_flight -= n
        if self.rank.get(tp, 0) > 0:
            self.held_low -= n

    def _forget(self, tps: list[TopicPartition]) -> dict[TopicPartition, int]:
        gone = set(tps)
        for tp in tps:
            self.gen.pop(tp, None)
            self._release(tp, len(self.parked.pop(tp, [])))
            self.gated.discard(tp)
            self.unchecked.discard(tp)
        for q in self.ready.values():
            for item in q:
                if item[0].tp in gone:
                    self._release(item[0].tp)
            kept = [item for item in q if item[0].tp not in gone]
            q.clear()
            q.extend(kept)
        return self.tracker.revoke(tps)

    def _on_revoke(self, tps: list[TopicPartition]) -> None:
        offsets = self._forget(tps)
        if offsets:
            try:
                self.consumer.commit(offsets)
                self.stats["commits"] += 1
            except Exception as exc:  # noqa: BLE001
                self.stats["commit_failures"] += 1
                log.warning("%s: commit on revoke failed: %s", self.name, exc)
        log.info("%s: revoked %s", self.name, tps)

    def _on_lost(self, tps: list[TopicPartition]) -> None:
        self._forget(tps)
        log.warning("%s: lost %s (not committed; the new owner redelivers)", self.name, tps)

    def _run(self, rec: Record, gen: int, tries: int) -> None:
        if self.gen.get(rec.tp) != gen:
            self._events.put(("stale", rec, gen, 0.0, tries))
            return
        key = (rec.tp, rec.offset, gen)
        self._started[key] = time.time()
        try:
            self._handle(rec, gen, tries)
        finally:
            self._started.pop(key, None)

    def _handle(self, rec: Record, gen: int, tries: int) -> None:
        try:
            self.handler(rec)
        except Retry as r:
            self._events.put(("retry", rec, gen, r.delay_s, tries))
            return
        except BaseException as exc:
            if self.on_error is None:
                log.exception("%s: handler failed on %s@%d; retried", self.name, rec.tp, rec.offset)
                self._events.put(("retry", rec, gen, self._backoff(tries), tries + 1))
                return
            try:
                self.on_error(rec, exc)
            except BaseException:
                log.exception("%s: error handler failed on %s@%d; retried", self.name, rec.tp, rec.offset)
                self._events.put(("retry", rec, gen, self._backoff(tries), tries + 1))
                return
            self._events.put(("error", rec, gen, 0.0, tries))
            return
        self._events.put(("done", rec, gen, 0.0, tries))

    def _backoff(self, tries: int) -> float:
        return random.uniform(0.0, min(30.0, self.error_backoff_s * 2 ** max(1, tries)))

    def _wait_for_thread(self, rec: Record, gen: int, tries: int = 0) -> None:
        self.ready.setdefault(self.rank.get(rec.tp, 0), deque()).append((rec, gen, tries))

    def _start_ready(self) -> None:
        while self.running < self.workers and not self.draining:
            item = None
            for rank in sorted(self.ready):
                if self.ready[rank]:
                    item = self.ready[rank].popleft()
                    break
            if item is None:
                return
            rec, gen, tries = item
            if self.gen.get(rec.tp) != gen:
                self._release_stale(rec)
                continue
            if rec.tp in self.gated:
                self.parked.setdefault(rec.tp, []).append(rec)
                continue
            self.running += 1
            self.pool.submit(self._run, rec, gen, tries)

    def _release_stale(self, rec: Record) -> None:
        self.stats["stale"] += 1
        self._release(rec.tp)

    def _dispatch(self, rec: Record) -> None:
        gen = self.gen.get(rec.tp)
        if gen is None:
            self.stats["stale"] += 1
            return
        self.tracker.received(rec.tp, rec.offset)
        self.stats["received"] += 1
        self.in_flight += 1
        if self.rank.get(rec.tp, 0) > 0:
            self.held_low += 1
        if rec.tp in self.unchecked:
            self._gate_one(rec.tp, fail_closed=True)
        if rec.tp in self.gated or self.draining:
            self.parked.setdefault(rec.tp, []).append(rec)
            return
        self._wait_for_thread(rec, gen)

    def _drain_events(self) -> None:
        while True:
            try:
                kind, rec, gen, delay, tries = self._events.get_nowait()
            except queue.Empty:
                return
            self.running -= 1
            if self.gen.get(rec.tp) != gen:
                self._release_stale(rec)
                continue
            if kind == "retry":
                self.stats["retried"] += 1
                heapq.heappush(self._retries, (time.monotonic() + delay, next(self._seq), rec, gen, tries))
                continue
            self.stats["completed" if kind == "done" else "errors"] += 1
            self.last_completed_at = time.time()
            self.tracker.completed(rec.tp, rec.offset)
            self._release(rec.tp)

    def _submit_due_retries(self) -> None:
        now = time.monotonic()
        while self._retries and self._retries[0][0] <= now:
            _due, _seq, rec, gen, tries = heapq.heappop(self._retries)
            if self.gen.get(rec.tp) != gen:
                self._release_stale(rec)
                continue
            self._wait_for_thread(rec, gen, tries)

    def _apply_gates(self, force: bool = False) -> None:
        now = time.monotonic()
        if self.gate is None or (not force and now - self._last_gate < self.gate_interval_s):
            return
        self._last_gate = now
        for tp in list(self.gen):
            self._gate_one(tp)

    def _gate_one(self, tp: TopicPartition, *, fail_closed: bool = False) -> None:
        try:
            is_open = bool(self.gate(tp))
        except Exception:
            log.exception("%s: gate check failed for %s", self.name, tp)
            if not fail_closed:
                return
            is_open = False
        self.unchecked.discard(tp)
        if not is_open and tp not in self.gated:
            self.gated.add(tp)
            self.consumer.pause([tp])
        elif is_open and tp in self.gated:
            self.gated.discard(tp)
            for rec in self.parked.pop(tp, []):
                self._wait_for_thread(rec, self.gen[tp])
            if not self._held_back(tp):
                self.consumer.resume([tp])

    def _backpressure(self) -> None:
        before = {tp for tp in self.gen if self._held_back(tp)}
        if not self.bp_paused and self.in_flight >= self.max_in_flight:
            self.bp_paused = True
            self.stats["bp_pauses"] += 1
        elif self.bp_paused and self.in_flight <= self.low_water:
            self.bp_paused = False
        if not self.bp_low_paused and self.held_low >= self.low_cap:
            self.bp_low_paused = True
        elif self.bp_low_paused and self.held_low <= self.low_cap // 2:
            self.bp_low_paused = False
        after = {tp for tp in self.gen if self._held_back(tp)}
        if after - before:
            self.consumer.pause(sorted(after - before))
        if before - after:
            self.consumer.resume(sorted(tp for tp in before - after if tp not in self.gated))

    def commit(self, *, asynchronous: bool = False) -> None:
        failed = self.consumer.failed_commits()
        if failed:
            self.stats["commit_failures"] += len(failed)
            self.tracker.uncommit(failed)
        offsets = {tp: off for tp, off in self.tracker.to_commit().items() if tp in self.gen}
        if not offsets:
            return
        try:
            self.consumer.commit(offsets, asynchronous=asynchronous)
        except Exception as exc:  # noqa: BLE001
            self.stats["commit_failures"] += 1
            log.warning("%s: commit failed: %s", self.name, exc)
            return
        self.tracker.mark_committed(offsets)
        self.stats["commits"] += 1

    def _maybe_commit(self) -> None:
        now = time.monotonic()
        if now - self._last_commit >= self.commit_interval_s:
            self._last_commit = now
            self.commit(asynchronous=True)

    def lag(self) -> dict[str, int]:
        now = time.monotonic()
        if now - self._lag_at >= 5.0:
            try:
                self._lag = self.consumer.lag()
            except Exception:
                log.debug("%s: lag unavailable", self.name, exc_info=True)
            self._lag_at = now
        return self._lag_view()

    def status(self) -> dict[str, Any]:
        started = list(self._started.values())
        return {
            "group": self.group,
            "in_flight": self.in_flight,
            "running": self.running,
            "oldest_running_s": round(time.time() - min(started), 1) if started else 0.0,
            "last_completed_at": self.last_completed_at,
            "waiting": sum(len(q) for q in self.ready.values()),
            "workers": self.workers,
            "max_in_flight": self.max_in_flight,
            "paused_backpressure": self.bp_paused,
            "paused_lower_ranks": self.bp_low_paused,
            "gated": sorted(f"{t}:{p}" for t, p in self.gated),
            "assigned": sorted(f"{t}:{p}" for t, p in self.gen),
            "draining": self.draining,
            "lag": self._lag_view(),
        } | dict(self.stats)

    def _lag_view(self) -> dict[str, int]:
        return {f"{t}:{p}": n for (t, p), n in sorted(self._lag.items())}

    def step(self) -> Record | None:
        t0 = time.monotonic()
        self._drain_events()
        self._submit_due_retries()
        self._apply_gates()
        self._start_ready()
        self._backpressure()
        rec = self.consumer.poll(self.poll_timeout_s)
        if rec is not None:
            self._dispatch(rec)
        self._drain_events()
        self._start_ready()
        self._maybe_commit()
        busy_ms = (time.monotonic() - t0 - (0.0 if rec is not None else self.poll_timeout_s)) * 1000
        if busy_ms > self.stats["step_ms_max"]:
            self.stats["step_ms_max"] = round(busy_ms, 1)
        if busy_ms > SLOW_STEP_MS:
            self.stats["slow_steps"] += 1
        return rec

    def start(self) -> None:
        self.consumer.subscribe(self.topics, on_assign=self._on_assign, on_revoke=self._on_revoke, on_lost=self._on_lost)

    def run(self, stop: threading.Event, drain_s: float = 60.0) -> None:
        self.start()
        try:
            while not stop.is_set():
                self.step()
                self.lag()
        finally:
            self.shutdown(drain_s)

    def shutdown(self, drain_s: float = 60.0) -> None:
        self.draining = True
        try:
            if self.gen:
                self.consumer.pause(list(self.gen))
            deadline = time.monotonic() + max(0.0, drain_s)
            while self.running > 0 and time.monotonic() < deadline:
                self._drain_events()
                self.consumer.poll(0.05)
            self._drain_events()
            self.commit()
            if self.in_flight:
                log.warning("%s: %d records not finished at shutdown (%d still running); redelivered to the next owner",
                            self.name, self.in_flight, self.running)
            self.consumer.close()
        finally:
            self.pool.shutdown(wait=False, cancel_futures=True)
            self.stopped.set()
