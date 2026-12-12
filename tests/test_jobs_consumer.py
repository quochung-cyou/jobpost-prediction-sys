from __future__ import annotations

import threading
import time

from labeler.app.jobs.bus import InProcessBus, OutRecord, partition_for
from labeler.app.jobs.consumer import ConsumerLoop, Retry


def produce(bus, n, topic="t", key="k", start=0):
    bus.producer().send([OutRecord(topic, key, str(i).encode(), {}) for i in range(start, start + n)])


def committed(bus, tp=("t", 0), group="g"):
    return bus.groups[group].committed.get(tp)


def make(bus, handler, *, name="a", partitions=1, **kw):
    bus.ensure_topic("t", partitions)
    kw = {"commit_interval_s": 0.0, "gate_interval_s": 0.0, "poll_timeout_s": 0.01, "error_backoff_s": 0.01} | kw
    loop = ConsumerLoop(bus, "g", ["t"], handler, name=name, **kw)
    loop.start()
    return loop


def pump(loops, cond, timeout=5.0):
    loops = loops if isinstance(loops, list) else [loops]
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        for lp in loops:
            lp.step()
        if cond():
            return True
    return cond()


def key_for(partition: int, partitions: int) -> str:
    return next(k for k in (f"k{i}" for i in range(1000)) if partition_for(k, partitions) == partition)


def test_in_flight_is_bounded_and_the_partition_paused_then_resumed():
    bus = InProcessBus()
    release = threading.Event()
    seen: list[bytes] = []
    lock = threading.Lock()

    def handler(rec):
        with lock:
            seen.append(rec.value)
        release.wait(5)

    loop = make(bus, handler, max_in_flight=2)
    produce(bus, 6)
    assert pump(loop, lambda: loop.bp_paused)
    for _ in range(20):
        loop.step()
    assert loop.in_flight == 2 and loop.stats["received"] == 2 and loop.consumer.paused == {("t", 0)}
    release.set()
    assert pump(loop, lambda: committed(bus) == 6 and not loop.bp_paused)
    assert sorted(int(v) for v in seen) == list(range(6))


def test_records_wait_for_a_thread_inside_the_buffer_without_pausing():
    bus = InProcessBus()
    release = threading.Event()
    running, peak = [0], [0]
    lock = threading.Lock()

    def handler(rec):
        with lock:
            running[0] += 1
            peak[0] = max(peak[0], running[0])
        release.wait(5)
        with lock:
            running[0] -= 1

    loop = make(bus, handler, workers=2, max_in_flight=10)
    produce(bus, 6)
    assert pump(loop, lambda: loop.stats["received"] == 6)
    for _ in range(10):
        loop.step()
    assert loop.running == 2 and loop.in_flight == 6 and loop.status()["waiting"] == 4
    assert not loop.bp_paused and loop.consumer.paused == set() and loop.stats["bp_pauses"] == 0
    release.set()
    assert pump(loop, lambda: committed(bus) == 6)
    assert peak[0] == 2 and loop.in_flight == 0 and loop.running == 0


def two_lane_loop(bus, handler, **kw):
    for t in ("x.live", "x.backfill"):
        bus.ensure_topic(t, 1)
    kw = {"commit_interval_s": 0.0, "gate_interval_s": 0.0, "poll_timeout_s": 0.01} | kw
    loop = ConsumerLoop(bus, "g", ["x.live", "x.backfill"], handler, name="a",
                        priority=lambda tp: 1 if tp[0].endswith(".backfill") else 0, **kw)
    loop.start()
    return loop


def test_live_records_start_before_waiting_backfill_and_backfill_holds_at_most_half():
    bus = InProcessBus()
    release = threading.Event()
    order: list[str] = []
    lock = threading.Lock()

    def handler(rec):
        with lock:
            order.append(rec.topic)
        release.wait(5)

    loop = two_lane_loop(bus, handler, workers=1, max_in_flight=8)
    produce(bus, 20, topic="x.backfill")
    assert pump(loop, lambda: loop.bp_low_paused)
    for _ in range(20):
        loop.step()
    assert loop.in_flight == 4 and loop.held_low == 4
    assert loop.consumer.paused == {("x.backfill", 0)} and not loop.bp_paused
    produce(bus, 3, topic="x.live")
    assert pump(loop, lambda: loop.in_flight == 7)
    release.set()
    assert pump(loop, lambda: committed(bus, ("x.live", 0)) == 3 and committed(bus, ("x.backfill", 0)) == 20)
    assert order[0] == "x.backfill" and order[1:4] == ["x.live"] * 3
    assert loop.in_flight == 0 and loop.held_low == 0


def test_a_gate_that_closes_parks_the_records_waiting_for_a_thread():
    bus = InProcessBus()
    is_open = {"v": True}
    release = threading.Event()
    handled: list[int] = []

    def handler(rec):
        handled.append(rec.offset)
        release.wait(5)

    loop = make(bus, handler, workers=1, max_in_flight=10, gate=lambda tp: is_open["v"])
    produce(bus, 4)
    assert pump(loop, lambda: loop.stats["received"] == 4)
    is_open["v"] = False
    loop.step()
    release.set()
    for _ in range(30):
        loop.step()
    assert handled == [0] and committed(bus) == 1 and loop.in_flight == 3
    is_open["v"] = True
    assert pump(loop, lambda: committed(bus) == 4)
    assert handled == [0, 1, 2, 3] and loop.in_flight == 0


def test_a_revoked_partition_drops_its_waiting_records_and_the_count_stays_exact():
    bus = InProcessBus()
    k1 = key_for(1, 2)
    release = threading.Event()
    calls: list[tuple[str, int, int]] = []
    lock = threading.Lock()

    def handler_for(name):
        def handler(rec):
            with lock:
                calls.append((name, rec.partition, rec.offset))
            if name == "a":
                release.wait(5)
        return handler

    a = make(bus, handler_for("a"), name="a", partitions=2, workers=1, max_in_flight=10)
    produce(bus, 4, key=k1)
    assert pump(a, lambda: a.stats["received"] == 4 and a.running == 1)
    b = make(bus, handler_for("b"), name="b", partitions=2)
    assert pump([a, b], lambda: ("t", 1) in b.gen and ("t", 1) not in a.gen)
    assert a.in_flight == 1 and a.status()["waiting"] == 0
    release.set()
    assert pump([a, b], lambda: committed(bus, ("t", 1)) == 4 and a.in_flight == 0)
    assert [c for c in calls if c[0] == "a"] == [("a", 1, 0)] and a.stats["stale"] >= 1
    assert sorted(c[2] for c in calls if c[0] == "b") == [0, 1, 2, 3] and b.in_flight == 0


def test_commits_only_up_to_the_highest_contiguous_completed_offset():
    bus = InProcessBus()
    hold = threading.Event()

    def handler(rec):
        if rec.offset == 0:
            hold.wait(5)

    loop = make(bus, handler, max_in_flight=8)
    produce(bus, 4)
    assert pump(loop, lambda: loop.stats["completed"] == 3)
    loop.commit()
    assert committed(bus) is None
    hold.set()
    assert pump(loop, lambda: committed(bus) == 4)


def test_retry_hands_the_record_out_again_and_keeps_it_uncommitted():
    bus = InProcessBus()
    tries: list[float] = []

    def handler(rec):
        tries.append(time.monotonic())
        if len(tries) == 1:
            raise Retry(0.2, "not due")

    loop = make(bus, handler)
    produce(bus, 1)
    assert pump(loop, lambda: len(tries) == 1)
    loop.step()
    assert committed(bus) is None
    assert pump(loop, lambda: committed(bus) == 1)
    assert len(tries) == 2 and tries[1] - tries[0] >= 0.2 and loop.stats["retried"] == 1


def test_errors_go_to_the_error_handler_and_a_failing_one_means_retry():
    bus = InProcessBus()
    dead: list[int] = []
    fails = {"n": 0}

    def on_error(rec, exc):
        fails["n"] += 1
        if fails["n"] == 1:
            raise RuntimeError("DLQ unavailable")
        dead.append(rec.offset)

    def handler(rec):
        raise ValueError("poison")

    loop = make(bus, handler, on_error=on_error)
    produce(bus, 1)
    assert pump(loop, lambda: committed(bus) == 1)
    assert dead == [0] and fails["n"] == 2 and loop.stats["errors"] == 1


def test_a_closed_gate_parks_records_until_it_opens():
    bus = InProcessBus()
    is_open = {"v": True}
    handled: list[int] = []
    loop = make(bus, lambda rec: handled.append(rec.offset), gate=lambda tp: is_open["v"])
    produce(bus, 2)
    assert pump(loop, lambda: committed(bus) == 2)
    is_open["v"] = False
    loop.step()
    produce(bus, 3, start=2)
    for _ in range(20):
        loop.step()
    assert handled == [0, 1] and committed(bus) == 2
    is_open["v"] = True
    assert pump(loop, lambda: committed(bus) == 5)
    assert handled == [0, 1, 2, 3, 4]


def test_a_newly_assigned_partition_is_gated_before_its_first_record():
    bus = InProcessBus()
    handled: list[int] = []
    bus.ensure_topic("t", 1)
    produce(bus, 3)
    loop = make(bus, lambda rec: handled.append(rec.offset), gate=lambda tp: False, gate_interval_s=3600.0)
    for _ in range(20):
        loop.step()
    assert handled == [] and ("t", 0) in loop.gated


def test_a_rebalance_moves_a_partition_and_its_late_completion_is_ignored():
    bus = InProcessBus()
    k0, k1 = key_for(0, 2), key_for(1, 2)
    slow = threading.Event()
    calls: list[tuple[str, int, int]] = []
    lock = threading.Lock()

    def handler_for(name):
        def handler(rec):
            with lock:
                calls.append((name, rec.partition, rec.offset))
            if name == "a" and rec.partition == 1:
                slow.wait(5)
        return handler

    a = make(bus, handler_for("a"), name="a", partitions=2)
    produce(bus, 1, key=k0)
    produce(bus, 1, key=k1)
    assert pump(a, lambda: committed(bus, ("t", 0)) == 1 and len(calls) == 2)
    b = make(bus, handler_for("b"), name="b", partitions=2)
    assert pump([a, b], lambda: ("t", 1) in b.gen)
    slow.set()
    assert pump([a, b], lambda: committed(bus, ("t", 1)) == 1)
    assert ("b", 1, 0) in calls and ("a", 1, 0) in calls
    time.sleep(0.05)
    a.step()
    assert a.stats["stale"] >= 1


def test_a_crashed_member_loses_nothing():
    bus = InProcessBus()
    a_calls: list[int] = []
    block = threading.Event()

    def a_handler(rec):
        a_calls.append(rec.offset)
        if rec.offset == 1:
            block.wait(5)

    a = make(bus, a_handler, name="a")
    produce(bus, 3)
    assert pump(a, lambda: committed(bus) == 1 and len(a_calls) == 3)
    a.consumer.crash()
    b_calls: list[int] = []
    b = make(bus, lambda rec: b_calls.append(rec.offset), name="b")
    assert pump(b, lambda: committed(bus) == 3)
    assert b_calls == [1, 2]
    block.set()


def test_shutdown_drains_in_flight_records_then_commits():
    bus = InProcessBus()
    done: list[int] = []

    def handler(rec):
        time.sleep(0.2)
        done.append(rec.offset)

    bus.ensure_topic("t", 1)
    loop = ConsumerLoop(bus, "g", ["t"], handler, name="a", max_in_flight=4, commit_interval_s=60.0, poll_timeout_s=0.01)
    stop = threading.Event()
    t = threading.Thread(target=loop.run, args=(stop, 5.0))
    t.start()
    produce(bus, 3)
    deadline = time.monotonic() + 5
    while loop.stats["received"] < 3 and time.monotonic() < deadline:
        time.sleep(0.01)
    stop.set()
    t.join(10)
    assert sorted(done) == [0, 1, 2] and committed(bus) == 3 and loop.consumer.closed


def test_shutdown_gives_up_after_the_drain_time_and_the_rest_is_redelivered():
    bus = InProcessBus()
    block = threading.Event()
    bus.ensure_topic("t", 1)
    loop = ConsumerLoop(bus, "g", ["t"], lambda rec: block.wait(5), name="a", poll_timeout_s=0.01)
    stop = threading.Event()
    t = threading.Thread(target=loop.run, args=(stop, 0.2))
    t.start()
    produce(bus, 1)
    deadline = time.monotonic() + 5
    while loop.stats["received"] < 1 and time.monotonic() < deadline:
        time.sleep(0.01)
    t0 = time.monotonic()
    stop.set()
    t.join(5)
    assert time.monotonic() - t0 < 2.0 and committed(bus) is None
    block.set()
