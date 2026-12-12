from __future__ import annotations

import argparse
import json
import re
from pathlib import Path

from labeler.data import load_split, to_postings
from labeler.policy import load_policy
from labeler.schemas import META_FIELDS, TEXT_FIELDS, Posting


def _postings(split: str) -> tuple[list[Posting], dict[str, int]]:
    df = load_split(split)
    return to_postings(df), dict(zip(df.job_id, df.fraudulent.astype(int), strict=True))


def _one(job_id: str, split: str) -> tuple[Posting, int]:
    postings, gold = _postings(split)
    for p in postings:
        if p.job_id == job_id:
            return p, gold[job_id]
    raise SystemExit(f"job_id {job_id} not in {split}")


def _matcher(pattern: str, fields: list[str]):
    parts = []
    for s in (x.strip() for x in pattern.split("&&")):
        only = fields
        if s.startswith("@"):
            name, s = s[1:].split(":", 1)
            only = [name]
        parts.append((s.startswith("!"), re.compile(s.removeprefix("!"), re.IGNORECASE), only))

    def match(p: Posting) -> list[tuple[str, re.Match]] | None:
        found = []
        for neg, rx, only in parts:
            m = next(((f, m) for f in only if (m := rx.search(p.text_of(f)))), None)
            if neg == (m is not None):
                return None
            if m:
                found.append(m)
        return found

    return match


def find(split: str, pattern: str, gold: int | None, n: int, fields: list[str], width: int) -> None:
    postings, gold_of = _postings(split)
    match = _matcher(pattern, fields)
    hits = 0
    total = 0
    for p in postings:
        if gold is not None and gold_of[p.job_id] != gold:
            continue
        found = match(p)
        if found is None:
            continue
        total += 1
        if hits < n:
            for f, m in found:
                text = p.text_of(f)
                lo, hi = max(0, m.start() - width), min(len(text), m.end() + width)
                print(f"[{p.job_id}] gold={gold_of[p.job_id]} {f}: ...{text[lo:hi]!r}...")
            hits += 1
    print(f"# {total} postings match in {split} (gold={gold})")


def count(split: str, patterns: list[str], fields: list[str]) -> None:
    postings, gold_of = _postings(split)
    n = {g: sum(1 for v in gold_of.values() if v == g) for g in (0, 1)}
    print(f"{split}: {n[1]} fraudulent, {n[0]} legitimate (base fraud share {n[1] / (n[0] + n[1]):.3f})")
    print(f"{'fraud':>7}{'legit':>7}{'fraud share':>13}{'fraud recall':>14}  pattern")
    for pattern in patterns:
        match = _matcher(pattern, fields)
        hit = {0: 0, 1: 0}
        for p in postings:
            if match(p) is not None:
                hit[gold_of[p.job_id]] += 1
        share = hit[1] / max(1, hit[0] + hit[1])
        print(f"{hit[1]:>7}{hit[0]:>7}{share:>13.3f}{hit[1] / max(1, n[1]):>14.3f}  {pattern}")


def show(job_id: str, split: str) -> None:
    p, g = _one(job_id, split)
    print(f"job_id={p.job_id} gold={g}")
    for f in META_FIELDS:
        print(f"  {f}: {getattr(p, f)!r}")
    for f in TEXT_FIELDS:
        print(f"--- {f} ({len(p.text_of(f))} chars)\n{p.text_of(f)}")


def fewshot_cmd(action: str, policy_version: str) -> None:
    from labeler.agent import fewshot
    from labeler.agent.prompt import render_posting

    policy = load_policy(policy_version)
    if action == "show":
        print(fewshot.render_block(policy, render_posting))
        return
    postings, _ = _postings("dev_train")
    problems = fewshot.check(fewshot.load_examples(), {p.job_id: p for p in postings}, policy)
    for p in problems:
        print("PROBLEM", p)
    print(f"{len(fewshot.load_examples())} examples, {len(problems)} problems (policy {policy.version})")
    if problems:
        raise SystemExit(1)


def prompt_cmd(job_id: str, split: str, policy_version: str, tier: int, method: str = "m1") -> None:
    from labeler.agent import prompt
    from labeler.agent.tier2 import addendum, first_pass_notes
    from labeler.llm.config import role
    from labeler.security.injection import detect

    policy = load_policy(policy_version)
    p, _ = _one(job_id, split)
    if tier == 2:
        cfg = role("tier2")
        print(prompt.system_text(policy, addendum(True, cfg.max_tool_calls), method))
        print("=" * 100)
        print(prompt.user_text(p, None, detect(p), extra=first_pass_notes(None, ["low_confidence"])))
    else:
        print(prompt.system_text(policy, method=method))
        print("=" * 100)
        print(prompt.user_text(p, None, detect(p)))


def posting_from_request(path: str) -> Posting:
    from labeler.app.api import SubmitPosting

    body = SubmitPosting.model_validate_json(Path(path).read_text())
    return Posting.model_validate(body.model_dump(exclude={"priority", "wait_seconds"}))


def label_cmd(job_id: str | None, split: str, policy_version: str, engine: str, kwargs: dict, file: str | None = None) -> None:
    from labeler import pipeline

    policy = load_policy(policy_version)
    if file:
        p, g = posting_from_request(file), None
    elif job_id:
        p, g = _one(job_id, split)
    else:
        raise SystemExit("give a job_id or --file")
    eng = pipeline.build_cascade(**kwargs) if engine == "cascade" else pipeline.build_single(**kwargs)
    r = eng.label(p, policy)
    print(json.dumps(r.model_dump(mode="json") | {"gold": g}, indent=2, ensure_ascii=False))


def main(argv: list[str] | None = None) -> None:
    ap = argparse.ArgumentParser(prog="labeler agent")
    sub = ap.add_subparsers(dest="cmd", required=True)
    f = sub.add_parser("find", help="browse postings matching a regex")
    f.add_argument("--split", default="dev_train")
    f.add_argument("--regex", required=True)
    f.add_argument("--gold", type=int, choices=(0, 1))
    f.add_argument("--n", type=int, default=10)
    f.add_argument("--fields", nargs="+", default=list(TEXT_FIELDS) + ["salary_range"])
    f.add_argument("--width", type=int, default=120)
    c = sub.add_parser("count", help="postings per class matching each regex")
    c.add_argument("--split", default="dev_train")
    c.add_argument("--regex", nargs="+", required=True)
    c.add_argument("--fields", nargs="+", default=list(TEXT_FIELDS) + ["salary_range"])
    s = sub.add_parser("show", help="print one posting")
    s.add_argument("job_id")
    s.add_argument("--split", default="dev_train")
    fs = sub.add_parser("fewshot", help="check or show the few-shot block")
    fs.add_argument("action", choices=("check", "show"))
    fs.add_argument("--policy", default="v1")
    pr = sub.add_parser("prompt", help="print the prompt for one posting")
    pr.add_argument("job_id")
    pr.add_argument("--split", default="dev_val")
    pr.add_argument("--policy", default="v1")
    pr.add_argument("--tier", type=int, choices=(1, 2), default=1)
    pr.add_argument("--method", default="m1")
    lb = sub.add_parser("label", help="label one posting and print the result")
    lb.add_argument("job_id", nargs="?")
    lb.add_argument("--split", default="dev_val")
    lb.add_argument("--policy", default="v1")
    lb.add_argument("--engine", choices=("single", "cascade"), default="single")
    lb.add_argument("--engine-kwargs", default="{}")
    lb.add_argument("--file", help="a POST /v1/postings request body (JSON) instead of a split posting")
    sc = sub.add_parser("schema", help="print the output schema built from a policy")
    sc.add_argument("--policy", default="v1")
    args = ap.parse_args(argv)
    if args.cmd == "find":
        find(args.split, args.regex, args.gold, args.n, args.fields, args.width)
    elif args.cmd == "count":
        count(args.split, args.regex, args.fields)
    elif args.cmd == "show":
        show(args.job_id, args.split)
    elif args.cmd == "fewshot":
        fewshot_cmd(args.action, args.policy)
    elif args.cmd == "prompt":
        prompt_cmd(args.job_id, args.split, args.policy, args.tier, args.method)
    elif args.cmd == "label":
        label_cmd(args.job_id, args.split, args.policy, args.engine, json.loads(args.engine_kwargs), args.file)
    elif args.cmd == "schema":
        from labeler.agent.schema import output_schema

        print(json.dumps(output_schema(load_policy(args.policy)), indent=2, ensure_ascii=False))


if __name__ == "__main__":
    main()
