from __future__ import annotations

import dataclasses
import json
import threading
import time
from typing import Any

from labeler.app.db import Database
from labeler.app.jobs.bus import InProcessBus
from labeler.app.queue import NewJob
from labeler.app.repositories import PostingRepo
from labeler.app.settings import JobSettings, Settings
from labeler.llm.client import CallUsage, LLMResponse
from labeler.llm.fake import assessment
from labeler.pipeline import build_cascade, build_single
from labeler.prefilter.base import PrefilterOutput, Signal
from labeler.schemas import Posting
from tests.test_app_support import make_settings, test_v1

T1 = "claude-haiku-5-5"
T2 = "claude-opus-5-5"
EV3 = {"applies": "yes", "evidence": [{"field": "description", "quote": "forward them by Western Union"}]}
ENGINE = "tests.jobs_support:build_test_cascade"


class FixedRisk:
    def __init__(self, risk: float):
        self.risk = risk

    def assess(self, posting, policy):
        return PrefilterOutput(risk=self.risk, signals=[Signal("§3", "pattern", "description", "Western Union", 54, 67)])


def build_test_cascade(risk: float = 0.5, client: Any = None, **routing: Any):
    kw = {"risk_high": 0.8, "risk_low": 0.05, "tier0_allow_below": 0.0} | routing
    return build_cascade(tier1=T1, tier2=T2, use_precedents=False, prefilter=FixedRisk(risk), client=client, **kw)


def build_test_single(client: Any = None):
    return build_single(model=T1, prefilter="none", client=client)


class PostingModel:
    def __init__(self, latency_s: float = 0.0):
        self.policy = test_v1()
        self.latency_s = latency_s
        self.calls: list[tuple[str, str]] = []
        self._lock = threading.Lock()
        self.mode = "fake"

    def answer(self, model_key: str, text: str) -> str:
        if model_key == T2:
            return assessment(self.policy, "VIOLATING", 0.9, s3=EV3)
        if "ESCALATE" in text:
            return assessment(self.policy, "VIOLATING", 0.5, s3=EV3)
        if "Western Union" in text:
            return assessment(self.policy, "VIOLATING", 0.95, s3=EV3)
        return assessment(self.policy, "ALLOWED", 0.99)

    def create(self, model_key: str, body: dict, timeout_s: float = 30.0, tag: str = "", **_route: Any) -> LLMResponse:
        text = json.dumps(body.get("messages", []), ensure_ascii=False)
        job = next((w for w in text.replace('"', " ").split() if w.startswith("job-")), "?")
        with self._lock:
            self.calls.append((model_key, job))
        if self.latency_s:
            time.sleep(self.latency_s)
        usage = CallUsage(model=model_key, input_tokens=1000, output_tokens=200, cost_usd=0.001, latency_ms=self.latency_s * 1000, wall_ms=self.latency_s * 1000)
        return LLMResponse(model_key, "k", [{"type": "text", "text": self.answer(model_key, text)}], "end_turn", usage)

    def count(self, model_key: str | None = None) -> int:
        with self._lock:
            return sum(1 for m, _ in self.calls if model_key is None or m == model_key)


FAST = dict(
    transport="kafka",
    bootstrap="memory",
    call_backoff_base_s=0.01,
    call_backoff_cap_s=0.05,
    call_grace_s=0.3,
    hold_backoff_base_s=0.05,
    hold_backoff_cap_s=0.2,
    sweep_interval_s=0.05,
    status_interval_s=0.2,
    reconcile_after_s=1.0,
    drain_s=5.0,
    breaker_cooldown_s=0.2,
    breaker_max_cooldown_s=0.5,
    call_lease_s=2.0,
    recovery_quiet_s=0.5,
)


def job_settings(**overrides: Any) -> JobSettings:
    return JobSettings(**(FAST | overrides))


def kafka_settings(tmp_path, engine_kwargs: dict | None = None, **jobs: Any) -> Settings:
    return make_settings(tmp_path, engine=ENGINE, engine_kwargs=engine_kwargs or {}, jobs=job_settings(**jobs))


def with_jobs(settings: Settings, **jobs: Any) -> Settings:
    return dataclasses.replace(settings, jobs=dataclasses.replace(settings.jobs, **jobs))


def posting(i: int | str, kind: str = "allowed") -> Posting:
    desc = {
        "allowed": "We build accounting software. Salary and benefits listed on our careers page.",
        "violating": "Receive customer payments into your account and forward them by Western Union. Earn $900 a week.",
        "escalate": "ESCALATE Receive customer payments into your account and forward them by Western Union.",
    }[kind]
    return Posting(job_id=f"job-{i}", title=f"Role {i}", company_profile="Acme", description=desc, requirements="None.")


def submit(db: Database, queue, postings: list[Posting], lane: str = "live") -> list[int]:
    ids = []
    with db.write() as c:
        for p in postings:
            row, _action = PostingRepo(c).upsert(p, status="queued")
            ids += queue.enqueue(c, [NewJob(kind="label", job_id=p.job_id, lane=lane, content_hash=row["content_hash"])])
    return ids


def wait_for(cond, timeout: float = 20.0, interval: float = 0.02) -> bool:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if cond():
            return True
        time.sleep(interval)
    return cond()


def labels(db: Database) -> dict[str, dict]:
    rows = db.conn().execute(
        "SELECT p.job_id, p.status, l.label, l.decided_by, l.result FROM postings p LEFT JOIN labels l ON l.id = p.current_label_id"
    ).fetchall()
    return {r["job_id"]: dict(r) for r in rows}


def all_labeled(db: Database, n: int) -> bool:
    return db.conn().execute("SELECT COUNT(*) AS n FROM postings WHERE status = 'labeled'").fetchone()["n"] >= n


def new_bus() -> InProcessBus:
    return InProcessBus(default_partitions=3)
