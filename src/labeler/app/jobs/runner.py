from __future__ import annotations

import inspect
import logging
import signal
import threading
import time
from collections.abc import Callable
from typing import Any

from labeler.app.db import Database
from labeler.app.jobs.bus import Bus, InProcessBus
from labeler.app.jobs.model_worker import ModelWorker, RoutedClient, breaker_board, limiters_for
from labeler.app.jobs.orchestrator import Orchestrator
from labeler.app.jobs.relays import CommandRelay, DelayForwarder, DlqIngester
from labeler.app.jobs.topics import TIERS, TopicNames, load_specs, plan
from labeler.app.jobs.variants import EngineVariants
from labeler.app.settings import Settings

log = logging.getLogger("labeler.jobs.runner")
_MEMORY_BUS: InProcessBus | None = None
_MEMORY_LOCK = threading.Lock()


class NoCallClient:
    mode = "none"

    def create(self, model_key: str, *_args: Any, **_kwargs: Any):
        raise RuntimeError(f"the orchestrator tried to call {model_key} directly; model calls run as jobs on the model workers")


def memory_bus() -> InProcessBus:
    global _MEMORY_BUS
    with _MEMORY_LOCK:
        if _MEMORY_BUS is None:
            _MEMORY_BUS = InProcessBus()
        return _MEMORY_BUS


def build_bus(settings: Settings) -> Bus:
    jobs = settings.jobs
    if not jobs.bootstrap:
        raise RuntimeError("LABELER_TRANSPORT=kafka needs LABELER_KAFKA_BOOTSTRAP (host:port, or 'memory' for one process)")
    if jobs.bootstrap == "memory":
        return memory_bus()
    from labeler.app.jobs.kafka_bus import KafkaBus

    return KafkaBus(jobs.bootstrap, client_id=f"{jobs.topic_prefix}", max_message_bytes=max(1_048_588, jobs.message_max_bytes + 4096),
                    session_timeout_ms=jobs.session_timeout_ms)


def specs_for(settings: Settings):
    j = settings.jobs
    return load_specs(j.topic_prefix, replication_factor=j.replication_factor or None, min_insync_replicas=j.min_insync_replicas or None,
                      partitions=j.partitions or None)


def ensure_topics(bus: Bus, settings: Settings, *, wait_s: float = 0.0) -> None:
    specs = specs_for(settings)
    if isinstance(bus, InProcessBus):
        for s in specs:
            bus.ensure_topic(s.name, s.partitions)
        return
    deadline = time.monotonic() + wait_s
    while True:
        try:
            missing = [a["topic"] for a in plan(bus.admin(), specs) if a["action"] == "create"]
        except Exception as exc:  # noqa: BLE001
            missing = [f"(cluster unreachable: {exc})"]
        if not missing:
            return
        if time.monotonic() >= deadline:
            raise RuntimeError(f"Kafka topics missing: {missing}; run `labeler app kafka-topics --apply`")
        time.sleep(2.0)


def _with_client(factory_spec: str, kwargs: dict[str, Any], client: Any) -> dict[str, Any]:
    import importlib

    module, _, attr = factory_spec.partition(":")
    factory = getattr(importlib.import_module(module), attr)
    try:
        accepts = "client" in inspect.signature(factory).parameters
    except (TypeError, ValueError):
        accepts = False
    return kwargs | {"client": client} if accepts and client is not None else kwargs


def load_engine(settings: Settings, db: Database, client: Any = None, extra: dict[str, Any] | None = None) -> tuple[Any, str]:
    from labeler.app.repositories import LabelRepo
    from labeler.app.worker import check_boundary_key
    from labeler.engine import load_engine as _load

    check_boundary_key(settings.engine)
    kwargs = dict(settings.engine_kwargs) | dict(extra or {})
    engine = _load(settings.engine, **_with_client(settings.engine, kwargs, client))
    with db.write() as c:
        h = LabelRepo(c).ensure_engine(engine.describe(), settings.engine, deployed=not extra)
    return engine, h


def engine_variants(settings: Settings, db: Database, client: Any, base: Any, base_hash: str,
                    on_build: Callable[[Any], None] | None = None) -> EngineVariants:
    def build(kwargs: dict[str, Any]) -> tuple[Any, str]:
        engine, h = load_engine(settings, db, client, kwargs)
        if on_build is not None:
            on_build(engine)
        return engine, h

    return EngineVariants(base, base_hash, build)


def model_client() -> Any:
    from labeler.llm.client import LLMClient
    from labeler.llm.faults import from_env

    return from_env(LLMClient(breaker=False, retries=0))


def make_orchestrator(settings: Settings, db: Database, bus: Bus, **kw: Any) -> Orchestrator:
    from labeler.app.jobs.transport import producer_info
    from labeler.app.worker import build_queue

    if not settings.jobs.kafka:
        raise RuntimeError("the orchestrator runs on LABELER_TRANSPORT=kafka only")
    client = NoCallClient()
    engine, h = load_engine(settings, db, client)
    queue = build_queue(settings, db)
    queue.producer = producer_info("orchestrator", h)
    return Orchestrator(settings, db, bus, engine, h, queue, variants=engine_variants(settings, db, client, engine, h), **kw)


def make_model_worker(settings: Settings, db: Database, bus: Bus, tier: str, *, inner: Any = None, **kw: Any) -> ModelWorker:
    if tier not in TIERS:
        raise ValueError(f"tier must be one of {TIERS}")
    routed = RoutedClient(inner if inner is not None else model_client(), db, settings, board=breaker_board(settings), limiters={})
    engine, h = load_engine(settings, db, routed)
    routed.limiters = limiters_for(engine, settings, tier)

    def add_limiters(variant: Any) -> None:
        routed.limiters = limiters_for(variant, settings, tier) | routed.limiters

    variants = engine_variants(settings, db, routed, engine, h, on_build=add_limiters)
    return ModelWorker(settings, db, bus, tier, engine, h, client=routed, variants=variants, **kw)


class RelayService:
    def __init__(self, settings: Settings, db: Database, bus: Bus, *, events: bool = True, worker_id: str | None = None):
        import os
        import socket
        import uuid

        from labeler.app.jobs.controls import StatusWriter
        from labeler.app.relay import KafkaSink, Relay

        names = TopicNames(settings.jobs.topic_prefix)
        self.jobs = settings.jobs
        self.worker_id = worker_id or f"relay-{socket.gethostname()}-{os.getpid()}-{uuid.uuid4().hex[:4]}"
        self.commands = CommandRelay(db, bus, owner=self.worker_id)
        self.forwarder = DelayForwarder(bus, names, max_bytes=settings.jobs.message_max_bytes)
        self.dlq = DlqIngester(db, bus, names)
        self.events = Relay(db, KafkaSink(bus, names.label_events, max_bytes=settings.jobs.message_max_bytes)) if events else None
        self.status_writer = StatusWriter(db, self.worker_id, "relay", "relay")

    def run(self, stop: threading.Event) -> None:
        threads = [
            threading.Thread(target=self.commands.run, args=(stop,), name="command-relay", daemon=True),
            threading.Thread(target=self.forwarder.loop.run, args=(stop, 5.0), name="delay-forwarder", daemon=True),
            threading.Thread(target=self.dlq.loop.run, args=(stop, 5.0), name="dlq-ingester", daemon=True),
        ]
        if self.events is not None:
            threads.append(threading.Thread(target=self.events.run_forever, args=(stop, 0.2), name="event-relay", daemon=True))
        for t in threads:
            t.start()
        self.write_status()
        while not stop.wait(self.jobs.status_interval_s):
            self.write_status()
        for t in threads:
            t.join()
        self.status_writer.remove()

    def write_status(self) -> None:
        try:
            self.status_writer.write(engine_hash=None, status="ok", detail=self.status())
        except Exception:
            log.exception("relay status write failed")

    def status(self) -> dict[str, Any]:
        return {"commands": self.commands.status(), "forwarded": self.forwarder.forwarded, "dlq_ingested": self.dlq.ingested,
                "events_parked": self.events.parked if self.events else 0,
                "consumers": {"delay-forwarder": self.forwarder.loop.status(), "dlq-ingester": self.dlq.loop.status()}}


class Stack:
    def __init__(self, settings: Settings, db: Database, bus: Bus | None = None, *, inner: Any = None, events: bool = True,
                 tiers: tuple[str, ...] | None = None):
        self.settings = settings
        self.db = db
        self.bus = bus or build_bus(settings)
        ensure_topics(self.bus, settings)
        self.stop = threading.Event()
        self.relay = RelayService(settings, db, self.bus, events=events)
        self.orchestrator = make_orchestrator(settings, db, self.bus)
        wanted = tiers if tiers is not None else tuple(self.orchestrator.tiers or ("tier1",))
        self.workers = {t: make_model_worker(settings, db, self.bus, t, inner=inner) for t in wanted}
        self.threads: list[threading.Thread] = []

    def start(self) -> Stack:
        roles = [("relay", self.relay.run), ("orchestrator", self.orchestrator.run)]
        roles += [(f"model-worker-{t}", w.run) for t, w in self.workers.items()]
        for name, fn in roles:
            t = threading.Thread(target=fn, args=(self.stop,), name=name, daemon=True)
            t.start()
            self.threads.append(t)
        return self

    def shutdown(self, timeout: float = 90.0) -> None:
        self.stop.set()
        deadline = time.monotonic() + timeout
        for t in self.threads:
            t.join(max(0.0, deadline - time.monotonic()))

    def __enter__(self) -> Stack:  # noqa: PYI034
        return self.start()

    def __exit__(self, *exc: object) -> None:
        self.shutdown()


def run_until_signal(target, *, name: str) -> None:
    stop = threading.Event()

    def _stop(signum, _frame):
        log.info("%s: signal %s, draining", name, signum)
        stop.set()

    signal.signal(signal.SIGTERM, _stop)
    signal.signal(signal.SIGINT, _stop)
    target(stop)
