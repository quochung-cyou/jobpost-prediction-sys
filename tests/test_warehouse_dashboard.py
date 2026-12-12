from __future__ import annotations

import json
import os
import time
import uuid
from collections.abc import Iterator
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest

from tests.test_warehouse import sample_payloads

GRAFANA = os.environ.get("LABELER_GRAFANA_URL", "").rstrip("/")
CH_URL = os.environ.get("LABELER_CLICKHOUSE_URL", "")
PANELS = 10

pytestmark = pytest.mark.skipif(not GRAFANA or not CH_URL, reason="needs Grafana and ClickHouse: set LABELER_GRAFANA_URL and LABELER_CLICKHOUSE_URL")


def _iso(t: datetime) -> str:
    return t.strftime("%Y-%m-%dT%H:%M:%S.") + f"{t.microsecond // 1000:03d}Z"


@pytest.fixture
def version() -> Iterator[str]:
    from labeler.app.warehouse import ClickHouse

    ch = ClickHouse(CH_URL)
    tag = uuid.uuid4().hex[:8]
    v = f"vtest-{tag}"
    now = datetime.now(UTC)
    rows = []
    for p in sample_payloads(30):
        rows.append(p | {"event_id": f"{p['event_id']}:{tag}", "policy_version": v, "event_at": _iso(now), "labeled_at": _iso(now),
                         "submitted_at": _iso(now - timedelta(seconds=11))})
    body = "\n".join(json.dumps(r, ensure_ascii=False) for r in rows)
    ch.execute("INSERT INTO warehouse.label_events SETTINGS date_time_input_format = 'best_effort' FORMAT JSONEachRow\n" + body)
    yield v
    ch.execute(f"DELETE FROM warehouse.label_events WHERE policy_version = '{v}'")


@pytest.fixture(scope="module")
def page() -> Iterator[Any]:
    sync_api = pytest.importorskip("playwright.sync_api")
    with sync_api.sync_playwright() as p:
        try:
            browser = p.chromium.launch(args=["--no-sandbox", "--disable-gpu"])
        except Exception as e:  # noqa: BLE001
            pytest.skip(f"Chromium for Playwright is not installed: {e}")
        pg = browser.new_page(viewport={"width": 1600, "height": 1000})
        r = pg.request.post(f"{GRAFANA}/login", data={"user": os.environ.get("GRAFANA_ADMIN_USER", "admin"),
                                                      "password": os.environ.get("GRAFANA_ADMIN_PASSWORD", "grafana-admin-dev")})
        assert r.ok, f"Grafana login: {r.status} {r.text()[:300]}"
        yield pg
        browser.close()


def panel_queries(page: Any, filter_value: str, timeout_s: float = 90.0, grafana: str = "", params: str = "") -> list[dict[str, Any]]:
    seen: list[dict[str, Any]] = []

    def on_response(r: Any) -> None:
        if "/api/ds/query" not in r.url:
            return
        try:
            body = r.json()
        except Exception:  # noqa: BLE001
            body = {"unreadable": r.text()[:300]}
        sql = [q.get("rawSql", "") for q in (r.request.post_data_json or {}).get("queries", [])]
        seen.append({"status": r.status, "body": body, "sql": sql})

    page.on("response", on_response)
    try:
        page.goto(f"{grafana or GRAFANA}/d/labeling-overview/labeling-overview?orgId=1&from=now-3h&to=now&var-policy_version={filter_value}{params}")
        deadline = time.monotonic() + timeout_s
        while sum(1 for q in seen if any("FROM warehouse.labels" in s or "FROM warehouse.reviews" in s for s in q["sql"])) < PANELS:
            assert time.monotonic() < deadline, f"only {len(seen)} queries in {timeout_s:.0f} s"
            page.wait_for_timeout(500)
    finally:
        page.remove_listener("response", on_response)
    return seen


def query_errors(seen: list[dict[str, Any]]) -> list[str]:
    out = []
    for q in seen:
        results = q["body"].get("results", {}) if isinstance(q["body"], dict) else {}
        bad = [f"{ref}: {res.get('error')}" for ref, res in results.items() if res.get("error")]
        if q["status"] != 200 or bad or not results:
            out.append(f"{q['status']} {bad or q['body']} for {q['sql']}")
    return out


def panel_value(seen: list[dict[str, Any]], marker: str) -> float:
    (q,) = [q for q in seen if any(marker in s for s in q["sql"])]
    (res,) = q["body"]["results"].values()
    return res["frames"][0]["data"]["values"][0][0]


def test_every_panel_answers_for_one_version_and_counts_its_rows(page, version):
    seen = panel_queries(page, version)
    assert query_errors(seen) == []
    assert panel_value(seen, "count() AS labels") == 30
    assert panel_value(seen, "count() AS reviews") == 3
    assert panel_value(seen, "AS overturn_rate") == pytest.approx(1.0)
    assert panel_value(seen, "AS tier2_share") == pytest.approx(10 / 30)


def test_every_panel_answers_with_all_versions(page, version):
    seen = panel_queries(page, "$__all")
    assert query_errors(seen) == []
    assert panel_value(seen, "count() AS labels") >= 30
