from __future__ import annotations

import time
from typing import Any

from labeler.app import dryrun, relabel
from labeler.app.db import Connection, Database, Row
from labeler.app.policy_store import POLICY_LOCK, PolicyStore, authors_of
from labeler.app.queue import DbQueue
from labeler.app.settings import GovernanceSettings, Principal


class GovernanceError(Exception):
    def __init__(self, status_code: int, code: str, message: str, **detail: Any):
        super().__init__(message)
        self.status_code = status_code
        self.code = code
        self.message = message
        self.detail = detail

    def body(self) -> dict[str, Any]:
        return {"detail": {"code": self.code, "message": self.message} | self.detail}


def _missing(code: str, message: str, **detail: Any) -> dict[str, Any]:
    return {"code": code, "message": message} | detail


def normalise_spec(spec: dict[str, Any] | None) -> dict[str, Any] | None:
    if spec is None:
        return None
    return {"since_days": float(spec.get("since_days", 30.0)), "scope": spec.get("scope", "affected"), "force": bool(spec.get("force", False))}


def check_dry_run(conn: Connection, run: Row, row: Row) -> list[dict[str, Any]]:
    out: list[dict[str, Any]] = []
    ref = {"dry_run_id": run["id"]}
    if run["kind"] != "policy":
        out.append(_missing("dry_run_kind", "a re-test is not a publish dry run", **ref))
    if run["policy_hash"] != row["content_hash"]:
        out.append(_missing("dry_run_content", "the dry run ran other content of this version (it was edited since)", **ref))
    if run["status"] != "done":
        out.append(_missing("dry_run_unfinished", f"the dry run is {run['status']} ({run['done'] + run['failed']} of {run['total']})",
                            **ref, status=run["status"]))
    errors = dryrun.item_errors(conn, run)
    if errors["items_with_errors"] or errors["failed"]:
        out.append(_missing("dry_run_errors", f"{errors['items_with_errors']} items carry errors and {errors['failed']} failed; "
                            "publish needs zero in every tier", **ref, item_errors=errors))
    return out


def best_dry_run(conn: Connection, row: Row, dry_run_id: int | None = None) -> tuple[Row | None, list[dict[str, Any]]]:
    if dry_run_id is not None:
        runs = conn.execute("SELECT * FROM dry_runs WHERE id = ? AND policy_version = ?", (dry_run_id, row["version"])).fetchall()
    else:
        runs = conn.execute("SELECT * FROM dry_runs WHERE policy_version = ? AND policy_hash = ? AND kind = 'policy' ORDER BY id DESC LIMIT 20",
                            (row["version"], row["content_hash"])).fetchall()
    first: tuple[Row | None, list[dict[str, Any]]] | None = None
    for run in runs:
        missing = check_dry_run(conn, run, row)
        if not missing:
            return run, []
        first = first or (run, missing)
    if first is not None:
        return first
    return None, [_missing("dry_run", "no dry run of this content yet: start one (POST /v1/policies/{version}/dry-run)")]


def gate(conn: Connection, version: str, spec: dict | None = None) -> dict[str, Any]:
    store = PolicyStore(conn)
    row = store.row(version)
    active = store.active_row()
    run, missing = best_dry_run(conn, row)
    return {
        "version": version,
        "status": row["status"],
        "content_hash": row["content_hash"],
        "authors": authors_of(row),
        "updated_by": row["updated_by"],
        "active_version": active["version"] if active is not None else None,
        "relabel": normalise_spec(spec),
        "rule": "a finished dry run of exactly this content, with no failed items and no item errors",
        "dry_run": dryrun.status_summary(conn, run) if run is not None else None,
        "missing": missing,
        "ready": row["status"] != "published" and not missing,
    }


def check_publish(conn: Connection, version: str, *, dry_run_id: int | None = None) -> dict[str, Any]:
    store = PolicyStore(conn)
    row = store.row(version)
    if row["status"] == "published":
        raise GovernanceError(409, "already_published", f"policy {version} is already published")
    run, missing = best_dry_run(conn, row, dry_run_id)
    if missing:
        raise GovernanceError(409, "dry_run_required", f"publishing {version} needs a clean dry run of its current content",
                              missing=missing)
    return {"row": row, "active": store.active_row(), "dry_run": run}


def publish(db: Database, queue: DbQueue, version: str, who: Principal, spec: dict | None, *, gov: GovernanceSettings,
            dry_run_id: int | None = None) -> dict[str, Any]:
    prep = check_publish(db.conn(), version, dry_run_id=dry_run_id)
    spec = normalise_spec(spec)
    t0 = time.perf_counter()
    with db.write(lock=POLICY_LOCK) as c:
        store = PolicyStore(c)
        row, active = store.row(version), store.active_row()
        if row["content_hash"] != prep["row"]["content_hash"] or (active["version"] if active else None) != (
                prep["active"]["version"] if prep["active"] is not None else None):
            raise GovernanceError(409, "changed", "the version or the active policy changed while publishing; try again")
        out = relabel.publish(c, queue, version, relabel_spec=spec, actor=who.name, gov=gov)
    out["transaction_ms"] = round((time.perf_counter() - t0) * 1000, 2)
    out["dry_run_id"] = prep["dry_run"]["id"]
    return out


def manual_relabel(db: Database, queue: DbQueue, who: Principal, spec: dict, *, gov: GovernanceSettings,
                   policy_version: str | None = None) -> dict[str, Any]:
    active = PolicyStore(db.conn()).active_row()
    if active is None:
        raise GovernanceError(409, "no_active_policy", "no published policy")
    if policy_version and policy_version != active["version"]:
        raise GovernanceError(409, "not_active", f"re-labels run under the published policy ({active['version']}); "
                              f"publish {policy_version} first")
    spec = normalise_spec(spec)
    with db.write(lock=POLICY_LOCK) as c:
        now_active = PolicyStore(c).active_row()
        if now_active is None or now_active["version"] != active["version"]:
            raise GovernanceError(409, "changed", "the active policy changed meanwhile; try again")
        rid = relabel.create(c, queue, now_active, since_days=spec["since_days"], scope=spec["scope"], force=spec["force"], trigger="manual",
                             actor=who.name, gov=gov)
    return {"relabel_job_id": rid, "status": "selecting", "selected": 0, "scope": spec["scope"], "policy_version": active["version"]}


def abort(db: Database, queue: DbQueue, relabel_id: int, who: Principal) -> dict[str, Any]:
    with db.write(lock=POLICY_LOCK) as c:
        relabel.abort(c, queue, relabel_id, who.name)
    return {"relabel_id": relabel_id, "status": "aborted"}
