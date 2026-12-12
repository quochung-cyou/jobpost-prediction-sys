from __future__ import annotations

import datetime as dt
import hashlib
import logging
import os
import threading
from collections.abc import Iterator, Mapping, Sequence
from contextlib import contextmanager
from functools import lru_cache
from pathlib import Path
from typing import Any

import psycopg
from psycopg import Error as DatabaseError
from psycopg import IntegrityError, OperationalError
from psycopg.adapt import Dumper
from psycopg_pool import ConnectionPool

log = logging.getLogger(__name__)
MIGRATIONS_DIR = Path(__file__).with_name("migrations")
DEFAULT_DATABASE_URL = "postgresql://docket:docket-dev@localhost:15432/docket"

__all__ = [
    "Connection",
    "Database",
    "DatabaseError",
    "IntegrityError",
    "OperationalError",
    "PendingMigrations",
    "Row",
    "ensure_schema",
    "iso_ago",
    "now_iso",
    "parse_iso",
    "xact_lock",
]


def now_iso() -> str:
    return dt.datetime.now(dt.UTC).isoformat(timespec="milliseconds").replace("+00:00", "Z")


def iso_ago(seconds: float) -> str:
    t = dt.datetime.now(dt.UTC) - dt.timedelta(seconds=seconds)
    return t.isoformat(timespec="milliseconds").replace("+00:00", "Z")


def parse_iso(value: str) -> dt.datetime:
    return dt.datetime.fromisoformat(value)


class PendingMigrations(RuntimeError):
    ...


class Row:
    __slots__ = ("_index", "_values")

    def __init__(self, index: dict[str, int], values: Sequence[Any]):
        self._index = index
        self._values = tuple(values)

    def __getitem__(self, key: int | str | slice) -> Any:
        if isinstance(key, str):
            return self._values[self._index[key]]
        return self._values[key]

    def keys(self) -> list[str]:
        return list(self._index)

    def get(self, key: str, default: Any = None) -> Any:
        i = self._index.get(key)
        return default if i is None else self._values[i]

    def __iter__(self) -> Iterator[Any]:
        return iter(self._values)

    def __len__(self) -> int:
        return len(self._values)

    def __eq__(self, other: object) -> bool:
        if isinstance(other, Row):
            return self._values == other._values and self._index == other._index
        if isinstance(other, tuple):
            return self._values == other
        return NotImplemented

    __hash__ = None  # type: ignore[assignment]

    def __repr__(self) -> str:
        return f"Row({dict(zip(self._index, self._values, strict=True))!r})"


def _row_factory(cursor: psycopg.Cursor[Any]):
    desc = cursor.description
    if desc is None:
        return tuple
    index: dict[str, int] = {}
    for i, d in enumerate(desc):
        index.setdefault(d.name, i)

    def make(values: Sequence[Any]) -> Row:
        return Row(index, values)

    return make


@lru_cache(maxsize=4096)
def _bind(sql: str, named: bool) -> str:
    out: list[str] = []
    i, n = 0, len(sql)
    while i < n:
        ch = sql[i]
        if ch in "'\"":
            j = i + 1
            while j < n:
                if sql[j] == ch:
                    if j + 1 < n and sql[j + 1] == ch:
                        j += 2
                        continue
                    break
                j += 1
            out.append(sql[i : j + 1].replace("%", "%%"))
            i = j + 1
            continue
        if ch == "%":
            out.append("%%")
        elif ch == "?" and not named:
            out.append("%s")
        elif ch == ":" and named and i + 1 < n and (sql[i + 1].isalpha() or sql[i + 1] == "_") and (
            i == 0 or sql[i - 1] != ":"
        ):
            j = i + 1
            while j < n and (sql[j].isalnum() or sql[j] == "_"):
                j += 1
            out.append(f"%({sql[i + 1 : j]})s")
            i = j
            continue
        elif ch == ":" and i + 1 < n and sql[i + 1] == ":":
            out.append("::")
            i += 2
            continue
        else:
            out.append(ch)
        i += 1
    return "".join(out)


def _prepare(sql: str, params: Any) -> str:
    if params is None:
        return sql
    return _bind(sql, isinstance(params, Mapping))


class Connection(psycopg.Connection[Row]):
    def execute(self, query: str, params: Any = None, *, prepare: bool | None = None, binary: bool = False):  # type: ignore[override]
        return super().execute(_prepare(query, params), params, prepare=prepare, binary=binary)

    def executemany(self, query: str, params_seq: Sequence[Any]) -> psycopg.Cursor[Row]:
        params_seq = list(params_seq)
        cur = self.cursor()
        if params_seq:
            cur.executemany(_prepare(query, params_seq[0]), params_seq)
        return cur


class Result:
    def __init__(self, rows: list[Row] | None, rowcount: int, description: Any):
        self._rows = rows or []
        self._pos = 0
        self.rowcount = rowcount
        self.description = description

    def fetchone(self) -> Row | None:
        if self._pos >= len(self._rows):
            return None
        self._pos += 1
        return self._rows[self._pos - 1]

    def fetchall(self) -> list[Row]:
        rest, self._pos = self._rows[self._pos :], len(self._rows)
        return rest

    def fetchmany(self, size: int = 1) -> list[Row]:
        rest = self._rows[self._pos : self._pos + size]
        self._pos += len(rest)
        return rest

    def __iter__(self) -> Iterator[Row]:
        return iter(self.fetchall())


class _Autocommit:
    def __init__(self, db: Database):
        self._db = db

    def execute(self, query: str, params: Any = None) -> Result:
        with self._db._pool.connection() as c:
            cur = c.execute(query, params)
            rows = cur.fetchall() if cur.description is not None else None
            return Result(rows, cur.rowcount, cur.description)

    def executemany(self, query: str, params_seq: Sequence[Any]) -> Result:
        with self._db._pool.connection() as c:
            with c.transaction():
                cur = c.executemany(query, params_seq)
            return Result(None, cur.rowcount, None)


class _FlagDumper(Dumper):
    oid = psycopg.adapters.types["int8"].oid

    def dump(self, obj: bool) -> bytes:
        return b"1" if obj else b"0"


def _configure(conn: psycopg.Connection[Any]) -> None:
    conn.adapters.register_dumper(bool, _FlagDumper)


def _lock_key(name: str) -> int:
    return int.from_bytes(hashlib.blake2b(name.encode(), digest_size=8).digest(), "big", signed=True)


def xact_lock(c: Connection, name: str) -> None:
    c.execute("SELECT pg_advisory_xact_lock(?)", (_lock_key(name),))


MIGRATION_LOCK = "labeler:migrations"


def pool_size() -> int:
    raw = os.environ.get("LABELER_DB_POOL_SIZE", "").strip()
    return int(raw) if raw else 16


class Database:
    def __init__(self, url: str, *, max_size: int | None = None, min_size: int = 1):
        if not url or not url.startswith(("postgresql://", "postgres://")):
            raise ValueError("Database needs a PostgreSQL URL (LABELER_DATABASE_URL=postgresql://...)")
        self.url = url
        self._local = threading.local()
        self._pool = ConnectionPool(
            url,
            min_size=min_size,
            max_size=max(min_size, max_size or pool_size()),
            kwargs={"autocommit": True, "row_factory": _row_factory},
            connection_class=Connection,
            configure=_configure,
            check=ConnectionPool.check_connection,
            name="labeler",
            timeout=60.0,
            open=True,
        )
        self._auto = _Autocommit(self)

    def conn(self) -> Connection | _Autocommit:
        tx = getattr(self._local, "tx", None)
        return tx if tx is not None else self._auto

    @contextmanager
    def write(self, lock: str | None = None) -> Iterator[Connection]:
        tx = getattr(self._local, "tx", None)
        if tx is not None:
            with tx.transaction():
                if lock is not None:
                    xact_lock(tx, lock)
                yield tx
            return
        with self._pool.connection() as c, c.transaction():
            if lock is not None:
                xact_lock(c, lock)
            self._local.tx = c
            try:
                yield c
            finally:
                self._local.tx = None

    def close(self) -> None:
        self._pool.close()

    def pending(self) -> list[str]:
        files = sorted(MIGRATIONS_DIR.glob("[0-9][0-9][0-9][0-9]_*.sql"))
        c = self.conn()
        has_table = c.execute("SELECT to_regclass('schema_migrations') IS NOT NULL").fetchone()[0]
        done = {r[0] for r in c.execute("SELECT version FROM schema_migrations")} if has_table else set()
        return [f.stem for f in files if f.stem not in done]

    def migrate(self, to: str | None = None) -> list[str]:
        files = sorted(MIGRATIONS_DIR.glob("[0-9][0-9][0-9][0-9]_*.sql"))
        if to is not None:
            files = [f for f in files if f.stem[:4] <= to[:4]]
        with self.write(lock=MIGRATION_LOCK) as c:
            c.execute(
                "CREATE TABLE IF NOT EXISTS schema_migrations (version text PRIMARY KEY, applied_at text NOT NULL)"
            )
            done = {r[0] for r in c.execute("SELECT version FROM schema_migrations")}
            applied = []
            for f in files:
                if f.stem in done:
                    continue
                c.execute(f.read_text())
                c.execute("INSERT INTO schema_migrations (version, applied_at) VALUES (?, ?)", (f.stem, now_iso()))
                applied.append(f.stem)
        return applied


def auto_migrate() -> bool:
    raw = os.environ.get("LABELER_AUTO_MIGRATE", "").strip().lower()
    if raw in ("", "1", "true", "on", "yes"):
        return True
    if raw in ("0", "false", "off", "no"):
        return False
    raise ValueError(f"LABELER_AUTO_MIGRATE must be on/off, got {raw!r}")


def ensure_schema(db: Database, process: str) -> list[str]:
    pending = db.pending()
    if not pending:
        return []
    if auto_migrate():
        return db.migrate()
    raise PendingMigrations(
        f"{process} refuses to start: {len(pending)} pending migration(s) ({', '.join(pending)}); run "
        "`labeler app migrate` first, or leave LABELER_AUTO_MIGRATE unset"
    )
