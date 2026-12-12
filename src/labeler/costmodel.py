from __future__ import annotations

import argparse
import dataclasses
import datetime as dt
import hashlib
import json
import math
import re
import sys
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import yaml

from labeler import DATA_DIR, REPO_ROOT
from labeler.pricing import PRICE_HOST, PRICING_YAML, REGION, Price, _get

EXP_DIR = REPO_ROOT / "experiments" / "08_costmodel"
ASSUMPTIONS = EXP_DIR / "assumptions.yaml"
INFRA_PRICES = EXP_DIR / "infra_prices.yaml"
MEASURED = EXP_DIR / "measured.json"
TOKEN_RATIO = EXP_DIR / "token_ratio.json"
RESULTS = EXP_DIR / "results.json"
PILOT = EXP_DIR / "pilot_calls.json"
SPEND_LOG = REPO_ROOT / "artifacts" / "llm_cache" / "spend.jsonl"
PROFILES = EXP_DIR / "profiles"
MEASURED_PROFILE = PROFILES / "fixed_eval_cascade-prec.json"
NOPREC_PROFILE = PROFILES / "fixed_eval_cascade-noprec.json"
FAST_PATH_PROFILE = PROFILES / "fixed_eval_cascade-gated-noprec.json"
TIER2_PROFILES = {
    "claude-sonnet-5-5": PROFILES / "dev_val_cascade-gated-t2sonnet.json",
    "claude-haiku-5-5": PROFILES / "dev_val_cascade-gated-t2haiku.json",
}
RUNS_MEASURED = EXP_DIR / "runs_measured.json"
TIER0_LATENCY = REPO_ROOT / "experiments" / "02_classical" / "latency.json"
KAFKA_TOPICS = REPO_ROOT / "config" / "kafka_topics.yaml"
TOPIC_VOLUME = REPO_ROOT / "experiments" / "16_model_jobs" / "results" / "memory_400_lat0_volume.json"
WAREHOUSE_E2E = REPO_ROOT / "experiments" / "23_warehouse" / "results.json"
RUNS_DIR = REPO_ROOT / "runs"
MEASURED_RUNS = {
    "chosen": "fixed_eval/cascade-prec",
    "chosen_noprec": "fixed_eval/cascade-noprec",
    "fast_path": "fixed_eval/cascade-gated-noprec",
    "haiku_all": "fixed_eval/single-haiku-low",
    "opus_all": "dev_val/single-opus-low",
    "sonnet_all": "dev_val/single-sonnet-low",
    "fast_path_sonnet_t2": "dev_val/cascade-gated-t2sonnet",
    "fast_path_haiku_t2": "dev_val/cascade-gated-t2haiku",
    "dev_val.chosen": "dev_val/cascade-prec",
    "dev_val.chosen_noprec": "dev_val/cascade-noprec",
    "dev_val.fast_path": "dev_val/cascade-gated-noprec",
    "dev_val.fast_path_prec": "dev_val/cascade-gated-prec",
    "dev_val.haiku_all": "dev_val/single-haiku-low",
}
COST_TABLES = REPO_ROOT / "experiments" / "08_costmodel" / "cost_tables.md"
PRICE_CACHE = DATA_DIR / "raw" / "pricing"

SECONDS_PER_DAY = 86_400
MINUTES_PER_DAY = 1_440
HOURS_PER_MONTH = 730


INFRA_SERVICES = (
    "AmazonECS",
    "AmazonMSK",
    "AmazonRDS",
    "AmazonEC2",
    "AmazonES",
    "AmazonApiGateway",
    "AmazonS3",
    "AmazonCloudWatch",
    "AmazonVPC",
    "AWSLambda",
    "AmazonRekognition",
)

INFRA_SELECTORS: dict[str, dict[str, Any]] = {
    "fargate_arm_vcpu_hour": {
        "service": "AmazonECS",
        "usagetype": "USW2-Fargate-ARM-vCPU-Hours:perCPU",
        "unit": "USD per vCPU-hour (Linux/ARM)",
    },
    "fargate_arm_gb_hour": {
        "service": "AmazonECS",
        "usagetype": "USW2-Fargate-ARM-GB-Hours",
        "unit": "USD per GB-hour (Linux/ARM)",
    },
    "msk_kafka_m7g_large_hour": {
        "service": "AmazonMSK",
        "usagetype": "USW2-Kafka.m7g.large",
        "unit": "USD per broker-hour (MSK provisioned, Standard broker kafka.m7g.large)",
    },
    "msk_kafka_m7g_xlarge_hour": {
        "service": "AmazonMSK",
        "usagetype": "USW2-Kafka.m7g.xlarge",
        "unit": "USD per broker-hour (MSK provisioned, Standard broker kafka.m7g.xlarge)",
    },
    "msk_storage_gb_month": {
        "service": "AmazonMSK",
        "usagetype": "USW2-Kafka.Storage.GP2",
        "unit": "USD per GB-month of provisioned broker storage (Standard brokers)",
    },
    "ec2_r7g_xlarge_hour": {
        "service": "AmazonEC2",
        "usagetype": "USW2-BoxUsage:r7g.xlarge",
        "attributes": {
            "operatingSystem": "Linux",
            "preInstalledSw": "NA",
            "tenancy": "Shared",
            "capacitystatus": "Used",
        },
        "unit": "USD per instance-hour (EC2 r7g.xlarge, Linux, on demand)",
    },
    "ec2_r7g_2xlarge_hour": {
        "service": "AmazonEC2",
        "usagetype": "USW2-BoxUsage:r7g.2xlarge",
        "attributes": {
            "operatingSystem": "Linux",
            "preInstalledSw": "NA",
            "tenancy": "Shared",
            "capacitystatus": "Used",
        },
        "unit": "USD per instance-hour (EC2 r7g.2xlarge, Linux, on demand)",
    },
    "ebs_gp3_gb_month": {
        "service": "AmazonEC2",
        "usagetype": "USW2-EBS:VolumeUsage.gp3",
        "unit": "USD per GB-month of gp3 EBS (3,000 IOPS and 125 MiB/s included)",
    },
    "ec2_regional_transfer_gb": {
        "service": "AmazonEC2",
        "usagetype": "USW2-DataTransfer-Regional-Bytes",
        "unit": "USD per GB between Availability Zones, billed on the sending and on the receiving side",
    },
    "aurora_pg_r7g_large_hour": {
        "service": "AmazonRDS",
        "attributes": {
            "instanceType": "db.r7g.large",
            "databaseEngine": "Aurora PostgreSQL",
            "deploymentOption": "Single-AZ",
        },
        "usagetype_regex": r"^USW2-InstanceUsage:db\.r7g\.large$",
        "unit": "USD per instance-hour (Aurora PostgreSQL, Aurora Standard)",
    },
    "aurora_pg_r7g_2xlarge_hour": {
        "service": "AmazonRDS",
        "attributes": {
            "instanceType": "db.r7g.2xlarge",
            "databaseEngine": "Aurora PostgreSQL",
            "deploymentOption": "Single-AZ",
        },
        "usagetype_regex": r"^USW2-InstanceUsage:db\.r7g\.2xl$",
        "unit": "USD per instance-hour (Aurora PostgreSQL, Aurora Standard)",
    },
    "aurora_storage_gb_month": {
        "service": "AmazonRDS",
        "usagetype": "USW2-Aurora:StorageUsage",
        "attributes": {"databaseEngine": "Aurora PostgreSQL"},
        "unit": "USD per GB-month (Aurora Standard storage)",
    },
    "aurora_io_per_million": {
        "service": "AmazonRDS",
        "usagetype": "USW2-Aurora:StorageIOUsage",
        "attributes": {"databaseEngine": "Aurora PostgreSQL"},
        "scale": 1_000_000,
        "unit": "USD per 1M I/O requests (Aurora Standard)",
    },
    "opensearch_r7g_large_hour": {
        "service": "AmazonES",
        "usagetype": "USW2-ESInstance:r7g.large",
        "unit": "USD per instance-hour (r7g.large.search)",
    },
    "opensearch_r7g_xlarge_hour": {
        "service": "AmazonES",
        "usagetype": "USW2-ESInstance:r7g.xlarge",
        "unit": "USD per instance-hour (r7g.xlarge.search)",
    },
    "opensearch_gp3_gb_month": {
        "service": "AmazonES",
        "usagetype": "USW2-ES:GP3-Storage",
        "unit": "USD per GB-month (gp3 EBS)",
    },
    "apigw_http_per_million": {
        "service": "AmazonApiGateway",
        "usagetype": "USW2-ApiGatewayHttpRequest",
        "tiered": "first_paid",
        "unit": "USD per 1M HTTP API requests (first tier)",
        "scale": 1_000_000,
    },
    "s3_standard_gb_month": {
        "service": "AmazonS3",
        "usagetype": "USW2-TimedStorage-ByteHrs",
        "tiered": "first_paid",
        "unit": "USD per GB-month (S3 Standard, first 50 TB)",
    },
    "s3_put_per_1k": {
        "service": "AmazonS3",
        "usagetype": "USW2-Requests-Tier1",
        "unit": "USD per 1,000 PUT/COPY/POST/LIST requests",
        "scale": 1000,
    },
    "cloudwatch_logs_ingest_gb": {
        "service": "AmazonCloudWatch",
        "usagetype": "USW2-DataProcessing-Bytes",
        "unit": "USD per GB ingested (Logs, Standard)",
        "tiered": "first_paid",
    },
    "cloudwatch_metric_month": {
        "service": "AmazonCloudWatch",
        "usagetype": "USW2-CW:MetricMonitorUsage",
        "tiered": "first_paid",
        "unit": "USD per custom metric-month (first tier)",
    },
    "vpc_endpoint_hour": {
        "service": "AmazonVPC",
        "usagetype": "USW2-VpcEndpoint-Hours",
        "unit": "USD per interface endpoint per AZ per hour",
    },
    "vpc_endpoint_gb": {
        "service": "AmazonVPC",
        "usagetype": "USW2-VpcEndpoint-Bytes",
        "tiered": "first_paid",
        "unit": "USD per GB processed by interface endpoints (first tier)",
    },
    "lambda_arm_gb_second": {
        "service": "AWSLambda",
        "usagetype": "USW2-Lambda-GB-Second-ARM",
        "tiered": "first_paid",
        "unit": "USD per GB-second (ARM, first tier)",
    },
    "lambda_arm_per_million": {
        "service": "AWSLambda",
        "usagetype": "USW2-Request-ARM",
        "unit": "USD per 1M requests (ARM)",
        "scale": 1_000_000,
    },
    "rekognition_detect_text_per_image": {
        "service": "AmazonRekognition",
        "usagetype": "USW2-Group2-ImagesProcessed",
        "tiered": "first_paid",
        "unit": "USD per image (Group 2 APIs incl. DetectText, first 1M images/month)",
    },
}


def _shown(path: Path) -> str:
    try:
        return str(path.relative_to(REPO_ROOT))
    except ValueError:
        return str(path)


def _price_file(service: str) -> tuple[Path, str]:
    PRICE_CACHE.mkdir(parents=True, exist_ok=True)
    index = json.loads(_get(f"{PRICE_HOST}/offers/v1.0/aws/{service}/current/region_index.json"))
    rel = index["regions"][REGION]["currentVersionUrl"]
    url = PRICE_HOST + rel
    cached = PRICE_CACHE / rel.strip("/").replace("/", "_")
    if not cached.exists():
        print(f"downloading {url}")
        cached.write_bytes(_get(url))
    return cached, url


def _cached_price_file(service: str) -> tuple[Path, str]:
    hits = sorted(PRICE_CACHE.glob(f"offers_v1.0_aws_{service}_*_{REGION}_index.json"))
    if not hits:
        return _price_file(service)
    path = hits[-1]
    version = path.name.split("_")[4]
    return path, f"{PRICE_HOST}/offers/v1.0/aws/{service}/{version}/{REGION}/index.json"


def _rows(doc: dict) -> list[dict]:
    rows = []
    on_demand = doc.get("terms", {}).get("OnDemand", {})
    for sku, product in doc.get("products", {}).items():
        attrs = product.get("attributes", {})
        for term in on_demand.get(sku, {}).values():
            for dim in term["priceDimensions"].values():
                rows.append(
                    {
                        "sku": sku,
                        "attributes": attrs,
                        "usagetype": attrs.get("usagetype", ""),
                        "unit": dim.get("unit", ""),
                        "usd": float(dim["pricePerUnit"].get("USD", "nan")),
                        "begin": float(dim.get("beginRange", "0") or 0),
                        "description": dim.get("description", ""),
                    }
                )
    return rows


def select_price(rows: list[dict], selector: dict[str, Any]) -> tuple[float, dict]:
    hits = rows
    if "usagetype" in selector:
        hits = [r for r in hits if r["usagetype"] == selector["usagetype"]]
    if "usagetype_regex" in selector:
        pat = re.compile(selector["usagetype_regex"])
        hits = [r for r in hits if pat.search(r["usagetype"])]
    for key, want in selector.get("attributes", {}).items():
        hits = [r for r in hits if r["attributes"].get(key) == want]
    if selector.get("tiered") == "first_paid":
        paid = [r for r in hits if r["usd"] > 0]
        if paid:
            first = min(r["begin"] for r in paid)
            hits = [r for r in paid if r["begin"] == first]
    if not hits:
        raise LookupError(f"no price row for {selector}")
    prices = {round(r["usd"], 10) for r in hits}
    if len(prices) > 1:
        raise LookupError(f"ambiguous price rows for {selector}: {sorted(prices)}")
    return prices.pop() * selector.get("scale", 1), hits[0]


def infra_prices() -> dict:
    out: dict[str, Any] = {
        "region": REGION,
        "retrieved": dt.date.today().isoformat(),
        "note": "On-demand list prices from the AWS Price List bulk files; extracted by "
        "`labeler costmodel infra-prices`.",
        "sources": {},
        "prices": {},
    }
    by_service: dict[str, list[dict]] = {}
    for key, sel in INFRA_SELECTORS.items():
        svc = sel["service"]
        if svc not in by_service:
            path, url = _cached_price_file(svc)
            doc = json.loads(path.read_text())
            by_service[svc] = _rows(doc)
            out["sources"][svc] = {"url": url, "publication_date": doc.get("publicationDate")}
        price, row = select_price(by_service[svc], sel)
        out["prices"][key] = {
            "usd": price,
            "unit": sel["unit"],
            "service": svc,
            "usagetype": row["usagetype"],
            "sku": row["sku"],
            "price_list_description": row["description"],
        }
    INFRA_PRICES.parent.mkdir(parents=True, exist_ok=True)
    INFRA_PRICES.write_text(yaml.safe_dump(out, sort_keys=False, allow_unicode=True))
    print(f"wrote {INFRA_PRICES.relative_to(REPO_ROOT)}")
    for key, v in out["prices"].items():
        print(f"  {key:<34} {v['usd']:>12.6g}  {v['unit']}")
    return out


def infra_rows(service: str, match: str, limit: int) -> None:
    path, url = _cached_price_file(service)
    rows = _rows(json.loads(path.read_text()))
    pat = re.compile(match, re.IGNORECASE)
    print(f"# {url}")
    shown = 0
    for r in sorted(rows, key=lambda r: (r["usagetype"], r["begin"])):
        if not (pat.search(r["usagetype"]) or pat.search(r["description"])):
            continue
        a = r["attributes"]
        extra = " ".join(
            f"{k}={a[k]}"
            for k in ("instanceType", "databaseEngine", "deploymentOption", "storageClass")
            if k in a
        )
        print(
            f"{r['usagetype']:<52} {r['usd']:<12g} {r['unit']:<10} from={r['begin']:<8g} {extra} | {r['description'][:90]}"
        )
        shown += 1
        if shown >= limit:
            break


def global_profile_ratio() -> dict[str, float]:
    from labeler.pricing import MODELS, _pick, download_price_file, price_rows

    doc, _ = download_price_file()
    out = {}
    for key, (name, _profile) in MODELS.items():
        rows = price_rows(doc, name)
        geo = _pick(rows, ("input_tokens",), ("global", "long_ctx", "cache", "batch"))
        glob = _pick(rows, ("input_tokens", "global"), ("long_ctx", "cache", "batch"))
        if geo and glob:
            out[key] = round(glob / geo, 4)
    return out


def _normalise(text: str) -> str:
    return re.sub(r"\s+", " ", text.lower()).strip()


def _quantiles(values, qs=(50, 90, 95, 99)) -> dict[str, float]:
    import numpy as np

    arr = np.asarray(values, dtype=float)
    out = {"mean": round(float(arr.mean()), 1)}
    out.update({f"p{q}": round(float(np.percentile(arr, q)), 1) for q in qs})
    out["max"] = float(arr.max())
    return out


def measure(near_dup_threshold: float = 0.9, policy_version: str = "v1") -> dict:
    import numpy as np
    import pandas as pd
    from sklearn.feature_extraction.text import TfidfVectorizer

    from labeler.data import load_split
    from labeler.metrics import PROD_PREVALENCE
    from labeler.policy import load_policy
    from labeler.schemas import META_FIELDS, TEXT_FIELDS
    from labeler.textmatch import hint_search

    df = pd.concat([load_split("dev_train"), load_split("dev_val")], ignore_index=True)
    df = df.sort_values("job_id", key=lambda s: s.astype(int)).reset_index(drop=True)
    fraud = df["fraudulent"].to_numpy() == 1
    text = df[list(TEXT_FIELDS)].apply(lambda r: "\n\n".join(v for v in r if str(v).strip()), axis=1)
    meta = df[list(META_FIELDS)].apply(lambda r: sum(len(f"{k}: {v}\n") for k, v in r.items()), axis=1)

    def weighted(mask) -> float:
        m = np.asarray(mask, dtype=bool)
        return float(PROD_PREVALENCE * m[fraud].mean() + (1 - PROD_PREVALENCE) * m[~fraud].mean())

    def by_class(mask) -> dict[str, float]:
        m = np.asarray(mask, dtype=bool)
        return {
            "fraud": round(float(m[fraud].mean()), 4),
            "legit": round(float(m[~fraud].mean()), 4),
            "at_prod_prevalence": round(weighted(m), 4),
        }

    first_seen: dict[str, int] = {}
    exact_dup = np.zeros(len(df), dtype=bool)
    exact_same_gold = []
    for i, t in enumerate(text):
        key = hashlib.sha1(_normalise(t).encode()).hexdigest()
        if key in first_seen:
            exact_dup[i] = True
            exact_same_gold.append(fraud[i] == fraud[first_seen[key]])
        else:
            first_seen[key] = i

    vec = TfidfVectorizer(min_df=2, sublinear_tf=True)
    X = vec.fit_transform(text)
    best = np.zeros(len(df))
    best_j = np.full(len(df), -1)
    step = 1500
    for i0 in range(0, len(df), step):
        i1 = min(i0 + step, len(df))
        sims = (X[i0:i1] @ X[:i1].T).toarray()
        earlier = np.arange(i1)[None, :] < np.arange(i0, i1)[:, None]
        sims = np.where(earlier, sims, 0.0)
        j = sims.argmax(axis=1)
        best[i0:i1] = sims[np.arange(i1 - i0), j]
        best_j[i0:i1] = np.where(best[i0:i1] > 0, j, -1)
    near = best >= near_dup_threshold
    near_same_gold = fraud[near] == fraud[best_j[near]]

    policy = load_policy(policy_version)
    hints: dict[str, Any] = {}
    any_pattern = np.zeros(len(df), dtype=bool)
    for s in policy.sections:
        pats = list(s.hints)
        hit = np.zeros(len(df), dtype=bool)
        if pats:
            for f in TEXT_FIELDS:
                col = df[f].astype(str)
                hit |= col.map(lambda v, pats=pats: any(hint_search(p, v) for p in pats)).to_numpy()
        field_hit = np.zeros(len(df), dtype=bool)
        for fh in s.field_hints:
            col = df[fh.field]
            if fh.empty is not None:
                field_hit |= (col.astype(str).str.strip() == "").to_numpy() == fh.empty
            if fh.equals is not None:
                field_hit |= (col == fh.equals).to_numpy()
        any_pattern |= hit
        hints[s.id] = {
            "pattern_hit": by_class(hit) if pats else None,
            "field_hit": by_class(field_hit) if s.field_hints else None,
            "affected_scope_if_changed": round(weighted(hit | field_hit | fraud), 4),
        }
    no_profile = (df["company_profile"].astype(str).str.strip() == "").to_numpy()
    has_url = text.str.contains("#URL_", regex=False).to_numpy()

    out = {
        "generated": dt.date.today().isoformat(),
        "rows": len(df),
        "splits": ["dev_train", "dev_val"],
        "prod_prevalence": round(PROD_PREVALENCE, 4),
        "note": "fixed_eval is not read. Shares 'at_prod_prevalence' re-weight the fraud and legit "
        "shares to the 4.84% base rate. job_id order stands in for arrival order (the dataset has "
        "no timestamps). The dataset masks e-mails, phones and URLs (#EMAIL_..., #PHONE_..., #URL_...), "
        "so contact-channel hints under-fire compared with raw production text.",
        "chars": {
            "text_fields": _quantiles(text.str.len()),
            "metadata_rendered": _quantiles(meta),
        },
        "duplicates": {
            "exact_earlier": by_class(exact_dup),
            "exact_same_gold_label": round(float(np.mean(exact_same_gold)), 4) if exact_same_gold else None,
            "near_threshold_cosine": near_dup_threshold,
            "near_earlier": by_class(near),
            "near_same_gold_label": round(float(near_same_gold.mean()), 4) if near.any() else None,
        },
        "hints": hints,
        "any_pattern_hint": by_class(any_pattern),
        "no_company_profile": by_class(no_profile),
        "has_url_token": by_class(has_url),
        "section5_alone_proxy": {
            "why": "no company profile and no pattern hint for sections 1-4: the share a literal "
            "reading of section 5 sends to NEEDS_REVIEW if the posting text is the only evidence",
            **by_class(no_profile & ~any_pattern),
        },
    }
    MEASURED.parent.mkdir(parents=True, exist_ok=True)
    MEASURED.write_text(json.dumps(out, indent=2, ensure_ascii=False) + "\n")
    print(json.dumps(out, indent=2, ensure_ascii=False))
    print(f"wrote {MEASURED.relative_to(REPO_ROOT)}")
    return out


def count_tokens(n: int, models: list[str], seed: int = 20261209) -> dict:
    import anthropic

    from labeler.data import load_split
    from labeler.policy import load_policy
    from labeler.schemas import TEXT_FIELDS

    df = load_split("dev_train").sample(n=n, random_state=seed)
    texts = [
        "\n\n".join(str(row[f]) for f in TEXT_FIELDS if str(row[f]).strip()) for row in df.to_dict("records")
    ]
    policy_text = load_policy("v1").render()
    client = anthropic.AnthropicBedrockMantle(aws_region=REGION)
    errors = {}
    for model in models:
        try:
            def count(text: str, model: str = model) -> int:
                r = client.messages.count_tokens(model=model, messages=[{"role": "user", "content": text}])
                return int(r.input_tokens)

            base = count(".")
            posting_tokens = [count(t) - base + 1 for t in texts]
            policy_tokens = count(policy_text) - base + 1
        except anthropic.APIError as exc:
            errors[model] = f"{type(exc).__name__}: {str(exc)[:200]}"
            continue
        chars = sum(len(t) for t in texts)
        out = {
            "generated": dt.date.today().isoformat(),
            "model": model,
            "endpoint": "bedrock-mantle CountTokens",
            "sample": {"split": "dev_train", "n": n, "seed": seed},
            "chars_per_token": round(chars / sum(posting_tokens), 3),
            "posting_tokens_mean": round(sum(posting_tokens) / n, 1),
            "posting_chars_mean": round(chars / n, 1),
            "policy_v1_chars": len(policy_text),
            "policy_v1_tokens": policy_tokens,
            "baseline_tokens": base,
            "errors_before_success": errors,
        }
        TOKEN_RATIO.write_text(json.dumps(out, indent=2) + "\n")
        print(json.dumps(out, indent=2))
        print(f"wrote {TOKEN_RATIO.relative_to(REPO_ROOT)}")
        return out
    sys.exit(f"CountTokens failed for every model: {errors}")


MODEL_NAMES = {
    "claude-haiku-5-5": "Haiku 5.5",
    "claude-sonnet-5-5": "Sonnet 5.5",
    "claude-opus-5-5": "Opus 5.5",
}
MODELS_YAML = REPO_ROOT / "config" / "models.yaml"


def flatten(node: Any, prefix: str = "") -> dict[str, dict]:
    if isinstance(node, dict) and "value" in node and "status" in node:
        return {prefix: dict(node)}
    out: dict[str, dict] = {}
    if isinstance(node, dict):
        for k, v in node.items():
            out.update(flatten(v, f"{prefix}.{k}" if prefix else str(k)))
    return out


def load_prices(path: Path = PRICING_YAML) -> tuple[dict[str, Price], str]:
    doc = yaml.safe_load(path.read_text())
    prices = {k: Price(**{f: v.get(f) for f in Price.__dataclass_fields__}) for k, v in doc["models"].items()}
    return prices, str(doc.get("source", ""))


@dataclass
class Inputs:
    leaves: dict[str, dict]
    prices: dict[str, Price]
    infra: dict[str, float]
    policy_chars: int
    max_tokens: dict[str, int] = field(default_factory=lambda: {"tier1": 6000, "tier2": 8000})
    profile: dict | None = None
    global_ratio: dict[str, float] = field(default_factory=dict)
    sources: dict[str, str] = field(default_factory=dict)
    extra_profiles: dict[str, dict] = field(default_factory=dict)
    runs: dict[str, dict] = field(default_factory=dict)
    scenarios: dict[str, dict] = field(default_factory=dict)
    kafka_topics: dict[str, dict] = field(default_factory=dict)

    def v(self, key: str) -> Any:
        return self.leaves[key]["value"]

    def put(self, key: str, value: Any, status: str, why: str) -> None:
        self.leaves[key] = {"value": value, "status": status, "why": why}

    @property
    def estimate(self) -> bool:
        return self.profile is None

    def todo(self) -> list[str]:
        return [k for k, leaf in self.leaves.items() if leaf["status"] == "todo"]


def prod_rate(x: Any) -> float:
    from labeler.metrics import PROD_PREVALENCE

    if isinstance(x, dict):
        return PROD_PREVALENCE * float(x["fraud"]) + (1 - PROD_PREVALENCE) * float(x["legit"])
    return float(x)


def apply_measured(inp: Inputs, measured: dict) -> None:
    why = "experiments/08_costmodel/measured.json (`labeler costmodel measure`, dev_train + dev_val)"
    dup = measured["duplicates"]
    inp.put("measured.posting_chars_mean", measured["chars"]["text_fields"]["mean"], "measured", why)
    inp.put("measured.posting_chars_p95", measured["chars"]["text_fields"]["p95"], "measured", why)
    inp.put("measured.meta_chars_mean", measured["chars"]["metadata_rendered"]["mean"], "measured", why)
    inp.put("measured.dedup_exact", dup["exact_earlier"]["at_prod_prevalence"], "measured", why)
    inp.put("measured.near_dup", dup["near_earlier"]["at_prod_prevalence"], "measured", why)
    inp.put("measured.url_share", measured["has_url_token"]["at_prod_prevalence"], "measured", why)
    inp.put(
        "measured.section5_alone", measured["section5_alone_proxy"]["at_prod_prevalence"], "measured", why
    )
    for sid, h in measured["hints"].items():
        inp.put(f"measured.scope.{sid}", h["affected_scope_if_changed"], "measured", why)


def apply_profile(inp: Inputs, doc: dict, source: str = "a token profile") -> None:
    why = f"{source} ({doc.get('source_run', 'labeling run')})"
    for key, name in (
        ("routing.escalation_rate", "escalation_rate"),
        ("routing.repair_rate", "repair_rate"),
        ("routing.needs_review_rate", "needs_review_rate"),
    ):
        if name in doc:
            inp.put(key, round(prod_rate(doc[name]), 4), "measured", why)
    for tier, key in (("tier1", "latency.tier1_call_s"), ("tier2", "latency.tier2_call_s")):
        t = doc.get("tiers", {}).get(tier, {})
        if t.get("latency_ms_p50") and t.get("calls_per_item"):
            inp.put(
                key, round(t["latency_ms_p50"] / 1000 / max(1.0, t["calls_per_item"]), 2), "measured", why
            )
    if doc.get("tiers", {}).get("tier2"):
        _supersede(
            inp,
            (
                "tier2_calls",
                "tier2_output_per_call",
                "tier2_tool_result_tokens",
                "tier2_draft_tokens",
                "tier2_instruction_chars",
                "tier2_tool_def_tokens",
            ),
            "the measured tier-2 profile",
        )
    inp.profile = doc


_RUN_OUTCOMES = {
    "agent_read": lambda r: not str(r.get("decided_by") or "").startswith("tier0"),
    "escalated": lambda r: any(str(s).startswith("escalate:") for s in r.get("route") or []),
    "needs_review": lambda r: r["label"] == "NEEDS_REVIEW",
    "violating": lambda r: r["label"] == "VIOLATING",
}


DEFER_RISK = (0.013457, 0.02, 0.05, 0.1, 0.3)
DEFER_DEFAULT = 0.02


def defer_bounds(run: str) -> tuple[float, ...]:
    return DEFER_RISK if run.startswith("dev_val/") else (DEFER_DEFAULT,)


def deferred_review(r: dict, review_only: frozenset[str], risk_below: float) -> bool:
    sections = set(r.get("policy_sections") or [])
    risk = r.get("risk_score")
    return (
        r["label"] == "NEEDS_REVIEW"
        and bool(sections)
        and sections <= review_only
        and risk is not None
        and float(risk) < risk_below
        and not r.get("injection_flags")
    )


_USAGE_KEYS = {
    "calls": "calls_per_item",
    "tool_calls": "tool_calls_per_item",
    "input_tokens": "input_tokens",
    "cache_write_tokens": "cache_write_tokens",
    "cache_read_tokens": "cache_read_tokens",
    "output_tokens": "output_tokens",
    "cost_usd": "cost_usd_per_item",
}


def _tier_usage(rows: list[dict]) -> dict[str, dict]:
    from collections import Counter

    per: dict[str, list[dict]] = {}
    models: dict[str, Counter] = {}
    for r in rows:
        for s in r.get("signals") or []:
            src = s.get("source")
            if s.get("kind") in ("assessment", "attempt") and "usage" in s and src in ("tier1", "tier2"):
                per.setdefault(src, []).append(s["usage"])
                models.setdefault(src, Counter())[s.get("model")] += 1
    out = {}
    for tier, us in per.items():
        out[tier] = {
            "model": models[tier].most_common(1)[0][0],
            "share_of_items": len(us) / len(rows),
            **{v: sum(float(u.get(k, 0) or 0) for u in us) / len(us) for k, v in _USAGE_KEYS.items()},
        }
    singles = [r for r in rows if str(r.get("decided_by") or "").startswith("single:")]
    if not per and singles:
        def mean(k: str) -> float:
            return sum(float(r.get(k) or 0) for r in singles) / len(singles)

        out["single"] = {
            "model": Counter(r["decided_by"].split(":", 1)[1] for r in singles).most_common(1)[0][0],
            "share_of_items": len(singles) / len(rows),
            "calls_per_item": 1.0,
            "tool_calls_per_item": 0.0,
            "input_tokens": mean("input_tokens"),
            "cache_write_tokens": 0.0,
            "cache_read_tokens": mean("cache_read_tokens"),
            "output_tokens": mean("output_tokens"),
            "cost_usd_per_item": mean("cost_usd"),
        }
    return out


def run_summary(
    rows: list[dict],
    review_only: frozenset[str] = frozenset({"§5"}),
    bounds: tuple[float, ...] = (DEFER_DEFAULT,),
) -> dict:
    from labeler.metrics import PROD_PREVALENCE, percentile

    outcomes = dict(_RUN_OUTCOMES)
    for t in bounds:
        outcomes[f"deferred_below_{t:g}"] = lambda r, t=t: deferred_review(r, review_only, t)
    by_class: dict[str, dict] = {}
    tiers: dict[str, dict[str, dict]] = {}
    for name, gold in (("fraud", 1), ("legit", 0)):
        sel = [r for r in rows if r["gold"] == gold]
        if not sel:
            raise ValueError(f"no {name} items in the run")
        by_class[name] = {
            "n": len(sel),
            **{k: round(sum(1 for r in sel if f(r)) / len(sel), 4) for k, f in outcomes.items()},
            "usd_per_item": sum(float(r.get("cost_usd") or 0.0) for r in sel) / len(sel),
        }
        tiers[name] = _tier_usage(sel)
    at_prod = {k: prod_rate({c: by_class[c][k] for c in by_class}) for k in [*outcomes, "usd_per_item"]}
    tiers_at_prod: dict[str, dict] = {}
    for tier in sorted(set(tiers["fraud"]) | set(tiers["legit"])):
        f, g = tiers["fraud"].get(tier), tiers["legit"].get(tier)
        wf = PROD_PREVALENCE * (f["share_of_items"] if f else 0.0)
        wl = (1 - PROD_PREVALENCE) * (g["share_of_items"] if g else 0.0)
        mix = {
            k: ((wf * (f[k] if f else 0.0) + wl * (g[k] if g else 0.0)) / (wf + wl))
            for k in _USAGE_KEYS.values()
        }
        tiers_at_prod[tier] = {
            "model": (f or g)["model"],
            "share_of_items": round(wf + wl, 6),
            **{k: round(v, 6 if k == "cost_usd_per_item" else 2) for k, v in mix.items()},
        }
    lat = [float(r["latency_ms"]) for r in rows]
    return {
        "n": len(rows),
        "by_class": by_class,
        "tiers_by_class": tiers,
        "tiers_at_prod": tiers_at_prod,
        "at_prod": {k: round(v, 6) for k, v in at_prod.items()},
        "usd_per_1k_at_prod": round(1000 * at_prod["usd_per_item"], 4),
        "usd_per_1k_run_mix": round(1000 * sum(float(r.get("cost_usd") or 0.0) for r in rows) / len(rows), 6),
        "tier_usd_per_1k_run_mix": {
            t: round(1000 * u["share_of_items"] * u["cost_usd_per_item"], 6)
            for t, u in _tier_usage(rows).items()
        },
        "latency_ms": {"p50": round(percentile(lat, 50)), "p95": round(percentile(lat, 95))},
    }


DEFERRED_READ = {"gate": "dev_val.fast_path", "read": "dev_val.chosen"}


def deferred_read_summary(gate_rows: list[dict], read_rows: list[dict]) -> dict:
    read = {str(r["job_id"]): r for r in read_rows}
    gated = [r for r in gate_rows if str(r.get("decided_by") or "").startswith("tier0")]
    missing = [r["job_id"] for r in gated if str(r["job_id"]) not in read]
    if missing:
        raise ValueError(f"the read run lacks {len(missing)} gated items, e.g. {missing[:3]}")
    by_class: dict[str, dict] = {}
    for name, gold in (("fraud", 1), ("legit", 0)):
        n = sum(1 for r in gate_rows if r["gold"] == gold)
        if not n:
            raise ValueError(f"no {name} items in the gate run")
        rd = [read[str(r["job_id"])] for r in gated if r["gold"] == gold]
        by_class[name] = {
            "n": n,
            "gated": len(rd) / n,
            "read_usd_per_item": sum(float(x.get("cost_usd") or 0.0) for x in rd) / n,
            "read_needs_review": sum(1 for x in rd if x["label"] == "NEEDS_REVIEW") / n,
            "read_violating": sum(1 for x in rd if x["label"] == "VIOLATING") / n,
        }
    keys = ("gated", "read_usd_per_item", "read_needs_review", "read_violating")
    at_prod = {k: prod_rate({c: by_class[c][k] for c in by_class}) for k in keys}
    g = at_prod["gated"]
    return {
        "by_class": by_class,
        "at_prod": {k: round(v, 8) for k, v in at_prod.items()},
        "read_usd_per_gated_posting": round(at_prod["read_usd_per_item"] / g, 6) if g else 0.0,
        "not_allowed_share_of_gated": round((at_prod["read_needs_review"] + at_prod["read_violating"]) / g, 6)
        if g
        else 0.0,
    }


def measure_runs(runs: dict[str, str] = MEASURED_RUNS, out: Path = RUNS_MEASURED) -> dict:
    from labeler.evaluate import read_predictions
    from labeler.metrics import PROD_PREVALENCE
    from labeler.policy import load_policy

    doc: dict[str, Any] = {
        "generated": dt.date.today().isoformat(),
        "prevalence": PROD_PREVALENCE,
        "source": "runs/<split>/<run>/predictions.jsonl via `labeler costmodel runs`",
        "runs": {},
        "scenarios": {},
    }
    rows: dict[str, list[dict]] = {}
    for key, rel in runs.items():
        run_dir = RUNS_DIR / rel
        if not (run_dir / "predictions.jsonl").exists():
            print(f"skip {key}: {rel} has no predictions", file=sys.stderr)
            continue
        meta = json.loads((run_dir / "run.json").read_text())
        policy = load_policy(meta.get("policy_version") or "v1")
        review_only = frozenset(s.id for s in policy.sections if s.alone == "NEEDS_REVIEW")
        rows[key] = read_predictions(run_dir)
        doc["runs"][key] = {
            "run": rel,
            "engine_kwargs": meta.get("engine_kwargs"),
            "review_only_sections": sorted(review_only),
            "deferred_review_bounds": list(defer_bounds(rel)),
            **run_summary(rows[key], review_only, defer_bounds(rel)),
        }
        s = doc["runs"][key]
        print(
            f"{key:<22} {rel:<34} read {s['at_prod']['agent_read']:6.1%}  escalated "
            f"{s['at_prod']['escalated']:6.1%}  review {s['at_prod']['needs_review']:6.1%}  "
            f"${s['usd_per_1k_at_prod']:.2f}/1k"
        )
    gate, read = DEFERRED_READ["gate"], DEFERRED_READ["read"]
    if gate in rows and read in rows:
        s = deferred_read_summary(rows[gate], rows[read])
        doc["scenarios"]["fast_path_deferred_read"] = {"gate_run": runs[gate], "read_run": runs[read], **s}
        print(
            f"deferred read of {runs[gate]}'s gated postings by {runs[read]}: gated {s['at_prod']['gated']:.1%}, "
            f"${1000 * s['at_prod']['read_usd_per_item']:.2f}/1k, review +{s['at_prod']['read_needs_review']:.1%}"
        )
    out.write_text(json.dumps(doc, indent=2) + "\n")
    print(f"wrote {out.relative_to(REPO_ROOT)}")
    return doc


def apply_runs(inp: Inputs, doc: dict) -> None:
    runs = doc.get("runs", {})
    inp.runs = runs
    inp.scenarios = doc.get("scenarios", {})
    for key, r in runs.items():
        single = (r.get("tiers_at_prod") or {}).get("single")
        if single:
            inp.extra_profiles[f"run:{key}"] = {"source_run": r["run"], "single": {single["model"]: single}}
        elif r.get("tiers_at_prod"):
            inp.extra_profiles[f"run:{key}"] = {"source_run": r["run"], "tiers": r["tiers_at_prod"]}
            t2 = r["tiers_at_prod"].get("tier2")
            if t2 and t2["model"] != OPUS and not key.startswith("dev_val."):
                inp.extra_profiles[f"tier2:{t2['model']}"] = inp.extra_profiles[f"run:{key}"]
    for key, name in (("chosen", "chosen"), ("fast_path", "fast_path")):
        r = runs.get(name)
        if not r:
            continue
        why = f"experiments/08_costmodel/runs_measured.json ({r['run']}, per class at 4.84%)"
        prefix = "routing" if key == "chosen" else "routing.fast_path"
        inp.put(f"{prefix}.agent_read_share", round(r["at_prod"]["agent_read"], 4), "measured", why)
        inp.put(f"{prefix}.violating_rate", round(r["at_prod"]["violating"], 4), "measured", why)
        if key == "chosen":
            held = r["at_prod"]["needs_review"] + r["at_prod"]["violating"]
            inp.put(
                "backfill.needs_review_share_of_window", round(held, 4), "measured", why + ", NR + VIOLATING"
            )
            k = f"deferred_below_{DEFER_DEFAULT:g}"
            if k in r["at_prod"]:
                inp.put(
                    "routing.deferred_review_rate",
                    round(r["at_prod"][k], 4),
                    "measured",
                    why
                    + f": NEEDS_REVIEW on review-only sections alone at tier-0 risk < {DEFER_DEFAULT}, no injection flag",
                )
        if key == "fast_path":
            inp.put(f"{prefix}.escalation_rate", round(r["at_prod"]["escalated"], 4), "measured", why)
            inp.put(f"{prefix}.needs_review_rate", round(r["at_prod"]["needs_review"], 4), "measured", why)


def apply_tier0_latency(inp: Inputs, doc: dict) -> None:
    m = doc["modes"]["encoder_off"]
    inp.put(
        "infra.tier0_vcpu_s",
        round(m["total_ms_p95"] / 1000, 4),
        "measured",
        f"experiments/02_classical/latency.json (`labeler prefilter latency`, {doc['n']} postings, encoder off): "
        f"p95 {m['total_ms_p95']:.1f} ms, p50 {m['total_ms_p50']:.1f} ms of one thread on a loaded box",
    )


def kafka_topics(path: Path = KAFKA_TOPICS) -> dict[str, dict]:
    doc = yaml.safe_load(path.read_text())
    defaults = doc["defaults"]
    out = {}
    for name, spec in doc["topics"].items():
        config = {**defaults.get("config", {}), **(spec.get("config") or {})}
        out[name] = {
            "partitions": int(spec["partitions"]),
            "replication_factor": int(spec.get("replication_factor", defaults["replication_factor"])),
            "retention_days": int(config["retention.ms"]) / 86_400_000,
        }
    return out


VOLUME_KEYS = {
    "label_request": ("label-requests.live",),
    "model_call_tier1": ("model-calls.tier1.live|tier1",),
    "model_call_tier2": ("model-calls.tier2.live|tier2",),
    "model_result_tier1": ("model-results.live|tier1",),
    "model_result_tier2": ("model-results.live|tier2",),
    "label_event": ("label-events|posting.labeled", "label-events|label.written"),
}


def apply_topic_volume(inp: Inputs, doc: dict, source: str) -> None:
    vol = doc["topic_volume"]
    why = f"{source} (bench.py on the in-process bus, {doc['labels_done']} dev_val postings, replay): value, key and headers"
    for key, names in VOLUME_KEYS.items():
        rows = [vol[n] for n in names]
        records = sum(r["records"] for r in rows)
        total = sum(r["value_bytes"] + r["key_bytes"] + r["header_bytes"] for r in rows)
        inp.put(
            f"infra.kafka_bytes.{key}",
            round(total / records, 1),
            "measured",
            f"{why}, mean of {records} records",
        )
    per_posting = sum(vol[n]["records"] for n in VOLUME_KEYS["label_event"]) / doc["labels_done"]
    inp.put(
        "infra.kafka_bytes.label_events_per_posting",
        round(per_posting, 3),
        "measured",
        f"{source} (bench.py on the in-process bus, replay): posting.labeled and label.written records per labeled posting",
    )


def apply_warehouse_events(inp: Inputs, doc: dict, source: str) -> None:
    lag = doc["outage"]["kafka_lag_while_down"]
    labels = doc["second_batch"]["batch"]["labeled"]
    reviews = len(doc["reviews_during_outage"])
    per_label = inp.v("infra.kafka_bytes.label_events_per_posting")
    inp.put(
        "infra.kafka.events_per_review",
        round((lag - labels * per_label) / reviews, 3),
        "measured",
        f"{source}: {lag} records of lag for {labels} labels and {reviews} reviews, less {per_label:g} events per label",
    )


def pilot(spend: Path = SPEND_LOG) -> dict:
    import numpy as np

    rows = [json.loads(line) for line in spend.read_text().splitlines() if line.strip()]
    groups: dict[tuple[str, str], list[dict]] = {}
    for r in rows:
        if r.get("tag", "") != "probe":
            groups.setdefault((r.get("tag", ""), r["model"]), []).append(r)
    out: dict[str, Any] = {
        "generated": dt.date.today().isoformat(),
        "source": str(spend.relative_to(REPO_ROOT)),
        "calls": len(rows),
        "groups": {},
    }
    for (tag, model), rs in sorted(groups.items()):
        ms = np.array([x.get("ms", 0) for x in rs], dtype=float)
        out["groups"][f"{tag}|{model}"] = {
            "tag": tag,
            "model": model,
            "n": len(rs),
            **{
                f: round(float(np.mean([x.get(f, 0) for x in rs])), 6 if f == "usd" else 1)
                for f in ("in", "out", "cache_read", "cache_write", "usd")
            },
            "ms_p50": round(float(np.percentile(ms, 50))),
            "ms_p95": round(float(np.percentile(ms, 95))),
        }
    PILOT.write_text(json.dumps(out, indent=2) + "\n")
    print(json.dumps(out, indent=2))
    print(f"wrote {PILOT.relative_to(REPO_ROOT)}")
    return out


def apply_pilot(inp: Inputs, doc: dict, min_calls: int = 10, min_for_rates: int = 100) -> None:
    groups = doc.get("groups", {})
    why = f"{doc.get('source', 'spend log')} via `labeler costmodel pilot`"

    def group(tag: str, model: str) -> dict | None:
        g = groups.get(f"{tag}|{model}")
        return g if g and g["n"] >= min_calls else None

    first = group("tier1", HAIKU) or group("single", HAIKU)
    if first:
        tag = first["tag"]
        n = first["n"]
        w = f"{why}: {n} {tag} calls on Haiku 5.5"
        inp.put("pilot.tier1.prefix_tokens", first["cache_read"] + first["cache_write"], "measured", w)
        inp.put("pilot.tier1.posting_tokens", first["in"], "measured", w)
        inp.put("pilot.tier1.output_tokens", first["out"], "measured", w)
        inp.put("latency.tier1_call_s", round(first["ms_p50"] / 1000, 2), "measured", w + " (p50)")
        _supersede(
            inp,
            ("tier1_instruction_chars", "tier1_schema_tokens", "answer_tokens", "hint_chars"),
            "pilot.tier1 token counts",
        )
        rep = groups.get(f"{tag}-repair|{HAIKU}")
        if rep:
            rw = f"{why}: {rep['n']} {tag}-repair calls"
            inp.put("pilot.tier1.repair_input_tokens", rep["in"], "measured", rw)
            inp.put("pilot.tier1.repair_output_tokens", rep["out"], "measured", rw)
            _supersede(inp, ("repair_extra_input_tokens", "repair_output_tokens"), "pilot.tier1 repair calls")
            if n >= min_for_rates:
                inp.put("routing.repair_rate", round(rep["n"] / n, 4), "measured", rw + f" / {n} first calls")
        else:
            est = first["in"] + first["out"] + inp.v("token_estimate.repair_extra_input_tokens")
            inp.put("pilot.tier1.repair_input_tokens", est, "assumed", "no repair calls recorded yet")
            inp.put(
                "pilot.tier1.repair_output_tokens", first["out"], "assumed", "no repair calls recorded yet"
            )
    for model in (HAIKU, SONNET, OPUS):
        g = group("single", model)
        if g:
            w = f"{why}: {g['n']} single calls"
            inp.put(f"pilot.single.{model}.output_tokens", g["out"], "measured", w)
            for f, key in (("in", "input"), ("cache_read", "cache_read"), ("cache_write", "cache_write")):
                inp.put(f"pilot.single.{model}.{key}_tokens", g[f], "measured", w)
            rep = groups.get(f"single-repair|{model}")
            n_rep = rep["n"] if rep else 0
            inp.put(
                f"pilot.single.{model}.repair_rate",
                round(n_rep / g["n"], 4),
                "measured",
                f"{w}, {n_rep} single-repair calls",
            )
            if rep:
                for f, key in (
                    ("in", "input"),
                    ("cache_read", "cache_read"),
                    ("cache_write", "cache_write"),
                    ("out", "output"),
                ):
                    inp.put(f"pilot.single.{model}.repair_{key}_tokens", rep[f], "measured", w)
    if all(f"pilot.single.{m}.output_tokens" in inp.leaves for m in (HAIKU, SONNET, OPUS)):
        _supersede(
            inp, tuple(f"thinking_tokens.{m}" for m in (HAIKU, SONNET, OPUS)), "pilot.single output sizes"
        )
    t2 = group("tier2", OPUS)
    if t2:
        w = f"{why}: {t2['n']} tier2 calls on Opus 5.5"
        for f, key in (
            ("in", "input"),
            ("cache_read", "cache_read"),
            ("cache_write", "cache_write"),
            ("out", "output"),
        ):
            inp.put(f"pilot.tier2.{key}_per_call", t2[f], "measured", w)
        inp.put("latency.tier2_call_s", round(t2["ms_p50"] / 1000, 2), "measured", w + " (p50)")


def apply_prompt_sizes(inp: Inputs, policy_version: str = "v1") -> None:
    try:
        from labeler.agent.prompt import system_text
        from labeler.agent.schema import output_schema
        from labeler.agent.tier2 import addendum
        from labeler.agent.tools import tool_definitions
        from labeler.policy import load_policy
    except ImportError:
        return
    policy = load_policy(policy_version)
    max_tools = int(inp.leaves.get("config.tier2_max_tool_calls", {"value": 4})["value"])
    t1 = len(system_text(policy))
    t2 = len(system_text(policy, addendum(True, max_tools)))
    tools = len(json.dumps(tool_definitions(True)))
    schema = len(json.dumps(output_schema(policy)))
    why = (
        "src/labeler/agent (system_text, tier-2 addendum, tool_definitions, output_schema) for policy "
        + policy_version
    )
    inp.put("measured.tier1_system_chars", t1, "measured", why)
    inp.put("measured.tier2_system_chars", t2 + tools, "measured", why + "; includes tool definitions")
    inp.put("measured.output_schema_chars", schema, "measured", why + "; sent with tier 1 and tier 2")
    if "pilot.tier1.prefix_tokens" in inp.leaves:
        prefix2 = inp.v("pilot.tier1.prefix_tokens") * (t2 + tools + schema) / (t1 + schema)
        inp.put(
            "pilot.tier2.prefix_tokens",
            round(prefix2),
            "assumed",
            "measured tier-1 prefix tokens x (tier-2 prefix chars / tier-1 prefix chars), schema in both",
        )
        _supersede(inp, ("tier2_instruction_chars", "tier2_tool_def_tokens"), "pilot.tier2.prefix_tokens")
    if "pilot.tier1.prefix_tokens" in inp.leaves and "pilot.tier2.prefix_tokens" in inp.leaves:
        _supersede(inp, ("chars_per_token",), "pilot.tier1 and pilot.tier2 token counts")


def _supersede(inp: Inputs, names: tuple[str, ...], by: str) -> None:
    for name in names:
        key = f"token_estimate.{name}"
        if key in inp.leaves:
            inp.put(key, inp.v(key), "unused", f"superseded by {by}")


def load_inputs(
    assumptions: Path = ASSUMPTIONS,
    pricing: Path = PRICING_YAML,
    infra: Path = INFRA_PRICES,
    measured: Path = MEASURED,
    ratio: Path = TOKEN_RATIO,
    profile: Path = MEASURED_PROFILE,
    pilot_calls: Path = PILOT,
    runs: Path = RUNS_MEASURED,
    tier0_latency: Path = TIER0_LATENCY,
    topic_volume: Path = TOPIC_VOLUME,
    warehouse_e2e: Path = WAREHOUSE_E2E,
    policy_version: str = "v1",
    with_global_ratio: bool = True,
) -> Inputs:
    from labeler.policy import load_policy

    prices, price_source = load_prices(pricing)
    infra_doc = yaml.safe_load(infra.read_text())
    inp = Inputs(
        leaves=flatten(yaml.safe_load(assumptions.read_text())),
        prices=prices,
        infra={k: float(v["usd"]) for k, v in infra_doc["prices"].items()},
        policy_chars=len(load_policy(policy_version).render()),
        sources={"bedrock": price_source, **{k: v["url"] for k, v in infra_doc["sources"].items()}},
    )
    apply_measured(inp, json.loads(measured.read_text()))
    if ratio.exists():
        r = json.loads(ratio.read_text())
        inp.put(
            "token_estimate.chars_per_token",
            r["chars_per_token"],
            "measured",
            f"Bedrock CountTokens on {r['sample']['n']} dev_train postings ({r['model']})",
        )
    if MODELS_YAML.exists():
        roles = yaml.safe_load(MODELS_YAML.read_text()).get("roles", {})
        for role in ("tier1", "tier2"):
            if role in roles and "max_tokens" in roles[role]:
                inp.max_tokens[role] = int(roles[role]["max_tokens"])
        if "max_tool_calls" in roles.get("tier2", {}):
            inp.put(
                "config.tier2_max_tool_calls",
                int(roles["tier2"]["max_tool_calls"]),
                "config",
                "config/models.yaml",
            )
    if pilot_calls.exists():
        apply_pilot(inp, json.loads(pilot_calls.read_text()))
    apply_prompt_sizes(inp, policy_version)
    if profile.exists():
        apply_profile(inp, json.loads(profile.read_text()), _shown(profile))
    for name, path in (
        ("fast_path", FAST_PATH_PROFILE),
        ("noprec", NOPREC_PROFILE),
        *((f"tier2:{m}", p) for m, p in TIER2_PROFILES.items()),
    ):
        if path.exists():
            inp.extra_profiles[name] = json.loads(path.read_text())
    if runs.exists():
        apply_runs(inp, json.loads(runs.read_text()))
    if tier0_latency.exists():
        apply_tier0_latency(inp, json.loads(tier0_latency.read_text()))
    inp.kafka_topics = kafka_topics()
    if topic_volume.exists():
        apply_topic_volume(inp, json.loads(topic_volume.read_text()), _shown(topic_volume))
    if warehouse_e2e.exists():
        apply_warehouse_events(inp, json.loads(warehouse_e2e.read_text()), _shown(warehouse_e2e))
    if with_global_ratio:
        try:
            inp.global_ratio = global_profile_ratio()
        except (OSError, ValueError, KeyError):
            inp.global_ratio = {}
    return inp


@dataclass(frozen=True)
class TierUse:
    model: str
    calls: float
    input: float
    cache_read: float = 0.0
    cache_write: float = 0.0
    output: float = 0.0
    source: str = "estimate"

    def cost(self, prices: dict[str, Price], ratio: float = 1.0) -> float:
        p = prices[self.model]
        usd = self.input * p.input + self.output * p.output
        usd += self.cache_read * (p.cache_read if p.cache_read is not None else p.input)
        usd += self.cache_write * (p.cache_write_5m if p.cache_write_5m is not None else p.input)
        return usd * ratio / 1e6

    def quota_tokens(self, burndown: float, cache_read_counts: bool) -> float:
        return (
            self.input
            + self.cache_write
            + (self.cache_read if cache_read_counts else 0.0)
            + burndown * self.output
        )

    def total_tokens(self) -> float:
        return self.input + self.cache_read + self.cache_write + self.output

    def uncached(self) -> TierUse:
        return TierUse(
            self.model,
            self.calls,
            self.input + self.cache_read + self.cache_write,
            0.0,
            0.0,
            self.output,
            self.source,
        )

    def plus_input(self, tokens_per_call: float) -> TierUse:
        return TierUse(
            self.model,
            self.calls,
            self.input + tokens_per_call * self.calls,
            self.cache_read,
            self.cache_write,
            self.output,
            self.source,
        )


def _text_tokens(inp: Inputs) -> tuple[float, float]:
    cpt = inp.v("token_estimate.chars_per_token")
    posting = (
        inp.v("measured.posting_chars_mean")
        + inp.v("measured.meta_chars_mean")
        + inp.v("token_estimate.hint_chars")
    ) / cpt
    return posting, inp.policy_chars / cpt


def output_delta(inp: Inputs, model: str, base: str) -> float:
    keys = [f"pilot.single.{m}.output_tokens" for m in (model, base)]
    if all(k in inp.leaves for k in keys):
        return inp.v(keys[0]) - inp.v(keys[1])
    return inp.v(f"token_estimate.thinking_tokens.{model}") - inp.v(f"token_estimate.thinking_tokens.{base}")


def estimate_single(inp: Inputs, model: str, cached: bool, image_tokens: float = 0.0) -> TierUse:
    key = f"pilot.single.{model}"
    if f"{key}.input_tokens" in inp.leaves:
        r = inp.v(f"{key}.repair_rate")
        rep = f"{key}.repair_input_tokens" in inp.leaves
        first = [inp.v(f"{key}.{f}_tokens") for f in ("input", "cache_read", "cache_write", "output")]
        repair = [
            inp.v(f"{key}.repair_{f}_tokens") if rep else 0.0
            for f in ("input", "cache_read", "cache_write", "output")
        ]
        use = TierUse(
            model,
            1 + r,
            input=first[0] + r * repair[0] + image_tokens * (1 + r),
            cache_read=first[1] + r * repair[1],
            cache_write=first[2] + r * repair[2],
            output=first[3] + r * repair[3],
            source="measured",
        )
        return use if cached else use.uncached()
    r = inp.v("routing.repair_rate")
    think = inp.v(f"token_estimate.thinking_tokens.{model}")
    if "pilot.tier1.prefix_tokens" in inp.leaves:
        delta = output_delta(inp, model, HAIKU)
        prefix = inp.v("pilot.tier1.prefix_tokens")
        suffix = inp.v("pilot.tier1.posting_tokens") + image_tokens
        out1 = inp.v("pilot.tier1.output_tokens") + delta
        repair_in = inp.v("pilot.tier1.repair_input_tokens") + image_tokens
        repair_out = inp.v("pilot.tier1.repair_output_tokens") + delta
    else:
        cpt = inp.v("token_estimate.chars_per_token")
        posting, policy = _text_tokens(inp)
        prefix = (
            inp.v("token_estimate.tier1_instruction_chars") / cpt
            + policy
            + inp.v("token_estimate.tier1_schema_tokens")
        )
        suffix = posting + image_tokens
        answer = inp.v("token_estimate.answer_tokens")
        out1 = answer + think
        repair_in = suffix + answer + inp.v("token_estimate.repair_extra_input_tokens")
        repair_out = inp.v("token_estimate.repair_output_tokens")
    output = out1 + r * repair_out
    if not cached:
        return TierUse(model, 1 + r, prefix + suffix + r * (prefix + repair_in), 0.0, 0.0, output)
    h = inp.v("routing.cache_hit_rate")
    return TierUse(
        model,
        1 + r,
        input=suffix + r * repair_in,
        cache_read=h * prefix + r * prefix,
        cache_write=(1 - h) * prefix,
        output=output,
    )


def estimate_agent(inp: Inputs, model: str, cached: bool, image_tokens: float = 0.0) -> TierUse:
    T = inp.v("token_estimate.tier2_calls")
    if "pilot.tier2.output_per_call" in inp.leaves:
        delta = output_delta(inp, model, OPUS)
        use = TierUse(
            model,
            T,
            input=T * (inp.v("pilot.tier2.input_per_call") + image_tokens),
            cache_read=T * inp.v("pilot.tier2.cache_read_per_call"),
            cache_write=T * inp.v("pilot.tier2.cache_write_per_call"),
            output=T * (inp.v("pilot.tier2.output_per_call") + delta),
        )
        return use if cached else use.uncached()
    if "pilot.tier2.prefix_tokens" in inp.leaves:
        P = inp.v("pilot.tier2.prefix_tokens")
        S = inp.v("pilot.tier1.posting_tokens") + inp.v("token_estimate.tier2_draft_tokens") + image_tokens
    else:
        cpt = inp.v("token_estimate.chars_per_token")
        posting, policy = _text_tokens(inp)
        P = (
            inp.v("token_estimate.tier2_instruction_chars") / cpt
            + policy
            + inp.v("token_estimate.tier2_tool_def_tokens")
        )
        S = posting + inp.v("token_estimate.tier2_draft_tokens") + image_tokens
    O = inp.v("token_estimate.tier2_output_per_call") + output_delta(inp, model, OPUS)
    R = inp.v("token_estimate.tier2_tool_result_tokens")
    if not cached:
        return TierUse(model, T, T * (P + S) + (O + R) * T * (T - 1) / 2, 0.0, 0.0, T * O)
    h = inp.v("routing.cache_hit_rate")
    reads = h * P + (T - 1) * (P + S) + (O + R) * (T - 1) * (T - 2) / 2
    writes = (1 - h) * P + S + (T - 1) * (O + R)
    return TierUse(model, T, 0.0, reads, writes, T * O)


def _profile_use(entry: dict, model: str) -> TierUse:
    return TierUse(
        model=entry.get("model", model),
        calls=float(entry.get("calls_per_item", 1.0)),
        input=float(entry.get("input_tokens", 0.0)),
        cache_read=float(entry.get("cache_read_tokens", 0.0)),
        cache_write=float(entry.get("cache_write_tokens", 0.0)),
        output=float(entry.get("output_tokens", 0.0)),
        source="measured",
    )


def tier_use(
    inp: Inputs,
    role: str,
    model: str,
    cached: bool,
    image_tokens: float = 0.0,
    profile: dict | None = None,
) -> TierUse:
    entry = None
    docs = [profile if profile is not None else inp.profile]
    if role == "tier2":
        docs.append(inp.extra_profiles.get(f"tier2:{model}"))
    for doc in docs:
        if not doc:
            continue
        if role in ("tier1", "tier2"):
            e = doc.get("tiers", {}).get(role)
        else:
            e = doc.get("single", {}).get(model)
        if e and e.get("model", model) == model:
            entry = e
            break
    if entry:
        use = _profile_use(entry, model)
        use = use if cached else use.uncached()
        return use.plus_input(image_tokens) if image_tokens else use
    if role == "tier2":
        return estimate_agent(inp, model, cached, image_tokens)
    return estimate_single(inp, model, cached, image_tokens)


@dataclass(frozen=True)
class Step:
    tier: str
    use: TierUse
    share: float


@dataclass(frozen=True)
class Design:
    key: str
    label: str
    steps: tuple[Step, ...]
    tier0: bool = True
    skip: float = 0.0
    note: str = ""

    def llm_per_item(self, prices: dict[str, Price], ratios: dict[str, float] | None = None) -> float:
        ratios = ratios or {}
        return (1 - self.skip) * sum(
            s.share * s.use.cost(prices, ratios.get(s.use.model, 1.0)) for s in self.steps
        )

    def by_step(self, prices: dict[str, Price]) -> dict[str, float]:
        return {s.tier: (1 - self.skip) * s.share * s.use.cost(prices) for s in self.steps}

    @property
    def source(self) -> str:
        kinds = {s.use.source for s in self.steps}
        return "measured" if kinds == {"measured"} else ("estimate" if kinds == {"estimate"} else "mixed")


HAIKU, SONNET, OPUS = "claude-haiku-5-5", "claude-sonnet-5-5", "claude-opus-5-5"


def build_designs(inp: Inputs, image_tokens: float = 0.0) -> dict[str, Design]:
    read = inp.v("routing.agent_read_share")
    e = inp.v("routing.escalation_rate")
    x = inp.extra_profiles
    base = x.get("run:chosen") or inp.profile
    fp = x.get("run:fast_path") or x.get("fast_path")
    fp_read = inp.v("routing.fast_path.agent_read_share")
    fp_e = inp.v("routing.fast_path.escalation_rate")
    noprec = x.get("run:chosen_noprec") or x.get("noprec")
    noprec_doc = x.get("noprec") or {}
    noprec_e = prod_rate(noprec_doc["escalation_rate"]) if "escalation_rate" in noprec_doc else e

    def single(model: str) -> Step:
        key = {OPUS: "opus_all", SONNET: "sonnet_all", HAIKU: "haiku_all"}[model]
        return Step("single", tier_use(inp, "single", model, True, image_tokens, x.get(f"run:{key}")), 1.0)

    def t1(cached: bool = True, share: float = read, profile: dict | None = base) -> Step:
        return Step("tier1", tier_use(inp, "tier1", HAIKU, cached, image_tokens, profile), share)

    def t2(model: str, share: float, cached: bool = True, profile: dict | None = base) -> Step:
        return Step("tier2", tier_use(inp, "tier2", model, cached, image_tokens, profile), share)

    designs = [
        Design("opus_all", "(a) Opus 5.5 on every posting", (single(OPUS),), tier0=False),
        Design("sonnet_all", "(b) Sonnet 5.5 on every posting", (single(SONNET),), tier0=False),
        Design("haiku_all", "(c) Haiku 5.5 on every posting", (single(HAIKU),), tier0=False),
        Design(
            "chosen",
            "(d) cascade: tier 0 routes, Haiku 5.5 reads every posting, Opus 5.5 on escalations (chosen)",
            (t1(), t2(OPUS, e)),
        ),
        Design(
            "fast_path",
            "(e) option: (d) with the tier-0 fast path (low-risk postings ALLOWED unread)",
            (t1(share=fp_read, profile=fp), t2(OPUS, fp_e, profile=fp)),
        ),
        Design(
            "chosen_noprec",
            "(d) without precedents in the tier-2 request",
            (t1(profile=noprec), t2(OPUS, noprec_e, profile=noprec)),
            note="sensitivity",
        ),
        Design(
            "chosen_uncached",
            "(d) without prompt caching",
            (t1(cached=False), t2(OPUS, e, cached=False)),
            note="sensitivity",
        ),
        Design(
            "chosen_sonnet_t2",
            "(d) with Sonnet 5.5 as tier 2",
            (t1(), t2(SONNET, e)),
            note="sensitivity",
        ),
        Design(
            "chosen_haiku_t2",
            "(d) with Haiku 5.5 as tier 2",
            (t1(), t2(HAIKU, e)),
            note="sensitivity",
        ),
        Design(
            "chosen_dedup",
            "(d) + decision reuse for exact duplicates (not built)",
            (t1(), t2(OPUS, e)),
            skip=inp.v("measured.dedup_exact"),
            note="sensitivity",
        ),
        Design(
            "fast_path_sonnet_t2",
            "(e) with Sonnet 5.5 as tier 2",
            (t1(share=fp_read, profile=fp), t2(SONNET, fp_e)),
            note="sensitivity",
        ),
        Design(
            "haiku_cached",
            "tier 0 + Haiku 5.5 on every posting, no tier 2",
            (t1(),),
            note="Basic service tier",
        ),
    ]
    return {d.key: d for d in designs}


def items_per_month(inp: Inputs, scale: float = 1.0) -> float:
    return inp.v("volume.postings_per_day") * inp.v("volume.days_per_month") * scale


def image_tokens(inp: Inputs) -> float:
    long_edge = inp.v("media.image_long_edge_px")
    short_edge = long_edge * inp.v("media.image_aspect")
    return math.ceil(long_edge / 28) * math.ceil(short_edge / 28)


MSK_PARTITIONS_PER_BROKER = {"msk_kafka_m7g_large_hour": 1000, "msk_kafka_m7g_xlarge_hour": 1000}
AURORA_BYTES_PER_CONNECTION = 9_531_392
AURORA_RESERVED_CONNECTIONS = 3


def _scale(inp: Inputs, scale: str) -> float:
    return 1.0 if scale == "1x" else float(inp.v("volume.growth_factor"))


def _fargate(p: dict[str, float], tasks: dict[str, dict]) -> float:
    return sum(
        t["count"]
        * (t["vcpu"] * p["fargate_arm_vcpu_hour"] + t["gb"] * p["fargate_arm_gb_hour"])
        * HOURS_PER_MONTH
        for t in tasks.values()
    )


def calls_per_item(design: Design) -> dict[str, float]:
    out = {"tier1": 0.0, "tier2": 0.0}
    for s in design.steps:
        out[s.tier] = out.get(s.tier, 0.0) + (1 - design.skip) * s.share * s.use.calls
    return out


def _reviews_per_day(inp: Inputs, k: float) -> float:
    audits = inp.v("review.audit_allowed_per_day") + inp.v("review.audit_violating_per_day")
    return inp.v("volume.postings_per_day") * k * inp.v("routing.needs_review_rate") + audits


def kafka_sizing(inp: Inputs, scale: str, relabel_items: float, calls: dict[str, float]) -> dict:
    p = inp.infra
    k = _scale(inp, scale)
    b = lambda key: inp.v(f"infra.kafka_bytes.{key}")
    t1, t2 = calls["tier1"], calls["tier2"]
    per_item = {
        "label-requests": b("label_request"),
        "model-calls.tier1": t1 * b("model_call_tier1"),
        "model-calls.tier2": t2 * b("model_call_tier2"),
        "model-results": t1 * b("model_result_tier1") + t2 * b("model_result_tier2"),
        "label-events": b("label_events_per_posting") * b("label_event"),
    }
    days = inp.v("volume.days_per_month")
    live_day = inp.v("volume.postings_per_day") * k
    reviews_day = _reviews_per_day(inp, k) * inp.v("infra.kafka.events_per_review") * b("label_event")
    full = inp.v("backfill.items_full") * k
    full_days = inp.v("backfill.target_hours_full") / 24
    groups = inp.v("infra.kafka.consumer_groups")
    topics = inp.kafka_topics or kafka_topics()
    replicas = inp.v("infra.kafka.offsets_partitions") * 3
    stored = produced = consumed = 0.0
    on_disk: dict[str, float] = {}
    for name, t in topics.items():
        replicas += t["partitions"] * t["replication_factor"]
        kind, _, lane = name.rpartition(".") if name.endswith((".live", ".backfill")) else (name, "", "")
        if kind not in per_item:
            continue
        burst = full * per_item[kind] * min(1.0, t["retention_days"] / full_days)
        if kind == "label-events":
            day, month = (
                live_day * per_item[kind] + reviews_day,
                (live_day * days + relabel_items) * per_item[kind],
            )
            month += reviews_day * days
        elif lane == "live":
            day, month, burst = live_day * per_item[kind], live_day * days * per_item[kind], 0.0
        else:
            day, month = 0.0, relabel_items * per_item[kind]
        on_disk[name] = (day * t["retention_days"] + burst) * t["replication_factor"]
        stored += on_disk[name]
        produced += month
        consumed += month * groups.get(name, 1)
    msk = inp.v(f"infra.msk_{scale}")
    brokers = msk["brokers"]
    stored_gb = stored / brokers / 1e9
    provisioned_gb = max(1, math.ceil(stored_gb / inp.v("infra.kafka.disk_max_utilization")))
    cross_az_gb = (produced + consumed) / 1e9 * inp.v("infra.kafka.cross_az_share")
    item_bytes = sum(per_item.values())
    peak_s = inp.v("volume.postings_per_day") * k / SECONDS_PER_DAY * inp.v("volume.peak_factor")
    return {
        "broker": msk["broker"],
        "brokers": brokers,
        "bytes_per_item": per_item,
        "bytes_per_item_total": item_bytes,
        "partition_replicas_per_broker": replicas / brokers,
        "recommended_replicas_per_broker": MSK_PARTITIONS_PER_BROKER.get(msk["broker"]),
        "stored_gb_per_broker": stored_gb,
        "stored_gb_by_topic": {n: v / 1e9 for n, v in on_disk.items()},
        "provisioned_gb_per_broker": provisioned_gb,
        "produced_gb_month": produced / 1e9,
        "consumed_gb_month": consumed / 1e9,
        "cross_az_gb_month": cross_az_gb,
        "ingress_mb_s_peak": (peak_s + full / (full_days * SECONDS_PER_DAY)) * item_bytes / 1e6,
        "usd_brokers": brokers * p[msk["broker"]] * HOURS_PER_MONTH,
        "usd_storage": brokers * provisioned_gb * p["msk_storage_gb_month"],
        "usd_cross_az": cross_az_gb * 2 * p["ec2_regional_transfer_gb"],
    }


def clickhouse_sizing(inp: Inputs, scale: str, relabel_items: float) -> dict:
    p = inp.infra
    k = _scale(inp, scale)
    ch = inp.v(f"infra.clickhouse_{scale}")
    disk = inp.v("infra.clickhouse_disk")
    rows_month = (
        items_per_month(inp, k) + relabel_items + _reviews_per_day(inp, k) * inp.v("volume.days_per_month")
    )
    data_gb = rows_month * disk["retention_months"] * disk["bytes_per_row"] / 1e9
    volume_gb = math.ceil(data_gb * disk["merge_headroom"] + disk["root_gb"])
    return {
        "instance": ch["instance"],
        "memory_gib": ch["memory_gib"],
        "rows_per_month": rows_month,
        "data_gb": data_gb,
        "volume_gb": volume_gb,
        "usd_instance": p[ch["instance"]] * HOURS_PER_MONTH,
        "usd_volume": volume_gb * p["ebs_gp3_gb_month"],
    }


def aurora_connections(inp: Inputs, scale: str) -> dict:
    db = inp.v(f"infra.aurora_{scale}")
    memory = inp.v("infra.aurora_instance_memory_gib")[db["instance"]]
    max_connections = min(memory * 2**30 / AURORA_BYTES_PER_CONNECTION, 5000)
    pool = inp.v("infra.app_db_pool_per_task")
    app = sum(math.ceil(t["count"]) * pool for t in inp.v(f"infra.tasks_{scale}").values())
    keycloak = inp.v(f"infra.keycloak_{scale}")["count"] * inp.v("infra.keycloak_db")["pool_per_task"]
    grafana = inp.v(f"infra.grafana_{scale}")
    grafana_n = grafana["count"] * grafana["db_connections"]
    needed = app + keycloak + grafana_n + AURORA_RESERVED_CONNECTIONS
    return {
        "max_connections_at_most": max_connections,
        "app": app,
        "keycloak": keycloak,
        "grafana": grafana_n,
        "needed": needed,
        "fits": needed <= max_connections,
    }


def infra_details(inp: Inputs, scale: str, relabel_items: float, calls: dict[str, float]) -> dict:
    return {
        "kafka": kafka_sizing(inp, scale, relabel_items, calls),
        "clickhouse": clickhouse_sizing(inp, scale, relabel_items),
        "aurora_connections": aurora_connections(inp, scale),
    }


def infra_month(
    inp: Inputs, scale: str, relabel_items: float, calls: dict[str, float] | None = None
) -> dict[str, float]:
    p = inp.infra
    k = _scale(inp, scale)
    items = items_per_month(inp, k)
    if calls is None:
        calls = {"tier1": inp.v("routing.agent_read_share"), "tier2": inp.v("routing.escalation_rate")}
    fargate = _fargate(p, inp.v(f"infra.tasks_{scale}"))
    kafka = kafka_sizing(inp, scale, relabel_items, calls)
    house = clickhouse_sizing(inp, scale, relabel_items)
    keycloak = _fargate(p, {"keycloak": inp.v(f"infra.keycloak_{scale}")})
    grafana = _fargate(p, {"grafana": inp.v(f"infra.grafana_{scale}")})
    db = inp.v(f"infra.aurora_{scale}")
    aurora = (
        db["count"] * p[db["instance"]] * HOURS_PER_MONTH + db["storage_gb"] * p["aurora_storage_gb_month"]
    )
    aurora += (items + relabel_items) * db["io_per_item"] / 1e6 * p["aurora_io_per_million"]
    os_ = inp.v(f"infra.opensearch_{scale}")
    search = os_["count"] * (
        p[os_["instance"]] * HOURS_PER_MONTH + os_["gb_per_node"] * p["opensearch_gp3_gb_month"]
    )
    processed = items + relabel_items
    api_requests = items * inp.v("infra.apigw_requests_per_item") + inp.v(
        "infra.analyst_requests_per_day"
    ) * inp.v("volume.days_per_month")
    apigw = api_requests / 1e6 * p["apigw_http_per_million"]
    s3_gb = items * inp.v("infra.s3_kb_per_item") / 1e6 * inp.v("infra.s3_retention_months")
    s3 = (
        s3_gb * p["s3_standard_gb_month"]
        + processed * inp.v("infra.s3_puts_per_item") / 1000 * p["s3_put_per_1k"]
    )
    logs = processed * inp.v("infra.log_kb_per_item") / 1e6 * p["cloudwatch_logs_ingest_gb"]
    cw = logs + inp.v("infra.custom_metrics") * p["cloudwatch_metric_month"]
    vpc = inp.v("infra.vpc_endpoints") * inp.v("infra.azs") * HOURS_PER_MONTH * p["vpc_endpoint_hour"]
    vpc += processed * inp.v("infra.vpc_endpoint_gb_per_item") * p["vpc_endpoint_gb"]
    return {
        "ECS Fargate (API, relay, orchestrator with the re-label driver, model workers; Graviton)": fargate,
        "Amazon MSK (3 brokers in 3 AZs, broker storage)": kafka["usd_brokers"] + kafka["usd_storage"],
        "Kafka client traffic between AZs": kafka["usd_cross_az"],
        "Aurora PostgreSQL (instances, storage, I/O; also Keycloak's and Grafana's databases)": aurora,
        "Keycloak (ECS Fargate; database on the Aurora cluster)": keycloak,
        "ClickHouse (one EC2 instance, gp3 EBS)": house["usd_instance"] + house["usd_volume"],
        "Grafana (ECS Fargate)": grafana,
        "OpenSearch Service (3 AZ, gp3)": search,
        "API Gateway HTTP API": apigw,
        "S3 (raw postings, decisions, traces)": s3,
        "CloudWatch (logs, metrics)": cw,
        "VPC interface endpoints": vpc,
    }


def media_per_item(
    inp: Inputs, designs_img: dict[str, Design], designs: dict[str, Design], key: str
) -> dict[str, float]:
    images = inp.v("media.share_with_images") * inp.v("media.images_per_posting")
    model = designs_img[key].llm_per_item(inp.prices) - designs[key].llm_per_item(inp.prices)
    ocr = images * inp.infra["rekognition_detect_text_per_image"]
    links = inp.v("measured.url_share") * (
        inp.v("media.link_fetch_gb_s") * inp.infra["lambda_arm_gb_second"]
        + inp.infra["lambda_arm_per_million"] / 1e6
    )
    return {
        "image tokens in the model calls": model,
        "OCR (Rekognition DetectText)": ocr,
        "link fetch (Lambda)": links,
    }


def capacity(inp: Inputs, design: Design, items_per_s: float) -> list[dict]:
    rows = []
    cr = inp.v("quotas.cache_read_counts")
    for s in design.steps:
        m = s.use.model
        flow = items_per_s * (1 - design.skip) * s.share
        calls_s = flow * s.use.calls
        burn = inp.v(f"quotas.output_burndown.{m}")
        tpm = flow * 60 * s.use.quota_tokens(burn, cr)
        quota = inp.v(f"quotas.tpm.{m}")
        latency = inp.v("latency.tier1_call_s" if s.tier != "tier2" else "latency.tier2_call_s")
        concurrency = calls_s * latency
        role = "tier2" if s.tier == "tier2" else "tier1"
        per_call_input = (s.use.input + s.use.cache_write) / max(s.use.calls, 1e-9)
        rows.append(
            {
                "tier": s.tier,
                "model": m,
                "items_per_s": flow,
                "calls_per_min": calls_s * 60,
                "input_tpm": flow * 60 * (s.use.input + s.use.cache_write + s.use.cache_read),
                "output_tpm": flow * 60 * s.use.output,
                "quota_tpm_used": tpm,
                "quota_tpm": quota,
                "utilisation": tpm / quota if quota else None,
                "concurrency": concurrency,
                "inflight_reservation": concurrency * (per_call_input + inp.max_tokens[role]),
                "tokens_per_day_all": flow * SECONDS_PER_DAY * s.use.total_tokens(),
                "tokens_per_day_uncached": flow * SECONDS_PER_DAY * (s.use.total_tokens() - s.use.cache_read),
            }
        )
    return rows


def backfill_rows(inp: Inputs, design: Design) -> list[dict]:
    per_item = design.llm_per_item(inp.prices)
    full = inp.v("backfill.items_full")
    nr = inp.v("backfill.needs_review_share_of_window")
    rows = [
        {
            "scope": "all (decision text or edge cases changed)",
            "share": 1.0,
            "hours": inp.v("backfill.target_hours_full"),
        }
    ]
    for key, leaf in inp.leaves.items():
        if key.startswith("measured.scope."):
            sid = key.rsplit(".", 1)[1]
            share = min(1.0, leaf["value"] + nr * (1 - leaf["value"]))
            rows.append(
                {
                    "scope": f"affected by a change to {sid}",
                    "share": share,
                    "hours": inp.v("backfill.target_hours_affected"),
                }
            )
    for r in rows:
        r["items"] = full * r["share"]
        r["llm_usd"] = r["items"] * per_item
        r["items_per_s"] = r["items"] / (r["hours"] * 3600)
    return rows


def review_load(inp: Inputs, items_per_day: float, nr_rate: float, audits: bool = True) -> dict[str, float]:
    reviews = items_per_day * nr_rate
    audits = (
        (inp.v("review.audit_allowed_per_day") + inp.v("review.audit_violating_per_day")) if audits else 0
    )
    hours = (reviews + audits) * inp.v("review.minutes_per_review") / 60
    fte = hours / inp.v("review.productive_hours_per_shift")
    return {
        "needs_review_per_day": reviews,
        "audits_per_day": audits,
        "analyst_hours_per_day": hours,
        "analysts_on_shift": fte,
        "headcount_7_day": fte * inp.v("review.coverage_factor"),
        "review_usd_per_1k": 1000
        * nr_rate
        * inp.v("review.minutes_per_review")
        / 60
        * inp.v("review.loaded_usd_per_hour"),
    }


def service_tiers(
    inp: Inputs, designs: dict[str, Design], infra_per_1k: float, infra_month_1x: float
) -> list[dict]:
    rows = []
    items_1k_month = items_per_month(inp) / 1000
    for tier in ("basic", "pro", "enterprise"):
        d = designs[inp.v(f"service_tiers.{tier}.design")]
        llm = 1000 * d.llm_per_item(inp.prices)
        price = inp.v(f"service_tiers.{tier}.usd_per_1k")
        cost = llm + infra_per_1k
        revenue = price
        if tier == "enterprise":
            cost = (
                llm
                + inp.v("service_tiers.enterprise.dedicated_infra_share") * infra_month_1x / items_1k_month
            )
            revenue = price + inp.v("service_tiers.enterprise.platform_fee_month") / items_1k_month
        rows.append(
            {
                "tier": tier,
                "design": d.key,
                "llm_per_1k": llm,
                "cost_per_1k": cost,
                "price_per_1k": price,
                "revenue_per_1k": revenue,
                "gross_margin": 1 - cost / revenue,
            }
        )
    return rows


def compute(inp: Inputs) -> dict:
    from labeler.metrics import PROD_PREVALENCE

    designs = build_designs(inp)
    designs_img = build_designs(
        inp,
        image_tokens=image_tokens(inp) * inp.v("media.share_with_images") * inp.v("media.images_per_posting"),
    )
    chosen = designs["chosen"]
    items_m = items_per_month(inp)
    growth = inp.v("volume.growth_factor")
    avg_s = inp.v("volume.postings_per_day") / SECONDS_PER_DAY
    peak_s = avg_s * inp.v("volume.peak_factor")

    scopes = sorted(r["share"] for r in backfill_rows(inp, chosen)[1:])
    median_scope = scopes[len(scopes) // 2] if scopes else 0.0
    relabel_items = 4 * inp.v("backfill.items_full") * median_scope
    calls = calls_per_item(chosen)
    infra_1x = infra_month(inp, "1x", relabel_items, calls)
    infra_10x = infra_month(inp, "10x", relabel_items * growth, calls)
    infra_sizing = {
        "1x": infra_details(inp, "1x", relabel_items, calls),
        "10x": infra_details(inp, "10x", relabel_items * growth, calls),
        "calls_per_item": calls,
    }
    infra_1x_total, infra_10x_total = sum(infra_1x.values()), sum(infra_10x.values())
    infra_per_1k = infra_1x_total / (items_m / 1000)
    infra_per_1k_10x = infra_10x_total / (items_m * growth / 1000)

    alternatives = []
    for d in designs.values():
        llm_1k = 1000 * d.llm_per_item(inp.prices)
        run = inp.runs.get(d.key)
        alternatives.append(
            {
                "key": d.key,
                "label": d.label,
                "note": d.note,
                "source": d.source,
                "measured_run": run["run"] if run else None,
                "measured_llm_per_1k": run["usd_per_1k_at_prod"] if run else None,
                "measured_review_rate": run["at_prod"]["needs_review"] if run else None,
                "llm_per_1k": llm_1k,
                "by_step_per_1k": {k: 1000 * v for k, v in d.by_step(inp.prices).items()},
                "infra_per_1k": infra_per_1k,
                "total_per_1k": llm_1k + infra_per_1k,
                "llm_month": llm_1k * items_m / 1000,
                "total_month": (llm_1k + infra_per_1k) * items_m / 1000,
                "total_month_10x": (llm_1k + infra_per_1k_10x) * items_m * growth / 1000,
            }
        )

    profiles = {
        k: [
            {
                "tier": s.tier,
                "share": s.share,
                **{
                    f: getattr(s.use, f)
                    for f in ("model", "calls", "input", "cache_read", "cache_write", "output", "source")
                },
                "usd_per_item_at_tier": s.use.cost(inp.prices),
            }
            for s in designs[k].steps
        ]
        for k in ("opus_all", "sonnet_all", "haiku_all", "chosen", "fast_path")
    }

    sweep = []
    for e in (0.03, 0.05, 0.08, 0.10, 0.15, 0.20, 0.30):
        trial = dataclasses.replace(inp, leaves=dict(inp.leaves))
        trial.put("routing.escalation_rate", e, "sweep", "")
        d = build_designs(trial)
        sweep.append(
            {
                "escalation_rate": e,
                "chosen_per_1k": 1000 * d["chosen"].llm_per_item(inp.prices),
                "chosen_sonnet_t2_per_1k": 1000 * d["chosen_sonnet_t2"].llm_per_item(inp.prices),
            }
        )

    cap = {}
    for name, rate in (
        ("average", avg_s),
        ("peak", peak_s),
        ("10x average", avg_s * growth),
        ("10x peak", peak_s * growth),
    ):
        cap[name] = {"items_per_s": rate, "tiers": capacity(inp, chosen, rate)}
    daily = {
        name: sum(t["tokens_per_day_uncached"] for t in capacity(inp, chosen, rate))
        for name, rate in (("1x", avg_s), ("10x", avg_s * growth))
    }
    daily_all = {
        name: sum(t["tokens_per_day_all"] for t in capacity(inp, chosen, rate))
        for name, rate in (("1x", avg_s), ("10x", avg_s * growth))
    }
    tier0_vcpu_peak = {
        "1x": peak_s * inp.v("infra.tier0_vcpu_s"),
        "10x": peak_s * growth * inp.v("infra.tier0_vcpu_s"),
    }

    bf = backfill_rows(inp, chosen)
    day_quota = inp.v("quotas.tokens_per_day")
    spare = max(0.0, day_quota - daily["1x"])
    regions = inp.v("backfill.dedicated_account_regions")
    for r in bf:
        r["capacity"] = capacity(inp, chosen, r["items_per_s"])
        r["tokens_per_day_uncached"] = sum(t["tokens_per_day_uncached"] for t in r["capacity"])
        r["tokens_total"] = r["tokens_per_day_uncached"] * r["hours"] / 24
        r["days_on_spare_quota"] = r["tokens_total"] / spare if spare else None
        r["hours_on_backfill_account"] = 24 * r["tokens_total"] / (regions * day_quota)

    nr = inp.v("routing.needs_review_rate")
    per_day = inp.v("volume.postings_per_day")
    deferred = min(nr, inp.v("routing.deferred_review_rate"))
    fp_nr = inp.v("routing.fast_path.needs_review_rate")
    review = {
        "planned": {
            "rate": nr,
            "deferred_rate": deferred,
            "held_rate": nr - deferred,
            "1x": review_load(inp, per_day, nr),
            "10x": review_load(inp, per_day * growth, nr),
            "held_1x": review_load(inp, per_day, nr - deferred, audits=False),
            "deferred_1x": review_load(inp, per_day, deferred, audits=False),
        },
        "fast_path": {"rate": fp_nr, "1x": review_load(inp, per_day, fp_nr)},
        "section5_literal": {
            "rate": inp.v("measured.section5_alone"),
            "1x": review_load(inp, per_day, inp.v("measured.section5_alone")),
        },
    }
    dv = inp.runs.get("dev_val.chosen")
    if dv:
        review["dev_val"] = {
            "rate": dv["at_prod"]["needs_review"],
            "1x": review_load(inp, per_day, dv["at_prod"]["needs_review"]),
        }
    deferral = []
    for key in ("dev_val.chosen", "chosen"):
        r = inp.runs.get(key)
        if not r:
            continue
        for t in DEFER_RISK:
            k = f"deferred_below_{t:g}"
            if k in r["at_prod"]:
                deferral.append(
                    {
                        "run": r["run"],
                        "risk_below": t,
                        "deferred_rate": r["at_prod"][k],
                        "needs_review_rate": r["at_prod"]["needs_review"],
                        "frauds_deferred": r["by_class"]["fraud"][k],
                        "deferred_per_day": r["at_prod"][k] * per_day,
                        "frauds_published_per_day": r["by_class"]["fraud"][k] * PROD_PREVALENCE * per_day,
                    }
                )
    deferred_read = None
    sc = inp.scenarios.get("fast_path_deferred_read")
    gate_run, comp_run = inp.runs.get(DEFERRED_READ["gate"]), inp.runs.get(DEFERRED_READ["read"])
    if sc and gate_run and comp_run:
        ap = sc["at_prod"]

        def scenario_row(
            name: str, run: str, read_live: float, read_later: float, usd: float, nr_: float, viol: float
        ):
            return {
                "name": name,
                "run": run,
                "agent_read_before_live": read_live,
                "agent_read_later": read_later,
                "model_usd_per_1k": usd,
                "model_usd_per_month": usd * per_day / 1000 * inp.v("volume.days_per_month"),
                "needs_review_rate": nr_,
                "needs_review_per_day": nr_ * per_day,
                "violating_rate": viol,
            }

        g, c = gate_run["at_prod"], comp_run["at_prod"]
        read_usd = 1000 * ap["read_usd_per_item"]
        deferred_read = {
            "gate_run": sc["gate_run"],
            "read_run": sc["read_run"],
            "read_usd_per_gated_posting": sc["read_usd_per_gated_posting"],
            "not_allowed_share_of_gated": sc["not_allowed_share_of_gated"],
            "frauds_gated": sc["by_class"]["fraud"]["gated"],
            "rows": [
                scenario_row(
                    "(d) chosen",
                    comp_run["run"],
                    c["agent_read"],
                    0.0,
                    comp_run["usd_per_1k_at_prod"],
                    c["needs_review"],
                    c["violating"],
                ),
                scenario_row(
                    "(e) fast path",
                    gate_run["run"],
                    g["agent_read"],
                    0.0,
                    gate_run["usd_per_1k_at_prod"],
                    g["needs_review"],
                    g["violating"],
                ),
                scenario_row(
                    "deferred read of the postings (e) ALLOWED unread",
                    f"`{sc['read_run']}` on the items `{sc['gate_run']}` gated",
                    0.0,
                    ap["gated"],
                    read_usd,
                    ap["read_needs_review"],
                    ap["read_violating"],
                ),
                scenario_row(
                    "(e) + deferred read of every gated posting",
                    "",
                    g["agent_read"],
                    ap["gated"],
                    gate_run["usd_per_1k_at_prod"] + read_usd,
                    g["needs_review"] + ap["read_needs_review"],
                    g["violating"] + ap["read_violating"],
                ),
            ],
        }
    review_cost = {usd: 1000 * nr * inp.v("review.minutes_per_review") / 60 * usd for usd in (20, 30, 40)}

    t2_item = next((s.use.cost(inp.prices) for s in chosen.steps if s.tier == "tier2"), 0.0)
    review_item = inp.v("review.minutes_per_review") / 60 * inp.v("review.loaded_usd_per_hour")
    break_even = {
        "tier2_usd_per_escalation": t2_item,
        "review_usd_per_item": review_item,
        "escalations_per_avoided_review": review_item / t2_item if t2_item else None,
    }
    media = media_per_item(inp, designs_img, designs, "chosen")
    tiers = service_tiers(inp, designs, infra_per_1k, infra_1x_total)
    month_days = inp.v("volume.days_per_month")

    def monthly_for(design: Design, load: dict) -> dict[str, float]:
        per_item = design.llm_per_item(inp.prices)
        return {
            "model, live postings": per_item * items_m,
            "model, re-labels (four affected-scope runs)": per_item * relabel_items,
            "infrastructure": infra_1x_total,
            "images and links": sum(media.values()) * items_m,
            "human review (NEEDS_REVIEW + audits)": (load["needs_review_per_day"] + load["audits_per_day"])
            * inp.v("review.minutes_per_review")
            / 60
            * inp.v("review.loaded_usd_per_hour")
            * month_days,
        }

    monthly = monthly_for(chosen, review["planned"]["1x"])
    monthly_fast = monthly_for(designs["fast_path"], review["fast_path"]["1x"])
    residency = {
        "global_over_geo_price": inp.global_ratio,
        "chosen_per_1k_geo": 1000 * chosen.llm_per_item(inp.prices),
        "chosen_per_1k_global": 1000 * chosen.llm_per_item(inp.prices, inp.global_ratio)
        if inp.global_ratio
        else None,
    }
    return {
        "generated": dt.date.today().isoformat(),
        "estimate": inp.estimate,
        "todo_inputs": inp.todo(),
        "volume": {
            "items_per_month": items_m,
            "avg_per_s": avg_s,
            "peak_per_s": peak_s,
            "peak_per_min": peak_s * 60,
            "growth": growth,
        },
        "alternatives": alternatives,
        "profiles": profiles,
        "escalation_sweep": sweep,
        "infra_1x": infra_1x,
        "infra_10x": infra_10x,
        "infra_1x_total": infra_1x_total,
        "infra_10x_total": infra_10x_total,
        "infra_sizing": infra_sizing,
        "relabel_items_per_month": relabel_items,
        "capacity": cap,
        "tokens_per_day_uncached": daily,
        "tokens_per_day_all": daily_all,
        "tier0_vcpu_at_peak": tier0_vcpu_peak,
        "backfill": [
            {k: v for k, v in r.items() if k != "capacity"}
            | {"quota_tpm_used": {t["tier"]: t["quota_tpm_used"] for t in r["capacity"]}}
            for r in bf
        ],
        "review": review,
        "review_usd_per_1k": review_cost,
        "escalation_break_even": break_even,
        "media_per_1k": {k: 1000 * v for k, v in media.items()},
        "service_tiers": tiers,
        "residency": residency,
        "monthly_chosen": monthly,
        "monthly_fast_path": monthly_fast,
        "deferral": deferral,
        "fast_path_deferred_read": deferred_read,
        "latency": {
            name: {
                "e2e_ms": (doc or {}).get("e2e_latency_ms"),
                "tiers_ms": {
                    t: {"p50": v.get("latency_ms_p50"), "p95": v.get("latency_ms_p95")}
                    for t, v in (doc or {}).get("tiers", {}).items()
                },
                "source": (doc or {}).get("source_run"),
            }
            for name, doc in (("chosen", inp.profile), ("fast_path", inp.extra_profiles.get("fast_path")))
            if doc
        },
        "max_tokens": inp.max_tokens,
        "image_tokens_each": image_tokens(inp),
    }


def _usd(x: float | None, digits: int | None = None) -> str:
    if x is None:
        return "-"
    if digits is None:
        digits = 0 if abs(x) >= 100 else (2 if abs(x) >= 1 else 3)
    return f"${x:,.{digits}f}"


def _n(x: float | None, digits: int = 0) -> str:
    return "-" if x is None else f"{x:,.{digits}f}"


def _pct(x: float | None, digits: int = 1) -> str:
    return "-" if x is None else f"{100 * x:.{digits}f}%"


def _table(header: list[str], rows: list[list[str]]) -> list[str]:
    out = ["| " + " | ".join(header) + " |", "|" + "|".join("---" for _ in header) + "|"]
    out += ["| " + " | ".join(r) + " |" for r in rows]
    return out + [""]


def render(res: dict, inp: Inputs) -> str:
    alt = {a["key"]: a for a in res["alternatives"]}
    chosen = alt["chosen"]
    vol = res["volume"]
    L: list[str] = [
        "# Cost and capacity tables",
        "",
        f"Generated by `labeler costmodel run` on {res['generated']}. Do not edit by hand: change an input and "
        "re-run. Inputs: `config/pricing.yaml` (Bedrock token prices, AWS Price List, us-west-2 regional rows "
        "for the `us.*` inference profiles), `experiments/08_costmodel/infra_prices.yaml` (AWS Price List), "
        "`experiments/08_costmodel/measured.json` (data facts), `experiments/08_costmodel/assumptions.yaml`"
        + (
            ", `experiments/08_costmodel/runs_measured.json` (per-class shares, review split, cost and per-tier "
            "tokens of the evaluation runs, `labeler costmodel runs`), `experiments/08_costmodel/profiles/` "
            "(per-tier token profiles and latency, `labeler analyze profile`), "
            "`experiments/08_costmodel/pilot_calls.json` (recorded calls), "
            "`experiments/02_classical/latency.json` (tier-0 time), `config/kafka_topics.yaml` (topics), "
            "`experiments/16_model_jobs/results/memory_400_lat0_volume.json` (bytes per Kafka record), "
            "`experiments/23_warehouse/results.json` (events per review)."
            if not res["estimate"]
            else "."
        ),
        "",
    ]
    if res["estimate"]:
        L += [
            (
                "> **ESTIMATE.** No measured token profile yet (`experiments/08_costmodel/profiles/`): the "
                "model-side numbers are built from the measured posting lengths and the rendered policy with the "
                "assumed token counts in section 11. They are planning numbers, not measurements."
            ),
            "",
        ]
    if res["todo_inputs"]:
        L += [
            "> **TODO inputs** (placeholders until measured): "
            + ", ".join(f"`{k}`" for k in res["todo_inputs"])
            + ".",
            "",
        ]
    L += [
        (
            f"Volume: {_n(vol['items_per_month'])} postings per month; {vol['avg_per_s']:.2f} postings/s on average, "
            f"{vol['peak_per_s']:.1f}/s ({_n(vol['peak_per_min'])}/min) at the 5x peak; 10x growth = "
            f"{vol['avg_per_s'] * vol['growth']:.1f}/s average, {vol['peak_per_s'] * vol['growth']:.0f}/s peak."
        ),
        "",
        "## 1. Alternatives",
        "",
        (
            "Per 1,000 postings and per month at 200,000 postings/day and the 4.84% production base rate. Every "
            "row uses prompt caching as the agents send it (the static prefix of policy, method and examples "
            "is cached; cache reads and writes as recorded), so the comparison is cached against cached; one "
            "sensitivity row shows (d) without caching. *Model $/1k* is this tool's figure from the measured "
            "token profile and routing shares; *measured* is the mean model cost per posting of the named "
            "evaluation run, per gold class re-weighted to 4.84%; *review* is that run's NEEDS_REVIEW share at "
            "4.84%. Infrastructure is the same stack for every row (section 4); human review is not in these "
            "rows (section 8)."
        ),
        "",
    ]
    rows = []
    for a in res["alternatives"]:
        if a["note"] == "Basic service tier":
            continue
        rows.append(
            [
                a["label"] + (" *(sensitivity)*" if a["note"] == "sensitivity" else ""),
                _usd(a["llm_per_1k"]),
                _usd(a["measured_llm_per_1k"]) if a["measured_llm_per_1k"] is not None else "-",
                _pct(a["measured_review_rate"]) if a["measured_review_rate"] is not None else "-",
                f"`{a['measured_run']}`" if a["measured_run"] else "-",
                _usd(a["infra_per_1k"]),
                _usd(a["total_per_1k"]),
                _usd(a["total_month"]),
                _usd(a["total_month_10x"]),
                f"{a['total_per_1k'] / chosen['total_per_1k']:.2f}x",
                a["source"],
            ]
        )
    L += _table(
        [
            "design",
            "model $/1k",
            "measured model $/1k",
            "review (measured)",
            "run",
            "infra $/1k",
            "total $/1k",
            "total $/month",
            "$/month at 10x",
            "vs (d)",
            "tokens",
        ],
        rows,
    )
    L += [
        (
            "Everything per month at 1x, for the chosen design (d) and the fast-path option (e). Review uses each "
            "design's measured NEEDS_REVIEW rate, the audits and the loaded analyst cost in section 11."
        ),
        "",
    ]
    monthly, fast = res["monthly_chosen"], res["monthly_fast_path"]
    L += _table(
        ["item", "(d) chosen $/month", "(e) fast path $/month"],
        [[k, _usd(v), _usd(fast[k])] for k, v in monthly.items()]
        + [["**total**", f"**{_usd(sum(monthly.values()))}**", f"**{_usd(sum(fast.values()))}**"]],
    )
    per_day = inp.v("volume.postings_per_day")
    diffs = []
    for key, what in (("fast_path", "the fast path (e)"), ("chosen_noprec", "(d) without precedents")):
        a = alt.get(key)
        if a and a.get("measured_llm_per_1k") is not None and chosen.get("measured_llm_per_1k") is not None:
            d_usd = chosen["measured_llm_per_1k"] - a["measured_llm_per_1k"]
            d_nr = a["measured_review_rate"] - chosen["measured_review_rate"]
            diffs.append(
                f"{what} costs {_usd(d_usd, 2)} per 1,000 less in model cost, and its NEEDS_REVIEW share is "
                f"{_n(100 * abs(d_nr), 1)} points {'higher' if d_nr > 0 else 'lower'} "
                f"({_n(abs(d_nr) * per_day)} {'more' if d_nr > 0 else 'fewer'} postings a day)"
            )
    rc, rn = inp.runs.get("chosen"), inp.runs.get("chosen_noprec")
    if rc and rn and "usd_per_1k_run_mix" in rc and "usd_per_1k_run_mix" in rn:
        diffs.append(
            f"on the runs' own 25% evaluation mix (not re-weighted), precedents cost "
            f"{_usd(rc['usd_per_1k_run_mix'] - rn['usd_per_1k_run_mix'], 2)} per 1,000 "
            f"({_usd(rc['usd_per_1k_run_mix'], 2)} against {_usd(rn['usd_per_1k_run_mix'], 2)})"
        )
    if diffs:
        L += ["Measured, against (d): " + "; ".join(diffs) + ".", ""]

    L += [
        "## 2. Token profile per tier",
        "",
        "Tokens per item that reaches the tier, summed over its calls; `output` includes adaptive thinking.",
        "",
    ]
    rows = []
    for key in ("opus_all", "sonnet_all", "haiku_all", "chosen", "fast_path"):
        for s in res["profiles"][key]:
            rows.append(
                [
                    alt[key]["label"].split(":")[0].split(" on ")[0].split(" with ")[0],
                    s["tier"],
                    MODEL_NAMES[s["model"]],
                    _pct(s["share"], 0),
                    f"{s['calls']:.2f}",
                    _n(s["input"]),
                    _n(s["cache_read"]),
                    _n(s["cache_write"]),
                    _n(s["output"]),
                    _usd(s["usd_per_item_at_tier"], 5),
                    s["source"],
                ]
            )
    L += _table(
        [
            "design",
            "tier",
            "model",
            "items",
            "calls",
            "input",
            "cache read",
            "cache write",
            "output",
            "$ per item at tier",
            "source",
        ],
        rows,
    )
    items_col = "items = share of all postings that reach the tier"
    steps = chosen["by_step_per_1k"]
    t1 = next((s for s in res["profiles"]["chosen"] if s["tier"] == "tier1"), None)
    extra = ""
    if steps.get("tier2") and sum(steps.values()):
        extra += f" Tier 2 is {_pct(steps['tier2'] / sum(steps.values()), 0)} of the chosen design's model cost at 4.84%"
        mix = (inp.runs.get("chosen") or {}).get("tier_usd_per_1k_run_mix") or {}
        if mix.get("tier2") and sum(mix.values()):
            extra += f" ({_pct(mix['tier2'] / sum(mix.values()), 0)} on the run's own 25% evaluation mix)"
        extra += "."
    if t1:
        prompt = t1["input"] + t1["cache_read"] + t1["cache_write"]
        extra += (
            f" The cached prefix is {_pct(t1['cache_read'] / prompt, 0)} of a tier-1 prompt "
            f"({_n(t1['cache_read'])} of {_n(prompt)} input tokens)."
        )
    L += [
        f"{items_col}. Chosen design, model cost per 1,000 postings by tier: "
        + ", ".join(f"{k} {_usd(v)}" for k, v in steps.items())
        + "."
        + extra,
        "",
    ]
    lat = res.get("latency", {})
    if lat:
        L += ["Measured latency per posting (model time per tier, end to end per posting):", ""]
        rows = []
        for name, v in lat.items():
            t = v["tiers_ms"]
            rows.append(
                [
                    alt[name]["label"].split(":")[0].split(" with ")[0],
                    f"`{v['source']}`",
                    " / ".join(_n(t.get("tier1", {}).get(q)) for q in ("p50", "p95")),
                    " / ".join(_n(t.get("tier2", {}).get(q)) for q in ("p50", "p95")),
                    " / ".join(_n((v["e2e_ms"] or {}).get(q)) for q in ("p50", "p95")),
                ]
            )
        L += _table(
            ["design", "run", "tier 1 p50 / p95 ms", "tier 2 p50 / p95 ms", "end to end p50 / p95 ms"], rows
        )
    L += [
        "## 3. Escalation-rate sensitivity",
        "",
        "Model cost of the chosen design per 1,000 postings as the share of postings sent to tier 2 varies.",
        "",
    ]
    L += _table(
        ["escalation rate", "(d) Opus tier 2 $/1k", "(d) Sonnet tier 2 $/1k"],
        [
            [_pct(s["escalation_rate"], 0), _usd(s["chosen_per_1k"]), _usd(s["chosen_sonnet_t2_per_1k"])]
            for s in res["escalation_sweep"]
        ],
    )

    L += [
        "## 4. Infrastructure per month",
        "",
        (
            "On-demand list prices, us-west-2 (sizing in `assumptions.yaml`, "
            f"`infra.*`). Includes {_n(res['relabel_items_per_month'])} re-labeled items per month (four affected-scope runs)."
        ),
        "",
    ]
    rows = [[k, _usd(v), _usd(res["infra_10x"][k])] for k, v in res["infra_1x"].items()]
    rows.append(["**total**", f"**{_usd(res['infra_1x_total'])}**", f"**{_usd(res['infra_10x_total'])}**"])
    L += _table(["component", "1x", "10x"], rows)
    L += [
        (
            f"Tier-0 CPU needed at peak: {res['tier0_vcpu_at_peak']['1x']:.2f} vCPU at 1x, "
            f"{res['tier0_vcpu_at_peak']['10x']:.1f} vCPU at 10x (`infra.tier0_vcpu_s` per posting)."
        ),
        "",
        (
            "The re-label and dry-run drivers run inside the orchestrator tasks, so they have no line. "
            "Kafka is sized from `config/kafka_topics.yaml` (partitions, replication, retention) and the bytes per record "
            "measured on the job path (`infra.kafka_bytes.*`); ClickHouse holds one row per label written and per review."
        ),
        "",
    ]
    sz = res["infra_sizing"]
    names = {
        "msk_kafka_m7g_large_hour": "kafka.m7g.large",
        "msk_kafka_m7g_xlarge_hour": "kafka.m7g.xlarge",
        "ec2_r7g_xlarge_hour": "r7g.xlarge",
        "ec2_r7g_2xlarge_hour": "r7g.2xlarge",
    }
    kx = {s: sz[s]["kafka"] for s in ("1x", "10x")}
    ch = {s: sz[s]["clickhouse"] for s in ("1x", "10x")}
    db = {s: sz[s]["aurora_connections"] for s in ("1x", "10x")}
    L += _table(
        ["sizing", "1x", "10x"],
        [
            ["Kafka bytes per labeled item (all topics, before replication)"]
            + [f"{kx[s]['bytes_per_item_total'] / 1000:,.1f} KB" for s in ("1x", "10x")],
            ["MSK brokers"]
            + [f"{kx[s]['brokers']} x {names.get(kx[s]['broker'], kx[s]['broker'])}" for s in ("1x", "10x")],
            ["partition replicas per broker (MSK recommends at most)"]
            + [
                f"{kx[s]['partition_replicas_per_broker']:.0f} ({kx[s]['recommended_replicas_per_broker']:,})"
                for s in ("1x", "10x")
            ],
            ["bytes on disk per broker, live retention + a full re-label"]
            + [f"{kx[s]['stored_gb_per_broker']:,.0f} GB" for s in ("1x", "10x")],
            ["broker storage provisioned per broker"]
            + [f"{kx[s]['provisioned_gb_per_broker']:,} GB" for s in ("1x", "10x")],
            ["ingress at the 5x peak with a full re-label running"]
            + [f"{kx[s]['ingress_mb_s_peak']:.1f} MB/s" for s in ("1x", "10x")],
            ["client traffic between AZs per month"]
            + [f"{kx[s]['cross_az_gb_month']:,.0f} GB" for s in ("1x", "10x")],
            ["ClickHouse instance, memory"]
            + [
                f"{names.get(ch[s]['instance'], ch[s]['instance'])}, {ch[s]['memory_gib']} GiB"
                for s in ("1x", "10x")
            ],
            ["ClickHouse rows per month; compressed data, 13 months"]
            + [f"{ch[s]['rows_per_month'] / 1e6:,.1f}M; {ch[s]['data_gb']:,.0f} GB" for s in ("1x", "10x")],
            ["ClickHouse gp3 volume"] + [f"{ch[s]['volume_gb']:,} GB" for s in ("1x", "10x")],
            ["Aurora connections at most (default max_connections of the writer)"]
            + [f"{db[s]['needed']:,} ({db[s]['max_connections_at_most']:,.0f})" for s in ("1x", "10x")],
        ],
    )
    L += [
        "## 5. Media and links add-on",
        "",
        (
            f"Per 1,000 postings, on top of the chosen design: {_pct(inp.v('media.share_with_images'), 0)} of postings carry "
            f"{inp.v('media.images_per_posting')} images on average, each {res['image_tokens_each']} visual tokens at a "
            f"{inp.v('media.image_long_edge_px')} px long edge; {_pct(inp.v('measured.url_share'), 0)} carry a link."
        ),
        "",
    ]
    rows = [[k, _usd(v, 3)] for k, v in res["media_per_1k"].items()]
    rows.append(["**total**", f"**{_usd(sum(res['media_per_1k'].values()), 3)}**"])
    L += _table(["item", "$ per 1k postings"], rows)

    L += [
        "## 6. Re-label of the last 30 days",
        "",
        (
            "Model cost with the chosen design's per-item cost (on-demand: "
            "the AWS Price List and the model cards publish no batch inference for the 5.5 models). Affected scope = "
            "postings whose tier-0 hints touch the changed section, every flagged posting (gold fraud used as the "
            "proxy for VIOLATING) and every NEEDS_REVIEW posting."
        ),
        "",
    ]
    rows = []
    for r in res["backfill"]:
        q = r["quota_tpm_used"]
        rows.append(
            [
                r["scope"],
                _pct(r["share"]),
                _n(r["items"]),
                _usd(r["llm_usd"]),
                _n(r["hours"]),
                f"{r['items_per_s']:.1f}",
                _n(q.get("tier1")),
                _n(q.get("tier2")),
                _n(r["tokens_total"] / 1e6) + "M",
                "-" if r["days_on_spare_quota"] is None else f"{r['days_on_spare_quota']:.1f}",
                f"{r['hours_on_backfill_account']:.1f}",
            ]
        )
    L += _table(
        [
            "scope",
            "share",
            "items",
            "model cost",
            "window h",
            "items/s",
            "Haiku quota tok/min",
            "Opus quota tok/min",
            "tokens (excl. cache reads)",
            "days on the live account's spare daily quota",
            "hours on a backfill account",
        ],
        rows,
    )
    spare = inp.v("quotas.tokens_per_day") - res["tokens_per_day_uncached"]["1x"]
    L += [
        (
            f"Daily quota: live traffic at 1x leaves {_n(spare / 1e6)}M of the "
            f"{_n(inp.v('quotas.tokens_per_day') / 1e6)}M Cross-Model Max Tokens Per Day in its account and Region. "
            f"A backfill account calling the `us.*` profiles from {inp.v('backfill.dedicated_account_regions')} "
            "source Regions has that quota once per Region. The window and TPM columns assume the run is not "
            "held back by the daily quota."
        ),
        "",
    ]

    L += [
        "## 7. Capacity",
        "",
        (
            "Chosen design. Quota tokens/min = uncached input + cache writes + output x burndown "
            "(cache reads do not count). In flight = calls/s x per-call latency. Reservation = in-flight calls x "
            "(input + max_tokens), deducted when a request starts and refunded when it ends."
        ),
        "",
    ]
    rows = []
    for name, c in res["capacity"].items():
        for t in c["tiers"]:
            rows.append(
                [
                    name,
                    f"{c['items_per_s']:.1f}",
                    t["tier"],
                    MODEL_NAMES[t["model"]],
                    _n(t["calls_per_min"]),
                    _n(t["input_tpm"]),
                    _n(t["output_tpm"]),
                    _n(t["quota_tpm_used"]),
                    _n(t["quota_tpm"]),
                    _pct(t["utilisation"]),
                    _n(t["concurrency"]),
                    _n(t["inflight_reservation"]),
                ]
            )
    L += _table(
        [
            "scenario",
            "postings/s",
            "tier",
            "model",
            "calls/min",
            "input tok/min (incl. cache reads)",
            "output tok/min",
            "quota tok/min",
            "quota",
            "used",
            "in flight",
            "reservation",
        ],
        rows,
    )
    q = inp.v("quotas.tokens_per_day")
    L += [
        (
            f"Daily tokens against the account's {_n(q / 1e6)}M Cross-Model Max Tokens Per Day (per account and Region; not adjustable in Service Quotas, a Support case can be considered): "
            f"{_n(res['tokens_per_day_uncached']['1x'] / 1e6)}M excluding cache reads "
            f"({_n(res['tokens_per_day_all']['1x'] / 1e6)}M including them) at 1x; "
            f"{_n(res['tokens_per_day_uncached']['10x'] / 1e6)}M ({_n(res['tokens_per_day_all']['10x'] / 1e6)}M) at 10x. "
            "AWS estimates this count from on-demand pricing, so the comparison is first-order."
        ),
        "",
    ]
    peak_use = {t["tier"]: t["utilisation"] for t in res["capacity"]["peak"]["tiers"]}
    if peak_use:
        L += [
            "Headroom at the 1x peak: "
            + ", ".join(
                f"{t} reaches its tokens-per-minute quota at {1 / u:.1f}x volume"
                for t, u in peak_use.items()
                if u
            )
            + ".",
            "",
        ]
    L += [
        "## 8. Human review load",
        "",
    ]
    rv = res["review"]
    p = rv["planned"]
    cases = [
        (f"(d) chosen, NEEDS_REVIEW {_pct(p['rate'])}", p["1x"], "1x"),
        (f"(d) of which held until reviewed ({_pct(p['held_rate'])})", p["held_1x"], "1x"),
        (f"(d) of which published while waiting ({_pct(p['deferred_rate'])})", p["deferred_1x"], "1x"),
        (f"(d) chosen, {_pct(p['rate'])}", p["10x"], "10x"),
    ]
    if "dev_val" in rv:
        cases.append((f"(d) on dev_val ({_pct(rv['dev_val']['rate'])})", rv["dev_val"]["1x"], "1x"))
    cases += [
        (f"(e) fast path ({_pct(rv['fast_path']['rate'])})", rv["fast_path"]["1x"], "1x"),
        (
            f"literal section 5 proxy ({_pct(rv['section5_literal']['rate'])} of postings)",
            rv["section5_literal"]["1x"],
            "1x",
        ),
    ]
    L += [
        (
            "Analyst load from the NEEDS_REVIEW share at 4.84% prevalence plus the fixed audit samples. "
            "*Published while waiting*: NEEDS_REVIEW resting only on review-only sections (v1: §5) at tier-0 "
            f"risk below {DEFER_DEFAULT} and without an injection flag (section 8b); every other review item is "
            "held from distribution until an analyst decides."
        ),
        "",
    ]
    rows = []
    for label, block, scale in cases:
        rows.append(
            [
                label,
                scale,
                _n(block["needs_review_per_day"]),
                _n(block["audits_per_day"]),
                _n(block["analyst_hours_per_day"]),
                _n(block["analysts_on_shift"], 1),
                _n(block["headcount_7_day"], 1),
                _usd(block["review_usd_per_1k"]),
            ]
        )
    L += _table(
        [
            "case",
            "volume",
            "reviews/day",
            "audits/day",
            "analyst h/day",
            "analysts on shift",
            "headcount (7-day)",
            "review $/1k postings",
        ],
        rows,
    )
    L += [
        "Review cost per 1,000 postings at the planned rate for a loaded analyst cost of "
        + ", ".join(f"${k}/h: {_usd(v)}" for k, v in res["review_usd_per_1k"].items())
        + f" (the chosen design's model cost is {_usd(chosen['llm_per_1k'])}).",
        "",
        (
            f"Break-even of an escalation: one tier-2 run costs {_usd(res['escalation_break_even']['tier2_usd_per_escalation'], 3)}, "
            f"one human review {_usd(res['escalation_break_even']['review_usd_per_item'], 2)}; tier 2 pays for itself if at "
            f"least one in {res['escalation_break_even']['escalations_per_avoided_review']:.0f} escalations settles an item "
            "that would otherwise go to review."
        ),
        "",
    ]
    if res.get("deferral"):
        L += [
            "## 8b. Deferred review: which NEEDS_REVIEW postings can be published while they wait",
            "",
            (
                "Share of all postings that are NEEDS_REVIEW on review-only sections alone (v1: §5) at tier-0 risk "
                f"below the bound with no injection flag, and the share of gold frauds among them (these would be "
                f"visible until an analyst reaches them). The bound in use is the routing's `risk_low` "
                f"({DEFER_DEFAULT:g}), fixed before this split was measured. The sweep over other bounds is on "
                "`dev_val`; `fixed_eval` is read at the fixed bound only. From "
                "`experiments/08_costmodel/runs_measured.json`."
            ),
            "",
        ]
        L += _table(
            [
                "run",
                "risk below",
                "NEEDS_REVIEW",
                "published while waiting",
                "per day",
                "of all frauds",
                "frauds published/day",
            ],
            [
                [
                    f"`{d['run']}`",
                    f"{d['risk_below']:g}" + (" (risk_low)" if d["risk_below"] == DEFER_DEFAULT else ""),
                    _pct(d["needs_review_rate"]),
                    _pct(d["deferred_rate"]),
                    _n(d["deferred_per_day"]),
                    _pct(d["frauds_deferred"], 0),
                    _n(d["frauds_published_per_day"]),
                ]
                for d in res["deferral"]
            ],
        )
    dr = res.get("fast_path_deferred_read")
    if dr:
        L += [
            "## 8c. The fast path with a deferred agent read of every gated posting",
            "",
            (
                "The fast path (e) is policy-grounded only if every posting it ALLOWED unread is read by the agent "
                "later, on the backfill lane. Sized on `dev_val` by pairing runs on the same items: "
                f"`{dr['gate_run']}` decides which postings skip the agent, `{dr['read_run']}` gives the agent's "
                "label and model cost for them. Shares are of all postings at 4.84%; review per day at 200,000 "
                f"postings. A read costs {_usd(dr['read_usd_per_gated_posting'], 5)} per gated posting, and "
                f"{_pct(dr['not_allowed_share_of_gated'])} of gated postings are not ALLOWED when read; "
                f"{_pct(dr['frauds_gated'], 0)} of `dev_val` frauds were gated, so the fraud figures under the gate "
                "are rough. The (d) row is the same split, for comparison; `fixed_eval` numbers for (d) and (e) "
                "are in section 1."
            ),
            "",
        ]
        L += _table(
            [
                "row",
                "run",
                "agent reads before live",
                "agent reads later",
                "model $/1k",
                "model $/month",
                "NEEDS_REVIEW",
                "NEEDS_REVIEW/day",
                "VIOLATING",
            ],
            [
                [
                    r["name"],
                    r["run"] if "`" in r["run"] or not r["run"] else f"`{r['run']}`",
                    _pct(r["agent_read_before_live"]),
                    _pct(r["agent_read_later"]),
                    _usd(r["model_usd_per_1k"], 2),
                    _usd(r["model_usd_per_month"], 0),
                    _pct(r["needs_review_rate"]),
                    _n(r["needs_review_per_day"]),
                    _pct(r["violating_rate"], 2),
                ]
                for r in dr["rows"]
            ],
        )
    L += [
        "## 9. Service tiers",
        "",
        (
            "Gross margin = 1 - cost / revenue per 1,000 postings. Basic and Pro share the multi-tenant stack (infra per "
            "1k as in section 1); Enterprise pays a platform fee for a dedicated copy of the 1x stack."
        ),
        "",
    ]
    rows = [
        [
            t["tier"],
            t["design"],
            _usd(t["llm_per_1k"]),
            _usd(t["cost_per_1k"]),
            _usd(t["price_per_1k"]),
            _usd(t["revenue_per_1k"]),
            _pct(t["gross_margin"], 0),
        ]
        for t in res["service_tiers"]
    ]
    L += _table(
        ["tier", "design", "model $/1k", "cost $/1k", "list price $/1k", "revenue $/1k", "gross margin"], rows
    )

    rs = res["residency"]
    L += ["## 10. Data residency: geographic vs global inference profiles", ""]
    if rs["global_over_geo_price"]:
        L += [
            "Global cross-region profiles may route to any commercial Region; `us.*` profiles stay in the US. "
            "Price ratio global/geo from the Price List: "
            + ", ".join(f"{MODEL_NAMES.get(k, k)} {v:.2f}" for k, v in rs["global_over_geo_price"].items())
            + f". Chosen design model cost: {_usd(rs['chosen_per_1k_geo'])}/1k on `us.*`, "
            f"{_usd(rs['chosen_per_1k_global'])}/1k on global.",
            "",
        ]
    L += [
        "## 11. Inputs",
        "",
        (
            "Status: given (brief), sourced (prices from the AWS Price List files config/pricing.yaml and "
            "experiments/08_costmodel/infra_prices.yaml; quotas from the Amazon Bedrock documentation), measured (a tool in this "
            "repo), config (read from config/models.yaml), assumed (reason given), todo (placeholder until measured), "
            "unused (kept for the fallback path, superseded by a measurement)."
        ),
        "",
    ]
    rows = []
    for key in sorted(inp.leaves):
        leaf = inp.leaves[key]
        val = leaf["value"]
        if isinstance(val, dict):
            val = "; ".join(f"{k}: {v}" for k, v in val.items())
        rows.append(
            [
                f"`{key}`",
                str(val).replace("|", "/"),
                leaf["status"],
                str(leaf.get("why", "")).replace("|", "/"),
            ]
        )
    L += _table(["input", "value", "status", "why"], rows)
    L += ["Price sources: " + "; ".join(f"{k}: {v}" for k, v in inp.sources.items()), ""]
    return "\n".join(L)


def run(out_md: Path = COST_TABLES, out_json: Path = RESULTS) -> dict:
    inp = load_inputs()
    res = compute(inp)
    out_md.parent.mkdir(parents=True, exist_ok=True)
    out_md.write_text(render(res, inp))
    out_json.write_text(json.dumps(res, indent=2, default=float) + "\n")
    banner = "ESTIMATE (no measured token profile)" if res["estimate"] else "measured token profile"
    print(f"{banner}; todo inputs: {len(res['todo_inputs'])}")
    for a in res["alternatives"]:
        print(f"  {a['label']:<72} {a['total_per_1k']:>8.3f} $/1k  {a['total_month']:>12,.0f} $/month")
    print(f"wrote {out_md.relative_to(REPO_ROOT)} and {out_json.relative_to(REPO_ROOT)}")
    return res


def main(argv: list[str] | None = None) -> None:
    ap = argparse.ArgumentParser(prog="labeler costmodel")
    sub = ap.add_subparsers(dest="cmd", required=True)
    sub.add_parser("run", help="compute every table -> experiments/08_costmodel/cost_tables.md")
    sub.add_parser("pilot", help="per-call token means from the live-call log")
    sub.add_parser("runs", help="per-class shares, review split and cost of the evaluation runs")
    sub.add_parser("infra-fetch")
    r = sub.add_parser("infra-rows")
    r.add_argument("--service", required=True, choices=INFRA_SERVICES)
    r.add_argument("--match", default=".")
    r.add_argument("--limit", type=int, default=60)
    sub.add_parser("infra-prices")
    m = sub.add_parser("measure")
    m.add_argument("--near-dup-threshold", type=float, default=0.9)
    c = sub.add_parser("count-tokens")
    c.add_argument("--n", type=int, default=100)
    c.add_argument("--models", nargs="+", default=["anthropic.claude-haiku-5-5", "anthropic.claude-opus-5-5"])
    args = ap.parse_args(argv)
    if args.cmd == "infra-fetch":
        for svc in INFRA_SERVICES:
            _path, url = _price_file(svc)
            print(f"ok {svc}: {url}")
    elif args.cmd == "infra-rows":
        infra_rows(args.service, args.match, args.limit)
    elif args.cmd == "infra-prices":
        infra_prices()
    elif args.cmd == "measure":
        measure(args.near_dup_threshold)
    elif args.cmd == "count-tokens":
        count_tokens(args.n, args.models)
    elif args.cmd == "run":
        run()
    elif args.cmd == "runs":
        measure_runs()
    elif args.cmd == "pilot":
        pilot()
