from __future__ import annotations

import argparse
import json
from collections import defaultdict
from pathlib import Path

from labeler.llm.client import SPEND_LOG, LLMBadRequest, LLMClient, Mode
from labeler.llm.config import model_ids
from labeler.policy import load_policy

PROBE_SCHEMA = {
    "type": "object",
    "properties": {
        "sections": {
            "type": "object",
            "properties": {
                "§1": {"type": "string", "enum": ["yes", "no", "unclear"]},
                "§2": {"type": "string", "enum": ["yes", "no", "unclear"]},
            },
            "required": ["§1", "§2"],
            "additionalProperties": False,
        },
        "word": {"type": "string"},
        "confidence": {"type": "number"},
    },
    "required": ["sections", "word", "confidence"],
    "additionalProperties": False,
}

ECHO_TOOL = {
    "name": "lookup_section",
    "description": "Return the policy text of one section. Call it before answering.",
    "strict": True,
    "input_schema": {
        "type": "object",
        "properties": {"section_id": {"type": "string", "description": "e.g. §2"}},
        "required": ["section_id"],
        "additionalProperties": False,
    },
}


def _fmt(u) -> str:
    return (
        f"in={u.input_tokens} out={u.output_tokens} cache_read={u.cache_read_tokens} "
        f"cache_write={u.cache_write_tokens} ${u.cost_usd:.5f} {u.latency_ms:.0f}ms"
    )


def probe(models: list[str], effort: str) -> None:
    client = LLMClient(mode=Mode.LIVE)
    policy = load_policy("v1")
    long_system = (
        "You are a careful policy analyst. Read the policy below.\n\n" + policy.render() + "\n"
    ) * 6
    for m in models:
        print(f"== {m} ({client.model_id(m)})")
        body = {
            "max_tokens": 2000,
            "output_config": {"effort": effort, "format": {"type": "json_schema", "schema": PROBE_SCHEMA}},
            "messages": [{"role": "user", "content": "Mark §1 yes and §2 no, word='ok', confidence 0.9."}],
        }
        try:
            r = client.create(m, body, timeout_s=60, tag="probe")
            parsed = json.loads(r.text())
            print(
                f"  structured output: stop={r.stop_reason} parsed={parsed} blocks={[b['type'] for b in r.content]}"
            )
            print(f"    usage {_fmt(r.usage)}")
        except (LLMBadRequest, json.JSONDecodeError) as exc:
            print(f"  structured output FAILED: {exc}")

        for i in range(2):
            body = {
                "max_tokens": 1000,
                "output_config": {"effort": effort},
                "system": [{"type": "text", "text": long_system, "cache_control": {"type": "ephemeral"}}],
                "messages": [
                    {"role": "user", "content": f"Probe {i}: reply with the number of sections only."}
                ],
            }
            try:
                r = client.create(m, body, timeout_s=60, tag="probe")
                print(f"  caching call {i}: {_fmt(r.usage)} text={r.text()[:40]!r}")
            except LLMBadRequest as exc:
                print(f"  caching call {i} FAILED: {exc}")

        body = {
            "max_tokens": 3000,
            "output_config": {"effort": effort, "format": {"type": "json_schema", "schema": PROBE_SCHEMA}},
            "tools": [ECHO_TOOL],
            "tool_choice": {"type": "auto"},
            "messages": [
                {
                    "role": "user",
                    "content": "Use lookup_section on §2 first, then answer: §1 no, §2 yes, word='done', confidence 0.5.",
                }
            ],
        }
        try:
            r = client.create(m, body, timeout_s=60, tag="probe")
            uses = r.tool_uses()
            print(
                f"  tool turn: stop={r.stop_reason} blocks={[b['type'] for b in r.content]} {_fmt(r.usage)}"
            )
            if uses:
                result = {
                    "type": "tool_result",
                    "tool_use_id": uses[0]["id"],
                    "content": policy.section("§2").text,
                }
                for label, assistant in (
                    ("with thinking", r.content),
                    ("without thinking", [b for b in r.content if b["type"] != "thinking"]),
                ):
                    follow = dict(body)
                    follow["messages"] = [
                        *body["messages"],
                        {"role": "assistant", "content": assistant},
                        {"role": "user", "content": [result]},
                    ]
                    try:
                        r2 = client.create(m, follow, timeout_s=60, tag="probe")
                        print(
                            f"  tool result ({label}): stop={r2.stop_reason} text={r2.text()[:80]!r} {_fmt(r2.usage)}"
                        )
                    except LLMBadRequest as exc:
                        print(f"  tool result ({label}) FAILED: {str(exc)[:200]}")
        except LLMBadRequest as exc:
            print(f"  tool turn FAILED: {str(exc)[:300]}")


TOOL_SETS = ("none", "noprec", "prec", "noprec-loose", "prec-loose")


def _probe_tools(tool_set: str) -> list[dict]:
    from labeler.agent.tools import tool_definitions

    if tool_set == "none":
        return []
    tools = [dict(t) for t in tool_definitions(tool_set.startswith("prec"))]
    if tool_set.endswith("-loose"):
        for t in tools:
            if t["name"] != "verify_quote":
                t.pop("strict", None)
    return tools


class _Ids:
    def __init__(self, ids: list[str]):
        self.section_ids = ids


def synthetic_ids(n: int, long: bool) -> list[str]:
    return [
        f"§{i}" + (f"-synthetic-section-with-a-long-identifier-{i:02d}" if long else "")
        for i in range(1, n + 1)
    ]


def grammar(
    models: list[str],
    policies: list[str],
    synthetic: list[int],
    long_ids: bool,
    forms: list[str],
    tool_sets: list[str],
    out,
) -> list[dict]:
    from labeler.agent.schema import output_schema

    client = LLMClient(mode=Mode.LIVE)
    cases: list[tuple[str, object]] = [(v, load_policy(v)) for v in policies]
    cases += [
        (f"synthetic-{n}{'-long' if long_ids else ''}", _Ids(synthetic_ids(n, long_ids))) for n in synthetic
    ]
    rows = []
    for m in models:
        for name, pol in cases:
            for form in forms:
                schema = output_schema(pol, form)
                for ts in tool_sets:
                    tools = _probe_tools(ts)
                    body = {
                        "max_tokens": 16,
                        "system": "Grammar probe.",
                        "messages": [{"role": "user", "content": "Reply."}],
                        "output_config": {
                            "effort": "low",
                            "format": {"type": "json_schema", "schema": schema},
                        },
                        **({"tools": tools} if tools else {}),
                    }
                    row = {
                        "model": m,
                        "policy": name,
                        "sections": len(pol.section_ids),
                        "form": form,
                        "tools": ts,
                        "strict_tools": sum(1 for t in tools if t.get("strict")),
                        "schema_chars": len(json.dumps(schema, ensure_ascii=False)),
                    }
                    try:
                        r = client.create(m, body, timeout_s=120, tag="grammar-probe")
                        row |= {
                            "accepted": True,
                            "usd": r.usage.cost_usd,
                            "latency_ms": round(r.usage.latency_ms),
                        }
                    except LLMBadRequest as exc:
                        row |= {"accepted": False, "error": str(exc)[:240]}
                    rows.append(row)
                    print(
                        f"{m:<18}{name:<26}{form:<7}{ts:<14}strict={row['strict_tools']} "
                        f"chars={row['schema_chars']:<6}{'ok' if row['accepted'] else 'REJECTED'}"
                        + (
                            f"  {row.get('error', '')[:110]}"
                            if not row["accepted"]
                            else f"  ${row['usd']:.4f}"
                        )
                    )
    if out:
        out.parent.mkdir(parents=True, exist_ok=True)
        old = json.loads(out.read_text()) if out.exists() else []
        out.write_text(json.dumps(old + rows, indent=2, ensure_ascii=False) + "\n")
    print(f"spend ${sum(r.get('usd', 0) for r in rows):.4f}")
    return rows


def spend(since: str | None, by: str) -> None:
    if not SPEND_LOG.exists():
        print("no spend log yet")
        return
    agg: dict[str, dict[str, float]] = defaultdict(lambda: defaultdict(float))
    total = 0.0
    for line in SPEND_LOG.read_text().splitlines():
        row = json.loads(line)
        if since and row["ts"] < since:
            continue
        k = row.get(by) or "-"
        a = agg[k]
        a["calls"] += 1
        a["usd"] += row["usd"]
        a["in"] += row["in"]
        a["out"] += row["out"]
        a["cache_read"] += row["cache_read"]
        total += row["usd"]
    print(f"{by:<34}{'calls':>8}{'USD':>10}{'in tok':>12}{'out tok':>12}{'cache rd':>12}")
    for k, a in sorted(agg.items(), key=lambda kv: -kv[1]["usd"]):
        print(
            f"{k:<34}{int(a['calls']):>8}{a['usd']:>10.3f}{int(a['in']):>12}{int(a['out']):>12}{int(a['cache_read']):>12}"
        )
    print(f"{'TOTAL':<34}{'':>8}{total:>10.3f}")


def main(argv: list[str] | None = None) -> None:
    ap = argparse.ArgumentParser(prog="labeler llm")
    sub = ap.add_subparsers(dest="cmd", required=True)
    p = sub.add_parser("probe")
    p.add_argument("--models", nargs="+", help="model keys from config/pricing.yaml (default: all)")
    p.add_argument("--effort", default="low")
    s = sub.add_parser("spend")
    s.add_argument("--since")
    s.add_argument("--by", default="model", choices=("model", "tag", "stop"))
    sub.add_parser("cache")
    g = sub.add_parser(
        "grammar", help="does the output schema compile with the strict tools (live, near-free)"
    )
    g.add_argument("--models", nargs="+", default=["claude-opus-5-5"])
    g.add_argument("--policies", nargs="*", default=["v1", "v2"])
    g.add_argument("--synthetic", nargs="*", type=int, default=[], help="section counts of stand-in policies")
    g.add_argument("--long-ids", action="store_true", help="long section ids for the stand-in policies")
    g.add_argument("--forms", nargs="+", default=["inline", "ref"], choices=("inline", "ref"))
    g.add_argument("--tools", nargs="+", default=["none", "noprec", "prec"], choices=TOOL_SETS)
    g.add_argument("--out", type=Path, help="append the rows to this JSON file")
    args = ap.parse_args(argv)
    if args.cmd == "grammar":
        grammar(args.models, args.policies, args.synthetic, args.long_ids, args.forms, args.tools, args.out)
    elif args.cmd == "probe":
        probe(args.models or list(model_ids()), args.effort)
    elif args.cmd == "spend":
        spend(args.since, args.by)
    else:
        from labeler.llm.cache import ReplayCache

        print(json.dumps(ReplayCache().stats(), indent=2))


if __name__ == "__main__":
    main()
