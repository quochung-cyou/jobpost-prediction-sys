from __future__ import annotations

from fastapi import APIRouter, Depends, FastAPI, HTTPException, Request
from fastapi.responses import JSONResponse
from pydantic import BaseModel, Field

from labeler.app.analyst import filters, review, search
from labeler.app.auth import require
from labeler.app.db import Database, now_iso
from labeler.app.policy_store import PolicyStore, policy_from_row
from labeler.app.repositories import ReviewRepo
from labeler.app.settings import Principal, Settings
from labeler.schemas import Label

LIST_EXTRA = ("sort", "limit", "cursor")


class ReviewBody(BaseModel):
    decision: Label
    sections: list[str] = Field(default_factory=list)
    note: str = Field("", max_length=4000)
    label_id: int
    content_hash: str = Field(min_length=1, max_length=64)


def _err(status: int, loc: list[str], msg: str, type_: str = "value_error") -> HTTPException:
    return HTTPException(status, [{"loc": loc, "msg": msg, "type": type_}])


def _policy_facts(c) -> tuple[set[str], set[str]]:
    store = PolicyStore(c)
    versions = {p["version"] for p in store.list()}
    sections: set[str] = set()
    for v in versions:
        row = store.maybe_row(v)
        if row is not None:
            sections |= set(policy_from_row(row).section_ids)
    return sections, versions


def install(app: FastAPI, settings: Settings, db: Database) -> None:
    app.include_router(build_router(settings, db))

    @app.exception_handler(review.ReviewConflict)
    async def _conflict(_request: Request, exc: review.ReviewConflict):
        return JSONResponse(status_code=exc.status_code, content={"detail": exc.detail()})

    @app.exception_handler(filters.FilterError)
    async def _filter_error(_request: Request, exc: filters.FilterError):
        return JSONResponse(status_code=422, content={"detail": exc.errors})


def build_router(settings: Settings, db: Database) -> APIRouter:
    r = APIRouter()

    def query_filter(request: Request, extra: tuple[str, ...] = LIST_EXTRA) -> tuple[filters.Filter, dict[str, list[str]]]:
        sections, versions = _policy_facts(db.conn())
        return filters.parse(request.query_params.multi_items(), allowed_extra=extra, known_sections=sections, known_versions=versions)

    def one(extra: dict[str, list[str]], key: str) -> str | None:
        vals = extra.get(key) or []
        if len(vals) > 1:
            raise _err(422, ["query", key], f"{key} takes one value")
        return vals[0] if vals else None

    @r.get("/v1/labels")
    def list_labels(request: Request, _who: Principal = Depends(require("read"))):
        f, extra = query_filter(request)
        sort = one(extra, "sort") or "newest"
        if sort not in filters.SORTS:
            raise _err(422, ["query", "sort"], f"sort must be one of {list(filters.SORTS)}", "enum")
        raw_limit = one(extra, "limit") or "50"
        if not raw_limit.isdigit() or not 1 <= int(raw_limit) <= 200:
            raise _err(422, ["query", "limit"], "limit must be an integer from 1 to 200", "int_parsing")
        return search.list_items(db.conn(), f, sort=sort, limit=int(raw_limit), cursor=one(extra, "cursor"), now=now_iso())

    @r.get("/v1/labels:grammar")
    def grammar(_who: Principal = Depends(require("read"))):
        return filters.describe()

    @r.get("/v1/labels:facets")
    def facet_counts(request: Request, _who: Principal = Depends(require("read"))):
        f, extra = query_filter(request, extra=("facets",))
        names = [n.strip() for v in extra.get("facets", []) for n in v.split(",") if n.strip()] or list(filters.FACET_KEYS)
        bad = [n for n in names if n not in filters.FACET_KEYS]
        if bad:
            raise _err(422, ["query", "facets"], f"unknown facets {bad}; facets are {list(filters.FACET_KEYS)}", "enum")
        return search.facets(db.conn(), f, names, now_iso()) | {"filter": f.canonical()}

    @r.post("/v1/labels/{job_id}/review")
    def submit_review(job_id: str, body: ReviewBody, who: Principal = Depends(require("review"))):
        if body.decision == Label.VIOLATING and not body.sections:
            raise _err(422, ["body", "sections"], "a VIOLATING decision must cite a section")
        with db.write() as c:
            _posting, label_row = review.check(c, job_id=job_id, label_id=body.label_id, content_hash=body.content_hash)
            if body.decision.value != label_row["label"] and not body.note.strip():
                raise _err(422, ["body", "note"], f"overturning the model label {label_row['label']} needs a note saying why", "missing")
            pol = PolicyStore(c).maybe_row(label_row["policy_version"])
            if pol is not None:
                known = policy_from_row(pol).section_ids
                unknown = [s for s in body.sections if s not in known]
                if unknown:
                    raise _err(422, ["body", "sections"], f"unknown sections {unknown} for policy {pol['version']}")
            return ReviewRepo(c).add(job_id=job_id, label_row=label_row, decision=body.decision.value, sections=body.sections,
                                     note=body.note, reviewer=who.name)

    return r
