from __future__ import annotations

import json
import logging
import math
import threading
import time
from collections import Counter
from collections.abc import Callable, Iterator
from dataclasses import dataclass, field
from typing import Any

from labeler.app import events
from labeler.app.db import Connection, Database, DatabaseError, Row, iso_ago, now_iso
from labeler.app.policy_store import PolicyStore, policy_from_row
from labeler.app.queue import DbQueue, NewJob
from labeler.app.settings import GovernanceSettings
from labeler.policy import FieldHint, Policy, diff
from labeler.schemas import TEXT_FIELDS, Posting
from labeler.textmatch import hint_search

log = logging.getLogger("labeler.relabel")

RELABEL_PRIORITY = 0
SCOPES = ("affected", "all")
ACTIVE = ("selecting", "running", "paused")
PAGE = 1000


class RelabelStateError(Exception):
    status_code = 409


def _field_hint_hits(fh: FieldHint, posting: Posting) -> bool:
    value = getattr(posting, fh.field, None)
    if value is None:
        return False
    if fh.empty is not None and (str(value or "").strip() == "") != fh.empty:
        return False
    if fh.equals is not None and value != fh.equals:
        return False
    return fh.empty is not None or fh.equals is not None


def hint_sections(policy: Policy, sections: set[str], posting: Posting) -> set[str]:
    hits = set()
    for sid in sections:
        if sid not in policy.section_ids:
            continue
        s = policy.section(sid)
        if any(hint_search(p, posting.text_of(f)) for p in s.hints for f in TEXT_FIELDS) or any(_field_hint_hits(fh, posting) for fh in s.field_hints):
            hits.add(sid)
    return hits


@dataclass
class Selection:
    scope_requested: str
    scope: str
    window_total: int = 0
    items: list[dict[str, Any]] = field(default_factory=list)
    by_version: dict[str, dict[str, Any]] = field(default_factory=dict)

    def summary(self) -> dict[str, Any]:
        reasons = Counter(i["reason"] for i in self.items)
        return {"window_total": self.window_total, "reasons": dict(reasons), "by_version": self.by_version,
                "pinned": sum(1 for i in self.items if i.get("pinned"))}


_ROWS_SQL = (
    "SELECT p.id, p.job_id, p.status, p.updated_at, p.current_label_id, p.split, l.policy_version, l.label, l.result, "
    "COALESCE((SELECT r.decision FROM reviews r WHERE r.label_id = l.id AND r.reverted_at IS NULL ORDER BY r.id DESC LIMIT 1), "
    "l.label) AS effective, "
    "(SELECT COUNT(*) FROM reviews r WHERE r.label_id = p.current_label_id AND r.reverted_at IS NULL) AS pinned "
    "FROM postings p LEFT JOIN labels l ON l.id = p.current_label_id "
    "WHERE p.updated_at >= :since AND (p.updated_at < :at OR (p.updated_at = :at AND p.id < :id)) "
    "AND (p.current_label_id IS NOT NULL OR p.status IN ('failed', 'processing')) "
    "ORDER BY p.updated_at DESC, p.id DESC LIMIT :n"
)
TOP_ID = 2**62

Decision = list


class Selector:
    def __init__(self, conn: Connection, new_policy: Policy, scope: str, since_at: str, until_at: str):
        if scope not in SCOPES:
            raise ValueError(f"scope must be one of {SCOPES}")
        self.c = conn
        self.policy = new_policy
        self.scope = scope
        self.since_at = since_at
        self.until_at = until_at
        self.store = PolicyStore(conn)
        self.diffs: dict[str, tuple[str, set[str], dict]] = {}
        self.per_version: dict[str, Counter] = {}
        self.window_total = 0

    def plan_for(self, old_version: str) -> tuple[str, set[str], dict]:
        if old_version not in self.diffs:
            old_row = self.store.maybe_row(old_version)
            if old_row is None:
                self.diffs[old_version] = ("all", set(), {"note": f"label policy {old_version} not in the database"})
            else:
                d = diff(policy_from_row(old_row), self.policy)
                eff = "all" if self.scope == "all" or d.global_change else "affected"
                self.diffs[old_version] = (eff, set(d.added) | set(d.changed), d.model_dump())
        return self.diffs[old_version]

    def page(self, after: dict | None, n: int = PAGE) -> tuple[list[Decision], bool]:
        at, pid = (after["at"], after["id"]) if after else (self.until_at, TOP_ID)
        rows = self.c.execute(_ROWS_SQL, {"since": self.since_at, "at": at, "id": pid, "n": n}).fetchall()
        hint_ids = [r["current_label_id"] for r in rows if r["current_label_id"] is not None]
        stored_hints: dict[int, set[str]] = {}
        for start in range(0, len(hint_ids), 900):
            chunk = hint_ids[start : start + 900]
            marks = ",".join("?" * len(chunk))
            for h in self.c.execute(f"SELECT label_id, section FROM label_sections WHERE kind = 'hint' AND label_id IN ({marks})", chunk):
                stored_hints.setdefault(h["label_id"], set()).add(h["section"])
        decisions: list[Decision] = []
        undecided: list[tuple[int, Row, list[str], set[str]]] = []
        for r in rows:
            key = {"at": r["updated_at"], "id": r["id"]}
            if r["current_label_id"] is None:
                reason = "failed" if r["status"] == "failed" else "in_flight"
                decisions.append([key, self._item(r, reason, []), "none", reason])
                continue
            version = r["policy_version"]
            eff, touched, _ = self.plan_for(version)
            old_sections = json.loads(r["result"]).get("policy_sections", [])
            if r["status"] == "processing":
                reason = "in_flight"
            elif eff == "all":
                reason = "scope_all" if self.scope == "all" else "global_change"
            elif r["effective"] in ("VIOLATING", "NEEDS_REVIEW"):
                reason = "label"
            elif touched & set(old_sections):
                reason = "cited"
            elif touched & stored_hints.get(r["current_label_id"], set()):
                reason = "hint"
            elif touched:
                undecided.append((len(decisions), r, old_sections, touched))
                decisions.append([key, None, version, "not_selected"])
                continue
            else:
                decisions.append([key, None, version, "not_selected"])
                continue
            decisions.append([key, self._item(r, reason, old_sections), version, reason])
        if undecided:
            ids = [u[1]["id"] for u in undecided]
            content: dict[int, str] = {}
            for start in range(0, len(ids), 900):
                chunk = ids[start : start + 900]
                content |= {c["id"]: c["content"] for c in self.c.execute(
                    f"SELECT id, content FROM postings WHERE id IN ({','.join('?' * len(chunk))})", chunk)}
            for idx, r, old_sections, touched in undecided:
                if r["id"] in content and hint_sections(self.policy, touched, Posting.model_validate_json(content[r["id"]])):
                    decisions[idx][1:] = [self._item(r, "hint_new", old_sections), r["policy_version"], "hint_new"]
        return decisions, len(rows) < n

    def take(self, d: Decision) -> dict[str, Any] | None:
        self.window_total += 1
        self.per_version.setdefault(d[2], Counter())[d[3]] += 1
        return d[1]

    @staticmethod
    def _item(r: Row, reason: str, old_sections: list[str]) -> dict[str, Any]:
        return {"job_id": r["job_id"], "posting_id": r["id"], "reason": reason, "old_label_id": r["current_label_id"],
                "old_label": r["label"], "old_sections": old_sections, "pinned": bool(r["pinned"]), "split": r["split"]}

    def effective(self) -> set[str]:
        return {plan[0] for plan in self.diffs.values()}

    def by_version(self) -> dict[str, dict[str, Any]]:
        out = {}
        for version, counts in self.per_version.items():
            eff, touched, d = self.diffs.get(version, ("affected", set(), {}))
            out[version] = {"scope": eff, "touched_sections": sorted(touched), "diff": d, "counts": dict(counts)}
        return out


def effective_scope(requested: str, effective: set[str]) -> str:
    if requested == "all":
        return "all"
    return "all" if effective == {"all"} else ("mixed" if len(effective) > 1 else "affected")


def iter_selection(conn: Connection, new_policy: Policy, since_days: float, scope: str,
                   until_at: str | None = None) -> Iterator[tuple[list[dict[str, Any]], Selector]]:
    sel = Selector(conn, new_policy, scope, iso_ago(since_days * 86400), until_at or now_iso())
    after: dict | None = None
    while True:
        decisions, exhausted = sel.page(after)
        yield [it for d in decisions if (it := sel.take(d)) is not None], sel
        if exhausted:
            return
        after = decisions[-1][0]


def select(conn: Connection, new_policy: Policy, since_days: float, scope: str) -> Selection:
    if scope not in SCOPES:
        raise ValueError(f"scope must be one of {SCOPES}")
    out = Selection(scope_requested=scope, scope=scope)
    sel: Selector | None = None
    for items, sel in iter_selection(conn, new_policy, since_days, scope):
        out.items += items
    assert sel is not None
    out.window_total, out.scope, out.by_version = sel.window_total, effective_scope(scope, sel.effective()), sel.by_version()
    return out


def supersede_running(conn: Connection, queue: DbQueue) -> list[int]:
    ids = [r[0] for r in conn.execute(
        f"SELECT id FROM relabel_jobs WHERE status IN ({','.join('?' * len(ACTIVE))}) AND kind = 'policy'", ACTIVE)]
    for relabel_id in ids:
        _stop(conn, queue, relabel_id, "superseded")
        events.relabel_finished(conn, relabel_id)
    return ids


def _stop(conn: Connection, queue: DbQueue, relabel_id: int, status: str, actor: str | None = None) -> None:
    now = now_iso()
    conn.execute(
        "UPDATE relabel_jobs SET status = ?, finished_at = ?, cancelled_by = COALESCE(?, cancelled_by) WHERE id = ?",
        (status, now, actor if status == "cancelled" else None, relabel_id),
    )
    conn.execute("UPDATE relabel_items SET status = 'cancelled', finished_at = ? WHERE status = 'pending' AND relabel_id = ?",
                 (now, relabel_id))
    queue.cancel(conn, "relabel", [relabel_id])


def create(
    conn: Connection,
    queue: DbQueue,
    policy_row: Row,
    *,
    since_days: float,
    scope: str,
    force: bool,
    trigger: str,
    actor: str,
    gov: GovernanceSettings | None = None,
    previous_version: str | None = None,
) -> int:
    if scope not in SCOPES:
        raise ValueError(f"scope must be one of {SCOPES}")
    gov = gov or GovernanceSettings()
    empty = {"window_total": 0, "reasons": {}, "by_version": {}, "pinned": 0, "effective": []}
    cur = conn.execute(
        "INSERT INTO relabel_jobs (policy_version, scope_requested, scope, since_days, force, selected, status, selection, trigger, "
        "created_by, started_at, previous_version, since_at, selection_done, chunk_size) "
        "VALUES (?, ?, ?, ?, ?, 0, 'selecting', ?, ?, ?, ?, ?, ?, 0, ?) RETURNING id",
        (policy_row["version"], scope, scope, since_days, int(force), json.dumps(empty), trigger, actor, now_iso(), previous_version,
         iso_ago(since_days * 86400), max(1, int(gov.chunk_size))),
    )
    return int(cur.fetchone()[0])


def publish(
    conn: Connection,
    queue: DbQueue,
    version: str,
    *,
    relabel_spec: dict[str, Any] | None,
    actor: str,
    gov: GovernanceSettings | None = None,
) -> dict[str, Any]:
    row, previous = PolicyStore(conn).publish(version)
    superseded = supersede_running(conn, queue)
    prev_version = previous["version"] if previous is not None else None
    relabel_id = None
    if relabel_spec is not None:
        relabel_id = create(
            conn,
            queue,
            row,
            since_days=float(relabel_spec.get("since_days", 30.0)),
            scope=relabel_spec.get("scope", "affected"),
            force=bool(relabel_spec.get("force", False)),
            trigger="publish",
            actor=actor,
            gov=gov,
            previous_version=prev_version,
        )
    return {
        "version": version,
        "published_at": row["published_at"],
        "previous_version": prev_version,
        "relabel_job_id": relabel_id,
        "relabel_status": None if relabel_id is None else "selecting",
        "selected": 0,
        "scope": relabel_spec.get("scope", "affected") if relabel_spec is not None else None,
        "superseded_relabels": superseded,
    }


def resume(conn: Connection, queue: DbQueue, relabel_id: int, actor: str) -> dict[str, Any]:
    job = _job(conn, relabel_id, lock=True)
    if job is None or job["status"] != "paused":
        raise RelabelStateError(f"re-label {relabel_id} is {job['status'] if job else 'missing'}, not paused")
    last = conn.execute("SELECT COALESCE(MAX(chunk), 0) FROM relabel_chunks WHERE relabel_id = ? AND evaluated_at IS NOT NULL",
                        (relabel_id,)).fetchone()[0]
    conn.execute("UPDATE relabel_chunks SET verdict = 'accepted' WHERE relabel_id = ? AND verdict = 'trip'", (relabel_id,))
    conn.execute(
        "UPDATE relabel_jobs SET status = CASE WHEN selection_done = 1 THEN 'running' ELSE 'selecting' END, breaker_from_chunk = ?, "
        "resumed_by = ? WHERE id = ?",
        (last + 1, actor, relabel_id),
    )
    ids = [r["job_id"] for r in conn.execute(
        "SELECT i.job_id FROM relabel_items i JOIN relabel_chunks k ON k.relabel_id = i.relabel_id AND k.chunk = i.chunk "
        "WHERE i.relabel_id = ? AND i.status = 'pending' AND k.released_at IS NOT NULL", (relabel_id,))]
    queue.enqueue(conn, [NewJob(kind="relabel", job_id=j, lane=job["lane"] or "backfill", ref_id=relabel_id, priority=RELABEL_PRIORITY)
                         for j in ids])
    events.emit(conn, "relabel.resumed", "relabel", str(relabel_id), {
        "relabel_id": relabel_id, "policy_version": job["policy_version"], "from_chunk": last + 1, "requeued": len(ids),
        "paused_reason": job["paused_reason"]})
    return {"requeued": len(ids), "from_chunk": last + 1}


def abort(conn: Connection, queue: DbQueue, relabel_id: int, actor: str) -> Row:
    job = _job(conn, relabel_id, lock=True)
    if job is None or job["kind"] != "policy" or job["status"] not in ACTIVE:
        raise RelabelStateError(
            f"re-label {relabel_id} is {job['status'] if job else 'missing'}; only an unfinished policy re-label can be aborted")
    _stop(conn, queue, relabel_id, "aborted")
    conn.execute("UPDATE relabel_jobs SET aborted_by = ? WHERE id = ?", (actor, relabel_id))
    events.relabel_finished(conn, relabel_id)
    return _job(conn, relabel_id)


def _insert_items(conn: Connection, relabel_id: int, items: list[dict[str, Any]], chunk: int | None = None) -> int:
    cur = conn.executemany(
        "INSERT INTO relabel_items (relabel_id, job_id, reason, old_label_id, old_label, old_sections, pinned, chunk) "
        "VALUES (?, ?, ?, ?, ?, ?, ?, ?) ON CONFLICT DO NOTHING",
        [(relabel_id, i["job_id"], i["reason"], i["old_label_id"], i["old_label"], json.dumps(i["old_sections"]), int(bool(i.get("pinned"))),
          chunk) for i in items],
    )
    return max(cur.rowcount, 0)


def record_item(
    conn: Connection, relabel_id: int, job_id: str, status: str, new_label_row: Row | None = None
) -> bool:
    item = conn.execute(
        "SELECT * FROM relabel_items WHERE relabel_id = ? AND job_id = ? AND status = 'pending'", (relabel_id, job_id)
    ).fetchone()
    if item is None:
        return False
    changed = held = False
    errors = status == "failed"
    new_label = new_sections = None
    if new_label_row is not None:
        new_label = new_label_row["label"]
        result = json.loads(new_label_row["result"])
        new_sections = result.get("policy_sections", [])
        errors = errors or bool(result.get("errors"))
        old_sections = json.loads(item["old_sections"] or "[]")
        changed = new_label != item["old_label"] or sorted(new_sections) != sorted(old_sections)
        held = bool(conn.execute(
            "SELECT 1 FROM postings p JOIN reviews r ON r.label_id = p.current_label_id AND r.reverted_at IS NULL "
            "WHERE p.job_id = ? AND p.current_label_id != ?",
            (job_id, new_label_row["id"]),
        ).fetchone())
    conn.execute(
        "UPDATE relabel_items SET status = ?, new_label_id = ?, new_label = ?, new_sections = ?, changed = ?, held = ?, "
        "errors = ?, finished_at = ? WHERE relabel_id = ? AND job_id = ?",
        (
            status,
            new_label_row["id"] if new_label_row is not None else None,
            new_label,
            json.dumps(new_sections) if new_sections is not None else None,
            int(changed),
            int(held),
            int(errors),
            now_iso(),
            relabel_id,
            job_id,
        ),
    )
    done = 1 if status in ("done", "skipped") else 0
    conn.execute(
        "UPDATE relabel_jobs SET done = done + ?, failed = failed + ?, skipped = skipped + ?, changed = changed + ?, held = held + ? "
        "WHERE id = ?",
        (done, int(status == "failed"), int(status == "skipped"), int(changed), int(held), relabel_id),
    )
    if item["chunk"] is not None:
        conn.execute(
            "UPDATE relabel_chunks SET finished = finished + 1, completed_at = CASE WHEN finished + 1 >= items THEN ? END "
            "WHERE relabel_id = ? AND chunk = ?",
            (now_iso(), relabel_id, item["chunk"]),
        )
        return changed
    finished = conn.execute(
        "UPDATE relabel_jobs SET status = 'done', finished_at = ? WHERE id = ? AND status = 'running' AND done + failed >= selected",
        (now_iso(), relabel_id),
    )
    if finished.rowcount == 1:
        events.relabel_finished(conn, relabel_id)
    return changed


class _Lost(Exception):
    ...


_DRIVE_SQL = (
    "SELECT id FROM relabel_jobs WHERE kind = 'policy' AND chunk_size IS NOT NULL AND status IN ('selecting', 'running', 'paused') "
    "ORDER BY id"
)


def drive(db: Database, queue: DbQueue, gov: GovernanceSettings | None = None, *,
          budget_seconds: float | None = None, clock: Callable[[], float] = time.monotonic) -> dict[str, Any]:
    gov = gov or GovernanceSettings()
    deadline = clock() + (gov.drive_budget_seconds if budget_seconds is None else budget_seconds)
    out: Counter = Counter()
    try:
        for (relabel_id,) in db.conn().execute(_DRIVE_SQL).fetchall():
            out += _drive_one(db, queue, relabel_id, gov, deadline, clock)
    except Exception:
        log.exception("re-label driver step failed")
        out["errors"] += 1
    return dict(out)


DRIVER_LEASE = "relabel-driver"


class Driver:
    def __init__(self, db: Database, queue: DbQueue, gov: GovernanceSettings | None, owner: str,
                 clock: Callable[[], float] = time.monotonic):
        from labeler.app.jobs.relays import LEASE_TTL_S, Lease

        self.db, self.queue, self.gov, self.clock = db, queue, gov or GovernanceSettings(), clock
        self.lease = Lease(db, DRIVER_LEASE, owner, ttl_s=max(LEASE_TTL_S, 3 * self.gov.drive_interval_seconds))
        self._last = -math.inf

    def tick(self) -> dict[str, Any]:
        now = self.clock()
        if now - self._last < 0.8 * self.gov.drive_interval_seconds:
            return {}
        self._last = now
        try:
            if not self.lease.acquire():
                return {"leader": 0}
        except DatabaseError:
            log.warning("re-label driver: lease not available (database busy)", exc_info=True)
            return {"errors": 1}
        out: Counter = Counter({"leader": 1})
        out += Counter(drive(self.db, self.queue, self.gov))
        return dict(out)

    def release(self) -> None:
        self.lease.release()


_DRIVERS: dict[tuple[int, str], Driver] = {}
_DRIVERS_LOCK = threading.Lock()


def drive_leased(db: Database, queue: DbQueue, gov: GovernanceSettings | None, owner: str) -> dict[str, Any]:
    with _DRIVERS_LOCK:
        d = _DRIVERS.get((id(db), owner))
        if d is None or d.db is not db or d.queue is not queue:
            d = _DRIVERS[(id(db), owner)] = Driver(db, queue, gov, owner)
    return d.tick()


def run_until_idle(worker: Any, max_jobs: int | None = None, *, process: Callable[..., int] | None = None,
                   budget_seconds: float = 60.0) -> int:
    process = process or worker.run_until_idle
    total = 0
    while True:
        moved = Counter(drive(worker.db, worker.queue, worker.settings.governance, budget_seconds=budget_seconds))
        n = process(None if max_jobs is None else max_jobs - total)
        total += n
        if max_jobs is not None and total >= max_jobs:
            return total
        if n == 0 and not any(v for k, v in moved.items() if k != "errors"):
            return total


def _job(conn: Connection, relabel_id: int, *, lock: bool = False) -> Row | None:
    sql = "SELECT * FROM relabel_jobs WHERE id = ?" + (" FOR UPDATE" if lock else "")
    return conn.execute(sql, (relabel_id,)).fetchone()


def _drive_one(db: Database, queue: DbQueue, relabel_id: int, gov: GovernanceSettings, deadline: float,
               clock: Callable[[], float]) -> Counter:
    out: Counter = Counter()
    conn = db.conn()
    job = _job(conn, relabel_id)
    if job["status"] in ACTIVE:
        while job["status"] in ACTIVE and not job["selection_done"] and clock() < deadline:
            try:
                out["chunks_sealed"] += _select_step(db, job, deadline, clock)
            except _Lost:
                pass
            job = _job(conn, relabel_id)
        out["chunks_evaluated"] += _evaluate(db, queue, relabel_id, gov)
        job = _job(conn, relabel_id)
        if job["status"] in ("selecting", "running"):
            out["chunks_released"] += _release(db, queue, relabel_id, gov)
    _finish(db, relabel_id)
    return out


def _select_step(db: Database, job: Row, deadline: float, clock: Callable[[], float]) -> int:
    conn = db.conn()
    size = int(job["chunk_size"])
    chunk = int(job["chunks"]) + 1
    have = conn.execute("SELECT items FROM relabel_chunks WHERE relabel_id = ? AND chunk = ?", (job["id"], chunk)).fetchone()
    have = int(have["items"]) if have else 0
    need = size - have
    cursor = json.loads(job["cursor"]) if job["cursor"] else None
    items: list[dict[str, Any]] = []
    done = False
    selector = Selector(conn, policy_from_row(PolicyStore(conn).row(job["policy_version"])), job["scope_requested"],
                        job["since_at"], job["started_at"])
    while len(items) < need:
        decisions, exhausted = selector.page(cursor)
        used = 0
        for d in decisions:
            if len(items) >= need:
                break
            used += 1
            cursor = d[0]
            if (item := selector.take(d)) is not None:
                items.append(item)
        if exhausted and used == len(decisions):
            done = True
            break
        if clock() >= deadline:
            break
    now = now_iso()
    with db.write() as c:
        cur = c.execute("SELECT * FROM relabel_jobs WHERE id = ? FOR UPDATE", (job["id"],)).fetchone()
        if cur["status"] not in ACTIVE or cur["selection_done"] or cur["cursor"] != job["cursor"] or cur["chunks"] != job["chunks"]:
            raise _Lost()
        inserted = _insert_items(c, job["id"], items, chunk) if items else 0
        total = have + inserted
        sealed = total > 0 and (total >= size or done)
        if inserted:
            c.execute(
                "INSERT INTO relabel_chunks (relabel_id, chunk, items, first_key, last_key, opened_at) VALUES (?, ?, ?, ?, ?, ?) "
                "ON CONFLICT (relabel_id, chunk) DO UPDATE SET items = relabel_chunks.items + excluded.items, last_key = excluded.last_key",
                (job["id"], chunk, inserted, job["cursor"], json.dumps(cursor), now),
            )
        if sealed:
            c.execute("UPDATE relabel_chunks SET selected_at = ? WHERE relabel_id = ? AND chunk = ?", (now, job["id"], chunk))
        summary = json.loads(cur["selection"] or "{}")
        summary["window_total"] = summary.get("window_total", 0) + selector.window_total
        reasons = Counter(summary.get("reasons") or {})
        reasons.update(i["reason"] for i in items)
        summary["reasons"] = dict(reasons)
        summary["pinned"] = summary.get("pinned", 0) + sum(1 for i in items if i.get("pinned"))
        merged = summary.get("by_version") or {}
        for version, v in selector.by_version().items():
            counts = Counter((merged.get(version) or {}).get("counts") or {})
            counts.update(v["counts"])
            merged[version] = v | {"counts": dict(counts)}
        summary["by_version"] = merged
        seen = set(summary.get("effective") or []) | selector.effective()
        summary["effective"] = sorted(seen)
        scope = effective_scope(cur["scope_requested"], seen) if seen else cur["scope"]
        c.execute(
            "UPDATE relabel_jobs SET cursor = ?, chunks = chunks + ?, selected = selected + ?, selection = ?, scope = ?, "
            "selection_done = ?, status = CASE WHEN ? = 1 AND status = 'selecting' THEN 'running' ELSE status END WHERE id = ?",
            (json.dumps(cursor) if cursor is not None else job["cursor"], int(sealed), inserted, json.dumps(summary), scope, int(done),
             int(done), job["id"]),
        )
    return int(sealed)


def _passed_through(conn: Connection, relabel_id: int) -> int:
    n = 0
    for r in conn.execute("SELECT chunk, verdict FROM relabel_chunks WHERE relabel_id = ? AND verdict IS NOT NULL ORDER BY chunk",
                          (relabel_id,)):
        if r["chunk"] != n + 1 or r["verdict"] not in ("pass", "accepted"):
            break
        n = r["chunk"]
    return n


def _release(db: Database, queue: DbQueue, relabel_id: int, gov: GovernanceSettings) -> int:
    conn = db.conn()
    passed = _passed_through(conn, relabel_id)
    from_chunk = conn.execute("SELECT breaker_from_chunk FROM relabel_jobs WHERE id = ?", (relabel_id,)).fetchone()[0]
    limit = passed + 1 if passed < from_chunk else passed + 1 + max(0, gov.lookahead_chunks)
    released = 0
    for (chunk,) in conn.execute("SELECT chunk FROM relabel_chunks WHERE relabel_id = ? AND released_at IS NULL AND selected_at IS NOT NULL "
                                 "AND chunk <= ? ORDER BY chunk", (relabel_id, limit)).fetchall():
        with db.write() as c:
            job = c.execute("SELECT status, lane FROM relabel_jobs WHERE id = ? FOR UPDATE", (relabel_id,)).fetchone()
            if job["status"] not in ("selecting", "running"):
                return released
            cur = c.execute("UPDATE relabel_chunks SET released_at = ? WHERE relabel_id = ? AND chunk = ? AND released_at IS NULL",
                            (now_iso(), relabel_id, chunk))
            if cur.rowcount != 1:
                continue
            ids = [x["job_id"] for x in c.execute(
                "SELECT job_id FROM relabel_items WHERE relabel_id = ? AND chunk = ? AND status = 'pending'", (relabel_id, chunk))]
            queue.enqueue(c, [NewJob(kind="relabel", job_id=j, lane=job["lane"] or "backfill", ref_id=relabel_id, priority=RELABEL_PRIORITY)
                              for j in ids])
        released += 1
    return released


def _counts(conn: Connection, relabel_id: int, chunk_from: int, chunk_to: int) -> dict[str, int]:
    r = conn.execute(
        "SELECT COUNT(*) AS n, COALESCE(SUM(CASE WHEN status = 'failed' OR errors = 1 THEN 1 ELSE 0 END), 0) AS item_errors FROM relabel_items "
        "WHERE relabel_id = ? AND chunk BETWEEN ? AND ? AND status IN ('done', 'skipped', 'failed')",
        (relabel_id, chunk_from, chunk_to),
    ).fetchone()
    return {"n": int(r["n"]), "item_errors": int(r["item_errors"])}


def error_check(counts: dict[str, int], error_max_share: float) -> dict[str, Any]:
    m, y = counts["n"], counts["item_errors"]
    over = m >= math.ceil(1 / max(error_max_share, 1e-9)) and y > error_max_share * m
    return {"ok": not over, "n": m, "item_errors": y, "share": round(y / m, 4) if m else 0.0, "error_max_share": error_max_share}


def _evaluate(db: Database, queue: DbQueue, relabel_id: int, gov: GovernanceSettings) -> int:
    conn = db.conn()
    n = 0
    for (chunk,) in conn.execute("SELECT chunk FROM relabel_chunks WHERE relabel_id = ? AND evaluated_at IS NULL AND completed_at IS NOT NULL "
                                 "ORDER BY chunk", (relabel_id,)).fetchall():
        job = _job(conn, relabel_id)
        if job["status"] not in ("selecting", "running"):
            return n
        chunk_counts = _counts(conn, relabel_id, chunk, chunk)
        chunk_check = error_check(chunk_counts, gov.error_max_share)
        run_check = error_check(_counts(conn, relabel_id, job["breaker_from_chunk"], chunk), gov.error_max_share)
        verdict = "pass" if chunk_check["ok"] and run_check["ok"] else "trip"
        detail = {"chunk": chunk, "check": chunk_check, "run_since_resume": run_check, "from_chunk": job["breaker_from_chunk"]}
        with db.write() as c:
            cur_job = c.execute("SELECT * FROM relabel_jobs WHERE id = ? FOR UPDATE", (relabel_id,)).fetchone()
            if cur_job["status"] not in ("selecting", "running"):
                return n
            if cur_job["breaker_from_chunk"] != job["breaker_from_chunk"]:
                continue
            cur = c.execute(
                "UPDATE relabel_chunks SET evaluated_at = ?, counts = ?, verdict = ?, detail = ? WHERE relabel_id = ? AND chunk = ? "
                "AND evaluated_at IS NULL",
                (now_iso(), json.dumps(chunk_counts), verdict, json.dumps(detail), relabel_id, chunk),
            )
            if cur.rowcount != 1:
                continue
            if verdict == "trip":
                _pause(c, queue, cur_job, "breaker", detail)
        n += 1
        if verdict == "trip":
            return n
    return n


def _pause(c: Connection, queue: DbQueue, job: Row, reason: str, detail: dict[str, Any]) -> None:
    cur = c.execute(
        "UPDATE relabel_jobs SET status = 'paused', paused_at = ?, paused_reason = ?, pause_detail = ?, trips = trips + 1 "
        "WHERE id = ? AND status IN ('selecting', 'running')",
        (now_iso(), reason, json.dumps(detail), job["id"]),
    )
    if cur.rowcount != 1:
        return
    held_jobs = queue.cancel(c, "relabel", [job["id"]])
    events.emit(c, "relabel.paused", "relabel", str(job["id"]), {
        "relabel_id": job["id"], "policy_version": job["policy_version"], "reason": reason, "chunk": detail.get("chunk"),
        "jobs_held": held_jobs, "detail": detail})


def _finish(db: Database, relabel_id: int) -> bool:
    conn = db.conn()
    job = _job(conn, relabel_id)
    if job["status"] not in ("selecting", "running") or not job["selection_done"]:
        return False
    open_chunks = conn.execute(
        "SELECT COUNT(*) FROM relabel_chunks WHERE relabel_id = ? AND (evaluated_at IS NULL OR verdict NOT IN ('pass', 'accepted'))",
        (relabel_id,)).fetchone()[0]
    if open_chunks:
        return False
    with db.write() as c:
        cur = c.execute(
            "UPDATE relabel_jobs SET status = 'done', finished_at = ? WHERE id = ? AND status IN ('selecting', 'running') "
            "AND selection_done = 1",
            (now_iso(), relabel_id),
        )
        if cur.rowcount != 1:
            return False
        events.relabel_finished(c, relabel_id)
    return True


def chunk_rows(conn: Connection, relabel_id: int, limit: int = 20) -> list[dict[str, Any]]:
    return [{"chunk": r["chunk"], "items": r["items"], "finished": r["finished"], "selected_at": r["selected_at"],
             "released_at": r["released_at"], "completed_at": r["completed_at"], "evaluated_at": r["evaluated_at"], "verdict": r["verdict"],
             "counts": json.loads(r["counts"]) if r["counts"] else None, "detail": json.loads(r["detail"]) if r["detail"] else None}
            for r in conn.execute("SELECT * FROM relabel_chunks WHERE relabel_id = ? ORDER BY chunk DESC LIMIT ?", (relabel_id, limit))]


def status(conn: Connection, relabel_id: int, sample: int = 50) -> dict[str, Any] | None:
    r = conn.execute("SELECT * FROM relabel_jobs WHERE id = ?", (relabel_id,)).fetchone()
    if r is None:
        return None
    transitions = {
        f"{t['old_label'] or 'none'}->{t['new_label']}": t["n"]
        for t in conn.execute(
            "SELECT old_label, new_label, COUNT(*) AS n FROM relabel_items WHERE relabel_id = ? AND status = 'done' "
            "GROUP BY old_label, new_label",
            (relabel_id,),
        )
    }
    changes = [
        {
            "job_id": c["job_id"],
            "title": c["title"],
            "reason": c["reason"],
            "old_label": c["old_label"],
            "new_label": c["new_label"],
            "old_sections": json.loads(c["old_sections"] or "[]"),
            "new_sections": json.loads(c["new_sections"] or "[]"),
            "held": bool(c["held"]),
        }
        for c in conn.execute(
            "SELECT i.*, p.title FROM relabel_items i JOIN postings p ON p.job_id = i.job_id "
            "WHERE i.relabel_id = ? AND i.changed = 1 ORDER BY i.finished_at DESC LIMIT ?",
            (relabel_id, sample),
        )
    ]
    out = {
        "id": r["id"],
        "relabel_job_id": r["id"],
        "policy_version": r["policy_version"],
        "scope": r["scope"],
        "scope_requested": r["scope_requested"],
        "since_days": r["since_days"],
        "force": bool(r["force"]),
        "selected": r["selected"],
        "done": r["done"],
        "changed": r["changed"],
        "failed": r["failed"],
        "skipped": r["skipped"],
        "status": r["status"],
        "trigger": r["trigger"],
        "created_by": r["created_by"],
        "started_at": r["started_at"],
        "finished_at": r["finished_at"],
        "selection": json.loads(r["selection"]),
        "transitions": transitions,
        "sample_changes": changes,
        "kind": r["kind"],
        "lane": r["lane"],
        "held": r["held"],
        "cancelled_by": r["cancelled_by"],
        "previous_version": r["previous_version"],
        "aborted_by": r["aborted_by"],
        "resumed_by": r["resumed_by"],
        "selection_done": bool(r["selection_done"]),
        "chunk_size": r["chunk_size"],
        "chunks": r["chunks"],
    }
    if r["chunk_size"] is not None:
        released = conn.execute("SELECT COUNT(*) FROM relabel_chunks WHERE relabel_id = ? AND released_at IS NOT NULL",
                                (relabel_id,)).fetchone()[0]
        out |= {
            "chunks_released": released,
            "chunks_passed": _passed_through(conn, relabel_id),
            "breaker": {"trips": r["trips"], "from_chunk": r["breaker_from_chunk"], "paused_at": r["paused_at"],
                        "paused_reason": r["paused_reason"], "detail": json.loads(r["pause_detail"]) if r["pause_detail"] else None},
            "recent_chunks": chunk_rows(conn, relabel_id),
        }
    return out


def list_jobs(conn: Connection, limit: int = 50, kind: str | None = None) -> list[dict[str, Any]]:
    keys = ("id", "policy_version", "scope", "selected", "done", "changed", "failed", "held", "status", "trigger",
            "kind", "lane", "created_by", "started_at", "finished_at", "trips", "selection_done", "previous_version", "paused_reason")
    sql, args = "SELECT * FROM relabel_jobs", ()
    if kind:
        sql, args = sql + " WHERE kind = ?", (kind,)
    return [{k: r[k] for k in keys} for r in conn.execute(sql + " ORDER BY id DESC LIMIT ?", (*args, limit))]
