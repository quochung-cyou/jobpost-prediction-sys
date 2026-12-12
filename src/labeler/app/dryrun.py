from __future__ import annotations

import hashlib
import json
import re
from collections import Counter
from dataclasses import dataclass
from typing import Any

import numpy as np

from labeler.app.db import Connection, Row, now_iso
from labeler.app.queue import DbQueue, NewJob
from labeler.app.repositories import PostingRepo
from labeler.metrics import Confusion, binary_scores, paired_bootstrap_delta
from labeler.schemas import LabelResult

SAMPLES = ("dev_val", "recent", "relabel")
TIERS = ("tier0", "tier1", "tier2", "other")
_TIER_RE = re.compile(r"^(tier[0-2])\b")
BASELINES = ("rerun", "stored")
DEFAULT_RELABEL_DAYS = 30
DRY_RUN_PRIORITY = 10


class DryRunError(Exception):
    pass


def _stable_order(job_id: str) -> str:
    return hashlib.sha256(job_id.encode()).hexdigest()


def ensure_dev_val_postings(conn: Connection) -> int:
    have = conn.execute("SELECT COUNT(*) FROM postings WHERE split = 'dev_val'").fetchone()[0]
    from labeler.data import load_split, to_postings

    try:
        df = load_split("dev_val")
    except (Exception, SystemExit) as exc:  # noqa: BLE001
        raise DryRunError(f"dev_val split unavailable ({exc}); run `labeler data splits`") from None
    if have >= len(df):
        return have
    gold = dict(zip(df.job_id.astype(str), df.fraudulent.astype(int), strict=True))
    repo = PostingRepo(conn)
    for p in to_postings(df):
        if repo.get(p.job_id) is None:
            repo.upsert(p, status="unlabeled", source="split", split="dev_val", gold=int(gold[p.job_id]))
    return conn.execute("SELECT COUNT(*) FROM postings WHERE split = 'dev_val'").fetchone()[0]


@dataclass
class Plan:
    sample: str
    rows: list[Row]
    population: int | None = None
    relabel_spec: dict[str, Any] | None = None
    policy_hash: str | None = None


def _rows_for(conn: Connection, job_ids: list[str]) -> dict[str, Row]:
    out: dict[str, Row] = {}
    for start in range(0, len(job_ids), 500):
        chunk = job_ids[start : start + 500]
        out |= {r["job_id"]: r for r in conn.execute(
            "SELECT p.job_id, p.gold, l.label, l.result FROM postings p LEFT JOIN labels l ON l.id = p.current_label_id "
            f"WHERE p.job_id IN ({','.join('?' * len(chunk))})", chunk)}
    return out


def plan(conn: Connection, *, policy_row: Row, sample: str, limit: int, baseline: str,
         relabel_spec: dict[str, Any] | None = None) -> Plan:
    if sample not in SAMPLES:
        raise DryRunError(f"sample must be one of {SAMPLES}")
    if baseline not in BASELINES:
        raise DryRunError(f"baseline must be one of {BASELINES}")
    need_label = baseline == "stored"
    if sample == "dev_val":
        ensure_dev_val_postings(conn)
        rows = conn.execute(
            "SELECT p.job_id, p.gold, l.label, l.result FROM postings p LEFT JOIN labels l ON l.id = p.current_label_id "
            "WHERE p.split = 'dev_val'" + (" AND p.current_label_id IS NOT NULL" if need_label else "")
        ).fetchall()
        return Plan(sample, sorted(rows, key=lambda r: _stable_order(r["job_id"]))[:limit], population=len(rows),
                    policy_hash=policy_row["content_hash"])
    if sample == "relabel":
        from labeler.app import relabel
        from labeler.app.policy_store import policy_from_row

        spec = {"since_days": float((relabel_spec or {}).get("since_days", DEFAULT_RELABEL_DAYS)),
                "scope": (relabel_spec or {}).get("scope", "affected")}
        if spec["scope"] not in relabel.SCOPES:
            raise DryRunError(f"scope must be one of {relabel.SCOPES}")
        selected: list[str] = []
        for page, _sel in relabel.iter_selection(conn, policy_from_row(policy_row), spec["since_days"], spec["scope"]):
            selected += [i["job_id"] for i in page if i.get("split") != "fixed_eval"]
        picked = sorted(selected, key=_stable_order)[:limit]
        by_id = _rows_for(conn, picked)
        rows = [by_id[j] for j in picked if j in by_id and (not need_label or by_id[j]["label"] is not None)]
        return Plan(sample, rows, population=len(selected), relabel_spec=spec, policy_hash=policy_row["content_hash"])
    population = conn.execute("SELECT COUNT(*) FROM postings p WHERE p.current_label_id IS NOT NULL AND (p.split IS NULL OR "
                              "p.split != 'fixed_eval')").fetchone()[0]
    rows = conn.execute(
        "SELECT p.job_id, p.gold, l.label, l.result FROM postings p JOIN labels l ON l.id = p.current_label_id "
        "WHERE p.split IS NULL OR p.split != 'fixed_eval' ORDER BY p.received_at DESC, p.id DESC LIMIT ?",
        (limit,),
    ).fetchall()
    return Plan(sample, rows, population=population, policy_hash=policy_row["content_hash"])


def create(
    conn: Connection,
    queue: DbQueue,
    *,
    policy_row: Row,
    baseline_row: Row,
    sample: str,
    limit: int,
    baseline: str,
    actor: str,
    relabel_spec: dict[str, Any] | None = None,
    planned: Plan | None = None,
) -> int:
    if planned is None or planned.policy_hash != policy_row["content_hash"] or planned.sample != sample:
        planned = plan(conn, policy_row=policy_row, sample=sample, limit=limit, baseline=baseline, relabel_spec=relabel_spec)
    if baseline not in BASELINES:
        raise DryRunError(f"baseline must be one of {BASELINES}")
    need_label = baseline == "stored"
    rows = planned.rows
    if not rows and sample != "relabel":
        raise DryRunError(f"no postings available for sample={sample!r}")
    now = now_iso()
    cur = conn.execute(
        "INSERT INTO dry_runs (policy_version, policy_hash, policy_yaml, baseline_version, baseline_yaml, baseline, sample, "
        "limit_n, total, status, created_by, created_at, population, relabel_spec, baseline_hash) "
        "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, 'running', ?, ?, ?, ?, ?) RETURNING id",
        (
            policy_row["version"],
            policy_row["content_hash"],
            policy_row["yaml"],
            baseline_row["version"],
            baseline_row["yaml"],
            baseline,
            sample,
            limit,
            len(rows),
            actor,
            now,
            planned.population,
            json.dumps(planned.relabel_spec) if planned.relabel_spec is not None else None,
            baseline_row["content_hash"],
        ),
    )
    run_id = int(cur.fetchone()[0])
    items = []
    for r in rows:
        old_sections = json.loads(r["result"]).get("policy_sections", []) if (need_label and r["result"]) else None
        items.append(
            (run_id, r["job_id"], r["gold"], r["label"] if need_label else None, json.dumps(old_sections) if need_label else None, r["label"])
        )
    conn.executemany(
        "INSERT INTO dry_run_items (dry_run_id, job_id, gold, old_label, old_sections, stored_label) VALUES (?, ?, ?, ?, ?, ?)", items
    )
    queue.enqueue(conn, [NewJob(kind="dry_run", job_id=r["job_id"], lane="backfill", ref_id=run_id, priority=DRY_RUN_PRIORITY) for r in rows])
    if not rows:
        maybe_finish(conn, run_id)
    return run_id


def record_item(
    conn: Connection, run_id: int, job_id: str, old: LabelResult | None, new: LabelResult | None, failed: bool = False
) -> None:
    sets, args = ["status = ?"], ["failed" if failed else "done"]
    if old is not None:
        sets += ["old_label = ?", "old_sections = ?", "old_result = ?", "old_confidence = ?"]
        args += [old.label.value, json.dumps(old.policy_sections), old.model_dump_json(), float(old.confidence)]
    if new is not None:
        sets += ["new_label = ?", "new_sections = ?", "new_result = ?", "new_confidence = ?"]
        args += [new.label.value, json.dumps(new.policy_sections), new.model_dump_json(), float(new.confidence)]
    cur = conn.execute(
        f"UPDATE dry_run_items SET {', '.join(sets)} WHERE dry_run_id = ? AND job_id = ? AND status = 'pending'",
        (*args, run_id, job_id),
    )
    if cur.rowcount != 1:
        return
    cost = (old.cost_usd if old else 0.0) + (new.cost_usd if new else 0.0)
    conn.execute(
        "UPDATE dry_runs SET done = done + ?, failed = failed + ?, cost_usd = cost_usd + ? WHERE id = ?",
        (int(not failed), int(failed), cost, run_id),
    )
    maybe_finish(conn, run_id)


def label_metrics(labels: list[str], gold: list[int | None]) -> dict[str, Any]:
    counts = Counter(labels)
    out: dict[str, Any] = {
        "n": len(labels),
        "by_label": {k: counts.get(k, 0) for k in ("VIOLATING", "NEEDS_REVIEW", "ALLOWED")},
        "review_rate": round(counts.get("NEEDS_REVIEW", 0) / len(labels), 4) if labels else 0.0,
    }
    pairs = [(lab, g) for lab, g in zip(labels, gold, strict=True) if g is not None]
    if pairs and {g for _, g in pairs} == {0, 1}:
        g = np.array([p[1] for p in pairs])
        p = np.array([p[0] for p in pairs])
        out["n_gold"] = len(pairs)
        out["flagged"] = {k: round(v, 4) for k, v in binary_scores(g, p, "flagged").items()}
        out["strict"] = {k: round(v, 4) for k, v in binary_scores(g, p, "strict").items()}
        out["confusion"] = Confusion.build(list(g), list(p)).counts
    return out


def maybe_finish(conn: Connection, run_id: int) -> bool:
    run = conn.execute("SELECT * FROM dry_runs WHERE id = ? FOR UPDATE", (run_id,)).fetchone()
    if run is None or run["status"] != "running" or run["done"] + run["failed"] < run["total"]:
        return False
    items = conn.execute(
        "SELECT * FROM dry_run_items WHERE dry_run_id = ? AND status = 'done' AND old_label IS NOT NULL AND new_label IS NOT NULL",
        (run_id,),
    ).fetchall()
    old = [r["old_label"] for r in items]
    new = [r["new_label"] for r in items]
    gold = [r["gold"] for r in items]
    m_old, m_new = label_metrics(old, gold), label_metrics(new, gold)
    comparison: dict[str, Any] = {
        "n": len(items),
        "changed": sum(
            1
            for r in items
            if r["old_label"] != r["new_label"] or sorted(json.loads(r["old_sections"] or "[]")) != sorted(json.loads(r["new_sections"] or "[]"))
        ),
        "transitions": dict(Counter(f"{a}->{b}" for a, b in zip(old, new, strict=True) if a != b)),
    }
    if "flagged" in m_new:
        idx = [i for i, g in enumerate(gold) if g is not None]
        g = np.array([gold[i] for i in idx])
        a = np.array([old[i] for i in idx])
        b = np.array([new[i] for i in idx])
        for mode in ("flagged", "strict"):
            d = paired_bootstrap_delta(g, a, b, mode)
            comparison[f"delta_f1_{mode}"] = {k: round(v, 4) for k, v in d.items()}
    conn.execute(
        "UPDATE dry_runs SET status = 'done', finished_at = ?, metrics_old = ?, metrics_new = ?, comparison = ?, item_errors = ? WHERE id = ?",
        (now_iso(), json.dumps(m_old), json.dumps(m_new), json.dumps(comparison), json.dumps(count_item_errors(conn, run_id, run["failed"])),
         run_id),
    )
    return True


def error_tier(error: str) -> str:
    m = _TIER_RE.match(error.strip())
    return m.group(1) if m else "other"


def count_item_errors(conn: Connection, run_id: int, failed: int) -> dict[str, Any]:
    new, old = Counter(), Counter()
    items = 0
    for r in conn.execute("SELECT new_result, old_result FROM dry_run_items WHERE dry_run_id = ? AND status = 'done'", (run_id,)):
        any_error = False
        for side, raw in ((new, r["new_result"]), (old, r["old_result"])):
            errors = (json.loads(raw).get("errors") or []) if raw else []
            for tier in {error_tier(e) for e in errors}:
                side[tier] += 1
            any_error = any_error or bool(errors)
        items += any_error
    return {"new": {t: new.get(t, 0) for t in TIERS}, "old": {t: old.get(t, 0) for t in TIERS}, "items_with_errors": items, "failed": failed}


def item_errors(conn: Connection, run: Row) -> dict[str, Any]:
    if run["status"] == "done" and run["item_errors"]:
        return json.loads(run["item_errors"])
    return count_item_errors(conn, run["id"], run["failed"])


def status_summary(conn: Connection, run: Row) -> dict[str, Any]:
    return {"dry_run_id": run["id"], "sample": run["sample"], "status": run["status"], "total": run["total"], "done": run["done"],
            "failed": run["failed"], "population": run["population"], "relabel_spec": json.loads(run["relabel_spec"]) if run["relabel_spec"] else None,
            "baseline_version": run["baseline_version"], "created_by": run["created_by"], "created_at": run["created_at"],
            "finished_at": run["finished_at"], "item_errors": item_errors(conn, run), "cost_usd": round(run["cost_usd"], 6)}


def status(conn: Connection, run_id: int, max_changed: int = 500) -> dict[str, Any] | None:
    run = conn.execute("SELECT * FROM dry_runs WHERE id = ?", (run_id,)).fetchone()
    if run is None:
        return None
    changed = []
    for r in conn.execute(
        "SELECT i.*, p.title FROM dry_run_items i JOIN postings p ON p.job_id = i.job_id WHERE i.dry_run_id = ? AND i.status = 'done' "
        "ORDER BY i.job_id",
        (run_id,),
    ):
        old_s, new_s = json.loads(r["old_sections"] or "[]"), json.loads(r["new_sections"] or "[]")
        if r["old_label"] == r["new_label"] and sorted(old_s) == sorted(new_s):
            continue
        changed.append(
            {
                "job_id": r["job_id"],
                "title": r["title"],
                "gold": r["gold"],
                "old_label": r["old_label"],
                "new_label": r["new_label"],
                "old_sections": old_s,
                "new_sections": new_s,
                "old_confidence": r["old_confidence"],
                "new_confidence": r["new_confidence"],
            }
        )
    return {
        "id": run["id"],
        "dry_run_id": run["id"],
        "policy_version": run["policy_version"],
        "policy_hash": run["policy_hash"],
        "baseline_version": run["baseline_version"],
        "baseline": run["baseline"],
        "sample": run["sample"],
        "limit": run["limit_n"],
        "status": run["status"],
        "total": run["total"],
        "done": run["done"],
        "failed": run["failed"],
        "cost_usd": round(run["cost_usd"], 6),
        "created_at": run["created_at"],
        "finished_at": run["finished_at"],
        "changed": changed[:max_changed],
        "changed_total": len(changed),
        "metrics_old": json.loads(run["metrics_old"]) if run["metrics_old"] else None,
        "metrics_new": json.loads(run["metrics_new"]) if run["metrics_new"] else None,
        "comparison": json.loads(run["comparison"]) if run["comparison"] else None,
        "kind": run["kind"],
        "lane": run["lane"],
        "cancelled_by": run["cancelled_by"],
        "item_errors": item_errors(conn, run),
        "population": run["population"],
        "relabel_spec": json.loads(run["relabel_spec"]) if run["relabel_spec"] else None,
        "baseline_hash": run["baseline_hash"],
    }


def item_result(conn: Connection, run_id: int, job_id: str) -> dict[str, Any] | None:
    r = conn.execute("SELECT * FROM dry_run_items WHERE dry_run_id = ? AND job_id = ?", (run_id, job_id)).fetchone()
    if r is None:
        return None
    return {
        "job_id": job_id,
        "status": r["status"],
        "gold": r["gold"],
        "old": json.loads(r["old_result"]) if r["old_result"] else {"label": r["old_label"], "policy_sections": json.loads(r["old_sections"] or "[]")},
        "new": json.loads(r["new_result"]) if r["new_result"] else None,
    }
