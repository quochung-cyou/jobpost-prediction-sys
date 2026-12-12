from __future__ import annotations

import json
import os
import re
import subprocess
import time
import uuid

import pytest
import yaml

from labeler import REPO_ROOT
from labeler.app.jobs.bus import InProcessBus, OutRecord
from labeler.app.jobs.envelope import Envelope
from labeler.app.jobs.topics import TopicNames, TopicSpec
from labeler.app.label_events import LABEL_TYPE, REVIEW_TYPE, label_payload, review_payload
from labeler.app.relay import KafkaSink
from labeler.schemas import Label, LabelResult, RouteStep

DDL = REPO_ROOT / "deploy" / "clickhouse" / "init" / "01-warehouse.sql"
DASHBOARD = REPO_ROOT / "deploy" / "grafana" / "dashboards" / "labeling-overview.json"
DATASOURCE = REPO_ROOT / "deploy" / "grafana" / "provisioning" / "datasources" / "clickhouse.yaml"
COMPOSE = REPO_ROOT / "docker-compose.yml"
REALM = REPO_ROOT / "deploy" / "keycloak" / "realm-docket.json"
GROUP = "clickhouse-warehouse"

CH_URL = os.environ.get("LABELER_CLICKHOUSE_URL", "")
BOOTSTRAP = os.environ.get("LABELER_KAFKA_BOOTSTRAP", "")
COMPOSE_PROJECT = os.environ.get("LABELER_KAFKA_COMPOSE_PROJECT", "")
CH_KAFKA = os.environ.get("LABELER_CLICKHOUSE_KAFKA", "kafka:9092")


def statements(text: str) -> list[str]:
    body = "\n".join(line for line in text.splitlines() if not line.strip().startswith("--"))
    return [s.strip() for s in body.split(";") if s.strip()]


def render(database: str, topic: str, group: str, brokers: str) -> list[str]:
    out = []
    for s in statements(DDL.read_text()):
        s = s.replace(f"'{GROUP}'", f"'{group}'").replace("'labeler.label-events'", f"'{topic}'").replace("'kafka:9092'", f"'{brokers}'")
        out.append(re.sub(r"\bwarehouse\b(?=[.\s;]|$)", database, s))
    return out


def _result(job_id: str = "17747", tier2: bool = True) -> LabelResult:
    steps = [RouteStep(step="tier0", outcome="risk 0.412", latency_ms=19.5),
             RouteStep(step="tier1", outcome="VIOLATING 0.55", cost_usd=0.0041, latency_ms=2950.0)]
    if tier2:
        steps.append(RouteStep(step="tier2", outcome="VIOLATING 0.91", cost_usd=0.0213, latency_ms=8120.0))
    return LabelResult(job_id=job_id, label=Label.VIOLATING, policy_sections=["§3", "§5"], confidence=0.91, policy_version="v1",
                       decided_by="tier2:claude-opus-5-5" if tier2 else "tier1:claude-haiku-5-5", risk_score=0.412,
                       cost_usd=0.0254 if tier2 else 0.0041, latency_ms=11100.0, route_steps=steps)


def sample_payloads(n: int, start: int = 1) -> list[dict]:
    out = []
    for i in range(start, start + n):
        p = label_payload(_result(f"job-{i}", tier2=i % 3 == 0), label_id=i, origin="live", lane="live", policy_epoch=1, engine_hash="e1",
                          labeled_at="2026-12-10T10:00:00.000Z", queue_wait_ms=12.0, e2e_ms=11200.0,
                          posting={"source": "api", "received_at": "2026-12-10T09:59:48.500Z"}, current=i % 7 != 0, held=i % 7 == 0,
                          effective_label="VIOLATING")
        out.append(p)
        if i % 10 == 0:
            row = {"id": i, "label": "VIOLATING", "policy_version": "v1", "policy_epoch": 1, "decided_by": p["decided_by"],
                   "confidence": 0.91, "risk_score": 0.412, "origin": "live", "lane": "live", "labeled_at": p["labeled_at"],
                   "engine_hash": "e1"}
            review = {"id": i, "job_id": p["job_id"], "decision": "ALLOWED", "outcome": "overturned", "sections": [],
                      "note": "A payroll provider.", "created_at": "2026-12-10T11:00:00.000Z"}
            out.append(review_payload(review, row, {"source": "api", "received_at": p["submitted_at"]}, current=True, effective_label="ALLOWED"))
    return out


def outbox_events(payloads: list[dict]) -> list[dict]:
    out = []
    for p in payloads:
        n = int(p["event_id"].split(":")[1])
        out.append({"id": 2 * n + (p["kind"] == "review"), "type": LABEL_TYPE if p["kind"] == "label" else REVIEW_TYPE,
                    "entity_type": "posting", "entity_id": p["job_id"], "created_at": p["event_at"], "payload": p})
    return out


def _create(name: str) -> str:
    (stmt,) = [s for s in statements(DDL.read_text()) if re.match(rf"CREATE (TABLE|MATERIALIZED VIEW|VIEW) IF NOT EXISTS warehouse\.{name}\b", s)]
    return stmt


def _columns(stmt: str) -> list[str]:
    body = stmt[stmt.index("(") + 1: stmt.index("\n)")]
    return [line.split()[0] for line in body.splitlines() if line.strip() and not line.strip().startswith("--")]


def test_the_relay_puts_the_record_where_the_view_reads_it():
    bus = InProcessBus(default_partitions=3)
    topic = TopicNames("labeler").label_events
    events = sample_payloads(10)
    assert set(outbox_events(events)[0]) == {"id", "type", "entity_type", "entity_id", "created_at", "payload"}
    KafkaSink(bus, topic).send(outbox_events(events))
    sent = [Envelope.decode(r.value, expect="label_event") for r in bus.records(topic)]
    assert sorted(e.payload["payload"]["event_id"] for e in sent) == sorted(p["event_id"] for p in events)
    assert {e.payload["type"] for e in sent} == {LABEL_TYPE, REVIEW_TYPE}
    assert all(e.job_id == e.payload["payload"]["job_id"] for e in sent)
    mv, errors = _create("label_events_mv"), _create("label_events_errors_mv")
    assert "JSONExtractRaw(raw, 'payload', 'payload') AS p" in mv
    assert f"JSONExtractString(raw, 'payload', 'type') IN ('{LABEL_TYPE}', '{REVIEW_TYPE}')" in mv and LABEL_TYPE in errors


def test_the_kafka_table_reads_the_label_events_topic_with_its_own_consumer_group():
    q = _create("label_events_queue")
    assert "ENGINE = Kafka" in q
    assert f"kafka_topic_list = '{TopicNames('labeler').label_events}'" in q
    assert f"kafka_group_name = '{GROUP}'" in q
    assert "kafka_format = 'JSONAsString'" in q and "kafka_handle_error_mode = 'stream'" in q
    assert not GROUP.startswith("labeler.")


def test_events_are_kept_in_a_replacing_merge_tree_keyed_by_event_id():
    t = _create("label_events")
    assert "ENGINE = ReplacingMergeTree" in t
    order = re.search(r"ORDER BY \(([^)]*)\)", t).group(1)
    assert "event_id" in [c.strip() for c in order.split(",")]
    assert "PARTITION BY toYYYYMM(event_at)" in t
    for view in ("labels", "reviews"):
        assert "FROM warehouse.label_events FINAL" in _create(view)


def test_the_view_loads_every_payload_field_into_a_column_of_the_same_name():
    payload_keys = set(sample_payloads(10)[0]) | set(sample_payloads(10)[-1])
    columns = set(_columns(_create("label_events")))
    mv = _create("label_events_mv")
    loaded = set(re.findall(r"\bAS (\w+)\s*,?\s*$", mv[mv.index("SELECT"):], flags=re.MULTILINE))
    assert payload_keys <= loaded, f"payload fields the view drops: {sorted(payload_keys - loaded)}"
    assert loaded - payload_keys == {"kafka_partition", "kafka_offset"}
    assert columns == loaded | {"ingested_at"}


def test_the_dashboard_has_the_panels_and_the_policy_version_filter():
    dash = json.loads(DASHBOARD.read_text())
    ds = yaml.safe_load(DATASOURCE.read_text())["datasources"][0]
    assert dash["title"] == "Labeling overview" and ds["type"] == "grafana-clickhouse-datasource"
    titles = {p["title"] for p in dash["panels"]}
    assert {"Labels per hour, by label", "NEEDS_REVIEW share", "Violations by policy section", "Model cost per 1,000 postings",
            "Latency p50 / p95 by tier", "Tier-2 share", "Analyst overturn rate"} <= titles
    cells = [(x, y) for p in dash["panels"] for g in [p["gridPos"]] for x in range(g["x"], g["x"] + g["w"]) for y in range(g["y"], g["y"] + g["h"])]
    assert len(cells) == len(set(cells)) and all(0 <= x < 24 for x, _ in cells)
    (var,) = dash["templating"]["list"]
    assert var["name"] == "policy_version" and var["multi"] and var["includeAll"]
    assert var["allValue"] == "'__all__'"
    for p in dash["panels"]:
        for t in p["targets"]:
            assert t["datasource"]["uid"] == ds["uid"]
            assert "${policy_version:singlequote}" in t["rawSql"] and "$__timeFilter(event_at)" in t["rawSql"]
            assert re.search(r"warehouse\.(labels|reviews)\b", t["rawSql"])


def test_the_compose_services_have_volumes_healthchecks_limits_and_restart():
    services = yaml.safe_load(COMPOSE.read_text())["services"]
    for name in ("clickhouse", "grafana"):
        s = services[name]
        assert s["restart"] == "unless-stopped" and s["healthcheck"]["test"]
        assert s["mem_limit"] and s["cpus"] == 1.0 and s["cpu_shares"] == 128
        assert any(str(v).endswith(("/var/lib/clickhouse", "/var/lib/grafana")) for v in s["volumes"])
    assert services["clickhouse"]["image"].startswith("clickhouse/clickhouse-server:")
    g = services["grafana"]
    assert g["image"].startswith("grafana/grafana-oss:") and g["ports"] == ["${GRAFANA_PORT:-3000}:3000"]
    env = g["environment"]
    assert env["GF_PLUGINS_PREINSTALL_SYNC"].startswith("grafana-clickhouse-datasource@")
    assert env["GF_AUTH_GENERIC_OAUTH_ENABLED"] == "true" and env["GF_AUTH_GENERIC_OAUTH_CLIENT_ID"] == "grafana"
    assert "/realms/docket/" in env["GF_AUTH_GENERIC_OAUTH_AUTH_URL"] and "/realms/docket/" in env["GF_AUTH_GENERIC_OAUTH_TOKEN_URL"]
    assert "policy_admin" in env["GF_AUTH_GENERIC_OAUTH_ROLE_ATTRIBUTE_PATH"] and "analyst" in env["GF_AUTH_GENERIC_OAUTH_ROLE_ATTRIBUTE_PATH"]


def _default(value: str) -> str:
    return re.sub(r"\$\{\w+:-([^}]*)\}", r"\1", value)


def test_grafana_signs_in_with_the_realms_grafana_client():
    realm = json.loads(REALM.read_text())
    (client,) = [c for c in realm["clients"] if c["clientId"] == "grafana"]
    services = yaml.safe_load(COMPOSE.read_text())["services"]
    env, kc = services["grafana"]["environment"], services["keycloak"]["environment"]
    assert env["GF_AUTH_GENERIC_OAUTH_CLIENT_ID"] == client["clientId"]
    assert client["standardFlowEnabled"] and not client["publicClient"] and not client["directAccessGrantsEnabled"]
    var, default = re.fullmatch(r"\$\{(\w+):([^}]*)\}", client["secret"]).groups()
    assert env["GF_AUTH_GENERIC_OAUTH_CLIENT_SECRET"] == kc[var] == f"${{{var}:-{default}}}"
    root = _default(env["GF_SERVER_ROOT_URL"])
    assert client["redirectUris"] == [f"{root}/login/generic_oauth"] and client["webOrigins"] == [root]
    signout = _default(env["GF_AUTH_SIGNOUT_REDIRECT_URL"])
    assert f"client_id={client['clientId']}" in signout
    assert signout.split("post_logout_redirect_uri=")[1] in client["attributes"]["post.logout.redirect.uris"].split("##")
    issuer = f"{_default(kc['KC_HOSTNAME'])}/realms/{realm['realm']}"
    assert _default(env["GF_AUTH_GENERIC_OAUTH_AUTH_URL"]) == f"{issuer}/protocol/openid-connect/auth"
    assert env["GF_AUTH_GENERIC_OAUTH_AUTH_URL"].startswith("${KEYCLOAK_URL:-") and kc["KC_HOSTNAME"].startswith("${KEYCLOAK_URL:-")
    for key in ("TOKEN_URL", "API_URL"):
        assert env[f"GF_AUTH_GENERIC_OAUTH_{key}"].startswith(f"http://keycloak:8080/realms/{realm['realm']}/protocol/openid-connect/")
    (mapper,) = [m for m in client["protocolMappers"] if m["config"].get("claim.name") == "roles"]
    assert mapper["protocolMapper"] == "oidc-usermodel-realm-role-mapper" and mapper["config"]["multivalued"] == "true"
    assert mapper["config"]["id.token.claim"] == mapper["config"]["userinfo.token.claim"] == "true"
    path = env["GF_AUTH_GENERIC_OAUTH_ROLE_ATTRIBUTE_PATH"]
    assert "roles[*]" in path and env["GF_AUTH_GENERIC_OAUTH_ROLE_ATTRIBUTE_STRICT"] == "true"
    realm_roles = {r["name"] for r in realm["roles"]["realm"]}
    assert set(re.findall(r"'(\w+)'\)", path)) == {"policy_admin", "analyst"} <= realm_roles


def test_keycloak_is_healthy_only_once_it_is_ready():
    (kind, cmd) = yaml.safe_load(COMPOSE.read_text())["services"]["keycloak"]["healthcheck"]["test"]
    assert kind == "CMD-SHELL" and "GET /health/ready " in cmd
    assert "grep -q '^HTTP/1.1 200'" in cmd and '"UP"' not in cmd


def test_the_long_running_services_fit_in_8_gib():
    out = subprocess.run(["docker", "compose", "-f", str(COMPOSE), "config", "--format", "json"], capture_output=True, text=True,
                         timeout=60, check=False, env=os.environ | {"LABELER_MEM_LIMIT": ""})
    if out.returncode != 0:
        pytest.skip(f"docker compose config is not available: {out.stderr[-300:]}")
    services = json.loads(out.stdout)["services"]
    assert all(int(s.get("mem_limit", 0)) > 0 for s in services.values())
    staying = {n: int(s["mem_limit"]) for n, s in services.items() if s.get("restart") == "unless-stopped" and not s.get("profiles")}
    assert {"postgres", "keycloak", "kafka", "api", "relay", "orchestrator", "model-worker-tier1", "model-worker-tier2", "clickhouse",
            "grafana"} <= set(staying)
    assert sum(staying.values()) <= 8 * 1024**3, staying


live = pytest.mark.skipif(not CH_URL or not BOOTSTRAP or BOOTSTRAP == "memory",
                          reason="needs ClickHouse and Kafka: set LABELER_CLICKHOUSE_URL and LABELER_KAFKA_BOOTSTRAP")


@pytest.fixture
def wh():
    from labeler.app.jobs.kafka_bus import KafkaBus
    from labeler.app.warehouse import ClickHouse

    tag = uuid.uuid4().hex[:8]
    database, topic, group = f"wh_test_{tag}", f"t{tag}.label-events", f"clickhouse-test-{tag}"
    bus = KafkaBus(BOOTSTRAP, client_id=f"warehouse-test-{tag}")
    bus.admin().create([TopicSpec(topic, 3, 1, {"min.insync.replicas": "1"})])
    ch = ClickHouse(CH_URL)
    for s in render(database, topic, group, CH_KAFKA):
        ch.execute(s)
    producer, sink = bus.producer("test"), KafkaSink(bus, topic)
    yield {"ch": ch, "db": database, "topic": topic, "group": group, "bus": bus, "producer": producer, "sink": sink}
    producer.close()
    sink.producer.close()
    ch.execute(f"DROP DATABASE IF EXISTS {database} SYNC")


def _send(wh, payloads: list[dict], copies: int = 1) -> None:
    for _ in range(copies):
        wh["sink"].send(outbox_events(payloads))


def _count(wh, sql: str) -> int:
    return int(wh["ch"].rows(sql.format(db=wh["db"]))[0]["n"])


def _wait_count(wh, sql: str, want: int, timeout_s: float = 90.0) -> int:
    deadline = time.monotonic() + timeout_s
    while True:
        try:
            got = _count(wh, sql)
        except Exception:  # noqa: BLE001
            got = -1
        if got == want or time.monotonic() > deadline:
            return got
        time.sleep(1.0)


def _wait_lag_zero(wh, timeout_s: float) -> bool:
    deadline = time.monotonic() + timeout_s
    while time.monotonic() < deadline:
        if sum(wh["bus"].group_lag(wh["group"], [wh["topic"]]).values()) == 0:
            return True
        time.sleep(1.0)
    return False


@live
def test_redelivered_events_are_counted_once_and_a_poison_message_is_kept_aside(wh):
    events = sample_payloads(40)
    _send(wh, events, copies=2)
    wh["producer"].send([OutRecord(wh["topic"], "x", b"{not json", {})])
    wh["sink"].send([{"id": 9999, "type": "posting.labeled", "entity_type": "posting", "entity_id": "job-1",
                      "created_at": "2026-12-10T10:00:00.000Z", "payload": {"job_id": "job-1", "label_id": 1, "label": "VIOLATING"}}])
    assert _wait_count(wh, "SELECT count() AS n FROM {db}.label_events_errors", 1) == 1
    assert _wait_count(wh, "SELECT count() AS n FROM {db}.label_events FINAL", len(events)) == len(events)
    assert _count(wh, "SELECT uniqExact(event_id) AS n FROM {db}.label_events") == len(events)
    assert _count(wh, "SELECT count() AS n FROM {db}.labels") == 40 and _count(wh, "SELECT count() AS n FROM {db}.reviews") == 4
    row = wh["ch"].rows(f"SELECT * FROM {wh['db']}.labels WHERE event_id = 'label:3'")[0]
    assert (row["tier"], row["tiers"], row["policy_sections"]) == ("tier2", ["tier0", "tier1", "tier2"], ["§3", "§5"])
    assert row["tier2_cost_usd"] == pytest.approx(0.0213) and row["tier2_latency_ms"] == pytest.approx(8120.0)
    assert row["submitted_at"].startswith("2026-12-10 09:59:48.5") and row["e2e_latency_ms"] == pytest.approx(11200.0)
    rev = wh["ch"].rows(f"SELECT * FROM {wh['db']}.reviews WHERE event_id = 'review:10'")[0]
    assert (rev["verdict"], rev["overturned"], rev["note_length"], rev["cost_usd"]) == ("ALLOWED", 1, len("A payroll provider."), 0)
    _send(wh, events[:5])
    assert _wait_lag_zero(wh, 60), "ClickHouse did not consume (and commit) the re-sent events"
    assert _count(wh, "SELECT count() AS n FROM {db}.label_events FINAL") == len(events)
    assert _count(wh, "SELECT count() AS n FROM {db}.label_events_errors") == 1
    assert _count(wh, "SELECT countIf(held = 1) AS n FROM {db}.labels") == 5


@live
@pytest.mark.skipif(not COMPOSE_PROJECT, reason="stops and starts ClickHouse: set LABELER_KAFKA_COMPOSE_PROJECT")
def test_events_wait_in_kafka_while_clickhouse_is_down_and_load_when_it_is_back(wh):
    first, later = sample_payloads(30), sample_payloads(30, start=31)
    _send(wh, first)
    assert _wait_count(wh, "SELECT count() AS n FROM {db}.label_events FINAL", len(first)) == len(first)

    def compose(*args: str) -> None:
        out = subprocess.run(["docker", "compose", "-p", COMPOSE_PROJECT, *args], capture_output=True, text=True, timeout=180, check=False)
        assert out.returncode == 0, out.stderr

    assert _wait_lag_zero(wh, 60)
    compose("stop", "clickhouse")
    try:
        _send(wh, later)
        waiting = sum(wh["bus"].group_lag(wh["group"], [wh["topic"]]).values())
    finally:
        compose("start", "clickhouse")
    assert waiting == len(later)
    want = len(first) + len(later)
    assert _wait_count(wh, "SELECT count() AS n FROM {db}.label_events FINAL", want, timeout_s=180) == want
    assert _wait_lag_zero(wh, 60)
