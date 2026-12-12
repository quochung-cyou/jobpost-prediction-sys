from __future__ import annotations

import json
import os
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from labeler import REPO_ROOT
from labeler.app.db import DEFAULT_DATABASE_URL

DEFAULT_ENGINE = "labeler.pipeline:build_cascade"
ROLES = ("marketplace", "analyst", "policy_admin")


def _env(name: str, default: str = "") -> str:
    return os.environ.get(name, default).strip()


def _float(name: str, default: float) -> float:
    raw = _env(name)
    return float(raw) if raw else default


def _int(name: str, default: int) -> int:
    raw = _env(name)
    return int(raw) if raw else default


def _bool(name: str, default: bool) -> bool:
    raw = _env(name).lower()
    if not raw:
        return default
    if raw in ("1", "true", "on", "yes"):
        return True
    if raw in ("0", "false", "off", "no"):
        return False
    raise ValueError(f"{name} must be on/off, got {raw!r}")


def secret_env(name: str) -> str:
    path = _env(name + "_FILE")
    if path:
        return Path(path).read_text(encoding="utf-8").strip()
    return _env(name)


def load_secret_files() -> None:
    for name in ("LABELER_BOUNDARY_KEY",):
        if _env(name + "_FILE"):
            os.environ[name] = secret_env(name)


@dataclass(frozen=True)
class Principal:
    name: str
    role: str
    kid: str = ""
    not_before: float | None = None
    not_after: float | None = None
    roles: tuple[str, ...] = ()

    def invalid_at(self, t: float) -> str | None:
        if self.not_before is not None and t < self.not_before:
            return "not valid yet"
        if self.not_after is not None and t >= self.not_after:
            return "expired"
        return None


DEFAULT_ISSUER = "http://localhost:8080/realms/docket"


@dataclass(frozen=True)
class OidcSettings:
    issuer: str = DEFAULT_ISSUER
    jwks_url: str = ""
    audience: str = "docket-api"
    clients: tuple[str, ...] = ("docket-web", "marketplace")
    ui_client_id: str = "docket-web"
    ui_authority: str = ""
    leeway_seconds: float = 30.0
    jwks_ttl_seconds: float = 300.0
    jwks_min_refresh_seconds: float = 10.0
    jwks_timeout_seconds: float = 5.0

    @property
    def certs_url(self) -> str:
        return self.jwks_url or self.issuer.rstrip("/") + "/protocol/openid-connect/certs"

    @property
    def authority(self) -> str:
        return self.ui_authority or self.issuer

    @classmethod
    def from_env(cls) -> OidcSettings:
        d = cls()
        clients = _env("LABELER_OIDC_CLIENTS", ",".join(d.clients))
        return cls(
            issuer=_env("LABELER_OIDC_ISSUER", d.issuer) or d.issuer,
            jwks_url=_env("LABELER_OIDC_JWKS_URL"),
            audience=_env("LABELER_OIDC_AUDIENCE", d.audience),
            clients=tuple(c.strip() for c in clients.split(",") if c.strip()),
            ui_client_id=_env("LABELER_OIDC_UI_CLIENT_ID", d.ui_client_id) or d.ui_client_id,
            ui_authority=_env("LABELER_OIDC_UI_AUTHORITY"),
            leeway_seconds=_float("LABELER_OIDC_LEEWAY_SECONDS", d.leeway_seconds),
            jwks_ttl_seconds=_float("LABELER_OIDC_JWKS_TTL_SECONDS", d.jwks_ttl_seconds),
            jwks_min_refresh_seconds=_float("LABELER_OIDC_JWKS_MIN_REFRESH_SECONDS", d.jwks_min_refresh_seconds),
            jwks_timeout_seconds=_float("LABELER_OIDC_JWKS_TIMEOUT_SECONDS", d.jwks_timeout_seconds),
        )


TRANSPORTS = ("db", "kafka")


def _json_env(name: str, default: Any) -> Any:
    raw = _env(name)
    return json.loads(raw) if raw else default


@dataclass(frozen=True)
class JobSettings:
    transport: str = "db"
    bootstrap: str = ""
    topic_prefix: str = "labeler"
    replication_factor: int = 0
    min_insync_replicas: int = 0
    partitions: int = 0
    session_timeout_ms: int = 10_000
    message_max_bytes: int = 900_000
    topics_wait_s: float = 120.0
    model_worker_concurrency: int = 32
    orchestrator_concurrency: int = 8
    consumer_buffer: int = 256
    call_max_attempts: int = 4
    call_backoff_base_s: float = 1.0
    call_backoff_cap_s: float = 30.0
    call_grace_s: float = 15.0
    call_reissues: int = 2
    max_age_s: float = 1800.0
    hold_backoff_base_s: float = 15.0
    hold_backoff_cap_s: float = 300.0
    backfill_max_age_s: float = 21600.0
    hold_reruns: int = 3
    hold_rerun_interval_s: float = 60.0
    hold_rerun_min_age_s: float = 60.0
    recovery_quiet_s: float = 60.0
    call_lease_s: float = 20.0
    breaker_failures: int = 5
    breaker_cooldown_s: float = 30.0
    breaker_max_cooldown_s: float = 300.0
    breaker_probes: int = 1
    tier1_max_rate: float = 20.4
    tier2_max_rate: float = 62.4
    model_routes: dict[str, list[dict[str, str]]] = field(default_factory=dict)
    reconcile_after_s: float = 300.0
    sweep_interval_s: float = 1.0
    status_interval_s: float = 5.0
    drain_s: float = 60.0
    admit_window_live: int = 64
    admit_window_backfill: int = 64

    @classmethod
    def from_env(cls) -> JobSettings:
        transport = (_env("LABELER_TRANSPORT", "db") or "db").lower()
        if transport not in TRANSPORTS:
            raise ValueError(f"LABELER_TRANSPORT must be one of {TRANSPORTS}, got {transport!r}")
        routes = _json_env("LABELER_MODEL_ROUTES", {})
        if not isinstance(routes, dict):
            raise TypeError("LABELER_MODEL_ROUTES must be a JSON object {model_key: [route, ...]}")
        return cls(
            transport=transport,
            bootstrap=_env("LABELER_KAFKA_BOOTSTRAP"),
            topic_prefix=_env("LABELER_KAFKA_TOPIC_PREFIX", "labeler") or "labeler",
            replication_factor=_int("LABELER_KAFKA_REPLICATION_FACTOR", 0),
            min_insync_replicas=_int("LABELER_KAFKA_MIN_INSYNC_REPLICAS", 0),
            partitions=_int("LABELER_KAFKA_PARTITIONS", 0),
            session_timeout_ms=_int("LABELER_KAFKA_SESSION_TIMEOUT_MS", 10_000),
            message_max_bytes=_int("LABELER_KAFKA_MESSAGE_MAX_BYTES", 900_000),
            topics_wait_s=_float("LABELER_KAFKA_TOPICS_WAIT_SECONDS", 120.0),
            model_worker_concurrency=_int("LABELER_MODEL_WORKER_CONCURRENCY", 32),
            orchestrator_concurrency=_int("LABELER_ORCHESTRATOR_CONCURRENCY", 8),
            consumer_buffer=_int("LABELER_CONSUMER_BUFFER", 256),
            call_max_attempts=_int("LABELER_CALL_MAX_ATTEMPTS", 4),
            call_backoff_base_s=_float("LABELER_CALL_BACKOFF_BASE_SECONDS", 1.0),
            call_backoff_cap_s=_float("LABELER_CALL_BACKOFF_CAP_SECONDS", 30.0),
            call_grace_s=_float("LABELER_CALL_GRACE_SECONDS", 15.0),
            call_reissues=_int("LABELER_CALL_REISSUES", 2),
            max_age_s=_float("LABELER_POSTING_MAX_AGE_SECONDS", 1800.0),
            hold_backoff_base_s=_float("LABELER_HOLD_BACKOFF_BASE_SECONDS", 15.0),
            hold_backoff_cap_s=_float("LABELER_HOLD_BACKOFF_CAP_SECONDS", 300.0),
            backfill_max_age_s=_float("LABELER_BACKFILL_MAX_AGE_SECONDS", 21600.0),
            hold_reruns=_int("LABELER_HOLD_RERUNS", 3),
            hold_rerun_interval_s=_float("LABELER_HOLD_RERUN_INTERVAL_SECONDS", 60.0),
            hold_rerun_min_age_s=_float("LABELER_HOLD_RERUN_MIN_AGE_SECONDS", 60.0),
            recovery_quiet_s=_float("LABELER_RECOVERY_QUIET_SECONDS", 60.0),
            call_lease_s=_float("LABELER_CALL_LEASE_SECONDS", 20.0),
            breaker_failures=_int("LABELER_BREAKER_FAILURES", 5),
            breaker_cooldown_s=_float("LABELER_BREAKER_COOLDOWN_SECONDS", 30.0),
            breaker_max_cooldown_s=_float("LABELER_BREAKER_MAX_COOLDOWN_SECONDS", 300.0),
            breaker_probes=_int("LABELER_BREAKER_PROBES", 1),
            tier1_max_rate=_float("LABELER_TIER1_MAX_RATE", 20.4),
            tier2_max_rate=_float("LABELER_TIER2_MAX_RATE", 62.4),
            model_routes=routes,
            reconcile_after_s=_float("LABELER_RECONCILE_AFTER_SECONDS", 300.0),
            sweep_interval_s=_float("LABELER_SWEEP_INTERVAL_SECONDS", 1.0),
            status_interval_s=_float("LABELER_STATUS_INTERVAL_SECONDS", 5.0),
            drain_s=_float("LABELER_DRAIN_SECONDS", 60.0),
            admit_window_live=_int("LABELER_ADMIT_WINDOW_LIVE", 64),
            admit_window_backfill=_int("LABELER_ADMIT_WINDOW_BACKFILL", 64),
        )

    @property
    def kafka(self) -> bool:
        return self.transport == "kafka"

    def max_rate(self, tier: str) -> float:
        return self.tier1_max_rate if tier == "tier1" else self.tier2_max_rate

    def admit_window(self, lane: str) -> int:
        return self.admit_window_live if lane == "live" else self.admit_window_backfill


@dataclass(frozen=True)
class GovernanceSettings:
    chunk_size: int = 1000
    lookahead_chunks: int = 4
    drive_budget_seconds: float = 1.0
    drive_interval_seconds: float = 5.0
    error_max_share: float = 0.01

    @classmethod
    def from_env(cls) -> GovernanceSettings:
        return cls(
            chunk_size=_int("LABELER_RELABEL_CHUNK", 1000),
            lookahead_chunks=_int("LABELER_RELABEL_LOOKAHEAD_CHUNKS", 4),
            drive_budget_seconds=_float("LABELER_RELABEL_DRIVE_SECONDS", 1.0),
            drive_interval_seconds=_float("LABELER_RELABEL_DRIVE_INTERVAL_SECONDS", 5.0),
            error_max_share=_float("LABELER_RELABEL_ERROR_MAX_SHARE", 0.01),
        )


@dataclass(frozen=True)
class Settings:
    database_url: str = field(default=DEFAULT_DATABASE_URL, repr=False)
    engine: str = DEFAULT_ENGINE
    engine_kwargs: dict[str, Any] = field(default_factory=dict)
    auth: bool = True
    oidc: OidcSettings = field(default_factory=OidcSettings)
    worker_threads: int = 8
    lease_seconds: float = 120.0
    max_attempts: int = 5
    backoff_base_seconds: float = 2.0
    backoff_max_seconds: float = 300.0
    backoff_jitter: float = 0.2
    backfill_max_share: float = 0.5
    backfill_rate: float = 0.0
    poll_interval_seconds: float = 0.05
    heartbeat_seconds: float = 5.0
    engine_retry_seconds: float = 30.0
    batch_max: int = 1000
    max_posting_chars: int = 100_000
    dry_run_max: int = 1000
    seed_runs: tuple[str, ...] = ()
    seed_publish: tuple[str, ...] = ()
    seed_dry_run: tuple[str, ...] = ()
    home: Path = REPO_ROOT
    jobs: JobSettings = field(default_factory=lambda: JobSettings())
    governance: GovernanceSettings = field(default_factory=GovernanceSettings)

    @classmethod
    def from_env(cls) -> Settings:
        load_secret_files()
        kwargs_raw = _env("LABELER_ENGINE_KWARGS", "{}") or "{}"
        engine_kwargs = json.loads(kwargs_raw)
        if not isinstance(engine_kwargs, dict):
            raise TypeError("LABELER_ENGINE_KWARGS must be a JSON object")
        database_url = secret_env("LABELER_DATABASE_URL") or DEFAULT_DATABASE_URL
        return cls(
            database_url=database_url,
            engine=_env("LABELER_ENGINE", DEFAULT_ENGINE) or DEFAULT_ENGINE,
            engine_kwargs=engine_kwargs,
            auth=_bool("LABELER_AUTH", True),
            oidc=OidcSettings.from_env(),
            worker_threads=_int("LABELER_WORKER_THREADS", 8),
            lease_seconds=_float("LABELER_LEASE_SECONDS", 120.0),
            max_attempts=_int("LABELER_MAX_ATTEMPTS", 5),
            backoff_base_seconds=_float("LABELER_BACKOFF_BASE_SECONDS", 2.0),
            backoff_max_seconds=_float("LABELER_BACKOFF_MAX_SECONDS", 300.0),
            backoff_jitter=_float("LABELER_BACKOFF_JITTER", 0.2),
            backfill_max_share=_float("LABELER_BACKFILL_MAX_SHARE", 0.5),
            backfill_rate=_float("LABELER_BACKFILL_RATE", 0.0),
            poll_interval_seconds=_float("LABELER_POLL_INTERVAL_SECONDS", 0.05),
            heartbeat_seconds=_float("LABELER_HEARTBEAT_SECONDS", 5.0),
            engine_retry_seconds=_float("LABELER_ENGINE_RETRY_SECONDS", 30.0),
            batch_max=_int("LABELER_BATCH_MAX", 1000),
            max_posting_chars=_int("LABELER_MAX_POSTING_CHARS", 100_000),
            dry_run_max=_int("LABELER_DRY_RUN_MAX", 1000),
            seed_runs=tuple(s.strip() for s in _env("LABELER_SEED_RUNS").split(",") if s.strip()),
            seed_publish=tuple(s.strip() for s in _env("LABELER_SEED_PUBLISH").split(",") if s.strip()),
            seed_dry_run=tuple(s.strip() for s in _env("LABELER_SEED_DRY_RUN").split(",") if s.strip()),
            home=REPO_ROOT,
            jobs=JobSettings.from_env(),
            governance=GovernanceSettings.from_env(),
        )

    def engine_label(self) -> str:
        return self.engine + (f" {json.dumps(self.engine_kwargs, sort_keys=True)}" if self.engine_kwargs else "")


ENVIRONMENTS = ("dev", "production")


class UnsafeConfig(RuntimeError):
    ...


def environment() -> str:
    env = _env("LABELER_ENV", "dev").lower() or "dev"
    if env not in ENVIRONMENTS:
        raise UnsafeConfig(f"LABELER_ENV must be one of {', '.join(ENVIRONMENTS)}, got {env!r}")
    return env


def unsafe_config(settings: Settings) -> list[str]:
    from labeler.agent.prompt import DEV_BOUNDARY_KEY

    env = environment()
    mode = _env("LABELER_LLM_MODE", "replay").lower() or "replay"
    problems = []
    if not settings.auth and env == "production":
        problems.append("LABELER_AUTH=off (every caller would act as policy_admin)")
    elif not settings.auth and mode != "replay":
        problems.append(f"LABELER_AUTH=off is allowed only with LABELER_LLM_MODE=replay (it is {mode}): every caller would act as policy_admin")
    if env == "production":
        if mode == "record":
            problems.append("LABELER_LLM_MODE=record writes model answers into the replay cache; production runs live")
        if not settings.oidc.issuer.startswith("https://"):
            problems.append(f"LABELER_OIDC_ISSUER is not https ({settings.oidc.issuer}): tokens and keys would travel in the clear")
        if not settings.oidc.audience:
            problems.append("LABELER_OIDC_AUDIENCE is empty (a token issued for any client of the realm would be accepted)")
        key = secret_env("LABELER_BOUNDARY_KEY")
        if not key or key == DEV_BOUNDARY_KEY:
            problems.append("LABELER_BOUNDARY_KEY is unset or the public development key")
        if not settings.jobs.kafka:
            problems.append("LABELER_TRANSPORT=db (production runs model calls as Kafka jobs: LABELER_TRANSPORT=kafka)")
        elif settings.jobs.bootstrap.strip().lower() in ("", "memory"):
            problems.append("LABELER_KAFKA_BOOTSTRAP is unset or `memory` (the in-process bus keeps nothing across a restart)")
    return problems


def check_startup(settings: Settings, process: str) -> None:
    problems = unsafe_config(settings)
    if problems:
        raise UnsafeConfig(f"{process} refuses to start (LABELER_ENV={environment()}): " + "; ".join(problems))

