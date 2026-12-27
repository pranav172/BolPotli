"""PostgreSQL persistence backend using psycopg 3 + connection pooling.

Used strictly in cloud mode (BOLPOTLI_STORAGE_MODE=cloud) when DATABASE_URL is set.
Never falls back to SQLite. Preserves the exact Database interface used by BolPotliService.

Isolation notes:
- Direct DATABASE_URL connections can bypass Supabase RLS if they use a privileged role.
- Use a restricted database role in production AND pass transaction-scoped owner_id
  via set_tenant() so pooled connections never leak identity between requests.
"""
from __future__ import annotations

import json
import os
import re
from contextlib import contextmanager
from typing import Any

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

    @property
    def rowcount(self) -> int:
        return int(self._cur.rowcount or 0)

    def execute(self, sql: str, params: tuple[Any, ...] = ()):
        self._cur.execute(translate_sql_for_postgres(sql), params)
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
            kwargs={"row_factory": dict_row},
            open=True,
        )

    @contextmanager
    def _scoped_conn(self, owner_id: str | None = None):
        with self._pool.connection() as conn:
            try:
                if owner_id:
                    with conn.cursor() as cur:
                        cur.execute("SELECT set_config('app.owner_id', %s, true)", (owner_id,))
                        cur.execute("SELECT set_config('request.jwt.claim.sub', %s, true)", (owner_id,))
                yield conn
                conn.commit()
            except Exception:
                conn.rollback()
                raise

    def close(self) -> None:
        self._pool.close()

    def execute(self, sql: str, params: tuple[Any, ...] = (), *, owner_id: str | None = None) -> _PgCursorAdapter:
        pg_sql = translate_sql_for_postgres(sql)
        with self._scoped_conn(owner_id) as conn:
            with conn.cursor() as cur:
                cur.execute(pg_sql, params)
                return _PgCursorAdapter(cur)

    def query_one(self, sql: str, params: tuple[Any, ...] = (), *, owner_id: str | None = None) -> dict[str, Any] | None:
        pg_sql = translate_sql_for_postgres(sql)
        with self._scoped_conn(owner_id) as conn:
            with conn.cursor() as cur:
                cur.execute(pg_sql, params)
                row = cur.fetchone()
                return dict(row) if row else None

    def query_all(self, sql: str, params: tuple[Any, ...] = (), *, owner_id: str | None = None) -> list[dict[str, Any]]:
        pg_sql = translate_sql_for_postgres(sql)
        with self._scoped_conn(owner_id) as conn:
            with conn.cursor() as cur:
                cur.execute(pg_sql, params)
                return [dict(r) for r in cur.fetchall()]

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
