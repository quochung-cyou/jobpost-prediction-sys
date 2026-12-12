from __future__ import annotations

import argparse
import json
import logging
import secrets
import socket
import sys
import time
import urllib.request
from pathlib import Path

from labeler.app.settings import Settings


def _setup_logging(level: str) -> None:
    logging.basicConfig(level=getattr(logging, level.upper(), logging.INFO), format="%(asctime)s %(levelname)s %(name)s: %(message)s")


def _db(settings: Settings, process: str = "command"):
    from labeler.app.db import Database, PendingMigrations, ensure_schema

    db = Database(settings.database_url)
    try:
        ensure_schema(db, process)
    except PendingMigrations as exc:
        sys.exit(str(exc))
    return db


def cmd_serve(args, settings: Settings) -> None:
    import uvicorn

    from labeler.app.api import create_app
    from labeler.app.settings import UnsafeConfig, check_startup

    try:
        check_startup(settings, "API")
    except UnsafeConfig as exc:
        sys.exit(str(exc))
    db = _db(settings, "API")
    if args.seed:
        from labeler.app.seed import seed

        print(json.dumps(seed(db, settings.seed_runs, settings.seed_publish, dry_runs=settings.seed_dry_run, settings=settings), indent=2))
    app = create_app(settings, db, with_worker=args.with_worker)
    uvicorn.run(app, host=args.host, port=args.port, log_level=args.log_level, proxy_headers=True)


def cmd_worker(args, settings: Settings) -> None:
    from labeler.app.settings import UnsafeConfig, check_startup
    from labeler.app.worker import EngineUnavailable, Worker

    try:
        check_startup(settings, "worker")
    except UnsafeConfig as exc:
        sys.exit(str(exc))
    db = _db(settings, "worker")
    worker = Worker(settings, db, threads=args.threads)
    if args.once:
        from labeler.app import relabel

        try:
            print(f"processed {relabel.run_until_idle(worker)} jobs")
        except EngineUnavailable as exc:
            sys.exit(f"engine {settings.engine} failed to load: {exc}")
        return
    worker.run_forever()


def cmd_seed(args, settings: Settings) -> None:
    from labeler import POLICIES_DIR
    from labeler.app.seed import seed

    runs = tuple(args.run) or settings.seed_runs
    publish = tuple(args.publish) or settings.seed_publish
    dry_runs = tuple(args.dry_run) or settings.seed_dry_run
    print(json.dumps(seed(_db(settings), runs, publish, policies_dir=args.policies_dir or POLICIES_DIR, dry_runs=dry_runs, settings=settings),
                     indent=2))


def _operator(args):
    from labeler.app.auth import ACTOR_RE
    from labeler.app.settings import Principal

    if not args.actor or not ACTOR_RE.fullmatch(args.actor):
        sys.exit("--as NAME is required (letters, digits, . _ -): the publish, dry run or re-label records who acts")
    return Principal(args.actor, "policy_admin", roles=("policy_admin",))


def _governed(fn) -> None:
    from labeler.app.governance import GovernanceError
    from labeler.app.relabel import RelabelStateError

    try:
        print(json.dumps(fn(), indent=2, default=str))
    except GovernanceError as exc:
        print(json.dumps({"status": exc.status_code} | exc.body(), indent=2, default=str))
        sys.exit(1)
    except RelabelStateError as exc:
        sys.exit(str(exc))


def _cli_spec(args) -> dict | None:
    return None if args.no_relabel else {"since_days": args.since_days, "scope": args.scope, "force": args.force}


def cmd_publish(args, settings: Settings) -> None:
    from labeler.app import governance
    from labeler.app.worker import build_queue

    db = _db(settings)
    who = _operator(args)
    _governed(lambda: governance.publish(db, build_queue(settings, db), args.version, who, _cli_spec(args), gov=settings.governance,
                                         dry_run_id=args.dry_run_id))


def cmd_gate(args, settings: Settings) -> None:
    from labeler.app import governance

    db = _db(settings)
    _governed(lambda: governance.gate(db.conn(), args.version, _cli_spec(args)))


def cmd_dry_run(args, settings: Settings) -> None:
    from labeler.app import dryrun
    from labeler.app.policy_store import POLICY_LOCK, PolicyStore
    from labeler.app.worker import build_queue

    db = _db(settings)
    who = _operator(args)
    queue = build_queue(settings, db)
    spec = {"since_days": args.since_days, "scope": args.scope} if args.sample == "relabel" else None
    planned = None
    if args.sample == "relabel":
        planned = dryrun.plan(db.conn(), policy_row=PolicyStore(db.conn()).row(args.version), sample=args.sample, limit=args.limit,
                              baseline=args.baseline, relabel_spec=spec)
    try:
        with db.write(lock=POLICY_LOCK) as c:
            store = PolicyStore(c)
            base = store.active_row()
            if base is None:
                sys.exit("no published policy to compare against")
            row = store.row(args.version)
            run_id = dryrun.create(c, queue, policy_row=row, baseline_row=base, sample=args.sample, limit=args.limit,
                                   baseline=args.baseline, actor=who.name, relabel_spec=spec, planned=planned)
    except dryrun.DryRunError as exc:
        sys.exit(str(exc))
    if args.wait:
        from labeler.app.worker import Worker

        worker = Worker(settings, db, threads=1)
        conn = db.conn()
        while conn.execute("SELECT status FROM dry_runs WHERE id = ?", (run_id,)).fetchone()["status"] == "running":
            if worker.run_until_idle(max_jobs=50) == 0:
                time.sleep(0.5)
    out = dryrun.status(db.conn(), run_id)
    print(json.dumps({k: out[k] for k in ("dry_run_id", "policy_version", "sample", "status", "total", "done", "failed", "population",
                                          "relabel_spec", "item_errors", "comparison")}, indent=2))


def cmd_relabel(args, settings: Settings) -> None:
    from labeler.app import governance
    from labeler.app.worker import build_queue

    db = _db(settings)
    who = _operator(args)
    spec = {"since_days": args.since_days, "scope": args.scope, "force": args.force}
    _governed(lambda: governance.manual_relabel(db, build_queue(settings, db), who, spec, gov=settings.governance))


def cmd_relabel_control(args, settings: Settings) -> None:
    from labeler.app import governance, relabel
    from labeler.app.policy_store import POLICY_LOCK
    from labeler.app.worker import build_queue

    db = _db(settings)
    who = _operator(args)
    queue = build_queue(settings, db)
    if args.action == "resume":
        def run():
            with db.write(lock=POLICY_LOCK) as c:
                out = relabel.resume(c, queue, args.relabel_id, who.name)
            return out
        _governed(run)
    else:
        _governed(lambda: governance.abort(db, queue, args.relabel_id, who))


def _check_startup(settings: Settings, process: str) -> None:
    from labeler.app.settings import UnsafeConfig, check_startup

    try:
        check_startup(settings, process)
    except UnsafeConfig as exc:
        sys.exit(str(exc))


def _kafka(settings: Settings, process: str):
    from labeler.app.jobs.runner import build_bus, ensure_topics

    _check_startup(settings, process)
    if not settings.jobs.kafka:
        sys.exit("this command runs with LABELER_TRANSPORT=kafka (and LABELER_KAFKA_BOOTSTRAP)")
    try:
        bus = build_bus(settings)
        ensure_topics(bus, settings, wait_s=settings.jobs.topics_wait_s)
    except RuntimeError as exc:
        sys.exit(str(exc))
    return bus


def cmd_kafka_topics(args, settings: Settings) -> None:
    from labeler.app.jobs.runner import build_bus, specs_for
    from labeler.app.jobs.topics import apply, plan

    _check_startup(settings, "topic init")
    try:
        bus = build_bus(settings)
    except RuntimeError as exc:
        sys.exit(str(exc))
    specs = specs_for(settings)
    deadline = time.monotonic() + args.wait
    while True:
        try:
            actions = apply(bus.admin(), specs) if args.apply else plan(bus.admin(), specs)
            break
        except Exception as exc:  # noqa: BLE001
            if time.monotonic() >= deadline:
                sys.exit(f"Kafka at {settings.jobs.bootstrap} not usable: {exc}")
            time.sleep(2.0)
    changed = [a for a in actions if a["action"] != "none"]
    print(json.dumps({"applied": args.apply, "topics": len(actions), "changes": changed}, indent=2))


def cmd_orchestrator(args, settings: Settings) -> None:
    from labeler.app.jobs.runner import make_orchestrator, run_until_signal

    bus = _kafka(settings, "orchestrator")
    run_until_signal(make_orchestrator(settings, _db(settings, "orchestrator"), bus).run, name="orchestrator")


def cmd_model_worker(args, settings: Settings) -> None:
    from labeler.app.jobs.runner import make_model_worker, run_until_signal

    bus = _kafka(settings, f"model worker {args.tier}")
    run_until_signal(make_model_worker(settings, _db(settings, f"model-worker {args.tier}"), bus, args.tier).run, name=f"model-worker {args.tier}")


def cmd_relay(args, settings: Settings) -> None:
    import signal
    import threading

    from labeler.app.relay import DeliveryError, Relay, build_sink

    if args.kafka:
        from labeler.app.jobs.runner import RelayService, run_until_signal

        bus = _kafka(settings, "relay")
        run_until_signal(RelayService(settings, _db(settings, "relay"), bus, events=not args.no_events).run, name="relay")
        return
    if not args.sink:
        sys.exit("relay needs --sink (jsonl:PATH, kafka:TOPIC) or --kafka")
    bus = None
    if args.sink.startswith("kafka:"):
        bus = _kafka(settings, "relay")
    try:
        sink = build_sink(args.sink, bus=bus)
    except ValueError as exc:
        sys.exit(str(exc))
    types = [t.strip() for t in (args.types or "").split(",") if t.strip()]
    relay = Relay(_db(settings, "relay"), sink, name=args.name, types=types, batch_size=args.batch,
                  max_attempts=args.max_attempts, backoff_base=args.backoff_base, backoff_max=args.backoff_max)
    if args.once:
        try:
            n = relay.drain()
        except DeliveryError as exc:
            sys.exit(f"relay {relay.name}: delivery failed after {args.max_attempts} attempts at cursor {relay.cursor()}: {exc}")
        print(json.dumps({"sink": relay.name, "delivered": n, "cursor": relay.cursor()}))
        return
    stop = threading.Event()
    for sig in (signal.SIGTERM, signal.SIGINT):
        signal.signal(sig, lambda *_: stop.set())
    relay.run_forever(stop, poll_seconds=args.poll_seconds)


def cmd_drift(args, settings: Settings) -> None:
    from labeler.app import drift

    out = drift.drift(_db(settings).conn(), window_days=args.window_days, baseline_days=args.baseline_days, source=args.source)
    print(json.dumps(out, indent=2))


def cmd_warehouse_check(args, settings: Settings) -> None:
    from labeler.app.warehouse import ClickHouse, wait_reconciled

    out = wait_reconciled(_db(settings, "warehouse-check"), ClickHouse(args.url), args.wait, args.database)
    print(json.dumps(out, indent=2))
    sys.exit(0 if out["ok"] else 1)


def cmd_healthcheck(args, settings: Settings) -> None:
    if args.worker:
        from labeler.app.db import Database

        c = Database(settings.database_url).conn()
        row = c.execute(
            "SELECT worker_id, last_seen, engine_status, engine_error FROM workers WHERE host = ? ORDER BY last_seen DESC LIMIT 1",
            (socket.gethostname(),),
        ).fetchone()
        age = time.time() - row["last_seen"] if row else None
        if age is None or age > args.max_age:
            sys.exit(f"unhealthy: last worker heartbeat {age if age is None else round(age, 1)} s ago")
        if row["engine_status"] == "error":
            sys.exit(f"unhealthy: engine failed to load: {row['engine_error']}")
        print(f"ok: heartbeat {age:.1f} s ago, engine {row['engine_status']}")
        return
    try:
        with urllib.request.urlopen(f"{args.url.rstrip('/')}/healthz", timeout=5) as r:
            body = json.loads(r.read())
    except OSError as exc:
        sys.exit(f"unhealthy: {exc}")
    if body.get("status") not in ("ok", "degraded"):
        sys.exit(f"unhealthy: {body}")
    print(body["status"] + (f" ({body['reason']})" if body.get("reason") else ""))


def main(argv: list[str] | None = None) -> None:
    ap = argparse.ArgumentParser(prog="labeler app")
    ap.add_argument("--log-level", default="info")
    sub = ap.add_subparsers(dest="cmd", required=True)

    s = sub.add_parser("serve", help="HTTP API + UI")
    s.add_argument("--host", default="127.0.0.1")
    s.add_argument("--port", type=int, default=8000)
    s.add_argument("--with-worker", action="store_true", help="also run worker threads in this process")
    s.add_argument("--seed", action="store_true", help="seed policies (and LABELER_SEED_RUNS) before serving")
    s.add_argument("--log-level", default="info")

    w = sub.add_parser("worker", help="queue consumers")
    w.add_argument("--threads", type=int)
    w.add_argument("--once", action="store_true", help="process until the queue is empty, then exit")

    mg = sub.add_parser("migrate", help="apply database migrations (the deploy step; services refuse to start with pending ones)")
    mg.add_argument("--status", action="store_true", help="list pending migrations; exit 1 if there are any")
    mg.add_argument("--to", help="apply pending migrations up to this one only, e.g. 0002")

    sd = sub.add_parser("seed", help="policies from policies/*.yaml, labels from evaluation runs")
    sd.add_argument("--run", action="append", default=[], help="run directory, e.g. runs/dev_val/<name> (repeatable)")
    sd.add_argument("--publish", action="append", default=[], help="bootstrap: publish this version on an empty database")
    sd.add_argument("--dry-run", action="append", default=[], help="start the publish dry run of this version (sample relabel)")
    sd.add_argument("--policies-dir", type=Path, help="directory of policy YAML files (default policies/)")

    def relabel_args(p: argparse.ArgumentParser) -> None:
        p.add_argument("--since-days", type=float, default=30.0)
        p.add_argument("--scope", choices=("affected", "all"), default="affected")
        p.add_argument("--force", action="store_true", help="re-run even if labeled by the same engine and policy")
        p.add_argument("--no-relabel", action="store_true")
        p.add_argument("--as", "--actor", dest="actor", help="the policy admin acting")

    pb = sub.add_parser("publish", help="publish a version after a clean dry run of its content and start the re-label (governance.py)")
    pb.add_argument("version")
    relabel_args(pb)
    pb.add_argument("--dry-run-id", type=int, help="the dry run to rest on (default: the newest clean one)")

    gt = sub.add_parser("gate", help="what publishing a version needs now and what is missing (JSON)")
    gt.add_argument("version")
    relabel_args(gt)

    dy = sub.add_parser("dry-run", help="dry run of a version against the published one")
    dy.add_argument("version")
    dy.add_argument("--sample", choices=("relabel", "recent", "dev_val"), default="relabel")
    dy.add_argument("--limit", type=int, default=200)
    dy.add_argument("--baseline", choices=("rerun", "stored"), default="rerun")
    dy.add_argument("--since-days", type=float, default=30.0, help="sample=relabel: the window")
    dy.add_argument("--scope", choices=("affected", "all"), default="affected", help="sample=relabel: the scope")
    dy.add_argument("--wait", action="store_true", help="process the queue here until the run finishes")
    dy.add_argument("--as", "--actor", dest="actor")

    r = sub.add_parser("relabel", help="re-label the window under the published policy")
    r.add_argument("--since-days", type=float, default=30.0)
    r.add_argument("--scope", choices=("affected", "all"), default="affected")
    r.add_argument("--force", action="store_true", help="re-run even if labeled by the same engine and policy")
    r.add_argument("--as", "--actor", dest="actor")

    for action in ("resume", "abort"):
        rc = sub.add_parser(f"relabel-{action}", help=f"{action} a paused or unfinished policy re-label")
        rc.add_argument("relabel_id", type=int)
        rc.add_argument("--as", "--actor", dest="actor")
        rc.set_defaults(action=action)

    kt = sub.add_parser("kafka-topics", help="provision the Kafka topics of config/kafka_topics.yaml")
    kt.add_argument("--apply", action="store_true", help="create missing topics, raise partition counts, set configs")
    kt.add_argument("--wait", type=float, default=0.0, help="seconds to wait for the broker")

    sub.add_parser("orchestrator", help="Kafka transport: label runs (sagas), sweeper, reconciler")
    mw = sub.add_parser("model-worker", help="Kafka transport: model calls of one tier")
    mw.add_argument("--tier", required=True, choices=("tier1", "tier2"))

    from labeler.app import events as _events

    rl = sub.add_parser("relay", help="push outbox events to a sink; --kafka: the Kafka transport's relay")
    rl.add_argument("--kafka", action="store_true", help="commands outbox -> Kafka, delay topics, DLQ ingest, events -> Kafka")
    rl.add_argument("--no-events", action="store_true", help="with --kafka: leave the label events to a separate relay")
    rl.add_argument("--sink", help="jsonl:PATH or kafka:TOPIC")
    rl.add_argument("--name", help="cursor name (default: derived from the sink)")
    rl.add_argument("--types", help=f"comma-separated subset of {', '.join(_events.TYPES)}")
    rl.add_argument("--batch", type=int, default=100)
    rl.add_argument("--max-attempts", type=int, default=5, help="tries per batch before pausing")
    rl.add_argument("--backoff-base", type=float, default=1.0, help="seconds; doubles per failed try")
    rl.add_argument("--backoff-max", type=float, default=60.0)
    rl.add_argument("--poll-seconds", type=float, default=1.0)
    rl.add_argument("--once", action="store_true", help="deliver until caught up, then exit")

    dr = sub.add_parser("drift", help="recent window against a baseline window, from stored labels")
    dr.add_argument("--window-days", type=float, default=1.0)
    dr.add_argument("--baseline-days", type=float, default=28.0)
    dr.add_argument("--source", help="one intake source (postings.source: api, ats, text_only, seed, split)")

    hc = sub.add_parser("healthcheck", help="container healthcheck")
    hc.add_argument("--url", default="http://127.0.0.1:8000")
    hc.add_argument("--worker", action="store_true")
    hc.add_argument("--max-age", type=float, default=30.0)

    sub.add_parser("gen-token", help="print a random secret for .env (LABELER_WEBHOOK_SECRET, LABELER_BOUNDARY_KEY)")

    wc = sub.add_parser("warehouse-check", help="compare the analytics warehouse with the operational database (app/warehouse.py)")
    wc.add_argument("--url", help="ClickHouse HTTP URL (default LABELER_CLICKHOUSE_URL or http://clickhouse:8123)")
    wc.add_argument("--database", default="warehouse")
    wc.add_argument("--wait", type=float, default=0.0, help="poll up to this many seconds until both agree")


    args = ap.parse_args(argv)
    _setup_logging(args.log_level)
    if args.cmd == "gen-token":
        print(secrets.token_urlsafe(32))
        return
    settings = Settings.from_env()
    if args.cmd == "migrate":
        from labeler.app.db import Database

        db = Database(settings.database_url)
        if args.status:
            pending = db.pending()
            print(f"pending: {pending or 'none'}")
            sys.exit(1 if pending else 0)
        t0 = time.perf_counter()
        applied = db.migrate(to=args.to)
        print(f"applied: {applied or 'nothing (up to date)'} in {time.perf_counter() - t0:.2f} s")
        return
    {
        "serve": cmd_serve,
        "worker": cmd_worker,
        "seed": cmd_seed,
        "publish": cmd_publish,
        "relabel": cmd_relabel,
        "gate": cmd_gate,
        "dry-run": cmd_dry_run,
        "relabel-resume": cmd_relabel_control,
        "relabel-abort": cmd_relabel_control,
        "kafka-topics": cmd_kafka_topics,
        "orchestrator": cmd_orchestrator,
        "model-worker": cmd_model_worker,
        "relay": cmd_relay,
        "drift": cmd_drift,
        "healthcheck": cmd_healthcheck,
        "warehouse-check": cmd_warehouse_check,
    }[args.cmd](args, settings)


if __name__ == "__main__":
    main()
