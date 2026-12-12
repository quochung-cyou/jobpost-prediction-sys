from __future__ import annotations

import json
import logging
from pathlib import Path

from labeler import POLICIES_DIR, REPO_ROOT
from labeler.app.db import Database, now_iso
from labeler.app.policy_store import POLICY_LOCK, PolicyStore, natural_key, parse_yaml_text
from labeler.app.repositories import LabelRepo, PostingRepo
from labeler.schemas import LabelResult

log = logging.getLogger("labeler.seed")


def seed_policies(db: Database, policies_dir: Path = POLICIES_DIR, publish: tuple[str, ...] = ()) -> dict[str, str]:
    files = sorted(policies_dir.glob("*.yaml"), key=lambda p: natural_key(p.stem))
    parsed = []
    for f in files:
        text = f.read_text()
        policy, _ = parse_yaml_text(text)
        parsed.append((policy, text))
    out: dict[str, str] = {}
    with db.write(lock=POLICY_LOCK) as c:
        store = PolicyStore(c)
        fresh = store.active_row() is None and c.execute("SELECT COUNT(*) FROM policies").fetchone()[0] == 0
        file_published = [p.version for p, _ in parsed if p.status == "published"]
        target = publish[-1] if publish else (file_published[0] if (fresh and file_published) else None)
        for policy, text in parsed:
            existing = store.maybe_row(policy.version)
            if existing is not None:
                if existing["content_hash"] != policy.content_hash():
                    log.warning("policy %s in the database differs from %s.yaml; keeping the database copy", policy.version, policy.version)
                out[policy.version] = f"exists ({existing['status']})"
                continue
            store.insert_seed(policy, text, "draft")
            status = "draft"
            out[policy.version] = f"imported ({status})"
        if target:
            row = store.row(target)
            active = store.active_row()
            if row["status"] == "published":
                pass
            elif active is not None:
                log.error("not publishing %s from the seed: %s is already published; dry-run it and publish (labeler app dry-run, publish)",
                          target, active["version"])
                out[target] = out.get(target, "") + f" -> not published ({active['version']} is live: needs a dry run)"
            else:
                store.publish(target)
                out[target] = out.get(target, "") + " -> published"
    return out


def seed_dry_runs(db: Database, settings, versions: tuple[str, ...]) -> dict[str, str]:
    from labeler.app import dryrun, governance
    from labeler.app.worker import build_queue

    out: dict[str, str] = {}
    spec = {"since_days": float(dryrun.DEFAULT_RELABEL_DAYS), "scope": "affected", "force": False}
    for version in versions:
        conn = db.conn()
        store = PolicyStore(conn)
        row, active = store.maybe_row(version), store.active_row()
        if row is None or active is None or row["status"] == "published":
            out[version] = "skipped (not a draft or archived version, or nothing published)"
            continue
        running = conn.execute("SELECT id FROM dry_runs WHERE policy_version = ? AND policy_hash = ? AND kind = 'policy' "
                               "AND status = 'running'", (version, row["content_hash"])).fetchone()
        run, missing = governance.best_dry_run(conn, row)
        if running is not None or not missing:
            out[version] = f"dry run {running['id'] if running is not None else run['id']} exists"
            continue
        planned = dryrun.plan(conn, policy_row=row, sample="relabel", limit=settings.dry_run_max, baseline="rerun", relabel_spec=spec)
        with db.write(lock=POLICY_LOCK) as c:
            run_id = dryrun.create(c, build_queue(settings, db), policy_row=row, baseline_row=active, sample="relabel",
                                   limit=settings.dry_run_max, baseline="rerun", actor="seed", relabel_spec=spec, planned=planned)
        out[version] = f"dry run {run_id} started ({len(planned.rows)} of {planned.population} postings)"
    return out


def import_run(db: Database, run_dir: Path) -> dict[str, int | str]:
    run_dir = run_dir if run_dir.is_absolute() else REPO_ROOT / run_dir
    key = str(run_dir.relative_to(REPO_ROOT)) if run_dir.is_relative_to(REPO_ROOT) else str(run_dir)
    meta = json.loads((run_dir / "run.json").read_text())
    with db.write() as c:
        if c.execute("SELECT 1 FROM seed_imports WHERE run_dir = ?", (key,)).fetchone():
            return {"run": key, "status": "already imported"}
    from labeler.data import load_split, to_postings

    df = load_split(meta["split"])
    gold = dict(zip(df.job_id.astype(str), df.fraudulent.astype(int), strict=True))
    postings = {p.job_id: p for p in to_postings(df)}
    rows = [json.loads(line) for line in (run_dir / "predictions.jsonl").read_text().splitlines() if line.strip()]
    n_labels = n_new = missing = 0
    with db.write() as c:
        store = PolicyStore(c)
        labels = LabelRepo(c)
        prepo = PostingRepo(c)
        engine_hash = labels.ensure_engine(meta.get("engine") or {"name": meta.get("engine_spec", "")}, meta.get("engine_spec", ""))
        epochs: dict[str, tuple[int, str]] = {}
        for row in rows:
            posting = postings.get(str(row["job_id"]))
            if posting is None:
                missing += 1
                continue
            result = LabelResult.model_validate(row)
            if result.policy_version not in epochs:
                prow = store.maybe_row(result.policy_version)
                if prow is None:
                    log.warning("run %s labels under policy %s, which is not in the database", key, result.policy_version)
                elif meta.get("policy_hash") and prow["content_hash"] != meta["policy_hash"]:
                    log.warning("run %s used %s with hash %s; database has %s", key, result.policy_version, meta["policy_hash"], prow["content_hash"])
                epochs[result.policy_version] = (
                    int(prow["publish_seq"] or 0) if prow else 0,
                    meta.get("policy_hash") or (prow["content_hash"] if prow else ""),
                )
            epoch, policy_hash = epochs[result.policy_version]
            prow_posting, action = prepo.upsert(
                posting, status="labeled", source="seed", split=meta["split"], gold=int(gold[posting.job_id])
            )
            n_new += action == "new"
            label_id = labels.insert(
                result,
                content_hash=prow_posting["content_hash"],
                policy_hash=policy_hash,
                policy_epoch=epoch,
                engine_hash=engine_hash,
                origin=f"seed:{meta['run_name']}",
            )
            labels.promote(posting.job_id, label_id, prow_posting["content_hash"], epoch)
            n_labels += 1
        c.execute(
            "INSERT INTO seed_imports (run_dir, split, n_postings, n_labels, imported_at) VALUES (?, ?, ?, ?, ?)",
            (key, meta["split"], n_new, n_labels, now_iso()),
        )
    return {"run": key, "status": "imported", "labels": n_labels, "new_postings": n_new, "missing_postings": missing}


def seed(db: Database, runs: list[str] | tuple[str, ...] = (), publish: tuple[str, ...] = (), policies_dir: Path = POLICIES_DIR,
         *, dry_runs: tuple[str, ...] = (), settings=None) -> dict:
    out: dict = {"policies": seed_policies(db, policies_dir, publish), "runs": []}
    for run in runs:
        try:
            out["runs"].append(import_run(db, Path(run)))
        except (OSError, KeyError, ValueError, SystemExit) as exc:
            log.error("could not import %s: %s", run, exc)
            out["runs"].append({"run": run, "status": f"error: {exc}"})
    if dry_runs and settings is not None:
        out["dry_runs"] = seed_dry_runs(db, settings, dry_runs)
    return out
