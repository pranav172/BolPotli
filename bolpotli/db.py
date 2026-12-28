"""SQLite persistence layer for BolPotli (revisions, word IDs, grants, audit)."""
from __future__ import annotations

import contextlib
import json
import sqlite3
import threading
import time
from pathlib import Path
from typing import Any

from .perf import get_tracker

SCHEMA = """
PRAGMA journal_mode = WAL;
PRAGMA foreign_keys = ON;

CREATE TABLE IF NOT EXISTS memories (
    id TEXT PRIMARY KEY,
    owner_id TEXT NOT NULL DEFAULT 'local',
    title TEXT NOT NULL DEFAULT 'Untitled memory',
    speaker_label TEXT NOT NULL DEFAULT 'Unnamed speaker',
    kind TEXT NOT NULL DEFAULT 'plain',
    language TEXT NOT NULL DEFAULT '',
    is_sample INTEGER NOT NULL DEFAULT 0,
    date_precision TEXT NOT NULL DEFAULT 'undated',
    approx_date TEXT,
    revision INTEGER NOT NULL DEFAULT 1,
    notes TEXT NOT NULL DEFAULT '',
    created_at INTEGER NOT NULL,
    updated_at INTEGER NOT NULL,
    deleted_at INTEGER
);

CREATE INDEX IF NOT EXISTS idx_memories_owner_updated ON memories(owner_id, updated_at DESC);

CREATE TABLE IF NOT EXISTS assets (
    id TEXT PRIMARY KEY,
    memory_id TEXT NOT NULL,
    role TEXT NOT NULL DEFAULT 'original',
    object_key TEXT NOT NULL,
    mime_type TEXT NOT NULL,
    byte_size INTEGER NOT NULL,
    duration_ms INTEGER,
    checksum TEXT NOT NULL,
    state TEXT NOT NULL DEFAULT 'verified',
    created_at INTEGER NOT NULL,
    FOREIGN KEY(memory_id) REFERENCES memories(id)
);

CREATE INDEX IF NOT EXISTS idx_assets_memory ON assets(memory_id);

CREATE TABLE IF NOT EXISTS consent_events (
    id TEXT PRIMARY KEY,
    memory_id TEXT NOT NULL,
    actor_id TEXT NOT NULL DEFAULT 'local',
    operation TEXT NOT NULL,
    granted INTEGER NOT NULL,
    created_at INTEGER NOT NULL,
    revoked_at INTEGER,
    FOREIGN KEY(memory_id) REFERENCES memories(id)
);

CREATE TABLE IF NOT EXISTS transcripts (
    id TEXT PRIMARY KEY,
    memory_id TEXT NOT NULL,
    asset_id TEXT,
    revision INTEGER NOT NULL,
    source TEXT NOT NULL DEFAULT 'manual',
    language TEXT NOT NULL DEFAULT '',
    text TEXT NOT NULL,
    words_json TEXT NOT NULL DEFAULT '[]',
    phrases_json TEXT NOT NULL DEFAULT '[]',
    created_at INTEGER NOT NULL,
    FOREIGN KEY(memory_id) REFERENCES memories(id)
);

CREATE INDEX IF NOT EXISTS idx_transcripts_memory_rev ON transcripts(memory_id, revision DESC);

CREATE TABLE IF NOT EXISTS derivatives (
    id TEXT PRIMARY KEY,
    memory_id TEXT NOT NULL,
    kind TEXT NOT NULL,
    model TEXT NOT NULL,
    source_revision INTEGER NOT NULL,
    payload_json TEXT NOT NULL,
    stale INTEGER NOT NULL DEFAULT 0,
    approved INTEGER NOT NULL DEFAULT 0,
    created_at INTEGER NOT NULL,
    FOREIGN KEY(memory_id) REFERENCES memories(id)
);

CREATE INDEX IF NOT EXISTS idx_derivatives_memory ON derivatives(memory_id, created_at DESC);

CREATE TABLE IF NOT EXISTS followups (
    id TEXT PRIMARY KEY,
    memory_id TEXT NOT NULL,
    field_name TEXT NOT NULL DEFAULT '',
    question_text TEXT NOT NULL,
    language TEXT NOT NULL DEFAULT 'en-IN',
    status TEXT NOT NULL DEFAULT 'open',
    answer_memory_id TEXT,
    answer_text TEXT,
    created_at INTEGER NOT NULL,
    updated_at INTEGER NOT NULL,
    FOREIGN KEY(memory_id) REFERENCES memories(id)
);

CREATE TABLE IF NOT EXISTS grants (
    id TEXT PRIMARY KEY,
    memory_id TEXT NOT NULL,
    recipient_label TEXT NOT NULL DEFAULT 'Invited listener',
    role TEXT NOT NULL DEFAULT 'listener',
    token_hash TEXT NOT NULL UNIQUE,
    expires_at INTEGER,
    revoked_at INTEGER,
    created_at INTEGER NOT NULL,
    FOREIGN KEY(memory_id) REFERENCES memories(id)
);

CREATE INDEX IF NOT EXISTS idx_grants_memory ON grants(memory_id);

CREATE TABLE IF NOT EXISTS usage_ledger (
    id TEXT PRIMARY KEY,
    memory_id TEXT,
    operation TEXT NOT NULL,
    product TEXT NOT NULL,
    status TEXT NOT NULL,
    latency_ms INTEGER NOT NULL DEFAULT 0,
    estimated_inr REAL NOT NULL DEFAULT 0.0,
    created_at INTEGER NOT NULL
);

CREATE TABLE IF NOT EXISTS audit_events (
    id TEXT PRIMARY KEY,
    actor_id TEXT NOT NULL DEFAULT 'local',
    memory_id TEXT,
    action TEXT NOT NULL,
    result TEXT NOT NULL,
    created_at INTEGER NOT NULL
);

CREATE TABLE IF NOT EXISTS ai_cache (
    cache_key TEXT PRIMARY KEY,
    memory_id TEXT,
    operation TEXT NOT NULL,
    model TEXT NOT NULL,
    response_json TEXT NOT NULL,
    created_at INTEGER NOT NULL
);

CREATE TABLE IF NOT EXISTS idempotency_keys (
    idem_key TEXT PRIMARY KEY,
    owner_id TEXT NOT NULL DEFAULT 'local',
    endpoint TEXT NOT NULL,
    response_json TEXT NOT NULL,
    status_code INTEGER NOT NULL DEFAULT 200,
    created_at INTEGER NOT NULL
);

CREATE TABLE IF NOT EXISTS stt_cache (
    cache_key TEXT PRIMARY KEY,
    owner_id TEXT NOT NULL DEFAULT 'local',
    memory_id TEXT,
    audio_sha256 TEXT NOT NULL,
    model TEXT NOT NULL,
    language TEXT NOT NULL DEFAULT '',
    mode TEXT NOT NULL DEFAULT 'transcribe',
    timestamp_granularity TEXT NOT NULL DEFAULT 'word',
    response_json TEXT NOT NULL,
    created_at INTEGER NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_stt_cache_memory ON stt_cache(memory_id);

CREATE TABLE IF NOT EXISTS translations (
    id TEXT PRIMARY KEY,
    memory_id TEXT NOT NULL,
    owner_id TEXT NOT NULL DEFAULT 'local',
    transcript_revision INTEGER NOT NULL,
    source_language TEXT NOT NULL DEFAULT 'auto',
    target_language TEXT NOT NULL,
    model TEXT NOT NULL,
    source_text_hash TEXT NOT NULL,
    translation_version INTEGER NOT NULL DEFAULT 1,
    translated_text TEXT NOT NULL,
    segments_json TEXT NOT NULL DEFAULT '[]',
    stale INTEGER NOT NULL DEFAULT 0,
    created_at INTEGER NOT NULL,
    FOREIGN KEY(memory_id) REFERENCES memories(id)
);

CREATE INDEX IF NOT EXISTS idx_translations_memory ON translations(memory_id, target_language, created_at DESC);

CREATE TABLE IF NOT EXISTS tts_cache (
    cache_key TEXT PRIMARY KEY,
    owner_id TEXT NOT NULL DEFAULT 'local',
    memory_id TEXT,
    language_code TEXT NOT NULL,
    model TEXT NOT NULL,
    speaker TEXT NOT NULL,
    text_hash TEXT NOT NULL,
    audio_base64 TEXT NOT NULL,
    mime_type TEXT NOT NULL DEFAULT 'audio/wav',
    created_at INTEGER NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_tts_cache_memory ON tts_cache(memory_id);

CREATE TABLE IF NOT EXISTS deletion_jobs (
    id TEXT PRIMARY KEY,
    owner_id TEXT NOT NULL DEFAULT 'local',
    memory_id TEXT,
    object_key TEXT NOT NULL,
    bucket TEXT NOT NULL DEFAULT 'bolpotli-originals',
    status TEXT NOT NULL DEFAULT 'pending',
    attempts INTEGER NOT NULL DEFAULT 0,
    next_retry_at INTEGER NOT NULL DEFAULT 0,
    max_attempts INTEGER NOT NULL DEFAULT 8,
    last_error TEXT NOT NULL DEFAULT '',
    created_at INTEGER NOT NULL,
    updated_at INTEGER NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_deletion_jobs_status ON deletion_jobs(status, owner_id);

CREATE TABLE IF NOT EXISTS search_index (
    memory_id TEXT PRIMARY KEY,
    owner_id TEXT NOT NULL DEFAULT 'local',
    normalized_text TEXT NOT NULL DEFAULT '',
    updated_at INTEGER NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_search_index_owner ON search_index(owner_id);
"""


def now_ms() -> int:
    return int(time.time() * 1000)


class Database:
    """Thread-safe SQLite wrapper using short atomic transactions."""

    def __init__(self, db_path: Path):
        self.db_path = Path(db_path)
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.RLock()
        self._conn = sqlite3.connect(str(self.db_path), check_same_thread=False)
        self._conn.row_factory = sqlite3.Row
        with self._lock:
            self._conn.executescript(SCHEMA)
            # Safe additive migrations for existing DBs
            cols = {r[1] for r in self._conn.execute("PRAGMA table_info(ai_cache)").fetchall()}
            if "memory_id" not in cols:
                self._conn.execute("ALTER TABLE ai_cache ADD COLUMN memory_id TEXT")
            mem_cols = {r[1] for r in self._conn.execute("PRAGMA table_info(memories)").fetchall()}
            for col_name in ("original_language", "selected_language", "detected_language", "translation_target_language"):
                if col_name not in mem_cols:
                    self._conn.execute(f"ALTER TABLE memories ADD COLUMN {col_name} TEXT DEFAULT ''")
            tr_cols = {r[1] for r in self._conn.execute("PRAGMA table_info(transcripts)").fetchall()}
            for col_name in ("original_language", "selected_language", "detected_language"):
                if col_name not in tr_cols:
                    self._conn.execute(f"ALTER TABLE transcripts ADD COLUMN {col_name} TEXT DEFAULT ''")
            ul_cols = {r[1] for r in self._conn.execute("PRAGMA table_info(usage_ledger)").fetchall()}
            if "owner_id" not in ul_cols:
                self._conn.execute("ALTER TABLE usage_ledger ADD COLUMN owner_id TEXT DEFAULT 'local'")
            asset_cols = {r[1] for r in self._conn.execute("PRAGMA table_info(assets)").fetchall()}
            if "bucket" not in asset_cols:
                self._conn.execute("ALTER TABLE assets ADD COLUMN bucket TEXT DEFAULT 'bolpotli-originals'")
            dj_cols = {r[1] for r in self._conn.execute("PRAGMA table_info(deletion_jobs)").fetchall()}
            if "next_retry_at" not in dj_cols:
                self._conn.execute("ALTER TABLE deletion_jobs ADD COLUMN next_retry_at INTEGER NOT NULL DEFAULT 0")
            if "max_attempts" not in dj_cols:
                self._conn.execute("ALTER TABLE deletion_jobs ADD COLUMN max_attempts INTEGER NOT NULL DEFAULT 8")
            ik_cols = {r[1] for r in self._conn.execute("PRAGMA table_info(idempotency_keys)").fetchall()}
            if "owner_id" not in ik_cols:
                self._conn.execute("ALTER TABLE idempotency_keys ADD COLUMN owner_id TEXT NOT NULL DEFAULT 'local'")
            self._conn.commit()

    def close(self) -> None:
        with self._lock:
            self._conn.close()

    @contextlib.contextmanager
    def session(self, owner_id: str | None = None):
        """Parity context manager with PostgresDatabase.session()."""
        tracker = get_tracker()
        if tracker is not None:
            tracker.transactions += 1
            tracker.connections += 1
        yield self._conn

    def execute(self, sql: str, params: tuple[Any, ...] = (), *, owner_id: str | None = None) -> sqlite3.Cursor:
        tracker = get_tracker()
        t0 = time.perf_counter()
        with self._lock:
            cur = self._conn.execute(sql, params)
            self._conn.commit()
        if tracker is not None:
            tracker.db_ms += (time.perf_counter() - t0) * 1000.0
            tracker.queries += 1
        return cur

    def query_one(self, sql: str, params: tuple[Any, ...] = (), *, owner_id: str | None = None) -> dict[str, Any] | None:
        tracker = get_tracker()
        t0 = time.perf_counter()
        with self._lock:
            row = self._conn.execute(sql, params).fetchone()
        if tracker is not None:
            tracker.db_ms += (time.perf_counter() - t0) * 1000.0
            tracker.queries += 1
        return dict(row) if row else None

    def query_all(self, sql: str, params: tuple[Any, ...] = (), *, owner_id: str | None = None) -> list[dict[str, Any]]:
        tracker = get_tracker()
        t0 = time.perf_counter()
        with self._lock:
            rows = self._conn.execute(sql, params).fetchall()
        if tracker is not None:
            tracker.db_ms += (time.perf_counter() - t0) * 1000.0
            tracker.queries += 1
        return [dict(r) for r in rows]

    def transaction(self, fn, *, owner_id: str | None = None):
        with self._lock:
            try:
                cur = self._conn.cursor()
                result = fn(cur)
                self._conn.commit()
                return result
            except Exception:
                self._conn.rollback()
                raise

    @staticmethod
    def loads_json(value: str | None, default: Any):
        if not value:
            return default
        try:
            return json.loads(value)
        except json.JSONDecodeError:
            return default
