from __future__ import annotations

import math

import pytest
import yaml

from labeler import costmodel as cm
from labeler.pricing import Price

PRICES = {
    cm.HAIKU: Price(
        input=1.0, output=10.0, cache_read=0.1, cache_write_5m=1.25, batch_input=None, batch_output=None
    ),
    cm.SONNET: Price(
        input=2.0, output=20.0, cache_read=0.2, cache_write_5m=2.5, batch_input=None, batch_output=None
    ),
    cm.OPUS: Price(
        input=4.0, output=40.0, cache_read=0.4, cache_write_5m=5.0, batch_input=None, batch_output=None
    ),
}
INFRA = {key: 1.0 for key in cm.INFRA_SELECTORS}
MEASURED = {
    "chars": {"text_fields": {"mean": 2800.0, "p95": 5300.0}, "metadata_rendered": {"mean": 250.0}},
    "duplicates": {
        "exact_earlier": {"at_prod_prevalence": 0.10},
        "near_earlier": {"at_prod_prevalence": 0.30},
    },
    "has_url_token": {"at_prod_prevalence": 0.3},
    "section5_alone_proxy": {"at_prod_prevalence": 0.17},
    "hints": {"§1": {"affected_scope_if_changed": 0.05}, "§4": {"affected_scope_if_changed": 0.08}},
}


@pytest.fixture()
def inp() -> cm.Inputs:
    leaves = cm.flatten(yaml.safe_load(cm.ASSUMPTIONS.read_text()))
    x = cm.Inputs(leaves=leaves, prices=PRICES, infra=INFRA, policy_chars=1500)
    cm.apply_measured(x, MEASURED)
    for key, value in {
        "token_estimate.chars_per_token": 4.0,
        "token_estimate.tier1_instruction_chars": 4000,
        "token_estimate.tier1_schema_tokens": 100,
        "token_estimate.hint_chars": 150,
        "token_estimate.answer_tokens": 200,
        "token_estimate.thinking_tokens.claude-haiku-5-5": 300,
        "token_estimate.repair_extra_input_tokens": 100,
        "token_estimate.repair_output_tokens": 400,
        "routing.repair_rate": 0.1,
        "routing.cache_hit_rate": 0.9,
        "routing.escalation_rate": 0.2,
    }.items():
        x.put(key, value, "test", "")
    return x


def test_flatten_reads_leaves_with_paths():
    doc = {
        "a": {"b": {"value": 1, "status": "given", "why": ""}, "c": {"d": {"value": 2, "status": "assumed"}}}
    }
    flat = cm.flatten(doc)
    assert set(flat) == {"a.b", "a.c.d"} and flat["a.c.d"]["value"] == 2


def test_assumption_file_is_well_formed():
    flat = cm.flatten(yaml.safe_load(cm.ASSUMPTIONS.read_text()))
    allowed = {"given", "sourced", "measured", "assumed", "todo"}
    assert flat and all(leaf["status"] in allowed for leaf in flat.values())
    assert all(leaf.get("why") for leaf in flat.values()), "every input states why"


def test_tier_cost_by_hand():
    use = cm.TierUse(
        cm.HAIKU, calls=1, input=1_000_000, cache_read=1_000_000, cache_write=1_000_000, output=1_000_000
    )
    assert use.cost(PRICES) == pytest.approx(1.0 + 0.1 + 1.25 + 10.0)
    assert use.cost(PRICES, ratio=0.9) == pytest.approx(0.9 * 12.35)


def test_quota_tokens_apply_burndown_and_skip_cache_reads():
    use = cm.TierUse(cm.OPUS, calls=2, input=100, cache_read=1000, cache_write=50, output=10)
    assert use.quota_tokens(burndown=10, cache_read_counts=False) == 100 + 50 + 100
    assert use.quota_tokens(burndown=1, cache_read_counts=True) == 100 + 1000 + 50 + 10


def test_single_call_estimate_by_hand(inp):
    u = cm.estimate_single(inp, cm.HAIKU, cached=False)
    assert u.calls == pytest.approx(1.1)
    assert u.input == pytest.approx(1475 + 800 + 0.1 * (1475 + 800 + 300))
    assert u.output == pytest.approx(500 + 0.1 * 400)
    c = cm.estimate_single(inp, cm.HAIKU, cached=True)
    assert c.cache_read == pytest.approx(0.9 * 1475 + 0.1 * 1475)
    assert c.cache_write == pytest.approx(0.1 * 1475)
    assert c.input == pytest.approx(800 + 0.1 * (800 + 300))
    assert c.input + c.cache_read + c.cache_write == pytest.approx(u.input)
    assert c.cost(PRICES) < u.cost(PRICES)


def test_agent_estimate_conserves_tokens(inp):
    for key, value in {
        "token_estimate.tier2_instruction_chars": 4000,
        "token_estimate.tier2_tool_def_tokens": 0,
        "token_estimate.tier2_draft_tokens": 0,
        "token_estimate.tier2_calls": 3,
        "token_estimate.tier2_output_per_call": 100,
        "token_estimate.tier2_tool_result_tokens": 100,
    }.items():
        inp.put(key, value, "test", "")
    P, S = 1000 + 375, 800
    u = cm.estimate_agent(inp, cm.OPUS, cached=False)
    assert u.input == pytest.approx(3 * (P + S) + 600)
    assert u.output == pytest.approx(300)
    c = cm.estimate_agent(inp, cm.OPUS, cached=True)
    assert c.input == 0
    assert c.cache_read + c.cache_write == pytest.approx(u.input)
    assert c.cache_write == pytest.approx(0.1 * P + S + 2 * 200)


def test_design_cost_applies_skip_and_shares():
    step1 = cm.Step("tier1", cm.TierUse(cm.HAIKU, 1, input=1_000_000), 1.0)
    step2 = cm.Step("tier2", cm.TierUse(cm.OPUS, 1, input=1_000_000), 0.25)
    d = cm.Design("x", "x", (step1, step2), skip=0.2)
    assert d.llm_per_item(PRICES) == pytest.approx(0.8 * (1.0 + 0.25 * 4.0))
    assert d.by_step(PRICES) == pytest.approx({"tier1": 0.8, "tier2": 0.8})


def test_designs_rank_as_expected(inp):
    d = cm.build_designs(inp)
    cost = {k: v.llm_per_item(PRICES) for k, v in d.items()}
    assert cost["opus_all"] > cost["sonnet_all"] > cost["haiku_all"]
    assert cost["chosen"] < cost["chosen_uncached"]
    assert cost["fast_path"] < cost["chosen"]
    assert cost["chosen_sonnet_t2"] < cost["chosen"]
    assert cost["chosen_dedup"] < cost["chosen"] and d["chosen_dedup"].skip == pytest.approx(0.10)
    assert d["chosen"].skip == 0
    assert cost["haiku_cached"] < cost["chosen"]


def test_every_compared_design_is_cached_except_the_marked_row(inp):
    d = cm.build_designs(inp)
    for key, design in d.items():
        cached = any(s.use.cache_read > 0 for s in design.steps)
        assert cached == (key != "chosen_uncached"), key


def test_fast_path_design_uses_its_own_shares(inp):
    inp.put("routing.fast_path.agent_read_share", 0.15, "test", "")
    inp.put("routing.fast_path.escalation_rate", 0.05, "test", "")
    d = cm.build_designs(inp)
    shares = {s.tier: s.share for s in d["fast_path"].steps}
    assert shares == {"tier1": 0.15, "tier2": 0.05}
    chosen = {s.tier: s.share for s in d["chosen"].steps}
    assert chosen == {"tier1": 1.0, "tier2": 0.2}


def _row(
    gold: int,
    label: str,
    sections: list[str],
    risk: float,
    *,
    tier0: bool = False,
    escalate: bool = False,
    cost: float = 0.0,
    flags: list[str] | None = None,
    usage: dict | None = None,
) -> dict:
    route = ["detector:clean", "tier0:risk"] + (["tier0:final"] if tier0 else ["tier1:x"])
    if escalate:
        route.append("escalate:low_confidence")
    signals = []
    if usage:
        for tier, u in usage.items():
            signals.append(
                {
                    "kind": "assessment",
                    "source": tier,
                    "model": cm.HAIKU if tier == "tier1" else cm.OPUS,
                    "usage": u,
                }
            )
    return {
        "gold": gold,
        "label": label,
        "policy_sections": sections,
        "risk_score": risk,
        "decided_by": "tier0:ensemble" if tier0 else ("tier2:opus" if escalate else "tier1:haiku"),
        "route": route,
        "injection_flags": flags or [],
        "cost_usd": cost,
        "latency_ms": 10.0,
        "signals": signals,
    }


def test_deferred_review_only_for_review_only_sections_at_low_risk():
    only5 = frozenset({"§5"})
    assert cm.deferred_review(_row(0, "NEEDS_REVIEW", ["§5"], 0.01), only5, 0.02)
    assert not cm.deferred_review(_row(0, "NEEDS_REVIEW", ["§5"], 0.02), only5, 0.02)
    assert not cm.deferred_review(_row(0, "NEEDS_REVIEW", ["§4", "§5"], 0.01), only5, 0.02)
    assert not cm.deferred_review(_row(0, "NEEDS_REVIEW", [], 0.01), only5, 0.02)
    assert not cm.deferred_review(_row(0, "NEEDS_REVIEW", ["§5"], 0.01, flags=["override"]), only5, 0.02)
    assert not cm.deferred_review(_row(0, "ALLOWED", ["§5"], 0.01), only5, 0.02)


def test_deferred_review_sweep_only_on_dev_val():
    assert cm.defer_bounds("fixed_eval/cascade-prec") == (cm.DEFER_DEFAULT,)
    assert cm.defer_bounds("dev_val/cascade-prec") == cm.DEFER_RISK
    rows = [_row(1, "NEEDS_REVIEW", ["§5"], 0.01), _row(0, "NEEDS_REVIEW", ["§5"], 0.04)]
    fixed = cm.run_summary(rows)["at_prod"]
    assert [k for k in fixed if k.startswith("deferred_below_")] == ["deferred_below_0.02"]
    swept = cm.run_summary(rows, bounds=cm.DEFER_RISK)["at_prod"]
    assert len([k for k in swept if k.startswith("deferred_below_")]) == len(cm.DEFER_RISK)


def test_deferred_read_pairs_gated_items_with_the_reading_run():
    from labeler.metrics import PROD_PREVALENCE as P

    def row(job, gold, label, decided_by="tier1:h", cost=0.0):
        return {"job_id": job, "gold": gold, "label": label, "decided_by": decided_by, "cost_usd": cost}

    gate = [
        row("1", 1, "NEEDS_REVIEW", cost=0.02),
        row("2", 1, "ALLOWED", decided_by="tier0"),
        row("3", 0, "ALLOWED", decided_by="tier0"),
        row("4", 0, "ALLOWED", decided_by="tier0"),
    ]
    read = [
        row("1", 1, "VIOLATING", cost=0.5),
        row("2", 1, "NEEDS_REVIEW", cost=0.03),
        row("3", 0, "NEEDS_REVIEW", cost=0.01),
        row("4", 0, "ALLOWED", cost=0.01),
    ]
    s = cm.deferred_read_summary(gate, read)
    f, g = s["by_class"]["fraud"], s["by_class"]["legit"]
    assert (f["gated"], f["read_needs_review"], f["read_usd_per_item"]) == (0.5, 0.5, 0.015)
    assert (g["gated"], g["read_needs_review"], g["read_usd_per_item"]) == (1.0, 0.5, 0.01)
    gated = P * 0.5 + (1 - P) * 1.0
    assert s["at_prod"]["gated"] == pytest.approx(gated)
    assert s["read_usd_per_gated_posting"] == pytest.approx((P * 0.015 + (1 - P) * 0.01) / gated, abs=1e-6)
    assert s["not_allowed_share_of_gated"] == pytest.approx((P * 0.5 + (1 - P) * 0.5) / gated, abs=1e-6)
    with pytest.raises(ValueError):
        cm.deferred_read_summary(gate, read[:2])


def test_run_summary_by_class_and_at_prevalence():
    from labeler.metrics import PROD_PREVALENCE as P

    u1 = {
        "calls": 1,
        "input_tokens": 1000,
        "cache_read_tokens": 9000,
        "output_tokens": 500,
        "cost_usd": 0.001,
    }
    u2f = {
        "calls": 1,
        "input_tokens": 2000,
        "cache_read_tokens": 10000,
        "output_tokens": 600,
        "cost_usd": 0.03,
    }
    u2l = {
        "calls": 1,
        "input_tokens": 1000,
        "cache_read_tokens": 10000,
        "output_tokens": 400,
        "cost_usd": 0.01,
    }
    rows = [
        _row(1, "ALLOWED", [], 0.001, tier0=True),
        _row(1, "NEEDS_REVIEW", ["§5"], 0.5, escalate=True, cost=0.031, usage={"tier1": u1, "tier2": u2f}),
        _row(0, "NEEDS_REVIEW", ["§5"], 0.01, cost=0.001, usage={"tier1": u1}),
        _row(0, "VIOLATING", ["§1"], 0.9, escalate=True, cost=0.011, usage={"tier1": u1, "tier2": u2l}),
    ]
    s = cm.run_summary(rows)
    f, g = s["by_class"]["fraud"], s["by_class"]["legit"]
    assert (f["agent_read"], f["escalated"], f["needs_review"]) == (0.5, 0.5, 0.5)
    assert (g["agent_read"], g["escalated"], g["violating"], g["deferred_below_0.02"]) == (1.0, 0.5, 0.5, 0.5)
    assert f["deferred_below_0.02"] == 0
    assert s["at_prod"]["needs_review"] == pytest.approx(P * 0.5 + (1 - P) * 0.5)
    assert s["usd_per_1k_at_prod"] == pytest.approx(1000 * (P * 0.031 / 2 + (1 - P) * 0.012 / 2), abs=1e-3)
    t2 = s["tiers_at_prod"]["tier2"]
    wf, wl = P * 0.5, (1 - P) * 0.5
    assert t2["share_of_items"] == pytest.approx(wf + wl, abs=1e-6)
    assert t2["output_tokens"] == pytest.approx((wf * 600 + wl * 400) / (wf + wl), abs=0.01)
    assert t2["model"] == cm.OPUS
    assert s["usd_per_1k_run_mix"] == pytest.approx(1000 * (0.031 + 0.001 + 0.011) / 4)
    assert s["tier_usd_per_1k_run_mix"]["tier2"] == pytest.approx(1000 * (0.03 + 0.01) / 4)


def test_prod_rate_reweights_per_class_rates():
    from labeler.metrics import PROD_PREVALENCE

    assert cm.prod_rate(0.07) == 0.07
    assert cm.prod_rate({"fraud": 1.0, "legit": 0.0}) == pytest.approx(PROD_PREVALENCE)


def test_measured_profile_replaces_estimate(inp):
    profile = {
        "source_run": "runs/dev_val/x",
        "escalation_rate": {"fraud": 0.5, "legit": 0.05},
        "tiers": {
            "tier1": {
                "model": cm.HAIKU,
                "calls_per_item": 1.0,
                "input_tokens": 900,
                "cache_read_tokens": 1500,
                "cache_write_tokens": 0,
                "output_tokens": 400,
                "latency_ms_p50": 2000,
            },
        },
    }
    cm.apply_profile(inp, profile)
    assert inp.leaves["routing.escalation_rate"]["status"] == "measured"
    assert inp.v("latency.tier1_call_s") == 2.0
    cached = cm.tier_use(inp, "tier1", cm.HAIKU, cached=True)
    assert (cached.input, cached.cache_read, cached.source) == (900, 1500, "measured")
    assert cm.tier_use(inp, "tier1", cm.HAIKU, cached=False).input == 2400
    assert cm.tier_use(inp, "tier2", cm.OPUS, cached=True).source == "estimate"


def test_select_price_tiers_scale_and_ambiguity():
    rows = [
        {"usagetype": "U", "usd": 0.0, "begin": 0, "attributes": {}, "description": "free"},
        {"usagetype": "U", "usd": 4e-7, "begin": 1e6, "attributes": {}, "description": "tier 1"},
        {"usagetype": "U", "usd": 3e-7, "begin": 1e11, "attributes": {}, "description": "tier 2"},
    ]
    price, _ = cm.select_price(rows, {"usagetype": "U", "tiered": "first_paid", "scale": 1_000_000})
    assert price == pytest.approx(0.4)
    with pytest.raises(LookupError):
        cm.select_price(rows, {"usagetype": "U"})
    with pytest.raises(LookupError):
        cm.select_price(rows, {"usagetype": "missing"})


def test_image_tokens_formula(inp):
    inp.put("media.image_long_edge_px", 1000, "test", "")
    inp.put("media.image_aspect", 0.75, "test", "")
    assert cm.image_tokens(inp) == math.ceil(1000 / 28) * math.ceil(750 / 28) == 972


def test_capacity_by_hand(inp):
    inp.put("quotas.output_burndown.claude-haiku-5-5", 10, "test", "")
    inp.put("quotas.cache_read_counts", False, "test", "")
    inp.put("quotas.tpm.claude-haiku-5-5", 1_000_000, "test", "")
    inp.put("latency.tier1_call_s", 2.0, "test", "")
    use = cm.TierUse(cm.HAIKU, calls=1.0, input=1000, cache_read=5000, cache_write=0, output=100)
    d = cm.Design("x", "x", (cm.Step("tier1", use, 1.0),), skip=0.5)
    (row,) = cm.capacity(inp, d, items_per_s=10)
    assert row["calls_per_min"] == pytest.approx(300)
    assert row["quota_tpm_used"] == pytest.approx(300 * (1000 + 10 * 100))
    assert row["utilisation"] == pytest.approx(0.6)
    assert row["concurrency"] == pytest.approx(10)
    assert row["tokens_per_day_uncached"] == pytest.approx(5 * 86_400 * 1100)


def test_backfill_scope_and_cost(inp):
    inp.put("backfill.needs_review_share_of_window", 0.04, "test", "")
    step = cm.Step("tier1", cm.TierUse(cm.HAIKU, 1, input=1_000_000), 1.0)
    rows = cm.backfill_rows(inp, cm.Design("x", "x", (step,)))
    full, s1 = rows[0], next(r for r in rows if r["scope"].endswith("§1"))
    assert full["items"] == 6_000_000 and full["llm_usd"] == pytest.approx(6_000_000)
    assert s1["share"] == pytest.approx(0.05 + 0.04 * 0.95)
    assert s1["items_per_s"] == pytest.approx(s1["items"] / (24 * 3600))


def test_review_load_by_hand(inp):
    for key, value in {
        "review.audit_allowed_per_day": 300,
        "review.audit_violating_per_day": 100,
        "review.minutes_per_review": 1.5,
        "review.productive_hours_per_shift": 6,
        "review.coverage_factor": 1.4,
        "review.loaded_usd_per_hour": 30,
    }.items():
        inp.put(key, value, "test", "")
    r = cm.review_load(inp, items_per_day=200_000, nr_rate=0.04)
    assert r["needs_review_per_day"] == 8000
    assert r["analyst_hours_per_day"] == pytest.approx(8400 * 1.5 / 60)
    assert r["headcount_7_day"] == pytest.approx(8400 * 1.5 / 60 / 6 * 1.4)
    assert r["review_usd_per_1k"] == pytest.approx(40 * 1.5 / 60 * 30)


def test_service_tier_margin(inp):
    designs = cm.build_designs(inp)
    rows = {r["tier"]: r for r in cm.service_tiers(inp, designs, infra_per_1k=0.5, infra_month_1x=3000)}
    pro = rows["pro"]
    assert pro["cost_per_1k"] == pytest.approx(pro["llm_per_1k"] + 0.5)
    assert pro["gross_margin"] == pytest.approx(1 - pro["cost_per_1k"] / pro["price_per_1k"])
    ent = rows["enterprise"]
    assert ent["revenue_per_1k"] == pytest.approx(ent["price_per_1k"] + 5000 / 6000)


def test_infra_lines_are_the_built_services(inp):
    res = cm.compute(inp)
    for scale in ("infra_1x", "infra_10x"):
        names = " | ".join(res[scale])
        for part in ("MSK", "Keycloak", "ClickHouse", "Grafana"):
            assert part in names, f"{part} missing from {scale}"
        for gone in ("SQS", "EventBridge", "Step Functions"):
            assert gone not in names
        assert all(v > 0 for v in res[scale].values())
        assert res[f"{scale}_total"] == pytest.approx(sum(res[scale].values()))
    for scale in ("1x", "10x"):
        sizing = res["infra_sizing"][scale]
        assert sizing["aurora_connections"]["fits"], (
            "Keycloak's and Grafana's databases fit on the Aurora cluster"
        )
        k = sizing["kafka"]
        assert k["partition_replicas_per_broker"] <= k["recommended_replicas_per_broker"]
    assert not {
        "sqs_standard_per_million",
        "eventbridge_custom_per_million",
        "stepfunctions_per_1k_transitions",
    } & set(cm.INFRA_SELECTORS)


def test_kafka_sizing_by_hand(inp):
    inp.kafka_topics = {
        "label-requests.live": {"partitions": 2, "replication_factor": 3, "retention_days": 7},
        "label-requests.backfill": {"partitions": 1, "replication_factor": 3, "retention_days": 7},
        "label-events": {"partitions": 2, "replication_factor": 3, "retention_days": 7},
        "dlq": {"partitions": 1, "replication_factor": 3, "retention_days": 30},
    }
    for key, value in {
        "infra.kafka_bytes.label_request": 1000,
        "infra.kafka_bytes.model_call_tier1": 0,
        "infra.kafka_bytes.model_call_tier2": 0,
        "infra.kafka_bytes.model_result_tier1": 0,
        "infra.kafka_bytes.model_result_tier2": 0,
        "infra.kafka_bytes.label_event": 500,
        "infra.kafka_bytes.label_events_per_posting": 2,
        "infra.kafka.events_per_review": 0,
        "infra.kafka.disk_max_utilization": 0.5,
        "infra.kafka.cross_az_share": 0.5,
        "infra.kafka.offsets_partitions": 50,
        "infra.kafka.consumer_groups": {"label-events": 2},
        "volume.postings_per_day": 200_000,
        "volume.days_per_month": 30,
        "backfill.items_full": 6_000_000,
        "backfill.target_hours_full": 72,
    }.items():
        inp.put(key, value, "test", "")
    k = cm.kafka_sizing(inp, "1x", relabel_items=1_000_000, calls={"tier1": 1.0, "tier2": 0.0})
    stored = (200_000 * 1000 * 7 + 6e6 * 1000 + (200_000 * 1000 * 7 + 6e6 * 1000)) * 3
    assert k["stored_gb_per_broker"] == pytest.approx(stored / 3 / 1e9)
    assert k["provisioned_gb_per_broker"] == math.ceil(stored / 3 / 1e9 / 0.5)
    assert k["partition_replicas_per_broker"] == pytest.approx((50 * 3 + 6 * 3) / 3)
    produced, consumed = 6e9 + 1e9 + 7e9, 6e9 + 1e9 + 2 * 7e9
    assert k["cross_az_gb_month"] == pytest.approx((produced + consumed) / 1e9 * 0.5)
    assert k["usd_cross_az"] == pytest.approx(
        k["cross_az_gb_month"] * 2 * inp.infra["ec2_regional_transfer_gb"]
    )
    assert k["usd_brokers"] == pytest.approx(3 * inp.infra["msk_kafka_m7g_large_hour"] * cm.HOURS_PER_MONTH)


def test_render_marks_estimates(inp):
    res = cm.compute(inp)
    md = cm.render(res, inp)
    assert "**ESTIMATE.**" in md
    assert "Opus 5.5 on escalations (chosen)" in md and "(e) option" in md
    assert res["estimate"] is True


def test_output_delta_prefers_measured_single_calls(inp):
    inp.put("token_estimate.thinking_tokens.claude-opus-5-5", 500, "test", "")
    assert cm.output_delta(inp, cm.OPUS, cm.HAIKU) == pytest.approx(200)
    inp.put(f"pilot.single.{cm.HAIKU}.output_tokens", 512.0, "test", "")
    inp.put(f"pilot.single.{cm.OPUS}.output_tokens", 377.0, "test", "")
    assert cm.output_delta(inp, cm.OPUS, cm.HAIKU) == pytest.approx(-135)


def _group(tag: str, n: int, tokens_in: float, out: float, cache_read: float, cache_write: float) -> dict:
    return {
        "tag": tag,
        "model": cm.HAIKU,
        "n": n,
        "in": tokens_in,
        "out": out,
        "cache_read": cache_read,
        "cache_write": cache_write,
        "usd": 0.0,
        "ms_p50": 3000,
        "ms_p95": 5000,
    }


def test_pilot_supersedes_fallback_estimates(inp):
    groups = {
        f"single|{cm.HAIKU}": _group("single", 200, 1200.0, 500.0, 9000.0, 400.0),
        f"single-repair|{cm.HAIKU}": _group("single-repair", 10, 1600.0, 700.0, 9400.0, 0.0),
    }
    inp.put("token_estimate.tier1_instruction_chars", 4500, "todo", "")
    cm.apply_pilot(inp, {"source": "test", "groups": groups})
    assert inp.v("pilot.tier1.prefix_tokens") == pytest.approx(9400)
    assert inp.v("routing.repair_rate") == pytest.approx(10 / 200)
    assert inp.leaves["token_estimate.tier1_instruction_chars"]["status"] == "unused"
    assert "token_estimate.tier1_instruction_chars" not in inp.todo()
    use = cm.estimate_single(inp, cm.HAIKU, cached=True)
    assert use.input == pytest.approx(1200 + 0.05 * 1600)
    assert use.cache_read + use.cache_write == pytest.approx(9400 * (1 + 0.05))
    assert use.output == pytest.approx(500 + 0.05 * 700)


def test_monthly_total_and_daily_quota_view(inp):
    res = cm.compute(inp)
    chosen = next(a for a in res["alternatives"] if a["key"] == "chosen")
    monthly = res["monthly_chosen"]
    assert monthly["model, live postings"] == pytest.approx(
        chosen["llm_per_1k"] / 1000 * cm.items_per_month(inp)
    )
    assert monthly["model, re-labels (four affected-scope runs)"] == pytest.approx(
        chosen["llm_per_1k"] / 1000 * res["relabel_items_per_month"]
    )
    spare = inp.v("quotas.tokens_per_day") - res["tokens_per_day_uncached"]["1x"]
    full = res["backfill"][0]
    assert full["tokens_total"] == pytest.approx(full["tokens_per_day_uncached"] * full["hours"] / 24)
    assert full["days_on_spare_quota"] == pytest.approx(full["tokens_total"] / spare)
    regions = inp.v("backfill.dedicated_account_regions")
    assert full["hours_on_backfill_account"] == pytest.approx(
        24 * full["tokens_total"] / (regions * inp.v("quotas.tokens_per_day"))
    )
