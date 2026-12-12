from __future__ import annotations

import os
from collections.abc import Mapping
from dataclasses import dataclass
from functools import lru_cache
from pathlib import Path
from typing import Any

import yaml

from labeler import REPO_ROOT
from labeler.schemas import META_FIELDS, TEXT_FIELDS, Posting

SOURCES_YAML = REPO_ROOT / "config" / "sources.yaml"
DEFAULT_SOURCE = "api"
DATASET_CONTRACTS_ENV = "LABELER_DATASET_CONTRACTS"
FIELDS: tuple[str, ...] = (*TEXT_FIELDS, *META_FIELDS)
BOOL_FIELDS: frozenset[str] = frozenset(f for f in FIELDS if Posting.model_fields[f].default is False)
STRING_FIELDS: tuple[str, ...] = tuple(f for f in FIELDS if f not in BOOL_FIELDS)
ROW_COLUMNS: tuple[str, ...] = ("job_id", *FIELDS)


class UnknownSource(ValueError):
    ...


@dataclass(frozen=True)
class SourceContract:
    name: str
    omits: frozenset[str]
    description: str = ""

    def provides(self, field: str) -> bool:
        return field not in self.omits


def _load(path: Path) -> tuple[dict[str, SourceContract], dict[str, str]]:
    doc = yaml.safe_load(path.read_text()) or {}
    out: dict[str, SourceContract] = {}
    for name, spec in (doc.get("sources") or {}).items():
        omits = frozenset(spec.get("omits") or [])
        unknown = sorted(omits - set(FIELDS))
        if unknown:
            raise ValueError(f"{path}: source {name!r} omits unknown fields {unknown}")
        if "job_id" in omits or "description" in omits:
            raise ValueError(f"{path}: source {name!r} may not omit job_id or description")
        out[str(name)] = SourceContract(str(name), omits, " ".join(str(spec.get("description", "")).split()))
    if doc.get("default", DEFAULT_SOURCE) != DEFAULT_SOURCE or DEFAULT_SOURCE not in out or out[DEFAULT_SOURCE].omits:
        raise ValueError(f"{path}: the default source {DEFAULT_SOURCE!r} must exist and omit nothing")
    datasets = {str(k): str(v) for k, v in (doc.get("datasets") or {}).items()}
    bad = sorted(v for v in datasets.values() if v not in out)
    if bad:
        raise ValueError(f"{path}: datasets name unknown sources {bad}")
    return out, datasets


@lru_cache(maxsize=1)
def _registry() -> tuple[dict[str, SourceContract], dict[str, str]]:
    return _load(SOURCES_YAML)


def contracts() -> dict[str, SourceContract]:
    return dict(_registry()[0])


def contract(source: str | None) -> SourceContract:
    name = source or DEFAULT_SOURCE
    try:
        return _registry()[0][name]
    except KeyError:
        raise UnknownSource(f"unknown source {name!r}; registered: {', '.join(sorted(_registry()[0]))}") from None


def contract_of_stored(source: str | None) -> SourceContract:
    return _registry()[0].get(source or DEFAULT_SOURCE) or _registry()[0][DEFAULT_SOURCE]


def dataset_contracts_on() -> bool:
    return os.environ.get(DATASET_CONTRACTS_ENV, "on").strip().lower() not in ("off", "0", "false", "no")


def contract_of_dataset(dataset: str | None) -> str | None:
    if not dataset or not dataset_contracts_on():
        return None
    return _registry()[1].get(dataset)


def _blank(value: object) -> bool:
    return value is None or value is False or (isinstance(value, str) and not value.strip())


def apply_contract(posting: Posting, source: str | None) -> Posting:
    c = contract(source)
    updates: dict[str, object] = {}
    for f in FIELDS:
        value = getattr(posting, f)
        if f in c.omits:
            if value is not None and _blank(value):
                updates[f] = None
        elif value is None:
            updates[f] = False if f in BOOL_FIELDS else ""
    return posting.model_copy(update=updates) if updates else posting


def posting_from_row(row: Mapping[str, Any]) -> Posting:
    p = Posting(**{c: row[c] for c in ROW_COLUMNS if c in row})
    name = contract_of_dataset(row.get("source")) if "source" in row else None
    return apply_contract(p, name) if name else p


def not_provided(posting: Posting) -> list[str]:
    return [f for f in FIELDS if getattr(posting, f) is None]
