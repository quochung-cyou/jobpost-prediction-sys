from __future__ import annotations

import argparse
import datetime as dt
import json
import sys
import urllib.request
from dataclasses import dataclass
from functools import lru_cache
from pathlib import Path

import yaml

from labeler import DATA_DIR, REPO_ROOT

PRICE_HOST = "https://pricing.us-east-1.amazonaws.com"
OFFER = "AmazonBedrockFoundationModels"
REGION = "us-west-2"
PRICING_YAML = REPO_ROOT / "config" / "pricing.yaml"
CACHE_DIR = DATA_DIR / "raw" / "pricing"

MODELS: dict[str, tuple[str, str]] = {
    "claude-haiku-5-5": ("Claude Haiku 5.5", "us.anthropic.claude-haiku-5-5"),
    "claude-sonnet-5-5": ("Claude Sonnet 5.5", "us.anthropic.claude-sonnet-5-5"),
    "claude-opus-5-5": ("Claude Opus 5.5", "us.anthropic.claude-opus-5-5"),
}


def _get(url: str) -> bytes:
    with urllib.request.urlopen(url, timeout=120) as r:
        return r.read()


def download_price_file() -> tuple[dict, str]:
    CACHE_DIR.mkdir(parents=True, exist_ok=True)
    region_index = json.loads(_get(f"{PRICE_HOST}/offers/v1.0/aws/{OFFER}/current/region_index.json"))
    rel = region_index["regions"][REGION]["currentVersionUrl"]
    url = PRICE_HOST + rel
    cached = CACHE_DIR / rel.strip("/").replace("/", "_")
    if not cached.exists():
        cached.write_bytes(_get(url))
    return json.loads(cached.read_text()), url


def price_rows(doc: dict, model_name: str) -> list[dict]:
    rows = []
    on_demand = doc["terms"].get("OnDemand", {})
    for sku, product in doc["products"].items():
        attrs = product.get("attributes", {})
        if attrs.get("model") != model_name:
            continue
        for term in on_demand.get(sku, {}).values():
            for dim in term["priceDimensions"].values():
                rows.append(
                    {
                        "sku": sku,
                        "usagetype": attrs.get("usagetype", ""),
                        "feature": attrs.get("feature", ""),
                        "inferenceType": attrs.get("inferenceType", ""),
                        "unit": dim.get("unit", ""),
                        "usd": float(dim["pricePerUnit"]["USD"]),
                        "description": dim.get("description", ""),
                    }
                )
    return sorted(rows, key=lambda r: r["usagetype"])


def _per_million(row: dict) -> float:
    unit = row["unit"].lower()
    desc = row["description"].lower()
    if "1k" in unit or "1,000 " in desc or "per 1k" in desc or "thousand" in unit:
        return row["usd"] * 1000
    if "1m" in unit or "million" in unit or "1m" in desc or "million" in desc:
        return row["usd"]
    return row["usd"] * 1_000_000


def _pick(rows: list[dict], must: tuple[str, ...], must_not: tuple[str, ...] = ()) -> float | None:
    hits = [
        r
        for r in rows
        if all(m in r["usagetype"].lower() for m in must) and not any(x in r["usagetype"].lower() for x in must_not)
    ]
    if not hits:
        return None
    values = {round(_per_million(r), 6) for r in hits}
    if len(values) > 1:
        raise ValueError(f"ambiguous price for {must} not {must_not}: {[(r['usagetype'], r['usd']) for r in hits]}")
    return values.pop()


def refresh() -> None:
    doc, url = download_price_file()
    out = {
        "source": url,
        "publication_date": doc.get("publicationDate"),
        "retrieved": dt.date.today().isoformat(),
        "region": REGION,
        "endpoint": "bedrock-runtime, US cross-region inference profile (us.*)",
        "unit": "USD per 1M tokens",
        "models": {},
    }
    no_global = ("global", "long_ctx", "long_context", "batch", "flex", "priority", "reserved")
    for key, (name, profile) in MODELS.items():
        rows = price_rows(doc, name)
        if not rows:
            print(f"warning: no price rows for {name}", file=sys.stderr)
            continue
        out["models"][key] = {
            "aws_model_name": name,
            "bedrock_model_id": profile,
            "input": _pick(rows, ("input_tokens",), no_global + ("cache",)),
            "output": _pick(rows, ("output_tokens",), no_global),
            "cache_read": _pick(rows, ("cache_read",), no_global),
            "cache_write_5m": _pick(rows, ("cache_write",), no_global + ("1h",)),
            "batch_input": _pick(rows, ("input_tokens", "batch"), ("global", "cache", "long_ctx")),
            "batch_output": _pick(rows, ("output_tokens", "batch"), ("global", "long_ctx")),
        }
    PRICING_YAML.parent.mkdir(parents=True, exist_ok=True)
    PRICING_YAML.write_text(yaml.safe_dump(out, sort_keys=False))
    print(f"wrote {PRICING_YAML}")
    show()


@dataclass(frozen=True)
class Price:
    input: float
    output: float
    cache_read: float | None
    cache_write_5m: float | None
    batch_input: float | None
    batch_output: float | None


@lru_cache(maxsize=1)
def table() -> dict[str, Price]:
    doc = yaml.safe_load(Path(PRICING_YAML).read_text())
    return {
        k: Price(**{f: v.get(f) for f in Price.__dataclass_fields__}) for k, v in doc["models"].items()
    }


def call_cost(
    model: str,
    input_tokens: int,
    output_tokens: int,
    cache_read_tokens: int = 0,
    cache_write_tokens: int = 0,
    batch: bool = False,
) -> float:
    p = table()[model]
    if batch and p.batch_input is not None and p.batch_output is not None:
        return (input_tokens * p.batch_input + output_tokens * p.batch_output) / 1e6
    cost = input_tokens * p.input + output_tokens * p.output
    cost += cache_read_tokens * (p.cache_read if p.cache_read is not None else p.input)
    cost += cache_write_tokens * (p.cache_write_5m if p.cache_write_5m is not None else p.input)
    return cost / 1e6


def show() -> None:
    doc = yaml.safe_load(Path(PRICING_YAML).read_text())
    print(f"source: {doc['source']} (published {doc['publication_date']}, retrieved {doc['retrieved']})")
    print(f"{'model':<20}{'input':>9}{'output':>9}{'c.read':>9}{'c.write':>9}{'b.in':>9}{'b.out':>9}  USD/1M tok")
    for k, v in doc["models"].items():
        cells = [v.get(f) for f in ("input", "output", "cache_read", "cache_write_5m", "batch_input", "batch_output")]
        print(f"{k:<20}" + "".join(f"{c:>9.3f}" if c is not None else f"{'-':>9}" for c in cells))


def main(argv: list[str] | None = None) -> None:
    ap = argparse.ArgumentParser(prog="labeler pricing")
    sub = ap.add_subparsers(dest="cmd", required=True)
    r = sub.add_parser("rows")
    r.add_argument("--model", required=True, help='AWS model name, e.g. "Claude Haiku 5.5"')
    sub.add_parser("refresh")
    sub.add_parser("show")
    args = ap.parse_args(argv)
    if args.cmd == "rows":
        doc, url = download_price_file()
        print(f"# {url}")
        for row in price_rows(doc, args.model):
            print(f"{row['usagetype']:<70} {row['inferenceType']:<34} {row['usd']:<14g} {row['unit']}")
    elif args.cmd == "refresh":
        refresh()
    else:
        show()


if __name__ == "__main__":
    main()
