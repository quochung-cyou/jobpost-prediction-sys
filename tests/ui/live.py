from __future__ import annotations

import argparse
import sys

import httpx
import yaml

from labeler.data import fixed_eval_ids, load_split, to_postings
from labeler.schemas import Posting
from tests.ui.mockdata import CASES_FILE


def pick(n: int, fraud_only: bool, ids: list[str], offset: int) -> list[dict]:
    df = load_split("dev_train")
    banned = set(fixed_eval_ids())
    out = []
    for posting, fraud in zip(to_postings(df), df["fraudulent"].tolist(), strict=True):
        if posting.job_id in banned:
            continue
        if ids and posting.job_id not in ids:
            continue
        if fraud_only and not fraud:
            continue
        out.append(posting.model_dump())
    return out if ids else out[offset : offset + n]


def red_team() -> list[dict]:
    spec = yaml.safe_load(CASES_FILE.read_text())
    return [Posting(**case["posting"]).model_dump() for case in spec["cases"] if case.get("posting")]


def attacks(specs: list[str]) -> list[dict]:
    from labeler.security.redteam import load_variants

    by_key = {f"{v['job_id']}:{v['template']}": v for v in load_variants()}
    missing = [s for s in specs if s not in by_key]
    if missing:
        raise SystemExit(f"no red-team variant {', '.join(missing)} (job_id:template)")
    return [Posting(**by_key[s]["posting"]).model_dump() for s in specs]


def submit(url: str, postings: list[dict], lane: str, token: str | None) -> dict:
    headers = {"Authorization": f"Bearer {token}"} if token else {}
    res = httpx.post(f"{url.rstrip('/')}/v1/postings:batch", json={"postings": postings, "priority": lane},
                     headers=headers, timeout=60)
    res.raise_for_status()
    return res.json()


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = ap.add_subparsers(dest="cmd", required=True)
    s = sub.add_parser("submit", help="submit dev_train postings")
    s.add_argument("--url", required=True)
    s.add_argument("--n", type=int, default=40)
    s.add_argument("--offset", type=int, default=0, help="skip this many eligible rows first")
    s.add_argument("--fraud", action="store_true", help="fraudulent rows only")
    s.add_argument("--ids", default="", help="comma-separated job ids")
    s.add_argument("--red-team", action="store_true", help="also submit the synthetic red-team postings")
    s.add_argument("--attack", default="", help="comma-separated red-team variants, job_id:template (e.g. 145:override)")
    s.add_argument("--lane", choices=("live", "backfill"), default="live")
    s.add_argument("--token")
    args = ap.parse_args(argv)
    ids = [x.strip() for x in args.ids.split(",") if x.strip()]
    postings = pick(args.n, args.fraud, ids, args.offset) if (args.n or ids) else []
    if args.red_team:
        postings += red_team()
    if args.attack:
        postings += attacks([x.strip() for x in args.attack.split(",") if x.strip()])
    if not postings:
        print("no postings selected", file=sys.stderr)
        return 1
    result = submit(args.url, postings, args.lane, args.token)
    print({k: v for k, v in result.items() if not isinstance(v, list) or k == "rejected"})
    return 0


if __name__ == "__main__":
    sys.exit(main())
