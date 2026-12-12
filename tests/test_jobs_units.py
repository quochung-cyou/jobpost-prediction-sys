from __future__ import annotations

import json
import random
import threading
import time
from types import SimpleNamespace

import anthropic
import httpx2
import pytest

from labeler.agent.runtime import Clock
from labeler.app.db import OperationalError
from labeler.app.jobs.bus import InProcessBus
from labeler.app.jobs.envelope import Envelope, EnvelopeError, EnvelopeTooLarge
from labeler.app.jobs.offsets import OffsetTracker
from labeler.app.jobs.resilience import (
    TIME_RETRY_KINDS,
    AimdLimiter,
    Category,
    CircuitBreaker,
    PermanentCallError,
    classify,
    error_from,
    full_jitter,
)
from labeler.app.jobs.topics import RETRY_LEVELS, TopicNames, apply, load_specs, plan
from labeler.codec import run_from_dict, run_to_dict, state_from_dict, state_to_dict
from labeler.llm.cache import ReplayCache
from labeler.llm.client import (
    CallUsage,
    CircuitOpen,
    LLMBadRequest,
    LLMClient,
    LLMUnavailable,
    Mode,
    ReplayMiss,
)
from labeler.llm.faults import FaultyClient
from tests import pg_support
from tests.jobs_support import T1, T2, PostingModel, build_test_cascade, posting
from tests.test_app_support import test_v1


class FakeClock:
    def __init__(self, t: float = 1000.0):
        self.t = t

    def __call__(self) -> float:
        return self.t

    def advance(self, s: float) -> None:
        self.t += s


def test_envelope_round_trip_is_canonical_and_keyed_by_job_id():
    env = Envelope(type="model_call", job_id="17", call_id="4.1.new.tier1.1", deadline=123.5, payload={"b": 1, "a": [1, 2]},
                   producer={"service": "orchestrator", "engine_hash": "abc"})
    data = env.encode()
    assert data == env.encode() and json.loads(data) == json.loads(json.dumps(env.to_dict(), sort_keys=True))
    assert list(json.loads(data)) == sorted(json.loads(data))
    back = Envelope.decode(data, expect="model_call")
    assert back == env and back.key == "17"
    assert env.headers() == {"type": "model_call", "schema_version": "1", "trace_id": env.trace_id}
    nxt = env.evolve(attempt=2)
    assert nxt.message_id != env.message_id and nxt.call_id == env.call_id and nxt.trace_id == env.trace_id
    old = json.loads(data) | {"tenant": "default"}
    assert Envelope.decode(json.dumps(old)).unknown == {"tenant": "default"}


@pytest.mark.parametrize(
    ("data", "why"),
    [
        (None, "empty"),
        (b"\xff not json", "not JSON"),
        (b"[1, 2]", "not an object"),
        (b'{"type": "model_call"}', "misses"),
        (json.dumps({"schema_version": 3, "type": "model_call", "message_id": "m", "job_id": "1", "attempt": 1, "trace_id": "t",
                     "created_at": "x", "producer": {}, "payload": {}}).encode(), "not supported"),
        (json.dumps({"schema_version": 1, "type": "model_call", "message_id": "m", "job_id": "1", "attempt": 0, "trace_id": "t",
                     "created_at": "x", "producer": {}, "payload": {}}).encode(), "positive integer"),
        (json.dumps({"schema_version": 1, "type": "label_event", "message_id": "m", "job_id": "1", "attempt": 1, "trace_id": "t",
                     "created_at": "x", "producer": {}, "payload": {}}).encode(), "on a topic for"),
    ],
)
def test_unreadable_envelopes_are_poison(data, why):
    with pytest.raises(EnvelopeError, match=why):
        Envelope.decode(data, expect="model_call")
    assert classify(EnvelopeError(why)).kind == "poison"


def test_a_newer_additive_schema_version_is_read_and_its_fields_kept():
    raw = {"schema_version": 2, "type": "model_call", "message_id": "m", "job_id": "1", "attempt": 1, "trace_id": "t",
           "created_at": "x", "producer": {}, "payload": {"run_id": 1, "new_in_v2": True}, "priority_class": "gold"}
    env = Envelope.decode(json.dumps(raw).encode(), expect="model_call")
    assert env.schema_version == 2 and env.payload["new_in_v2"] is True
    forwarded = json.loads(env.evolve(attempt=2).encode())
    assert forwarded["schema_version"] == 2 and forwarded["priority_class"] == "gold" and forwarded["attempt"] == 2
    assert classify(EnvelopeError("x")).kind == "poison"


def test_envelope_size_cap():
    env = Envelope(type="label_request", job_id="1", payload={"text": "x" * 2000})
    with pytest.raises(EnvelopeTooLarge):
        env.encode(max_bytes=1000)
    assert len(env.encode(max_bytes=10_000)) < 10_000


def test_topic_names_and_delay_levels():
    n = TopicNames("lab")
    assert n.model_calls("tier2", "backfill") == "lab.model-calls.tier2.backfill"
    assert n.lane_of(n.label_requests("live")) == "live" and n.tier_of(n.model_calls("tier1", "live")) == "tier1"
    assert n.lane_of(n.dlq) is None
    assert [n.retry_for(d)[1] for d in (0.0, 0.5, 1.0, 1.1, 29.0, 31.0, 1000.0)] == [1.0, 1.0, 1.0, 5.0, 30.0, 120.0, 120.0]
    assert len(set(n.all())) == len(n.all()) == 2 + 4 + 2 + len(RETRY_LEVELS) + 2
    with pytest.raises(ValueError):
        n.model_calls("tier3", "live")


def test_topic_specs_overrides_and_idempotent_provisioning():
    specs = load_specs("lab")
    assert {s.name for s in specs} == set(TopicNames("lab").all())
    by = {s.name: s for s in specs}
    assert by["lab.label-requests.live"].replication_factor == 3 and by["lab.label-requests.live"].config["min.insync.replicas"] == "2"
    assert by["lab.dlq"].config["cleanup.policy"] == "delete"
    local = load_specs("lab", replication_factor=1)
    assert {s.config["min.insync.replicas"] for s in local} == {"1"} and {s.replication_factor for s in local} == {1}
    admin = InProcessBus().admin()
    first = apply(admin, local)
    assert {a["action"] for a in first} == {"create"}
    assert {a["action"] for a in plan(admin, local)} == {"none"}
    more = [s if s.name != "lab.dlq" else type(s)(s.name, 3, s.replication_factor, s.config | {"retention.ms": "1"}) for s in local]
    step = next(a for a in apply(admin, more) if a["topic"] == "lab.dlq")
    assert step["partitions"] == {"from": 1, "to": 3} and step["config"]["retention.ms"]["to"] == "1"
    fewer = [s if s.name != "lab.dlq" else type(s)(s.name, 1, s.replication_factor, s.config | {"retention.ms": "1"}) for s in local]
    step = next(a for a in plan(admin, fewer) if a["topic"] == "lab.dlq")
    assert step["action"] == "none" and "never lowered" in step["note"]


def test_commits_stop_at_the_first_unfinished_offset():
    t = OffsetTracker()
    tp = ("t", 0)
    for off in (5, 6, 7, 9):
        t.received(tp, off)
    t.completed(tp, 6)
    t.completed(tp, 7)
    assert t.to_commit() == {}
    t.completed(tp, 5)
    assert t.to_commit() == {tp: 8}
    t.mark_committed({tp: 8})
    assert t.to_commit() == {}
    t.completed(tp, 9)
    assert t.to_commit() == {tp: 10} and t.in_flight() == 0
    with pytest.raises(ValueError):
        t.received(tp, 9)


def test_revoke_returns_the_commit_point_and_forgets_late_completions():
    t = OffsetTracker()
    tp = ("t", 1)
    t.received(tp, 0)
    t.received(tp, 1)
    t.completed(tp, 0)
    assert t.revoke([tp]) == {tp: 1}
    t.completed(tp, 1)
    assert t.to_commit() == {} and t.partitions() == []


@pytest.mark.parametrize(
    ("exc", "category", "kind"),
    [
        (LLMUnavailable("x", kind="throttle", status=429), Category.RETRYABLE, "throttle"),
        (LLMUnavailable("x", kind="server", status=503), Category.RETRYABLE, "server"),
        (LLMUnavailable("x", kind="timeout"), Category.RETRYABLE, "timeout"),
        (CircuitOpen("x"), Category.RETRYABLE, "circuit_open"),
        (ReplayMiss("x"), Category.PERMANENT, "replay_miss"),
        (LLMBadRequest("x", status=400), Category.PERMANENT, "bad_request"),
        (LLMBadRequest("x", status=403), Category.PERMANENT, "access"),
        (PermanentCallError("x", kind="access", status=403), Category.PERMANENT, "access"),
        (OperationalError("database is locked"), Category.RETRYABLE, "db_unavailable"),
        (ConnectionResetError("reset"), Category.RETRYABLE, "connection"),
        (TimeoutError("t"), Category.RETRYABLE, "timeout"),
        (KeyError("defect"), Category.PERMANENT, "internal"),
    ],
)
def test_error_taxonomy(exc, category, kind):
    info = classify(exc)
    assert (info.category, info.kind) == (category, kind)
    back = classify(error_from(info.to_dict()))
    assert (back.category, back.kind) == (category, kind)


def test_backpressure_kinds_are_retried_on_time():
    assert {"throttle", "circuit_open", "rate_limit"} == TIME_RETRY_KINDS


def test_full_jitter_stays_in_its_window():
    rng = random.Random(1)
    for attempt in range(1, 12):
        for _ in range(50):
            d = full_jitter(attempt, 0.5, 8.0, rng)
            assert 0.0 <= d <= min(8.0, 0.5 * 2**attempt)
    draws = [full_jitter(3, 1.0, 30.0, rng) for _ in range(2000)]
    assert 3.0 < sum(draws) / len(draws) < 5.0


def test_breaker_opens_probes_and_backs_off():
    clock = FakeClock()
    b = CircuitBreaker("m@r", failure_threshold=3, cooldown_s=10, max_cooldown_s=25, clock=clock)
    for _ in range(2):
        b.failure(b.acquire())
    b.success(b.acquire())
    for _ in range(3):
        b.failure(b.acquire())
    assert b.state == "open" and b.acquire() is None
    clock.advance(10)
    assert b.state == "half_open"
    probe = b.acquire()
    assert probe is not None and probe.probe and b.acquire() is None
    b.failure(probe)
    assert b.state == "open" and b.snapshot()["retry_in_s"] == 20
    clock.advance(20)
    b.failure(b.acquire())
    assert b.snapshot()["cooldown_s"] == 25
    clock.advance(25)
    probe = b.acquire()
    b.neutral(probe)
    assert b.state == "half_open"
    b.success(b.acquire())
    snap = b.snapshot()
    assert snap["state"] == "closed" and snap["cooldown_s"] == 10 and snap["consecutive_failures"] == 0
    assert snap["last_success_s_ago"] == 0 and snap["last_failure_s_ago"] == 25


def test_throttles_cut_backfill_first_then_the_rate_down_to_the_live_floor():
    clock = FakeClock()
    lim = AimdLimiter("m", 10.0, backfill_share=0.5, cooldown_s=2.0, clock=clock)
    shares = []
    for _ in range(5):
        lim.on_throttle()
        lim.on_throttle()
        shares.append(lim.backfill_share)
        clock.advance(2.0)
    assert shares == [0.25, 0.125, 0.0625, 0.0, 0.0] and lim.throttles == 10
    assert lim.rate == 5.0
    for _ in range(5):
        lim.on_throttle()
        clock.advance(2.0)
    assert lim.rate == lim.min_rate == 2.0


def test_backfill_share_grows_back_only_after_a_quiet_period():
    clock = FakeClock()
    lim = AimdLimiter("m", 10.0, backfill_share=0.5, recover_s=10.0, clock=clock)
    lim.on_throttle()
    lim.on_success()
    assert lim.backfill_share == 0.25
    clock.advance(10.0)
    lim.on_success()
    assert lim.backfill_share == pytest.approx(0.30)
    lim.set_backfill_share(0.0)
    assert lim.backfill_share == 0.0


def test_live_calls_go_first_and_backfill_stops_at_share_zero():
    lim = AimdLimiter("m", 1000.0, backfill_share=0.0)
    assert lim.acquire("live", timeout=0.05)
    assert not lim.acquire("backfill", timeout=0.05)
    lim.set_backfill_share(1.0)
    assert lim.acquire("backfill", timeout=0.5)
    slow = AimdLimiter("m", 2.0, backfill_share=1.0, initial_rate=2.0)
    assert slow.acquire("live", timeout=0.1)
    order: list[str] = []

    def take(lane):
        if slow.acquire(lane, timeout=3.0):
            order.append(lane)

    bf = threading.Thread(target=take, args=("backfill",))
    bf.start()
    time.sleep(0.05)
    live = threading.Thread(target=take, args=("live",))
    live.start()
    bf.join()
    live.join()
    assert order == ["live", "backfill"]


def test_live_calls_count_wall_time_and_replayed_calls_their_recorded_latency():
    c = Clock(55.0)
    c.add(CallUsage(model=T1, latency_ms=50_000.0, wall_ms=1.0, replayed=False))
    assert c.elapsed_ms() < 1000
    c.add(CallUsage(model=T1, latency_ms=30_000.0, wall_ms=0.0, replayed=True))
    assert 30_000 <= c.elapsed_ms() < 31_000 and c.remaining_s() < 25.0


def test_a_restored_clock_counts_the_time_in_transit():
    c = Clock(55.0)
    snap = c.snapshot() | {"at": time.time() - 3.0}
    r = Clock.restore(snap)
    assert 3000 <= r.elapsed_ms() < 4000
    assert abs(r.deadline_at() - (time.time() + r.remaining_s())) < 0.1


def test_engine_hash_moves_with_prompt_text_and_profile_ids_but_request_keys_do_not(monkeypatch):
    from labeler.agent import prompt
    from labeler.llm import config
    from labeler.pipeline import fingerprint

    base = fingerprint("m1", [T1, T2])
    monkeypatch.setattr(prompt, "METHOD", prompt.METHOD + " (edited)")
    assert fingerprint("m1", [T1, T2])["prompt"] != base["prompt"]
    monkeypatch.undo()
    ids = config.model_ids()
    monkeypatch.setattr(config, "model_ids", lambda: ids | {T1: "global." + ids[T1]})
    assert fingerprint("m1", [T1, T2])["profiles"] != base["profiles"]
    assert {"code", "fewshot", "tier0_artifacts", "libraries"} <= set(base)


def test_engine_option_snapshots_parse_and_variants_are_built_once_per_kwargs():
    from labeler.app.jobs.variants import EngineOptionError, EngineVariants, option_of

    assert option_of(None) is None and option_of("") is None
    assert option_of('{"name": "x", "kwargs": {}}') is None
    assert option_of({"name": "x", "kwargs": {"a": 1}}) == {"name": "x", "kwargs": {"a": 1}}
    for bad in ("{not json", '["a"]', '{"name": "x", "kwargs": [1]}'):
        with pytest.raises(EngineOptionError):
            option_of(bad)
    builds = []

    def build(kwargs):
        builds.append(kwargs)
        if "bad" in kwargs:
            raise TypeError("unexpected keyword argument 'bad'")
        return f"engine{kwargs}", f"hash-{len(builds)}"

    v = EngineVariants("base", "hash-base", build)
    assert v.get(None) == ("base", "hash-base")
    first = v.get({"name": "a", "kwargs": {"x": 1, "y": 2}})
    assert v.get({"name": "renamed", "kwargs": {"y": 2, "x": 1}}) == first and len(builds) == 1
    with pytest.raises(EngineOptionError, match="cannot be built: TypeError"):
        v.get({"name": "b", "kwargs": {"bad": 1}})
    assert v.hash_of({"name": "b", "kwargs": {"bad": 1}}) is None
    with pytest.raises(EngineOptionError, match="cannot build"):
        EngineVariants("base", "h").get({"name": "a", "kwargs": {"x": 1}})


def _req():
    return httpx2.Request("POST", "https://bedrock.invalid")


def _throttled(retry_after: str | None = None):
    headers = {"retry-after": retry_after} if retry_after else {}
    return anthropic.RateLimitError("slow down", response=httpx2.Response(429, request=_req(), headers=headers), body=None)


class _Block(SimpleNamespace):
    def model_dump(self, mode="json", exclude_none=True):
        return dict(vars(self))


class ScriptSDK:
    def __init__(self, *errors):
        self.errors = list(errors)
        self.n = 0
        self.messages = self

    def create(self, model, timeout=None, **body):
        self.n += 1
        if self.errors:
            raise self.errors.pop(0)
        return SimpleNamespace(content=[_Block(type="text", text="ok")], stop_reason="end_turn", model="served-model-id",
                               _request_id="req-1",
                               usage=_Block(input_tokens=10, output_tokens=2, cache_read_input_tokens=0, cache_creation_input_tokens=0))


def _client(tmp_path, sdk, **kw):
    waits: list[float] = []
    kw = {"spend_log": tmp_path / "spend.jsonl"} | kw
    return LLMClient(mode=Mode.LIVE, cache=ReplayCache(tmp_path / "cache"), sdk_client=sdk, sleep=waits.append, **kw), waits


def test_the_sdk_is_built_without_its_own_retries():
    c = LLMClient(mode=Mode.LIVE, spend_log=None)
    assert c.sdk.max_retries == 0 and c.sdk_for("eu-west-1").max_retries == 0


def test_retry_after_within_the_budget_is_honoured(tmp_path):
    c, waits = _client(tmp_path, ScriptSDK(_throttled("2")))
    r = c.create(T1, {"max_tokens": 5, "messages": []}, timeout_s=30.0)
    assert waits == [2.0] and r.text() == "ok"
    assert (r.usage.served_model, r.usage.request_id) == ("served-model-id", "req-1")


def test_a_retry_after_longer_than_the_budget_ends_the_call_at_once(tmp_path):
    sdk = ScriptSDK(_throttled("30"))
    c, waits = _client(tmp_path, sdk)
    with pytest.raises(LLMUnavailable) as e:
        c.create(T1, {"max_tokens": 5, "messages": []}, timeout_s=10.0)
    assert e.value.kind == "throttle" and waits == [] and sdk.n == 1


def test_backoff_waits_are_capped_by_what_is_left(tmp_path):
    err = anthropic.InternalServerError("boom", response=httpx2.Response(503, request=_req()), body=None)
    sdk = ScriptSDK(err, err, err)
    c, waits = _client(tmp_path, sdk, retries=5, retry_base_s=100.0, retry_cap_s=100.0)
    t0 = time.perf_counter()
    with pytest.raises(LLMUnavailable):
        c.create(T1, {"max_tokens": 5, "messages": []}, timeout_s=3.0)
    assert all(w <= 3.0 - 1.0 for w in waits) and time.perf_counter() - t0 < 1.0


def test_job_workers_get_one_attempt_per_message(tmp_path):
    sdk = ScriptSDK(_throttled("1"))
    c, waits = _client(tmp_path, sdk, retries=0, breaker=False)
    with pytest.raises(LLMUnavailable):
        c.create(T1, {"max_tokens": 5, "messages": []}, timeout_s=30.0)
    assert sdk.n == 1 and waits == []


def test_a_failed_warm_up_releases_the_waiters_in_parallel(tmp_path):
    events: list[tuple[str, str]] = []
    lock = threading.Lock()
    first = threading.Event()

    class WarmFails(ScriptSDK):
        def create(self, model, timeout=None, **body):
            q = body["messages"][0]["content"]
            with lock:
                events.append(("start", q))
            if q == "q0":
                first.set()
                time.sleep(0.1)
                with lock:
                    events.append(("end", q))
                raise anthropic.InternalServerError("boom", response=httpx2.Response(500, request=_req()), body=None)
            time.sleep(0.1)
            with lock:
                events.append(("end", q))
            return super().create(model, timeout=timeout, **body)

    c, _ = _client(tmp_path, WarmFails(), retries=0)
    system = [{"type": "text", "text": "policy", "cache_control": {"type": "ephemeral"}}]

    def call(i):
        try:
            c.create(T1, {"max_tokens": 5, "system": system, "messages": [{"role": "user", "content": f"q{i}"}]}, timeout_s=10.0)
        except LLMUnavailable:
            pass

    t0 = threading.Thread(target=call, args=(0,))
    t0.start()
    first.wait(5)
    others = [threading.Thread(target=call, args=(i,)) for i in range(1, 4)]
    for t in others:
        t.start()
    for t in [t0, *others]:
        t.join()
    after = events[events.index(("end", "q0")) + 1:]
    starts = [i for i, e in enumerate(after) if e[0] == "start"]
    assert len(starts) == 3 and max(starts) < min(i for i, e in enumerate(after) if e[0] == "end")


def test_metering_or_cache_failures_never_fail_a_billed_call(tmp_path):
    blocked = tmp_path / "spend-is-a-dir"
    blocked.mkdir()
    c, _ = _client(tmp_path, ScriptSDK(), spend_log=blocked)
    assert c.create(T1, {"max_tokens": 5, "messages": []}).text() == "ok" and c.metering_errors == 1

    class BrokenCache(ReplayCache):
        def put(self, *a, **k):
            raise OSError("disk full")

    rec = LLMClient(mode=Mode.RECORD, cache=BrokenCache(tmp_path / "c2"), sdk_client=ScriptSDK(), spend_log=None)
    assert rec.create(T1, {"max_tokens": 5, "messages": []}).text() == "ok" and rec.metering_errors == 1


def test_fault_injector_scripts_rates_and_model_filter():
    f = FaultyClient(PostingModel(), {"script": ["throttle", None, "server_error"], "only_models": [T2]})
    body = {"messages": [{"role": "user", "content": "job-1"}]}
    f.create(T1, body)
    with pytest.raises(LLMUnavailable) as e:
        f.create(T2, body)
    assert e.value.kind == "throttle" and e.value.status == 429
    f.create(T2, body)
    with pytest.raises(LLMUnavailable, match="HTTP 500"):
        f.create(T2, body)
    with pytest.raises(LLMBadRequest):
        FaultyClient(PostingModel(), {"access_denied": 1.0}).create(T1, body)
    assert f.stats()["injected"] == {"throttle": 1, "server_error": 1}
    with pytest.raises(ValueError, match="unknown fault"):
        FaultyClient(PostingModel(), {"thorttle": 0.1})
    bad = FaultyClient(PostingModel(), {"malformed": 1.0}).create(T1, body)
    assert "truncated" in bad.content[0]["text"]


def drive_as_jobs(engine, item, policy):
    state = engine.start(item, policy)
    while state.pending is not None:
        doc = json.loads(json.dumps(state_to_dict(state)))
        worker_state = state_from_dict(doc)
        try:
            run = engine.run_call(worker_state.pending, item, policy, worker_state)
        except LLMUnavailable as exc:
            state = engine.advance(state_from_dict(doc), item, policy, None, exc)
            continue
        run = run_from_dict(json.loads(json.dumps(run_to_dict(run))))
        state = state_from_dict(doc)
        state.clock = Clock.restore(worker_state.clock.snapshot())
        state = engine.advance(state, item, policy, run, None)
    return state.result


@pytest.mark.parametrize("kind", ["allowed", "violating", "escalate"])
@pytest.mark.parametrize("faults", [{}, {"server_error": 1.0, "only_models": [T1]}, {"server_error": 1.0, "only_models": [T2]}])
def test_the_step_machine_labels_as_the_in_process_driver(kind, faults):
    policy = test_v1()
    item = posting(7, kind)
    ref = build_test_cascade(client=FaultyClient(PostingModel(), faults)).label(item, policy)
    got = drive_as_jobs(build_test_cascade(client=FaultyClient(PostingModel(), faults)), item, policy)
    for field in ("label", "decided_by", "route", "policy_sections", "errors", "cost_usd", "input_tokens", "output_tokens"):
        assert getattr(got, field) == getattr(ref, field), field
    assert [s.step for s in got.route_steps] == [s.step for s in ref.route_steps]


def test_both_tiers_down_raises_in_both_drivers():
    policy = test_v1()
    faults = {"server_error": 1.0}
    with pytest.raises(LLMUnavailable):
        build_test_cascade(client=FaultyClient(PostingModel(), faults)).label(posting(1, "allowed"), policy)
    with pytest.raises(LLMUnavailable):
        drive_as_jobs(build_test_cascade(client=FaultyClient(PostingModel(), faults)), posting(1, "allowed"), policy)


@pytest.mark.parametrize(
    ("argv", "process"),
    [
        (["orchestrator"], "orchestrator"),
        (["model-worker", "--tier", "tier1"], "model worker tier1"),
        (["model-worker", "--tier", "tier2"], "model worker tier2"),
        (["relay", "--kafka"], "relay"),
        (["kafka-topics", "--apply"], "topic init"),
    ],
)
def test_the_job_system_entry_points_run_the_startup_check(tmp_path, monkeypatch, argv, process):
    from labeler.app import cli

    monkeypatch.setenv("LABELER_DATABASE_URL", pg_support.database_for(tmp_path / "labeler.db"))
    monkeypatch.setenv("LABELER_TRANSPORT", "kafka")
    monkeypatch.setenv("LABELER_KAFKA_BOOTSTRAP", "127.0.0.1:1")
    monkeypatch.setenv("LABELER_AUTH", "off")
    monkeypatch.setenv("LABELER_LLM_MODE", "live")
    monkeypatch.delenv("LABELER_ENV", raising=False)
    with pytest.raises(SystemExit, match=f"^{process} refuses to start .*LABELER_AUTH=off"):
        cli.main(argv)
