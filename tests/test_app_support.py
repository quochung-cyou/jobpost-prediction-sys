from __future__ import annotations

import itertools
import random

import pandas as pd

from labeler.app import relabel
from labeler.app.db import Database
from labeler.app.policy_store import PolicyStore, parse_yaml_text
from labeler.app.repositories import LabelRepo, PostingRepo
from labeler.app.settings import GovernanceSettings, Settings
from labeler.app.worker import Worker
from labeler.policy import Policy, dump_policy, load_policy
from labeler.schemas import Label, LabelResult, Posting
from tests import pg_support
from tests.realm import REALM

MKT = REALM.headers("service-account-marketplace", ["marketplace"], azp="marketplace")
ANALYST = REALM.headers("ann", ["analyst"])
BOB = REALM.headers("bob", ["analyst"])
ADMIN = REALM.headers("pat", ["analyst", "policy_admin"])
DEFAULT_RELABEL = {"since_days": 30, "scope": "affected"}
TEST_GOVERNANCE = GovernanceSettings(drive_interval_seconds=0.05)

FEE = "Great role. There is a training fee of $50 before your first day."
CHAT = "Contact our recruiter on WhatsApp to complete the application."
PLAIN = "We build accounting software. Join a team of twelve engineers in Leeds."
TRIAL = "Before we decide, complete an unpaid trial shift of two weeks."
PAY = "Earn $900 per day from home."
_VOCAB = ["".join(p) for p in itertools.product("bcdfgklmnprst", "aeiou", "bcdfgklmnprst")]


def distinct_text(seed: object, words: int = 30) -> str:
    return " ".join(random.Random(str(seed)).sample(_VOCAB, words)) + "."


def make_settings(tmp_path, **overrides) -> Settings:
    base = dict(
        database_url=pg_support.database_for(tmp_path / "app.db"),
        engine="labeler.app.fake_engine:build_fake_engine",
        auth=True,
        oidc=REALM.oidc(),
        worker_threads=2,
        max_attempts=3,
        backoff_base_seconds=0.0,
        backoff_jitter=0.0,
        poll_interval_seconds=0.01,
        heartbeat_seconds=0.2,
        governance=TEST_GOVERNANCE,
    )
    return Settings(**(base | overrides))


def review(client, job_id: str, decision: str, sections=(), who=ANALYST, *, note: str = "checked in a test", **extra):
    st = client.get(f"/v1/postings/{job_id}", headers=ADMIN)
    seen = st.json() if st.status_code == 200 else {"history": [], "content_hash": "none"}
    label_id = next((h["label_id"] for h in seen["history"] if h["current"]), 0)
    body = {"decision": decision, "sections": list(sections), "note": note, "label_id": label_id, "content_hash": seen["content_hash"]} | extra
    return client.post(f"/v1/labels/{job_id}/review", json=body, headers=who)


TEST_HINTS = {"§1": [r"\btraining fee\b"], "§2": [r"\bwhatsapp\b"], "§3": [r"\breshipping\b"], "§4": [r"\$\d+ per day\b"], "§5": []}


def test_v1() -> Policy:
    data = load_policy("v1").model_dump(mode="json")
    for s in data["sections"]:
        s["hints"] = TEST_HINTS[s["id"]]
    return Policy.model_validate(data)


test_v1.__test__ = False


def posting(job_id: str, description: str, **kw) -> dict:
    return {"job_id": job_id, "title": kw.pop("title", f"Job {job_id}"), "company_profile": kw.pop("company_profile", "Acme Ltd"),
            "description": description} | kw


def v2_yaml(extra_section: bool = True, change_section4: bool = False, edge_case: str | None = None, drop: str | None = None) -> str:
    data = test_v1().model_dump(mode="json")
    if extra_section:
        data["sections"].append(
            {"id": "§6", "title": "Unpaid trial work", "text": "The applicant must do unpaid trial work before an offer.",
             "alone": "VIOLATING", "hints": [r"\bunpaid trial\b"]}
        )
    if change_section4:
        data["sections"][3]["text"] += " Includes daily pay above market rates."
    if edge_case:
        data["edge_cases"].append(edge_case)
    if drop:
        data["sections"] = [s for s in data["sections"] if s["id"] != drop]
    data["changelog"] = "test change"
    data["version"], data["parent_version"], data["status"] = "v2", "v1", "draft"
    return dump_policy(parse_yaml_text(dump_policy(Policy.model_validate(data)))[0])


def add_draft(db: Database, version: str, yaml_text: str, parent: str = "v1") -> None:
    with db.write() as c:
        PolicyStore(c).create(parent_version=parent, version=version, yaml_text=yaml_text, policy=None, actor="test")


def publish(db: Database, version: str) -> None:
    with db.write() as c:
        PolicyStore(c).publish(version)


def put_label(db: Database, job_id: str, description: str, label: Label, sections: list[str], hints: list[str] = (),
              version: str = "v1", updated_at: str | None = None) -> int:
    with db.write() as c:
        row, _ = PostingRepo(c).upsert(Posting(**posting(job_id, description)), status="labeled", received_at=updated_at)
        repo = LabelRepo(c)
        eh = repo.ensure_engine({"name": "manual"}, "manual")
        prow = PolicyStore(c).row(version)
        result = LabelResult(job_id=job_id, label=label, policy_sections=sections, confidence=0.7, policy_version=version,
                             signals=[{"section": h, "kind": "pattern"} for h in hints], decided_by="manual")
        lid = repo.insert(result, content_hash=row["content_hash"], policy_hash=prow["content_hash"],
                          policy_epoch=prow["publish_seq"] or 0, engine_hash=eh, origin="test")
        repo.promote(job_id, lid, row["content_hash"], prow["publish_seq"] or 0)
        return lid


def tiny_split() -> pd.DataFrame:
    rows = [posting(str(9000 + i), d) | {"fraudulent": f} for i, (d, f) in enumerate(
        [(FEE, 1), (CHAT, 1), (PLAIN, 0), (TRIAL, 1), (PAY, 0), (PLAIN + " Pension.", 0)])]
    df = pd.DataFrame(rows)
    for col in ("requirements", "benefits", "location", "department", "salary_range", "employment_type",
                "required_experience", "required_education", "industry", "function"):
        df[col] = ""
    for col in ("telecommuting", "has_company_logo", "has_questions"):
        df[col] = False
    return df


class DrivingWorker(Worker):
    def run_until_idle(self, max_jobs: int | None = None) -> int:
        return relabel.run_until_idle(self, max_jobs, process=super().run_until_idle)


def run_dry_run(worker: Worker, run_id: int) -> dict:
    conn = worker.db.conn()
    while conn.execute("SELECT status FROM dry_runs WHERE id = ?", (run_id,)).fetchone()["status"] == "running":
        if not Worker.process_one(worker):
            break
    return dict(conn.execute("SELECT * FROM dry_runs WHERE id = ?", (run_id,)).fetchone())


def governed_publish(client, worker, version: str, relabel_spec: dict | None = DEFAULT_RELABEL, *, publisher=ADMIN,
                     limit: int = 1000):
    window = {"since_days": relabel_spec["since_days"], "scope": relabel_spec.get("scope", "affected")} if relabel_spec else None
    dr = client.post(f"/v1/policies/{version}/dry-run", json={"sample": "relabel", "limit": limit, "relabel": window}, headers=publisher)
    assert dr.status_code == 202, dr.text
    run_dry_run(worker, dr.json()["dry_run_id"])
    return client.post(f"/v1/policies/{version}/publish", json={"relabel": relabel_spec}, headers=publisher)
