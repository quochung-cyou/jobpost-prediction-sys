from __future__ import annotations

import functools
import json
import os
import subprocess
import time

import httpx
import pytest

from labeler import REPO_ROOT
from labeler.app.db import Database
from labeler.schemas import Posting

URL = os.environ.get("LABELER_E2E_URL", "")
DB_URL = os.environ.get("LABELER_E2E_DATABASE_URL", "")
PROJECT = os.environ.get("LABELER_E2E_COMPOSE_PROJECT", "")
RECORDED = REPO_ROOT / "runs" / "dev_val" / "cascade-prec"

pytestmark = pytest.mark.skipif(not (URL and DB_URL and PROJECT),
                                reason="needs a running stack: LABELER_E2E_URL, LABELER_E2E_DATABASE_URL, LABELER_E2E_COMPOSE_PROJECT")


@functools.cache
def recorded() -> dict[str, dict]:
    with open(RECORDED / "predictions.jsonl") as f:
        return {r["job_id"]: r for r in map(json.loads, f)}


@functools.cache
def _postings() -> dict[str, Posting]:
    from labeler.data import load_split, to_postings

    return {p.job_id: p for p in to_postings(load_split("dev_val"))}


def pick(n_tier1: int, n_tier2: int, skip: int) -> list[Posting]:
    rec = list(recorded().values())
    t1 = [r["job_id"] for r in rec if r["decided_by"].startswith("tier1:")][skip:skip + n_tier1]
    t2 = [r["job_id"] for r in rec if r["decided_by"].startswith("tier2:") and any(s["step"] == "tier1" for s in r["route_steps"])]
    return [_postings()[j] for j in t1 + t2[skip:skip + n_tier2]]


@pytest.fixture(scope="module")
def api():
    with httpx.Client(base_url=URL, timeout=30.0) as c:
        assert c.get("/healthz").status_code == 200
        yield c


@pytest.fixture(scope="module")
def db():
    d = Database(DB_URL, max_size=2)
    yield d
    d.close()


def submit(api, items: list[Posting]) -> None:
    r = api.post("/v1/postings:batch", json={"postings": [p.model_dump(mode="json", exclude_none=True) for p in items]})
    assert r.status_code == 202, r.text


def labeled(db, ids: list[str]) -> int:
    return db.conn().execute("SELECT COUNT(*) FROM postings WHERE job_id = ANY(?) AND status = 'labeled'", (ids,)).fetchone()[0]


def wait_labeled(db, ids: list[str], timeout_s: float) -> bool:
    deadline = time.monotonic() + timeout_s
    while time.monotonic() < deadline:
        if labeled(db, ids) == len(ids):
            return True
        time.sleep(0.5)
    return False


def check_as_recorded(api, ids: list[str]) -> None:
    for j in ids:
        got = api.get(f"/v1/postings/{j}").json()
        label = got["result"] or {}
        want = recorded()[j]
        assert (label.get("label"), sorted(label.get("policy_sections") or []), label.get("decided_by")) == (
            want["label"], sorted(want["policy_sections"]), want["decided_by"]), (j, label)


def check_exactly_once(db, ids: list[str]) -> None:
    c = db.conn()
    per_posting = {r["job_id"]: r["n"] for r in c.execute(
        "SELECT job_id, COUNT(*) AS n FROM labels WHERE job_id = ANY(?) GROUP BY job_id", (ids,))}
    assert per_posting == dict.fromkeys(ids, 1), "a posting without a label or with more than one"
    ledger = {r["status"]: r["n"] for r in c.execute(
        "SELECT status, COUNT(*) AS n FROM queue_jobs WHERE job_id = ANY(?) GROUP BY status", (ids,))}
    assert ledger == {"done": len(ids)}, ledger
    runs = {(r["status"], r["outcome"]): r["n"] for r in c.execute(
        "SELECT status, outcome, COUNT(*) AS n FROM label_runs WHERE job_id = ANY(?) GROUP BY status, outcome", (ids,))}
    assert runs == {("done", "labeled"): len(ids)}, runs
    current = c.execute(
        "SELECT COUNT(*) FROM postings p JOIN labels l ON l.id = p.current_label_id WHERE p.job_id = ANY(?) AND p.status = 'labeled'",
        (ids,)).fetchone()[0]
    assert current == len(ids)
    assert c.execute("SELECT COUNT(*) FROM dlq_entries WHERE job_id = ANY(?)", (ids,)).fetchone()[0] == 0


def compose(*args: str) -> None:
    subprocess.run(["docker", "compose", "-p", PROJECT, *args], check=True, cwd=REPO_ROOT, capture_output=True, timeout=180)


def test_a_batch_is_labeled_as_recorded(api, db):
    items = pick(10, 5, skip=0)
    ids = [p.job_id for p in items]
    submit(api, items)
    assert wait_labeled(db, ids, timeout_s=300), f"{labeled(db, ids)} of {len(ids)} labeled"
    check_as_recorded(api, ids)
    check_exactly_once(db, ids)


def test_killed_orchestrator_and_model_worker_mid_batch_finish_every_posting_once(api, db):
    items = pick(30, 10, skip=10)
    ids = [p.job_id for p in items]
    submit(api, items)
    deadline = time.monotonic() + 120
    while labeled(db, ids) == 0 and time.monotonic() < deadline:
        time.sleep(0.2)
    before = labeled(db, ids)
    compose("kill", "-s", "SIGKILL", "orchestrator", "model-worker-tier1")
    in_flight = db.conn().execute(
        "SELECT COUNT(*) FROM label_runs WHERE job_id = ANY(?) AND status IN ('running', 'waiting')", (ids,)).fetchone()[0]
    assert 0 < before < len(ids) and in_flight > 0, (before, in_flight)
    time.sleep(5)
    compose("start", "orchestrator", "model-worker-tier1")
    assert wait_labeled(db, ids, timeout_s=600), f"{labeled(db, ids)} of {len(ids)} labeled after the restart"
    check_as_recorded(api, ids)
    check_exactly_once(db, ids)
