from __future__ import annotations

from dataclasses import dataclass
from typing import Any

from labeler.app import dryrun, relabel
from labeler.app.db import Connection, Row
from labeler.app.policy_store import policy_from_row
from labeler.app.queue import Job
from labeler.app.repositories import LabelRepo, PostingRepo
from labeler.pipeline import HOLD_DECIDED_BY
from labeler.policy import Policy
from labeler.schemas import LabelResult, Posting


class NoPublishedPolicy(Exception):
    pass


@dataclass
class Context:
    posting_row: Row | None
    posting: Posting | None = None
    policy_row: Row | None = None
    policy: Policy | None = None
    epoch: int = 0
    content_hash: str = ""
    skip: str | None = None

    @property
    def policy_hash(self) -> str:
        return self.policy_row["content_hash"] if self.policy_row is not None else ""


def load(conn: Connection, job: Job) -> Context:
    prow = PostingRepo(conn).get(job.job_id)
    if prow is None:
        return Context(None, skip="missing")
    ctx = Context(prow, PostingRepo.posting(prow), content_hash=prow["content_hash"])
    if job.kind == "label" and job.content_hash and job.content_hash != prow["content_hash"]:
        ctx.skip = "superseded"
        return ctx
    if job.kind == "dry_run":
        return ctx
    if not job.pinned_policy_version:
        raise NoPublishedPolicy("no published policy")
    policy_row = conn.execute("SELECT * FROM policies WHERE version = ?", (job.pinned_policy_version,)).fetchone()
    if policy_row is None:
        raise NoPublishedPolicy(f"pinned policy {job.pinned_policy_version} not found")
    ctx.policy_row = policy_row
    ctx.policy = policy_from_row(policy_row)
    ctx.epoch = int(policy_row["publish_seq"] or 0)
    return ctx


def forced(conn: Connection, job: Job, cache: dict[int, bool] | None = None) -> bool:
    if job.kind != "relabel" or job.ref_id is None:
        return False
    if cache is not None and job.ref_id in cache:
        return cache[job.ref_id]
    r = conn.execute("SELECT force FROM relabel_jobs WHERE id = ?", (job.ref_id,)).fetchone()
    value = bool(r and r["force"])
    if cache is not None:
        cache[job.ref_id] = value
    return value


def reusable(conn: Connection, job: Job, ctx: Context, engine_hash: str, is_forced: bool = False) -> Row | None:
    if is_forced or ctx.policy is None:
        return None
    same = LabelRepo(conn).find_same(job.job_id, ctx.content_hash, ctx.policy.version, engine_hash)
    if same is None or same["decided_by"] == HOLD_DECIDED_BY:
        return None
    return same


def timing(job: Job, done_at: float) -> dict[str, float]:
    return {
        "queue_wait_ms": round((job.claimed_at - job.enqueued_at) * 1000, 2),
        "e2e_ms": round((done_at - job.enqueued_at) * 1000, 2),
    }


def write_reuse(w: Connection, job: Job, ctx: Context, same: Row, engine_hash: str, done_at: float) -> int | None:
    repo = LabelRepo(w)
    reuse_id = same["id"]
    if same["policy_epoch"] < ctx.epoch:
        copy = LabelResult.model_validate_json(same["result"]).model_copy(update={"cost_usd": 0.0, "latency_ms": 0.0})
        reuse_id = repo.insert(
            copy,
            content_hash=ctx.content_hash,
            policy_hash=same["policy_hash"],
            policy_epoch=ctx.epoch,
            engine_hash=engine_hash,
            origin=f"reused:{same['id']}",
            lane=job.lane,
            queue_job_id=job.id,
            **timing(job, done_at),
        )
        if reuse_id is None:
            return None
    repo.promote(job.job_id, reuse_id, ctx.content_hash, ctx.epoch)
    if job.kind == "relabel" and job.ref_id is not None:
        relabel.record_item(w, job.ref_id, job.job_id, "skipped", repo.get(reuse_id))
    return reuse_id


def write_label(
    w: Connection, job: Job, ctx: Context, result: LabelResult, engine_hash: str, done_at: float
) -> int | None:
    repo = LabelRepo(w)
    label_id = repo.insert(
        result,
        content_hash=ctx.content_hash,
        policy_hash=ctx.policy_hash,
        policy_epoch=ctx.epoch,
        engine_hash=engine_hash,
        origin=f"relabel:{job.ref_id}" if job.kind == "relabel" else job.lane,
        lane=job.lane,
        queue_job_id=job.id,
        **timing(job, done_at),
    )
    if label_id is None:
        return None
    repo.promote(job.job_id, label_id, ctx.content_hash, ctx.epoch)
    if job.kind == "relabel" and job.ref_id is not None:
        relabel.record_item(w, job.ref_id, job.job_id, "done", repo.get(label_id))
    return label_id


def record_reused(w: Connection, job: Job, label_id: int, ctx: Context) -> None:
    repo = LabelRepo(w)
    repo.promote(job.job_id, label_id, ctx.content_hash, ctx.epoch)
    if job.kind == "relabel" and job.ref_id is not None:
        relabel.record_item(w, job.ref_id, job.job_id, "skipped", repo.get(label_id))


def write_dry_run(w: Connection, run_id: int, job_id: str, old: LabelResult | None, new: LabelResult | None) -> None:
    dryrun.record_item(w, run_id, job_id, old, new)


def held_postings(conn: Connection, limit: int, *, labeled_before: str | None = None,
                  max_holds: int | None = None) -> list[Row]:
    where, args = ["l.decided_by = ?", "l.content_hash = p.content_hash"], [HOLD_DECIDED_BY]
    if labeled_before is not None:
        where.append("l.labeled_at < ?")
        args.append(labeled_before)
    if max_holds is not None:
        where.append("(SELECT COUNT(*) FROM labels h WHERE h.job_id = p.job_id AND h.content_hash = p.content_hash AND h.decided_by = ?) <= ?")
        args += [HOLD_DECIDED_BY, max_holds]
    return conn.execute(
        "SELECT p.job_id, p.content_hash FROM postings p JOIN labels l ON l.id = p.current_label_id WHERE " + " AND ".join(where)
        + " AND NOT EXISTS (SELECT 1 FROM queue_jobs q WHERE q.job_id = p.job_id AND q.status IN ('queued', 'leased')) LIMIT ?",
        (*args, limit),
    ).fetchall()


def normalise(result: LabelResult, job_id: str, policy_version: str, engine_ms: float) -> LabelResult:
    updates: dict[str, Any] = {}
    errors = list(result.errors)
    if result.job_id != job_id:
        errors.append(f"engine returned job_id {result.job_id!r}; corrected")
        updates["job_id"] = job_id
    if result.policy_version != policy_version:
        errors.append(f"engine returned policy_version {result.policy_version!r}; pinned {policy_version}")
        updates["policy_version"] = policy_version
    if not result.latency_ms:
        updates["latency_ms"] = round(engine_ms, 2)
    if errors != result.errors:
        updates["errors"] = errors
    return result.model_copy(update=updates) if updates else result
