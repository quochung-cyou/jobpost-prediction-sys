from __future__ import annotations

import bisect
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import yaml

from labeler import REPO_ROOT

TOPICS_FILE = REPO_ROOT / "config" / "kafka_topics.yaml"
LANES = ("live", "backfill")
TIERS = ("tier1", "tier2")
RETRY_LEVELS = (1.0, 5.0, 30.0, 120.0)


def _level_name(seconds: float) -> str:
    return f"retry.{int(seconds)}s"


@dataclass(frozen=True)
class TopicNames:
    prefix: str = "labeler"

    def _n(self, name: str) -> str:
        return f"{self.prefix}.{name}"

    def label_requests(self, lane: str) -> str:
        _check(lane, LANES)
        return self._n(f"label-requests.{lane}")

    def model_calls(self, tier: str, lane: str) -> str:
        _check(tier, TIERS)
        _check(lane, LANES)
        return self._n(f"model-calls.{tier}.{lane}")

    def model_results(self, lane: str) -> str:
        _check(lane, LANES)
        return self._n(f"model-results.{lane}")

    def retry(self, level_s: float) -> str:
        if level_s not in RETRY_LEVELS:
            raise ValueError(f"unknown delay level {level_s}")
        return self._n(_level_name(level_s))

    def retry_for(self, delay_s: float) -> tuple[str, float]:
        i = bisect.bisect_left(RETRY_LEVELS, max(0.0, delay_s))
        level = RETRY_LEVELS[min(i, len(RETRY_LEVELS) - 1)]
        return self.retry(level), level

    @property
    def retry_topics(self) -> list[str]:
        return [self.retry(level) for level in RETRY_LEVELS]

    @property
    def dlq(self) -> str:
        return self._n("dlq")

    @property
    def label_events(self) -> str:
        return self._n("label-events")

    def lane_of(self, topic: str) -> str | None:
        last = topic.rsplit(".", 1)[-1]
        return last if last in LANES else None

    def lane_rank(self, tp: tuple[str, int]) -> int:
        return 1 if self.lane_of(tp[0]) == "backfill" else 0

    def tier_of(self, topic: str) -> str | None:
        parts = topic.split(".")
        return parts[-2] if len(parts) >= 3 and parts[-3] == "model-calls" else None

    def all(self) -> list[str]:
        out = [self.label_requests(lane) for lane in LANES]
        out += [self.model_calls(t, lane) for t in TIERS for lane in LANES]
        out += [self.model_results(lane) for lane in LANES]
        out += self.retry_topics + [self.dlq, self.label_events]
        return out


def _check(value: str, allowed: tuple[str, ...]) -> None:
    if value not in allowed:
        raise ValueError(f"{value!r} is not one of {allowed}")


@dataclass(frozen=True)
class TopicSpec:
    name: str
    partitions: int
    replication_factor: int
    config: dict[str, str] = field(default_factory=dict)


def load_specs(
    prefix: str = "labeler",
    path: Path = TOPICS_FILE,
    *,
    replication_factor: int | None = None,
    min_insync_replicas: int | None = None,
    partitions: int | None = None,
) -> list[TopicSpec]:
    doc = yaml.safe_load(Path(path).read_text())
    defaults = doc.get("defaults", {})
    base_cfg = {str(k): str(v) for k, v in (defaults.get("config") or {}).items()}
    names = TopicNames(prefix)
    declared = {f"{prefix}.{name}": spec for name, spec in (doc.get("topics") or {}).items()}
    missing = sorted(set(names.all()) - set(declared))
    if missing:
        raise ValueError(f"{path} does not declare {missing}")
    out = []
    for name in names.all():
        spec = declared[name] or {}
        cfg = base_cfg | {str(k): str(v) for k, v in (spec.get("config") or {}).items()}
        rf = int(replication_factor or spec.get("replication_factor") or defaults.get("replication_factor", 1))
        if min_insync_replicas is not None:
            cfg["min.insync.replicas"] = str(min_insync_replicas)
        if int(cfg.get("min.insync.replicas", "1")) > rf:
            cfg["min.insync.replicas"] = str(rf)
        out.append(TopicSpec(name, int(partitions or spec["partitions"]), rf, cfg))
    return out


def plan(admin: Any, specs: list[TopicSpec]) -> list[dict[str, Any]]:
    have = admin.describe([s.name for s in specs])
    actions = []
    for s in specs:
        cur = have.get(s.name)
        if cur is None:
            actions.append({"topic": s.name, "action": "create", "partitions": s.partitions, "replication_factor": s.replication_factor, "config": s.config})
            continue
        step: dict[str, Any] = {"topic": s.name, "action": "none"}
        if cur["partitions"] < s.partitions:
            step |= {"action": "update", "partitions": {"from": cur["partitions"], "to": s.partitions}}
        elif cur["partitions"] > s.partitions:
            step["note"] = f"has {cur['partitions']} partitions, spec {s.partitions}: never lowered"
        changed = {k: {"from": cur["config"].get(k), "to": v} for k, v in s.config.items() if cur["config"].get(k) != v}
        if changed:
            step |= {"action": "update", "config": changed}
        actions.append(step)
    return actions


def apply(admin: Any, specs: list[TopicSpec]) -> list[dict[str, Any]]:
    actions = plan(admin, specs)
    by_name = {s.name: s for s in specs}
    admin.create([by_name[a["topic"]] for a in actions if a["action"] == "create"])
    for a in actions:
        if a["action"] != "update":
            continue
        if "partitions" in a:
            admin.add_partitions(a["topic"], a["partitions"]["to"])
        if "config" in a:
            admin.set_config(a["topic"], by_name[a["topic"]].config)
    return actions
