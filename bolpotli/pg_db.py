"""PostgreSQL persistence backend using psycopg 3 + connection pooling.

Used strictly in cloud mode (BOLPOTLI_STORAGE_MODE=cloud) when DATABASE_URL is set.
Never falls back to SQLite. Preserves the exact Database interface used by BolPotliService.

Isolation notes:
- Direct DATABASE_URL connections can bypass Supabase RLS if they use a privileged role.
- Use a restricted database role in production AND pass transaction-scoped owner_id
  via set_tenant() so pooled connections never leak identity between requests.
"""
from __future__ import annotations

import contextvars
import json
import os
import re
import time
from contextlib import contextmanager
from typing import Any

from .perf import get_tracker

try:
    import psycopg
    from psycopg.rows import dict_row
    from psycopg_pool import ConnectionPool

    HAS_PSYCOPG = True
except ImportError:
    psycopg = None  # type: ignore[assignment]
    dict_row = None  # type: ignore[assignment]
    ConnectionPool = None  # type: ignore[assignment]
    HAS_PSYCOPG = False


_INSERT_OR_REPLACE_RE = re.compile(
    r"^\s*INSERT\s+OR\s+REPLACE\s+INTO\s+([a-zA-Z0-9_]+)\s*\(([^)]+)\)\s*VALUES\s*\(([^)]+)\)\s*$",
    re.IGNORECASE | re.DOTALL,
)
_INSERT_OR_IGNORE_RE = re.compile(
    r"^\s*INSERT\s+OR\s+IGNORE\s+INTO\s+",
    re.IGNORECASE,
)

# Primary key columns for tables used with INSERT OR REPLACE in BolPotli
_PK_BY_TABLE = {
    "ai_cache": "cache_key",
    "stt_cache": "cache_key",
    "tts_cache": "cache_key",
    "idempotency_keys": "idem_key",
    "search_index": "memory_id",
}


def translate_sql_for_postgres(sql: str) -> str:
    """Translate SQLite-flavored SQL used by BolPotliService to PostgreSQL syntax.

    Handles:
    - `?` placeholders -> `%s`
    - `INSERT OR REPLACE INTO ...` -> `INSERT ... ON CONFLICT (<pk>) DO UPDATE SET ...`
    - `INSERT OR IGNORE INTO ...` -> `INSERT ... ON CONFLICT DO NOTHING`
    - `rowid` tie-breaker -> `created_at` (PostgreSQL has no SQLite rowid)
    """
    out = sql.strip()
    m_rep = _INSERT_OR_REPLACE_RE.match(out)
    if m_rep:
        table = m_rep.group(1).lower()
        cols = [c.strip() for c in m_rep.group(2).split(",")]
        vals = m_rep.group(3).strip()
        pk = _PK_BY_TABLE.get(table, "id")
        updates = ", ".join(f"{c} = EXCLUDED.{c}" for c in cols if c != pk)
        if updates:
            out = f"INSERT INTO {table} ({', '.join(cols)}) VALUES ({vals}) ON CONFLICT ({pk}) DO UPDATE SET {updates}"
        else:
            out = f"INSERT INTO {table} ({', '.join(cols)}) VALUES ({vals}) ON CONFLICT ({pk}) DO NOTHING"
    elif _INSERT_OR_IGNORE_RE.match(out):
        out = _INSERT_OR_IGNORE_RE.sub("INSERT INTO ", out) + " ON CONFLICT DO NOTHING"

    out = out.replace(", rowid DESC", "")
    out = out.replace("rowid DESC", "created_at DESC")
    # Convert SQLite integer boolean literals to PostgreSQL booleans
    for col in ("is_sample", "stale", "approved", "granted"):
        out = re.sub(rf"\b{col}\s*=\s*0\b", f"{col} = false", out)
        out = re.sub(rf"\b{col}\s*=\s*1\b", f"{col} = true", out)
    # Convert ? placeholders outside single-quoted string literals to %s
    result: list[str] = []
    in_quote = False
    i = 0
    while i < len(out):
        ch = out[i]
        if ch == "'":
            in_quote = not in_quote
            result.append(ch)
        elif ch == "?" and not in_quote:
            result.append("%s")
        elif ch == "%" and not in_quote:
            result.append("%%")
        else:
            result.append(ch)
        i += 1
    return "".join(result)


class _PgCursorAdapter:
    """Thin wrapper giving service code `.rowcount` and `.fetchone()` parity."""

    def __init__(self, cur: Any):
        self._cur = cur
        try:
            self._rowcount = int(cur.rowcount) if cur.rowcount is not None and cur.rowcount >= 0 else 0
        except Exception:
            self._rowcount = 0

    @property
    def rowcount(self) -> int:
        return self._rowcount

    def execute(self, sql: str, params: tuple[Any, ...] = ()):
        self._cur.execute(translate_sql_for_postgres(sql), params)
        try:
            self._rowcount = int(self._cur.rowcount) if self._cur.rowcount is not None and self._cur.rowcount >= 0 else 0
        except Exception:
            self._rowcount = 0
        return self

    def fetchone(self):
        row = self._cur.fetchone()
        if row is None:
            return None
        if isinstance(row, dict):
            return tuple(row.values())
        return row

    def fetchall(self):
        return self._cur.fetchall()


_ACTIVE_SESSION: contextvars.ContextVar[tuple[Any, str | None] | None] = contextvars.ContextVar(
    "bolpotli_pg_session", default=None
)


class PostgresDatabase:
    """Pooled PostgreSQL adapter implementing BolPotli's Database contract."""

    backend_name = "postgresql"

    def __init__(self, database_url: str | None = None, *, min_size: int = 1, max_size: int = 8):
        if not HAS_PSYCOPG:
            raise RuntimeError(
                "psycopg 3 and psycopg_pool are required for PostgreSQL cloud mode. "
                "Install with: pip install -r requirements-cloud.txt"
            )
        dsn = (database_url or os.environ.get("DATABASE_URL", "")).strip()
        if not dsn:
            raise RuntimeError("DATABASE_URL is required for PostgreSQL cloud mode.")
        self.database_url = dsn
        self._pool = ConnectionPool(
            conninfo=dsn,
            min_size=min_size,
            max_size=max_size,
            timeout=15.0,
            kwargs={"row_factory": dict_row},
            open=True,
        )

    @contextmanager
    def session(self, owner_id: str | None = None):
        """Reuse one pooled connection and one transaction across multiple DB calls.

        Guarantees:
        - One checkout, one transaction, one transaction-local set_config('app.owner_id', ...).
        - Fails closed if a nested session attempts to switch owner_id.
        - Never leaks owner context across pooled connections.
        """
        existing = _ACTIVE_SESSION.get()
        if existing is not None:
            conn, active_owner = existing
            if owner_id is not None and active_owner is not None and str(owner_id) != str(active_owner):
                raise RuntimeError("Cannot switch owner_id inside an active database session.")
            yield conn
            return

        tracker = get_tracker()
        t_pool = time.perf_counter()
        with self._pool.connection() as conn:
            if tracker is not None:
                tracker.pool_wait_ms += (time.perf_counter() - t_pool) * 1000.0
                tracker.connections += 1
                tracker.transactions += 1
            token = _ACTIVE_SESSION.set((conn, owner_id))
            try:
                if owner_id:
                    t_owner = time.perf_counter()
                    with conn.cursor() as cur:
                        cur.execute(
                            "SELECT pg_catalog.set_config('app.owner_id', %s, true), "
                            "pg_catalog.set_config('request.jwt.claim.sub', %s, true)",
                            (owner_id, owner_id),
                        )
                    if tracker is not None:
                        tracker.owner_setup_ms += (time.perf_counter() - t_owner) * 1000.0
                        tracker.queries += 1
                yield conn
                conn.commit()
            except Exception:
                conn.rollback()
                raise
            finally:
                _ACTIVE_SESSION.reset(token)

    @contextmanager
    def _scoped_conn(self, owner_id: str | None = None):
        with self.session(owner_id=owner_id) as conn:
            yield conn

    def close(self) -> None:
        self._pool.close()

    def execute(self, sql: str, params: tuple[Any, ...] = (), *, owner_id: str | None = None) -> _PgCursorAdapter:
        pg_sql = translate_sql_for_postgres(sql)
        tracker = get_tracker()
        with self._scoped_conn(owner_id) as conn:
            t0 = time.perf_counter()
            with conn.cursor() as cur:
                cur.execute(pg_sql, params)
                adapter = _PgCursorAdapter(cur)
            if tracker is not None:
                tracker.db_ms += (time.perf_counter() - t0) * 1000.0
                tracker.queries += 1
            return adapter

    def query_one(self, sql: str, params: tuple[Any, ...] = (), *, owner_id: str | None = None) -> dict[str, Any] | None:
        pg_sql = translate_sql_for_postgres(sql)
        tracker = get_tracker()
        with self._scoped_conn(owner_id) as conn:
            t0 = time.perf_counter()
            with conn.cursor() as cur:
                cur.execute(pg_sql, params)
                row = cur.fetchone()
            if tracker is not None:
                tracker.db_ms += (time.perf_counter() - t0) * 1000.0
                tracker.queries += 1
            return dict(row) if row else None

    def query_all(self, sql: str, params: tuple[Any, ...] = (), *, owner_id: str | None = None) -> list[dict[str, Any]]:
        pg_sql = translate_sql_for_postgres(sql)
        tracker = get_tracker()
        with self._scoped_conn(owner_id) as conn:
            t0 = time.perf_counter()
            with conn.cursor() as cur:
                cur.execute(pg_sql, params)
                rows = [dict(r) for r in cur.fetchall()]
            if tracker is not None:
                tracker.db_ms += (time.perf_counter() - t0) * 1000.0
                tracker.queries += 1
            return rows

    def transaction(self, fn, *, owner_id: str | None = None):
        with self._scoped_conn(owner_id) as conn:
            with conn.cursor() as cur:
                return fn(_PgCursorAdapter(cur))

    @staticmethod
    def loads_json(value: Any, default: Any):
        if value is None or value == "":
            return default
        if isinstance(value, (dict, list)):
            return value
        try:
            return json.loads(value)
        except (TypeError, json.JSONDecodeError):
            return default
