from __future__ import annotations

import json
import os
import time
from typing import Any

import httpx

from labeler.app.db import Database

DEFAULT_URL = "http://clickhouse:8123"
COST_TOLERANCE = 1e-9


class ClickHouse:
    def __init__(self, url: str | None = None, user: str | None = None, password: str | None = None, timeout_s: float = 30.0):
        self.url = (url or os.environ.get("LABELER_CLICKHOUSE_URL") or DEFAULT_URL).rstrip("/")
        self.auth = (user or os.environ.get("LABELER_CLICKHOUSE_USER") or "warehouse",
                     password if password is not None else os.environ.get("LABELER_CLICKHOUSE_PASSWORD", "warehouse-dev"))
        self.timeout_s = timeout_s

    def execute(self, sql: str) -> str:
        r = httpx.post(self.url + "/", content=sql.encode(), auth=self.auth, timeout=self.timeout_s)
        if r.status_code != 200:
            raise RuntimeError(f"ClickHouse {r.status_code}: {r.text.strip()[:500]}")
        return r.text

    def rows(self, sql: str) -> list[dict[str, Any]]:
        text = self.execute(sql.rstrip().rstrip(";") + " FORMAT JSONEachRow")
        return [json.loads(line) for line in text.splitlines() if line.strip()]


def _operational(db: Database) -> dict[str, tuple]:
    c = db.conn()
    out: dict[str, tuple] = {}
    for r in c.execute("SELECT id, label, policy_version, decided_by, cost_usd FROM labels"):
        out[f"label:{r['id']}"] = (r["label"], r["policy_version"], (r["decided_by"] or "").split(":", 1)[0] or "none",
                                   float(r["cost_usd"]), "")
    for r in c.execute("SELECT r.id, r.model_label, r.decision, l.policy_version, l.decided_by FROM reviews r "
                       "JOIN labels l ON l.id = r.label_id"):
        out[f"review:{r['id']}"] = (r["model_label"], r["policy_version"], (r["decided_by"] or "").split(":", 1)[0] or "none", 0.0,
                                    r["decision"])
    return out


def _warehouse(ch: ClickHouse, database: str) -> dict[str, tuple]:
    rows = ch.rows(f"SELECT event_id, label, policy_version, tier, cost_usd, verdict FROM {database}.label_events FINAL")
    return {r["event_id"]: (r["label"], r["policy_version"], r["tier"], float(r["cost_usd"]), r["verdict"]) for r in rows}


def _same(a: tuple, b: tuple) -> bool:
    return a[:3] == b[:3] and abs(a[3] - b[3]) <= COST_TOLERANCE and a[4] == b[4]


def reconcile(db: Database, ch: ClickHouse, database: str = "warehouse", sample: int = 20) -> dict[str, Any]:
    ops, wh = _operational(db), _warehouse(ch, database)
    missing = sorted(set(ops) - set(wh))
    extra = sorted(set(wh) - set(ops))
    differ = sorted(k for k in set(ops) & set(wh) if not _same(ops[k], wh[k]))
    raw = ch.rows(f"SELECT count() AS n FROM {database}.label_events")[0]["n"]
    errors = ch.rows(f"SELECT count() AS n FROM {database}.label_events_errors")[0]["n"]
    by = {"label": {}, "review": {}}
    for key, (label, *_rest) in ops.items():
        kind = key.split(":", 1)[0]
        by[kind][label] = by[kind].get(label, 0) + 1
    return {
        "ok": not (missing or extra or differ),
        "operational": {"labels": sum(by["label"].values()), "reviews": sum(by["review"].values()), "labels_by_label": by["label"]},
        "warehouse": {"events": len(wh), "rows_before_dedup": int(raw), "load_errors": int(errors)},
        "missing": len(missing), "extra": len(extra), "differ": len(differ),
        "missing_sample": missing[:sample], "extra_sample": extra[:sample], "differ_sample": differ[:sample],
    }


def wait_reconciled(db: Database, ch: ClickHouse, wait_s: float, database: str = "warehouse", interval_s: float = 2.0) -> dict[str, Any]:
    t0 = time.monotonic()
    while True:
        try:
            out = reconcile(db, ch, database)
        except (httpx.HTTPError, RuntimeError) as exc:
            out = {"ok": False, "error": f"{type(exc).__name__}: {exc}"[:500]}
        out["waited_s"] = round(time.monotonic() - t0, 1)
        if out["ok"] or time.monotonic() - t0 >= wait_s:
            return out
        time.sleep(interval_s)
