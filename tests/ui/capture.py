from __future__ import annotations

import argparse
import datetime as dt
import sys
import time
from pathlib import Path
from typing import Any

import httpx

from labeler import REPO_ROOT
from tests.ui.mockdata import MOCK_DIR, write

SORTS = ["newest", "oldest", "recently_labeled", "confidence_asc", "confidence_desc", "risk_desc", "risk_asc", "review_first"]
LABELS = ["VIOLATING", "ALLOWED", "NEEDS_REVIEW"]
FACETS = "label,section"
PAGE = 200
UNFINISHED_DRY_RUN = ("queued", "running")


class Api:
    def __init__(self, url: str, token: str | None) -> None:
        headers = {"Accept": "application/json"} | ({"Authorization": f"Bearer {token}"} if token else {})
        self.http = httpx.Client(base_url=url.rstrip("/") + "/", headers=headers, timeout=60)

    def get(self, path: str, **params: Any) -> Any:
        res = self.http.get(path, params={k: v for k, v in params.items() if v is not None})
        res.raise_for_status()
        return res.json()


def busy(api: Api, expect: list[str]) -> list[str]:
    out = []
    q = api.get("v1/stats")["queue"]
    if q["live"] or q["backfill"]:
        out.append(f"queue live {q['live']}, backfill {q['backfill']}")
    for r in api.get("v1/dry-runs"):
        if r["status"] in UNFINISHED_DRY_RUN:
            out.append(f"dry run #{r['id']} {r['status']} ({r['done'] + r['failed']} of {r['total']})")
    for job_id in expect:
        res = api.http.get(f"v1/postings/{job_id}")
        if res.status_code == 404 or res.json().get("label_state") != "labeled":
            out.append(f"posting {job_id} not labeled yet")
    return out


def wait_idle(api: Api, expect: list[str], timeout_s: float) -> None:
    t0 = time.monotonic()
    while True:
        doing = busy(api, expect)
        if not doing:
            return
        if time.monotonic() - t0 > timeout_s:
            raise SystemExit(f"the stack is still busy after {timeout_s:.0f} s: {'; '.join(doing)}")
        print("waiting:", "; ".join(doing), flush=True)
        time.sleep(5)


def all_rows(api: Api, sort: str, **query: Any) -> list[dict[str, Any]]:
    rows: list[dict[str, Any]] = []
    cursor = None
    while True:
        page = api.get("v1/labels", sort=sort, limit=PAGE, cursor=cursor, **query)
        rows += page["items"]
        cursor = page["next_cursor"]
        if not cursor:
            return rows


def capture(api: Api) -> dict[str, Any]:
    rows = all_rows(api, "newest")
    postings = {r["job_id"]: api.get(f"v1/postings/{r['job_id']}") for r in rows}
    summaries = api.get("v1/policies")
    versions = {s["version"]: api.get(f"v1/policies/{s['version']}") for s in summaries}
    diffs = {v: api.get(f"v1/policies/{v}/diff") for v, p in versions.items() if p.get("parent_version")}
    listed = api.get("v1/dry-runs")
    runs = [api.get(f"v1/dry-runs/{r['id']}") for r in sorted(listed, key=lambda r: r["id"])]
    items = {str(run["id"]): {c["job_id"]: api.get(f"v1/dry-runs/{run['id']}/items/{c['job_id']}") for c in run["changed"]}
             for run in runs}
    for run in runs:
        if run["changed_total"] > len(run["changed"]):
            raise SystemExit(f"dry run #{run['id']} lists {len(run['changed'])} of its {run['changed_total']} changes")
    relabels = api.get("v1/relabel")
    if len(relabels) > 1:
        raise SystemExit(f"{len(relabels)} re-labels: the mock server holds one (web/src/lib/mock/governance.ts)")
    relabel = api.get(f"v1/relabel/{relabels[0]['id']}") if relabels else {}
    sections = sorted({s["id"] for p in versions.values() for s in p["sections"]})
    facet_queries: list[dict[str, str]] = [{}] + [{"label": lbl} for lbl in LABELS] + [{"section": s} for s in sections]
    answers = {
        "facets": [{"query": q, "answer": api.get("v1/labels:facets", facets=FACETS, **q)} for q in facet_queries],
        "orders": {sort: [r["job_id"] for r in all_rows(api, sort)] for sort in SORTS},
        "dry_runs": listed,
        "gates": {v: api.get(f"v1/policies/{v}/gate") for v in versions},
    }
    return {
        "labels": {"items": rows, "next_cursor": None, "sort": "newest", "stable": True},
        "postings": postings,
        "policies": summaries,
        "policy_versions": versions,
        "policy_diffs": diffs,
        "dry_runs": {"runs": runs, "items": items},
        "relabel": relabel,
        "stats": api.get("v1/stats"),
        "health": api.get("v1/health"),
        "drift": api.get("v1/drift"),
        "api_answers": answers,
    }


def failures(data: dict[str, Any]) -> list[str]:
    out = []
    q = data["stats"]["queue"]
    if q.get("failed"):
        out.append(f"{q['failed']} dead-lettered items")
    out += [f"dry run #{r['id']}: {r['failed']} failed items" for r in data["dry_runs"]["runs"] if r.get("failed")]
    out += [f"posting {j}: errors {p['result']['errors']}" for j, p in data["postings"].items() if (p.get("result") or {}).get("errors")]
    return out


def meta(data: dict[str, Any], args: argparse.Namespace) -> dict[str, Any]:
    postings = data["postings"]
    reviews = sum(len(p.get("reviews") or []) for p in postings.values())
    runs = data["dry_runs"]["runs"]
    return {
        "kind": "recorded",
        "captured_at": dt.datetime.now(dt.UTC).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "source": args.source,
        "commit": args.commit,
        "tool": "python -m tests.ui.capture",
        "added": args.added,
        "reviews": reviews,
        "counts": {
            "labels": len(data["labels"]["items"]),
            "postings": len(postings),
            "injection": sorted(j for j, p in postings.items() if (p.get("result") or {}).get("injection_flags")),
            "policies": {s["version"]: s["status"] for s in data["policies"]},
            "dry_runs": [{"id": r["id"], "policy_version": r["policy_version"], "sample": r["sample"], "total": r["total"],
                          "changed": r["changed_total"], "failed": r["failed"]} for r in runs],
            "relabels": 1 if data["relabel"] else 0,
            "workers": len(data["health"].get("workers") or []),
        },
    }


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--url", required=True, help="the API, e.g. http://127.0.0.1:18000")
    ap.add_argument("--token", help="a bearer token of an analyst with policy_admin (auth on); none with auth off")
    ap.add_argument("--out", type=Path, default=MOCK_DIR)
    ap.add_argument("--expect", default="", help="comma-separated job ids that must be labeled before the capture")
    ap.add_argument("--wait", type=float, default=900, help="seconds to wait for an idle stack")
    ap.add_argument("--source", default="", help="the stack the answers come from (meta.json)")
    ap.add_argument("--commit", default="", help="the commit the stack's image was built from (meta.json)")
    ap.add_argument("--added", action="append", default=[], help="what was sent to the stack beyond its seed, and how (meta.json)")
    ap.add_argument("--allow-failed", action="store_true", help="capture a stack with failed work")
    ap.add_argument("--wait-only", action="store_true", help="only wait for an idle stack (e.g. the seed's dry run), write nothing")
    args = ap.parse_args(argv)
    api = Api(args.url, args.token)
    expect = [x.strip() for x in args.expect.split(",") if x.strip()]
    wait_idle(api, expect, args.wait)
    if args.wait_only:
        print("idle")
        return 0
    data = capture(api)
    problems = failures(data)
    if problems and not args.allow_failed:
        print("not captured, the stack has failed work:", "; ".join(problems), file=sys.stderr)
        return 1
    reviews = sum(len(p.get("reviews") or []) for p in data["postings"].values())
    if reviews and not any("review" in a for a in args.added):
        print(f"not captured: {reviews} reviews in the data, and no --added says who made them", file=sys.stderr)
        return 1
    if busy(api, expect):
        print("the stack started new work during the capture; run it again", file=sys.stderr)
        return 1
    data["meta"] = meta(data, args)
    args.out.mkdir(parents=True, exist_ok=True)
    for name, value in data.items():
        write(args.out / f"{name}.json", value)
    out = args.out.relative_to(REPO_ROOT) if args.out.is_relative_to(REPO_ROOT) else args.out
    c = data["meta"]["counts"]
    print(f"wrote {len(data)} files to {out}: {c['labels']} labels, {len(c['policies'])} policy versions, "
          f"{len(c['dry_runs'])} dry runs, {data['meta']['reviews']} reviews, injection {c['injection']}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
