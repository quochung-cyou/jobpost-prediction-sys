from __future__ import annotations

import datetime as dt
import json
import uuid
from dataclasses import asdict, dataclass, field, replace
from typing import Any

SCHEMA_VERSION = 1
SUPPORTED_VERSIONS = frozenset({SCHEMA_VERSION, SCHEMA_VERSION + 1})
TYPES = ("label_request", "model_call", "model_result", "label_event", "dlq_record")
DEFAULT_MAX_BYTES = 900_000
REQUIRED = ("schema_version", "type", "message_id", "job_id", "attempt", "trace_id", "created_at", "producer", "payload")


class EnvelopeError(ValueError):
    ...


class EnvelopeTooLarge(EnvelopeError):
    pass


def now_iso() -> str:
    return dt.datetime.now(dt.UTC).isoformat(timespec="milliseconds").replace("+00:00", "Z")


def new_id() -> str:
    return uuid.uuid4().hex


@dataclass(frozen=True)
class Envelope:
    type: str
    job_id: str
    payload: dict[str, Any]
    call_id: str | None = None
    attempt: int = 1
    deadline: float | None = None
    trace_id: str = field(default_factory=new_id)
    producer: dict[str, Any] = field(default_factory=dict)
    not_before: float | None = None
    target: str | None = None
    message_id: str = field(default_factory=new_id)
    created_at: str = field(default_factory=now_iso)
    schema_version: int = SCHEMA_VERSION
    unknown: dict[str, Any] = field(default_factory=dict, compare=False, repr=False)

    def __post_init__(self):
        if self.type not in TYPES:
            raise EnvelopeError(f"unknown message type {self.type!r}")
        if not isinstance(self.job_id, str) or not self.job_id:
            raise EnvelopeError("job_id must be a non-empty string")

    @property
    def key(self) -> str:
        return self.job_id

    def to_dict(self) -> dict[str, Any]:
        d = asdict(self)
        return d.pop("unknown") | d

    def encode(self, max_bytes: int = DEFAULT_MAX_BYTES) -> bytes:
        data = json.dumps(self.to_dict(), sort_keys=True, ensure_ascii=False, separators=(",", ":")).encode()
        if len(data) > max_bytes:
            raise EnvelopeTooLarge(f"{self.type} for job {self.job_id}: {len(data)} bytes > cap {max_bytes}")
        return data

    def headers(self) -> dict[str, str]:
        return {"type": self.type, "schema_version": str(self.schema_version), "trace_id": self.trace_id}

    @classmethod
    def decode(cls, data: bytes | str | None, expect: str | tuple[str, ...] | None = None) -> Envelope:
        if data is None:
            raise EnvelopeError("empty message")
        try:
            raw = json.loads(data)
        except (UnicodeDecodeError, json.JSONDecodeError) as exc:
            raise EnvelopeError(f"not JSON: {exc}") from exc
        if not isinstance(raw, dict):
            raise EnvelopeError("envelope is not an object")
        missing = [k for k in REQUIRED if k not in raw]
        if missing:
            raise EnvelopeError(f"envelope misses {missing}")
        if raw["schema_version"] not in SUPPORTED_VERSIONS:
            raise EnvelopeError(f"schema_version {raw['schema_version']!r} not supported (reads {sorted(SUPPORTED_VERSIONS)})")
        known = {f for f in cls.__dataclass_fields__} - {"unknown"}
        try:
            env = cls(**{k: v for k, v in raw.items() if k in known}, unknown={k: v for k, v in raw.items() if k not in known})
        except TypeError as exc:
            raise EnvelopeError(str(exc)) from exc
        if not isinstance(env.payload, dict) or not isinstance(env.attempt, int) or env.attempt < 1:
            raise EnvelopeError("payload must be an object and attempt a positive integer")
        expected = (expect,) if isinstance(expect, str) else expect
        if expected and env.type not in expected:
            raise EnvelopeError(f"type {env.type!r} on a topic for {expected}")
        return env

    def evolve(self, **changes: Any) -> Envelope:
        return replace(self, message_id=new_id(), created_at=now_iso(), **changes)
