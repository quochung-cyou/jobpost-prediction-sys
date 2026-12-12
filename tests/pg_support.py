from __future__ import annotations

import os
import threading
import uuid
from pathlib import Path
from urllib.parse import urlsplit, urlunsplit

import psycopg
import pytest

from labeler.app.db import Database

ADMIN_URL = os.environ.get("LABELER_TEST_DATABASE_URL", "").strip()

_lock = threading.Lock()
_template: str | None = None
_by_key: dict[str, str] = {}
_created: list[str] = []


def url_of(name: str) -> str:
    parts = urlsplit(ADMIN_URL)
    return urlunsplit(parts._replace(path="/" + name))


def _admin() -> psycopg.Connection:
    return psycopg.connect(ADMIN_URL, autocommit=True)


def _ensure_template() -> str:
    global _template
    if _template is None:
        name = f"labeler_test_tmpl_{os.getpid()}"
        with _admin() as c:
            c.execute(f'DROP DATABASE IF EXISTS "{name}" WITH (FORCE)')
            c.execute(f'CREATE DATABASE "{name}"')
        db = Database(url_of(name), max_size=1)
        try:
            db.migrate()
        finally:
            db.close()
        _template = name
    return _template


def database_for(key: str | Path = "default", *, migrated: bool = True) -> str:
    if not ADMIN_URL:
        pytest.skip("needs PostgreSQL: set LABELER_TEST_DATABASE_URL (README, Tests)")
    k = f"{key}|{migrated}"
    with _lock:
        name = _by_key.get(k)
        if name is None:
            template = _ensure_template() if migrated else "template0"
            name = f"labeler_test_{uuid.uuid4().hex[:16]}"
            with _admin() as c:
                c.execute(f'CREATE DATABASE "{name}" TEMPLATE "{template}"')
            _by_key[k] = name
            _created.append(name)
    return url_of(name)


def drop_test_databases() -> None:
    with _lock:
        names, _created[:] = list(_created), []
        _by_key.clear()
    if not names:
        return
    with _admin() as c:
        for name in names:
            c.execute(f'DROP DATABASE IF EXISTS "{name}" WITH (FORCE)')


def drop_template() -> None:
    global _template
    if _template is not None and ADMIN_URL:
        with _admin() as c:
            c.execute(f'DROP DATABASE IF EXISTS "{_template}" WITH (FORCE)')
        _template = None
