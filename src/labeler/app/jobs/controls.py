from __future__ import annotations

import json
import logging
import os
import socket
import time
from typing import Any

from labeler.app.db import Connection, Database, DatabaseError, now_iso

log = logging.getLogger("labeler.jobs.controls")


class StatusWriter:
    def __init__(self, db: Database, component: str, role: str, engine_name: str = "", threads: int = 1):
        self.db = db
        self.component = component
        self.role = role
        self.engine_name = engine_name or role
        self.threads = threads
        self.started = time.time()

    def write(self, *, engine_hash: str | None, status: str, detail: dict[str, Any], in_flight: int = 0, engine_error: str | None = None) -> None:
        now = time.time()
        with self.db.write() as c:
            c.execute(
                "INSERT INTO component_status (component, role, host, pid, engine_hash, status, detail, started_at, updated_at) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?) ON CONFLICT (component) DO UPDATE SET engine_hash = excluded.engine_hash, "
                "status = excluded.status, detail = excluded.detail, updated_at = excluded.updated_at",
                (self.component, self.role, socket.gethostname(), os.getpid(), engine_hash, status,
                 json.dumps(detail, sort_keys=True, default=str), self.started, now),
            )
            engine_status = "ok" if status in ("ok", "draining") else ("loading" if status == "loading" else "error")
            c.execute(
                "INSERT INTO workers (worker_id, host, pid, engine, engine_hash, threads, in_flight, started_at, last_seen, "
                "engine_status, engine_error, engine_attempts) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 1) "
                "ON CONFLICT (worker_id) DO UPDATE SET in_flight = excluded.in_flight, last_seen = excluded.last_seen, "
                "engine_hash = excluded.engine_hash, engine_status = excluded.engine_status, engine_error = excluded.engine_error",
                (self.component, socket.gethostname(), os.getpid(), self.engine_name, engine_hash, self.threads, in_flight,
                 now_iso(), now, engine_status, engine_error),
            )

    def remove(self) -> None:
        try:
            with self.db.write() as c:
                c.execute("DELETE FROM workers WHERE worker_id = ?", (self.component,))
                c.execute("UPDATE component_status SET status = 'stopped', updated_at = ? WHERE component = ?", (time.time(), self.component))
        except DatabaseError:
            log.exception("could not deregister %s", self.component)


def components(c: Connection, max_age_s: float = 60.0) -> list[dict[str, Any]]:
    now = time.time()
    out = []
    for r in c.execute("SELECT * FROM component_status ORDER BY component"):
        d = dict(r) | {"detail": json.loads(r["detail"])}
        d["age_s"] = round(now - r["updated_at"], 1)
        d["live"] = d["age_s"] <= max_age_s and r["status"] != "stopped"
        out.append(d)
    return out
