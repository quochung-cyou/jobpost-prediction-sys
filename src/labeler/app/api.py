from __future__ import annotations

import asyncio
import json
import logging
import time
import uuid
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any, Literal

from fastapi import Depends, FastAPI, HTTPException, Query, Request
from fastapi.concurrency import run_in_threadpool
from fastapi.encoders import jsonable_encoder
from fastapi.exceptions import RequestValidationError
from fastapi.responses import HTMLResponse, JSONResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field, ValidationError
from starlette.exceptions import HTTPException as StarletteHTTPException

from labeler.app import (
    analyst_api,
    drift,
    dryrun,
    governance,
    marketplace,
    relabel,
)
from labeler.app.auth import TokenVerifier, require
from labeler.app.db import Database, ensure_schema
from labeler.app.policy_store import POLICY_LOCK, PolicyError, PolicyNotFound, PolicyStore, policy_from_row
from labeler.app.queue import NewJob
from labeler.app.repositories import (
    BatchRepo,
    LabelRepo,
    PostingRepo,
    ReviewRepo,
    content_hash,
    label_dict,
    stats,
)
from labeler.app.settings import Principal, Settings, check_startup
from labeler.app.worker import build_queue
from labeler.policy import diff
from labeler.schemas import TEXT_FIELDS, Posting
from labeler.sources import DEFAULT_SOURCE, UnknownSource, apply_contract

log = logging.getLogger("labeler.api")
HEALTH = {
    "ok": ("ok", None),
    "loading": ("degraded", "engine_loading"),
    "error": ("degraded", "engine_error"),
    "no_worker": ("degraded", "no_worker"),
}
UI_DIR = Path(__file__).resolve().parents[1] / "ui" / "static"
Lane = Literal["live", "backfill"]


class SubmitPosting(Posting):
    priority: Lane = "live"
    wait_seconds: float = Field(0.0, ge=0.0, le=30.0)
    source: str | None = Field(None, max_length=64)


class BatchBody(BaseModel):
    postings: list[Any]
    priority: Lane = "live"
    source: str | None = Field(None, max_length=64)


class PolicyCreate(BaseModel):
    parent_version: str | None = None
    version: str | None = None
    yaml: str | None = None
    policy: dict[str, Any] | None = None


class PolicyUpdate(BaseModel):
    yaml: str | None = None
    policy: dict[str, Any] | None = None


class RelabelSpec(BaseModel):
    since_days: float = Field(30.0, gt=0, le=3650)
    scope: Literal["affected", "all"] = "affected"
    force: bool = False


class RelabelWindow(BaseModel):
    since_days: float = Field(30.0, gt=0, le=3650)
    scope: Literal["affected", "all"] = "affected"


class DryRunBody(BaseModel):
    sample: Literal["dev_val", "recent", "relabel"] = "dev_val"
    limit: int = Field(200, ge=1)
    baseline: Literal["rerun", "stored"] = "rerun"
    relabel: RelabelWindow | None = None


class PublishBody(BaseModel):
    relabel: RelabelSpec | None = Field(default_factory=RelabelSpec)
    dry_run_id: int | None = None


class RelabelBody(RelabelSpec):
    policy_version: str | None = None


class SPAStaticFiles(StaticFiles):
    async def get_response(self, path: str, scope):
        try:
            return await super().get_response(path, scope)
        except StarletteHTTPException as exc:
            last = path.rsplit("/", 1)[-1]
            if exc.status_code == 404 and "." not in last and not path.startswith(("v1", "healthz")):
                return await super().get_response("index.html", scope)
            raise


PLACEHOLDER = """<!doctype html><meta charset="utf-8"><title>Labeler API</title>
<body style="font-family:system-ui;margin:3rem;max-width:40rem">
<h1>Labeler API</h1><p>The analyst UI is not built into this checkout (expected in
<code>src/labeler/ui/static/</code>). The API is up: see <a href="/docs">/docs</a> (OpenAPI).</p>
"""


def _posting_error(p: Posting, settings: Settings) -> str | None:
    if not p.job_id.strip():
        return "job_id must not be empty"
    if len(p.job_id) > 128:
        return "job_id longer than 128 characters"
    chars = sum(len(p.text_of(f)) for f in TEXT_FIELDS)
    if chars > settings.max_posting_chars:
        return f"text fields total {chars} characters (max {settings.max_posting_chars})"
    return None


def _short_input(error: dict, limit: int = 1000) -> dict:
    if "input" in error and len(text := json.dumps(error["input"], default=str, ensure_ascii=False)) > limit:
        return error | {"input": f"<{len(text):,} characters, not shown>"}
    return error


def _item_error(exc: ValidationError) -> str:
    return "; ".join(f"{'.'.join(str(x) for x in e['loc']) or 'posting'}: {e['msg']}" for e in exc.errors(include_url=False))


def create_app(settings: Settings | None = None, db: Database | None = None, *, with_worker: bool = False) -> FastAPI:
    settings = settings or Settings.from_env()
    check_startup(settings, "API")
    db = db or Database(settings.database_url)
    ensure_schema(db, "API")
    queue = build_queue(settings, db)

    @asynccontextmanager
    async def lifespan(app: FastAPI):
        worker = None
        if with_worker and settings.jobs.kafka:
            from labeler.app.jobs.runner import Stack

            worker = Stack(settings, db).start()
        elif with_worker:
            from labeler.app.worker import Worker

            worker = Worker(settings, db)
            worker.start()
        try:
            yield
        finally:
            if worker:
                worker.shutdown(timeout=10)

    app = FastAPI(title="Job-posting fraud labeler", version="1", lifespan=lifespan)
    app.state.settings = settings
    app.state.db = db
    app.state.queue = queue
    app.state.verifier = TokenVerifier(settings.oidc)

    @app.exception_handler(PolicyError)
    async def _policy_error(_request: Request, exc: PolicyError):
        return JSONResponse(status_code=exc.status_code, content={"detail": exc.errors, "message": exc.message})

    @app.exception_handler(RequestValidationError)
    async def _validation_error(_request: Request, exc: RequestValidationError):
        return JSONResponse(status_code=422, content={"detail": [_short_input(e) for e in jsonable_encoder(exc.errors())]})

    @app.exception_handler(dryrun.DryRunError)
    async def _dry_run_error(_request: Request, exc: dryrun.DryRunError):
        return JSONResponse(status_code=409, content={"detail": str(exc)})

    @app.exception_handler(governance.GovernanceError)
    async def _governance_error(_request: Request, exc: governance.GovernanceError):
        return JSONResponse(status_code=exc.status_code, content=jsonable_encoder(exc.body()))

    @app.exception_handler(relabel.RelabelStateError)
    async def _relabel_state_error(_request: Request, exc: relabel.RelabelStateError):
        return JSONResponse(status_code=409, content={"detail": {"code": "relabel_state", "message": str(exc)}})

    def _enqueue_posting(c, posting: Posting, lane: str, batch_id: str | None = None, *,
                         source: str | None = None) -> tuple[str, str, str]:
        repo = PostingRepo(c)
        old = repo.get(posting.job_id)
        h = content_hash(posting)
        if old is not None and old["content_hash"] == h:
            if old["status"] in ("failed", "unlabeled"):
                repo.set_status(posting.job_id, "queued")
                queue.enqueue(c, [NewJob(kind="label", job_id=posting.job_id, lane=lane, content_hash=h, batch_id=batch_id)])
                return "retried", "queued", h
            return "unchanged", old["status"], h
        _row, action = repo.upsert(posting, status="queued", source=source or DEFAULT_SOURCE)
        queue.enqueue(c, [NewJob(kind="label", job_id=posting.job_id, lane=lane, content_hash=h, batch_id=batch_id)])
        return action, "queued", h

    def _state(job_id: str, h: str) -> tuple[str, dict | None]:
        c = db.conn()
        row = c.execute(
            "SELECT p.status, p.content_hash, l.result, l.content_hash AS lh FROM postings p "
            "LEFT JOIN labels l ON l.id = p.current_label_id WHERE p.job_id = ?",
            (job_id,),
        ).fetchone()
        if row is None:
            return "queued", None
        if row["result"] and row["lh"] == h and row["status"] == "labeled":
            return "labeled", json.loads(row["result"])
        return row["status"], None

    @app.post("/v1/postings", status_code=202)
    async def submit(body: SubmitPosting, who: Principal = Depends(require("submit"))):
        posting = Posting.model_validate(body.model_dump(exclude={"priority", "wait_seconds", "source"}))
        try:
            posting = apply_contract(posting, body.source)
        except UnknownSource as exc:
            raise HTTPException(422, [{"loc": ["body", "source"], "msg": str(exc), "type": "value_error"}]) from None
        if err := _posting_error(posting, settings):
            raise HTTPException(422, [{"loc": ["body"], "msg": err, "type": "value_error"}])

        def write():
            with db.write() as c:
                lane = body.priority
                action, status, h = _enqueue_posting(c, posting, lane, source=body.source)
            return action, status, h, lane

        action, status, h, lane = await run_in_threadpool(write)
        status, result = await run_in_threadpool(_state, posting.job_id, h)
        deadline = time.monotonic() + body.wait_seconds
        delay = 0.05
        while status not in ("labeled", "failed") and time.monotonic() < deadline:
            await asyncio.sleep(min(delay, max(0.0, deadline - time.monotonic())))
            delay = min(delay * 1.5, 0.25)
            status, result = await run_in_threadpool(_state, posting.job_id, h)
        out = {"job_id": posting.job_id, "status": status, "action": action, "content_hash": h, "lane": lane}
        labeled = status == "labeled" and body.wait_seconds > 0
        if who.role == "marketplace":
            view = marketplace.MarketSubmit.model_validate(out | {"result": marketplace.result_view(result) if labeled else None})
            return JSONResponse(status_code=200 if labeled else 202, content=view.model_dump(mode="json"))
        if labeled:
            return JSONResponse(status_code=200, content=out | {"result": result})
        return JSONResponse(status_code=202, content=out)

    @app.post("/v1/postings:batch", status_code=202)
    def submit_batch(body: BatchBody, who: Principal = Depends(require("submit"))):
        if len(body.postings) > settings.batch_max:
            raise HTTPException(
                422, [{"loc": ["body", "postings"], "msg": f"at most {settings.batch_max} postings per batch", "type": "too_long"}]
            )
        accepted: list[tuple[int, Posting]] = []
        rejected: list[dict] = []
        seen: set[str] = set()
        sources: dict[int, str | None] = {}
        for i, raw in enumerate(body.postings):
            try:
                p = Posting.model_validate(raw)
            except ValidationError as exc:
                rejected.append({"index": i, "error": _item_error(exc)})
                continue
            source = raw.get("source", body.source) if isinstance(raw, dict) else body.source
            try:
                if source is not None and not isinstance(source, str):
                    raise UnknownSource("source must be a string")
                p = apply_contract(p, source)
            except UnknownSource as exc:
                rejected.append({"index": i, "error": f"source: {exc}"})
                continue
            err = _posting_error(p, settings) or (f"duplicate job_id {p.job_id!r} in batch" if p.job_id in seen else None)
            if err:
                rejected.append({"index": i, "error": err})
                continue
            seen.add(p.job_id)
            accepted.append((i, p))
            sources[i] = source
        batch_id = "b-" + uuid.uuid4().hex[:16]
        actions: dict[str, int] = {}
        with db.write() as c:
            lane = body.priority
            items = []
            for i, p in accepted:
                action, _status, h = _enqueue_posting(c, p, lane, batch_id, source=sources[i])
                actions[action] = actions.get(action, 0) + 1
                items.append((i, p.job_id, h))
            rejected.sort(key=lambda r: r["index"])
            BatchRepo(c).create(batch_id, lane, items, len(rejected), who.name)
        out = {
            "batch_id": batch_id,
            "accepted": len(items),
            "rejected": rejected,
            "job_ids": [job_id for _, job_id, _ in items],
            "actions": actions,
            "lane": lane,
        }
        return marketplace.MarketBatch.model_validate(out).model_dump(mode="json") if who.role == "marketplace" else out

    @app.get("/v1/postings/{job_id}")
    def get_posting(job_id: str, who: Principal = Depends(require("read_results"))):
        c = db.conn()
        row = PostingRepo(c).get(job_id)
        if row is None:
            raise HTTPException(404, f"posting {job_id!r} not found")
        labels = LabelRepo(c)
        cur = labels.get(row["current_label_id"]) if row["current_label_id"] else None
        result = label_dict(cur) if cur is not None and cur["content_hash"] == row["content_hash"] else None
        review = ReviewRepo(c).latest_for_label(cur["id"]) if cur is not None else None
        timing = None
        if cur is not None:
            timing = {
                "received_at": row["received_at"],
                "labeled_at": cur["labeled_at"],
                "lane": cur["lane"],
                "queue_wait_ms": cur["queue_wait_ms"],
                "e2e_ms": cur["e2e_ms"],
                "engine_latency_ms": cur["engine_latency_ms"],
            }
        label_state = "labeled" if result is not None else "pending"
        final_label = (review["decision"] if review else cur["label"]) if result is not None else None
        body = {
            "job_id": job_id,
            "posting": PostingRepo.posting(row).model_dump(mode="json"),
            "status": row["status"],
            "result": result,
            "final_label": final_label,
            "label_state": label_state,
            "review": review,
            "reviews": ReviewRepo(c).for_job(job_id),
            "history": labels.history(job_id, row["current_label_id"]),
            "timing": timing,
            "content_hash": row["content_hash"],
            "source": row["source"],
            "split": row["split"],
            "gold": row["gold"] if who.role != "marketplace" else None,
            "received_at": row["received_at"],
            "updated_at": row["updated_at"],
        }
        if who.role == "marketplace":
            return marketplace.posting_view(body)
        return body

    @app.get("/v1/batches/{batch_id}")
    def get_batch(batch_id: str, who: Principal = Depends(require("read_results"))):
        out = BatchRepo(db.conn()).status(batch_id)
        if out is None:
            raise HTTPException(404, f"batch {batch_id!r} not found")
        return marketplace.MarketBatchStatus.model_validate(out).model_dump() if who.role == "marketplace" else out

    def _full(row, who: Principal | None = None) -> dict:
        p = policy_from_row(row)
        return p.model_dump(mode="json") | {
            "rendered": p.render(),
            "yaml": row["yaml"],
            "content_hash": row["content_hash"],
            "updated_at": row["updated_at"],
            "archived_at": row["archived_at"],
        }

    @app.get("/v1/policies")
    def list_policies(_who: Principal = Depends(require("read"))):
        return PolicyStore(db.conn()).list()

    @app.get("/v1/policies/active")
    def active_policy(who: Principal = Depends(require("read"))):
        row = PolicyStore(db.conn()).active_row()
        if row is None:
            raise HTTPException(404, "no published policy")
        return _full(row, who)

    @app.get("/v1/policies/{version}")
    def get_policy(version: str, who: Principal = Depends(require("read"))):
        return _full(PolicyStore(db.conn()).row(version), who)

    @app.post("/v1/policies", status_code=201)
    def create_policy(body: PolicyCreate, who: Principal = Depends(require("policy_write"))):
        with db.write(lock=POLICY_LOCK) as c:
            store = PolicyStore(c)
            parent = body.parent_version or (store.active_row()["version"] if store.active_row() else None)
            row = store.create(parent_version=parent, version=body.version, yaml_text=body.yaml, policy=body.policy, actor=who.name)
        return _full(row)

    @app.put("/v1/policies/{version}")
    def update_policy(version: str, body: PolicyUpdate, who: Principal = Depends(require("policy_write"))):
        with db.write(lock=POLICY_LOCK) as c:
            row = PolicyStore(c).update(version, yaml_text=body.yaml, policy=body.policy, actor=who.name)
        return _full(row)

    @app.post("/v1/policies/{version}/validate")
    def validate_policy(version: str, body: PolicyUpdate, _who: Principal = Depends(require("read"))):
        return PolicyStore(db.conn()).validate(version, yaml_text=body.yaml, policy=body.policy)

    @app.get("/v1/policies/{version}/diff")
    def policy_diff(version: str, against: str | None = None, _who: Principal = Depends(require("read"))):
        store = PolicyStore(db.conn())
        row = store.row(version)
        base = against or row["parent_version"] or (store.active_row() or {"version": None})["version"]
        if base is None:
            raise PolicyNotFound("nothing to diff against: pass ?against=")
        d = diff(store.get(base), policy_from_row(row))
        return d.model_dump() | {"global_change": d.global_change}

    @app.post("/v1/policies/{version}/dry-run", status_code=202)
    def dry_run(version: str, body: DryRunBody | None = None, who: Principal = Depends(require("policy_write"))):
        body = body or DryRunBody()
        cap = settings.dry_run_max
        if body.limit > cap:
            raise HTTPException(422, [{"loc": ["body", "limit"], "msg": f"limit at most {cap}", "type": "too_large"}])
        spec = (body.relabel or RelabelWindow()).model_dump() if body.sample == "relabel" else None
        planned = None
        if body.sample == "relabel":
            planned = dryrun.plan(db.conn(), policy_row=PolicyStore(db.conn()).row(version), sample=body.sample, limit=body.limit,
                                  baseline=body.baseline, relabel_spec=spec)
        with db.write(lock=POLICY_LOCK) as c:
            store = PolicyStore(c)
            row = store.row(version)
            base = store.active_row()
            if base is None:
                raise HTTPException(409, "no published policy to compare against")
            run_id = dryrun.create(c, queue, policy_row=row, baseline_row=base, sample=body.sample, limit=body.limit, baseline=body.baseline,
                                   actor=who.name, relabel_spec=spec, planned=planned)
        return {"dry_run_id": run_id}

    @app.get("/v1/dry-runs")
    def list_dry_runs(policy_version: str | None = None, _who: Principal = Depends(require("read"))):
        c = db.conn()
        sql = 'SELECT id, policy_version, baseline_version, baseline, sample, limit_n AS "limit", total, done, failed, status, created_at, finished_at FROM dry_runs'
        args: tuple = ()
        if policy_version:
            sql += " WHERE policy_version = ?"
            args = (policy_version,)
        return [dict(r) for r in c.execute(sql + " ORDER BY id DESC LIMIT 50", args)]

    @app.get("/v1/dry-runs/{dry_run_id}")
    def get_dry_run(dry_run_id: int, _who: Principal = Depends(require("read"))):
        out = dryrun.status(db.conn(), dry_run_id)
        if out is None:
            raise HTTPException(404, f"dry run {dry_run_id} not found")
        return out

    @app.get("/v1/dry-runs/{dry_run_id}/items/{job_id}")
    def get_dry_run_item(dry_run_id: int, job_id: str, _who: Principal = Depends(require("read"))):
        out = dryrun.item_result(db.conn(), dry_run_id, job_id)
        if out is None:
            raise HTTPException(404, "item not found")
        return out

    gov = settings.governance

    @app.get("/v1/policies/{version}/gate")
    def publish_gate(
        version: str,
        relabel_q: Literal["window", "none"] = Query("window", alias="relabel"),
        since_days: float = Query(30.0, gt=0, le=3650),
        scope: Literal["affected", "all"] = "affected",
        force: bool = False,
        _who: Principal = Depends(require("read")),
    ):
        spec = None if relabel_q == "none" else {"since_days": since_days, "scope": scope, "force": force}
        return governance.gate(db.conn(), version, spec)

    @app.post("/v1/policies/{version}/publish")
    def publish(version: str, body: PublishBody | None = None, who: Principal = Depends(require("policy_write"))):
        body = body if body is not None else PublishBody()
        spec = body.relabel.model_dump() if body.relabel is not None else None
        return governance.publish(db, queue, version, who, spec, gov=gov, dry_run_id=body.dry_run_id)

    @app.post("/v1/relabel", status_code=202)
    def start_relabel(body: RelabelBody, who: Principal = Depends(require("policy_write"))):
        return governance.manual_relabel(db, queue, who, body.model_dump(exclude={"policy_version"}), gov=gov,
                                         policy_version=body.policy_version)

    @app.get("/v1/relabel")
    def list_relabels(_who: Principal = Depends(require("read"))):
        return relabel.list_jobs(db.conn())

    @app.get("/v1/relabel/{relabel_id}")
    def get_relabel(relabel_id: int, _who: Principal = Depends(require("read"))):
        out = relabel.status(db.conn(), relabel_id)
        if out is None:
            raise HTTPException(404, f"relabel job {relabel_id} not found")
        return out

    @app.post("/v1/relabel/{relabel_id}:resume")
    def resume_relabel(relabel_id: int, who: Principal = Depends(require("policy_write"))):
        with db.write(lock=POLICY_LOCK) as c:
            if relabel.status(c, relabel_id) is None:
                raise HTTPException(404, f"relabel job {relabel_id} not found")
            out = relabel.resume(c, queue, relabel_id, who.name)
        return relabel.status(db.conn(), relabel_id) | {"resume": out}

    @app.post("/v1/relabel/{relabel_id}:abort")
    def abort_relabel(relabel_id: int, who: Principal = Depends(require("policy_write"))):
        if relabel.status(db.conn(), relabel_id) is None:
            raise HTTPException(404, f"relabel job {relabel_id} not found")
        out = governance.abort(db, queue, relabel_id, who)
        return out | {"relabel": relabel.status(db.conn(), relabel_id)}

    @app.get("/v1/stats")
    def get_stats(_who: Principal = Depends(require("read"))):
        return stats(db.conn(), queue.depth(), queue.oldest_ready_age("live"))

    @app.get("/v1/drift")
    def get_drift(
        window_days: float = Query(1.0, gt=0, le=90),
        baseline_days: float = Query(28.0, gt=0, le=365),
        source: str | None = Query(None, min_length=1, max_length=64, description="one intake source (postings.source)"),
        _who: Principal = Depends(require("read")),
    ):
        return drift.drift(db.conn(), window_days=window_days, baseline_days=baseline_days, source=source)

    @app.get("/v1/me")
    def me(request: Request, who: Principal = Depends(require("read_results"))):
        out = {"name": who.name, "role": who.role, "kid": who.kid, "auth": settings.auth,
               "expires_at": who.not_after}
        if who.role == "marketplace":
            return marketplace.MarketMe.model_validate(out).model_dump()
        return out | {"roles": list(who.roles)}

    @app.get("/v1/auth/config")
    def auth_config():
        if not settings.auth:
            return {"mode": "off"}
        o = settings.oidc
        return {"mode": "oidc", "authority": o.authority, "client_id": o.ui_client_id, "scope": "openid profile"}

    @app.get("/healthz")
    def healthz():
        h = health_details()
        return JSONResponse(status_code=200 if h["status"] != "down" else 503, content={"status": h["status"], "reason": h["reason"]})

    @app.get("/v1/health")
    def health(request: Request, who: Principal = Depends(require("read"))):
        h = health_details()
        if settings.jobs.kafka and h["ok"]:
            h["jobs"] = jobs_section()
        return JSONResponse(status_code=200 if h["status"] != "down" else 503, content=h)

    def jobs_section() -> dict:
        from labeler.app.jobs import controls

        c = db.conn()
        comps = [{"component": comp["component"], "role": comp["role"], "status": comp["status"], "live": comp["live"],
                  "engine_hash": comp["engine_hash"], "age_s": comp["age_s"]}
                 for comp in controls.components(c) if comp["role"] != "lease"]
        return {
            "transport": settings.jobs.transport,
            "components": comps,
            "outbox_pending": c.execute("SELECT COUNT(*) AS n FROM outbox_commands WHERE published_at IS NULL").fetchone()["n"],
            "dlq_parked": c.execute("SELECT COUNT(*) AS n FROM dlq_entries WHERE status = 'parked'").fetchone()["n"],
        }

    def health_details() -> dict:
        c = db.conn()
        try:
            c.execute("SELECT 1").fetchone()
            db_ok = True
        except Exception:  # noqa: BLE001
            db_ok = False
        depth = queue.depth() if db_ok else {}
        workers = [
            {"worker_id": r["worker_id"], "engine": r["engine"], "engine_status": r["engine_status"], "engine_error": r["engine_error"],
             "engine_attempts": r["engine_attempts"], "threads": r["threads"], "in_flight": r["in_flight"],
             "last_seen_s": round(time.time() - r["last_seen"], 1)}
            for r in c.execute("SELECT * FROM workers WHERE last_seen >= ? ORDER BY last_seen DESC", (time.time() - 30,))
        ] if db_ok else []
        statuses = [w["engine_status"] for w in workers]
        engine_status = next((s for s in ("ok", "loading", "error") if s in statuses), "no_worker")
        engine_error = next((w["engine_error"] for w in workers if w["engine_status"] == "error"), None) if engine_status == "error" else None
        active = PolicyStore(c).active_row() if db_ok else None
        status, reason = ("down", "db_unavailable") if not db_ok else HEALTH[engine_status]
        return {
            "status": status,
            "reason": reason,
            "ok": db_ok,
            "db": "ok" if db_ok else "error",
            "queue_depth": sum(v["queued"] + v["leased"] for v in depth.values()) if depth else None,
            "engine": settings.engine_label(),
            "engine_status": engine_status if db_ok else None,
            "engine_error": engine_error,
            "workers": workers,
            "active_policy": active["version"] if active else None,
        }

    analyst_api.install(app, settings, db)

    if UI_DIR.is_dir() and (UI_DIR / "index.html").exists():
        app.mount("/", SPAStaticFiles(directory=UI_DIR, html=True), name="ui")
    else:
        @app.get("/", include_in_schema=False)
        def placeholder():
            return HTMLResponse(PLACEHOLDER)

    return app


