"""Domain service orchestrating memories, audio assets, revisions, AI, search, and sharing."""
from __future__ import annotations

import base64
import hashlib
import json
import secrets
import threading
import time
from typing import Any

from .config import (
    ALLOWED_KINDS,
    ALLOWED_LLM_MODELS,
    ALLOWED_MIME,
    MAX_AUDIO_BYTES,
    get_daily_budget_inr,
    get_llm_model,
    get_max_storage_bytes_per_user,
    get_storage_mode,
    get_user_daily_budget_inr,
)
from .coordinator import AgentCoordinator, make_cache_key
from .db import Database, now_ms
from .evidence import (
    build_phrases,
    deterministic_organise,
    ingest_words,
    normalize_text,
    search_phrases,
)
from .languages import get_bulbul_speaker, is_supported_language, list_languages
from .intelligence import (
    DictateClient,
    DocumentAIClient,
    PrismDecisionClient,
    TokenFactoryEmbeddingsClient,
    _ENTITY_GROUPS,
    _FRIENDLY_STATUS_LABELS,
    check_evidence_eligibility,
    deduplicate_evidence,
    estimate_embedding_inr,
    estimate_prism_inr,
    feature_enabled,
    hybrid_rank_segments,
    natural_speaker_name,
    parse_query_intent,
    validate_generated_answer,
)
from .pricing import estimate_llm_inr, estimate_stt_inr, estimate_translate_inr, estimate_tts_inr
from .sample import sample_records
from .sarvam import ProviderError, SarvamClient
from .storage import LocalBlobStore


class ServiceError(Exception):
    def __init__(self, status: int, code: str, message: str):
        super().__init__(message)
        self.status = status
        self.code = code
        self.message = message


def _hash_token(raw_token: str) -> str:
    return hashlib.sha256(raw_token.encode("utf-8")).hexdigest()


def _new_id(prefix: str) -> str:
    return f"{prefix}_{secrets.token_hex(6)}"


class BolPotliService:
    """Single domain facade used by the HTTP router and tests."""

    def __init__(
        self,
        db: Database,
        blobs: LocalBlobStore,
        sarvam: SarvamClient | None = None,
        worker_db: Any | None = None,
    ):
        self.db = db
        self.worker_db = worker_db
        self.blobs = blobs
        self.sarvam = sarvam or SarvamClient("")
        self.coordinator = AgentCoordinator(self.sarvam)
        self._inflight_lock = threading.Lock()
        self._inflight: set[tuple[str, str]] = set()
        self.ensure_samples()

    @property
    def _is_postgres(self) -> bool:
        return getattr(self.db, "backend_name", "sqlite") == "postgresql"

    def daily_spend_inr(self) -> float:
        day_start = int(time.time() // 86400) * 86400 * 1000
        if self._is_postgres:
            row = self.db.query_one(
                "SELECT public.bolpotli_global_daily_spend(?) AS total",
                (day_start,),
            )
            return round(float((row or {}).get("total") or 0.0), 4)
        row = self.db.query_one(
            "SELECT COALESCE(SUM(estimated_inr), 0.0) AS total FROM usage_ledger WHERE created_at >= ? AND status IN ('ok', 'reserved', 'uncertain')",
            (day_start,),
        )
        return round(float((row or {}).get("total") or 0.0), 4)

    def user_daily_spend_inr(self, owner_id: str = "local") -> float:
        day_start = int(time.time() // 86400) * 86400 * 1000
        row = self.db.query_one(
            "SELECT COALESCE(SUM(estimated_inr), 0.0) AS total FROM usage_ledger WHERE owner_id = ? AND created_at >= ? AND status IN ('ok', 'reserved', 'uncertain')",
            (owner_id, day_start),
        )
        return round(float((row or {}).get("total") or 0.0), 4)

    def _reserve_budget(
        self,
        operation: str,
        product: str,
        estimated_inr: float,
        memory_id: str | None = None,
        *,
        owner_id: str = "local",
    ) -> str:
        """Atomically check BOTH global server cap and per-user daily quota BEFORE any external HTTP call."""
        budget = get_daily_budget_inr()
        user_budget = get_user_daily_budget_inr()
        day_start = int(time.time() // 86400) * 86400 * 1000
        res_id = _new_id("use")

        if self._is_postgres:
            try:
                self.db.query_one(
                    "SELECT public.bolpotli_reserve_budget(?, ?, ?, ?, ?, ?, ?, ?, ?, ?) AS id",
                    (res_id, owner_id, memory_id, operation, product, float(estimated_inr), float(budget), float(user_budget), day_start, now_ms()),
                    owner_id=owner_id,
                )
                return res_id
            except Exception as e:
                msg = str(e)
                if "user_quota_exceeded" in msg:
                    raise ServiceError(429, "user_quota_exceeded", f"Your daily AI quota (₹{user_budget:.2f}) has been reached.") from e
                if "budget_exceeded" in msg:
                    raise ServiceError(429, "budget_exceeded", f"Global daily spending limit (₹{budget:.2f}) reached.") from e
                raise

        def _tx(cur):
            row_global = cur.execute(
                "SELECT COALESCE(SUM(estimated_inr), 0.0) FROM usage_ledger WHERE created_at >= ? AND status IN ('ok', 'reserved', 'uncertain')",
                (day_start,),
            ).fetchone()
            spent_global = float(row_global[0] or 0.0)
            if budget > 0 and (spent_global + estimated_inr) > budget:
                raise ServiceError(
                    429,
                    "budget_exceeded",
                    f"Global daily spending limit (₹{budget:.2f}) reached. Current est. spend: ₹{spent_global:.2f}.",
                )
            if owner_id != "local":
                row_user = cur.execute(
                    "SELECT COALESCE(SUM(estimated_inr), 0.0) FROM usage_ledger WHERE owner_id = ? AND created_at >= ? AND status IN ('ok', 'reserved', 'uncertain')",
                    (owner_id, day_start),
                ).fetchone()
                spent_user = float(row_user[0] or 0.0)
                if user_budget > 0 and (spent_user + estimated_inr) > user_budget:
                    raise ServiceError(
                        429,
                        "user_quota_exceeded",
                        f"Your daily AI quota (₹{user_budget:.2f}) has been reached. Current est. spend: ₹{spent_user:.2f}.",
                    )
            cur.execute(
                """INSERT INTO usage_ledger
                (id, owner_id, memory_id, operation, product, status, latency_ms, estimated_inr, created_at)
                VALUES (?, ?, ?, ?, ?, 'reserved', 0, ?, ?)""",
                (res_id, owner_id, memory_id, operation, product, estimated_inr, now_ms()),
            )
            return res_id

        return self.db.transaction(_tx)

    # ---------- Persistent SQLite transcription cache ----------
    @staticmethod
    def make_stt_cache_key(
        audio_sha256: str,
        *,
        owner_id: str = "local",
        model: str = "saaras:v4",
        language: str = "",
        mode: str = "transcribe",
        timestamp_granularity: str = "word",
    ) -> str:
        raw = json.dumps(
            {
                "audio_sha256": audio_sha256,
                "owner_id": owner_id,
                "model": model,
                "language": language or "",
                "mode": mode,
                "timestamp_granularity": timestamp_granularity,
            },
            sort_keys=True,
        )
        return hashlib.sha256(raw.encode("utf-8")).hexdigest()

    def get_stt_cache(self, cache_key: str, *, owner_id: str = "local") -> dict[str, Any] | None:
        row = self.db.query_one(
            "SELECT response_json FROM stt_cache WHERE cache_key = ? AND owner_id = ?",
            (cache_key, owner_id),
            owner_id=owner_id,
        )
        if not row:
            return None
        return self.db.loads_json(row["response_json"], None)

    def put_stt_cache(
        self,
        cache_key: str,
        audio_sha256: str,
        result: dict[str, Any],
        *,
        owner_id: str = "local",
        memory_id: str | None = None,
        model: str = "saaras:v4",
        language: str = "",
        mode: str = "transcribe",
        timestamp_granularity: str = "word",
    ) -> None:
        self.db.execute(
            """INSERT OR REPLACE INTO stt_cache
            (cache_key, owner_id, memory_id, audio_sha256, model, language, mode, timestamp_granularity, response_json, created_at)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
            (
                cache_key, owner_id, memory_id, audio_sha256, model,
                language or "", mode, timestamp_granularity,
                json.dumps(result, ensure_ascii=False), now_ms(),
            ),
            owner_id=owner_id,
        )

    def prune_stale_cache(self, max_age_hours: int = 24) -> int:
        """Delete abandoned unattached STT cache entries older than max_age_hours."""
        cutoff = now_ms() - (max(1, max_age_hours) * 3600 * 1000)
        cur = self.db.execute(
            "DELETE FROM stt_cache WHERE memory_id IS NULL AND created_at < ?",
            (cutoff,),
        )
        return cur.rowcount or 0

    def _settle_budget(
        self,
        res_id: str,
        status: str,
        latency_ms: int,
        final_inr: float | None = None,
        *,
        owner_id: str = "local",
    ) -> None:
        if self._is_postgres:
            self.db.query_one(
                "SELECT public.bolpotli_settle_budget(?, ?, ?, ?, ?)",
                (res_id, owner_id, status, int(latency_ms), None if final_inr is None else float(final_inr)),
                owner_id=owner_id,
            )
            return
        if final_inr is None:
            self.db.execute(
                "UPDATE usage_ledger SET status=?, latency_ms=? WHERE id=?",
                (status, latency_ms, res_id),
            )
        else:
            self.db.execute(
                "UPDATE usage_ledger SET status=?, latency_ms=?, estimated_inr=? WHERE id=?",
                (status, latency_ms, final_inr, res_id),
            )

    def _check_budget(self, estimated_inr: float) -> None:
        budget = get_daily_budget_inr()
        spent = self.daily_spend_inr()
        if budget > 0 and (spent + estimated_inr) > budget:
            raise ServiceError(
                429,
                "budget_exceeded",
                f"Daily estimated spending limit (₹{budget:.2f}) reached. Current est. spend: ₹{spent:.2f}.",
            )

    def _acquire_inflight(self, memory_id: str, operation: str) -> None:
        key = (memory_id, operation)
        with self._inflight_lock:
            if key in self._inflight:
                raise ServiceError(429, "request_in_flight", "This operation is already running. Please wait.")
            self._inflight.add(key)

    def _release_inflight(self, memory_id: str, operation: str) -> None:
        key = (memory_id, operation)
        with self._inflight_lock:
            self._inflight.discard(key)

    # ---------- Seed labelled fictional samples (SQLite only; static read-only in PostgreSQL) ----------
    @staticmethod
    def _static_sample_dict(s: dict[str, Any]) -> dict[str, Any]:
        draft = deterministic_organise(
            {"id": s["id"], "title": s["title"], "language": s["language"], "revision": 1, "asset_id": None},
            s["words"], s["phrases"], s["kind"],
        )
        return {
            "id": s["id"],
            "title": s["title"],
            "speaker_label": s["speaker_label"],
            "kind": s["kind"],
            "language": s["language"],
            "original_language": s["language"],
            "selected_language": "",
            "detected_language": "",
            "translation_target_language": "",
            "is_sample": True,
            "date_precision": s["date_precision"],
            "approx_date": s["approx_date"],
            "revision": 1,
            "notes": s["notes"],
            "created_at": 0,
            "updated_at": 0,
            "asset": None,
            "transcript": {
                "id": f"tr_{s['id']}",
                "revision": 1,
                "source": "sample",
                "language": s["language"],
                "text": s["transcript"],
                "words": s["words"],
                "phrases": s["phrases"],
                "created_at": 0,
            },
            "derivative": {
                "id": f"drv_{s['id']}",
                "kind": s["kind"],
                "model": "saved-sample-v1",
                "source_revision": 1,
                "data": draft,
                "stale": False,
                "approved": True,
                "created_at": 0,
            },
            "followups": [],
            "translations": [],
        }

    def ensure_samples(self) -> None:
        # In PostgreSQL cloud mode, owner_id is a verified UUID referencing auth.users.
        # Never insert fictional demo samples with hardcoded owner_id='local'.
        if self._is_postgres:
            return
        for s in sample_records():
            existing = self.db.query_one("SELECT id FROM memories WHERE id = ?", (s["id"],))
            if existing:
                continue
            ts = now_ms()
            self.db.execute(
                """INSERT INTO memories
                (id, owner_id, title, speaker_label, kind, language, is_sample, date_precision,
                 approx_date, revision, notes, created_at, updated_at)
                VALUES (?, 'local', ?, ?, ?, ?, TRUE, ?, ?, 1, ?, ?, ?)""",
                (
                    s["id"], s["title"], s["speaker_label"], s["kind"], s["language"],
                    s["date_precision"], s["approx_date"], s["notes"], ts, ts,
                ),
            )
            self.db.execute(
                """INSERT INTO transcripts
                (id, memory_id, asset_id, revision, source, language, text, words_json, phrases_json, created_at)
                VALUES (?, ?, NULL, 1, 'sample', ?, ?, ?, ?, ?)""",
                (
                    _new_id("tr"), s["id"], s["language"], s["transcript"],
                    json.dumps(s["words"], ensure_ascii=False),
                    json.dumps(s["phrases"], ensure_ascii=False),
                    ts,
                ),
            )
            draft = deterministic_organise(
                {"id": s["id"], "title": s["title"], "language": s["language"], "revision": 1, "asset_id": None},
                s["words"], s["phrases"], s["kind"],
            )
            self.db.execute(
                """INSERT INTO derivatives
                (id, memory_id, kind, model, source_revision, payload_json, stale, approved, created_at)
                VALUES (?, ?, ?, 'saved-sample-v1', 1, ?, FALSE, TRUE, ?)""",
                (_new_id("drv"), s["id"], s["kind"], json.dumps(draft, ensure_ascii=False), ts),
            )

    def _audit(self, action: str, result: str, memory_id: str | None = None, actor_id: str = "local") -> None:
        self.db.execute(
            "INSERT INTO audit_events (id, actor_id, memory_id, action, result, created_at) VALUES (?, ?, ?, ?, ?, ?)",
            (_new_id("aud"), actor_id, memory_id, action, result, now_ms()),
            owner_id=actor_id if actor_id != "local" else None,
        )

    def _record_usage(self, operation: str, product: str, status: str, latency_ms: int, estimated_inr: float, memory_id: str | None = None) -> None:
        self.db.execute(
            """INSERT INTO usage_ledger
            (id, memory_id, operation, product, status, latency_ms, estimated_inr, created_at)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?)""",
            (_new_id("use"), memory_id, operation, product, status, latency_ms, estimated_inr, now_ms()),
        )

    # ---------- Memory CRUD ----------
    def list_memories(
        self,
        owner_id: str = "local",
        include_samples: bool = True,
        kind: str | None = None,
        sort: str = "updated_desc",
    ) -> list[dict[str, Any]]:
        sql = """SELECT
                m.id, m.title, m.speaker_label, m.kind, m.language, m.is_sample,
                m.date_precision, m.approx_date, m.revision, m.updated_at, m.created_at,
                (SELECT a.id FROM assets a WHERE a.memory_id = m.id ORDER BY a.created_at DESC LIMIT 1) AS asset_id,
                (SELECT a.byte_size FROM assets a WHERE a.memory_id = m.id ORDER BY a.created_at DESC LIMIT 1) AS byte_size,
                (SELECT a.duration_ms FROM assets a WHERE a.memory_id = m.id ORDER BY a.created_at DESC LIMIT 1) AS duration_ms,
                (SELECT SUBSTR(t.text, 1, 140) FROM transcripts t WHERE t.memory_id = m.id ORDER BY t.revision DESC LIMIT 1) AS tr_text,
                (SELECT t.source FROM transcripts t WHERE t.memory_id = m.id ORDER BY t.revision DESC LIMIT 1) AS tr_source,
                (SELECT COUNT(*) FROM followups f WHERE f.memory_id = m.id AND f.status = 'answered') AS answer_count
            FROM memories m
            WHERE m.owner_id = ? AND m.deleted_at IS NULL
              AND NOT EXISTS (
                  SELECT 1 FROM followups f_ans
                  JOIN memories m_par ON f_ans.memory_id = m_par.id
                  WHERE f_ans.answer_memory_id = m.id
                    AND m_par.deleted_at IS NULL
              )"""
        params: list[Any] = [owner_id]
        if not include_samples:
            sql += " AND m.is_sample = FALSE"
        if kind and kind in ALLOWED_KINDS:
            sql += " AND m.kind = ?"
            params.append(kind)
        sql += " ORDER BY m.is_sample ASC, m.updated_at DESC"
        rows = self.db.query_all(sql, tuple(params), owner_id=owner_id)
        out = []
        for r in rows:
            tr_text = r.get("tr_text") or ""
            out.append({
                "id": r["id"],
                "title": r["title"],
                "speaker_label": r["speaker_label"],
                "kind": r["kind"],
                "language": r["language"],
                "is_sample": bool(r["is_sample"]),
                "date_precision": r["date_precision"],
                "approx_date": r["approx_date"],
                "revision": r["revision"],
                "has_audio": r.get("asset_id") is not None,
                "asset_id": r.get("asset_id"),
                "byte_size": int(r.get("byte_size") or 0),
                "duration_ms": r.get("duration_ms"),
                "answer_count": int(r.get("answer_count") or 0),
                "transcript_preview": tr_text[:140],
                "transcript_source": r.get("tr_source"),
                "updated_at": r["updated_at"],
                "created_at": r["created_at"],
            })
        if sort == "size_desc":
            out.sort(key=lambda m: (m["is_sample"], -m["byte_size"], -m["updated_at"]))
        if self._is_postgres and include_samples:
            for s in sample_records():
                if kind and kind in ALLOWED_KINDS and s["kind"] != kind:
                    continue
                out.append({
                    "id": s["id"],
                    "title": s["title"],
                    "speaker_label": s["speaker_label"],
                    "kind": s["kind"],
                    "language": s["language"],
                    "is_sample": True,
                    "date_precision": s["date_precision"],
                    "approx_date": s["approx_date"],
                    "revision": 1,
                    "has_audio": False,
                    "asset_id": None,
                    "byte_size": 0,
                    "duration_ms": None,
                    "transcript_preview": s["transcript"][:140],
                    "transcript_source": "sample",
                    "updated_at": 0,
                    "created_at": 0,
                })
        return out

    def create_memory(
        self,
        *,
        owner_id: str = "local",
        title: str = "Untitled memory",
        speaker_label: str = "Unnamed speaker",
        kind: str = "plain",
        language: str = "",
        selected_language: str = "",
        detected_language: str = "",
        notes: str = "",
        transcript_text: str = "",
        raw_words: list[dict[str, Any]] | None = None,
        transcript_source: str = "manual",
        approx_date: str | None = None,
    ) -> dict[str, Any]:
        kind = kind if kind in ALLOWED_KINDS else "plain"
        mid = _new_id("mem")
        ts = now_ms()
        title = (title or "Untitled memory").strip()[:160]
        speaker_label = (speaker_label or "Unnamed speaker").strip()[:80]
        notes = (notes or "").strip()[:4000]
        precision = "approx" if approx_date else "undated"
        orig_lang = detected_language or language or selected_language

        tr_obj: dict[str, Any] | None = None
        revisions_list: list[dict[str, Any]] = []
        with self.db.session(owner_id=owner_id):
            self.db.execute(
                """INSERT INTO memories
                (id, owner_id, title, speaker_label, kind, language, original_language, selected_language,
                 detected_language, is_sample, date_precision, approx_date, revision, notes, created_at, updated_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, FALSE, ?, ?, 1, ?, ?, ?)""",
                (mid, owner_id, title, speaker_label, kind, language, orig_lang, selected_language, detected_language, precision, approx_date, notes, ts, ts),
                owner_id=owner_id,
            )
            if transcript_text.strip():
                tr_id = _new_id("tr")
                norm_text = normalize_text(transcript_text)
                words = ingest_words(raw_words, transcript_text)
                phrases = build_phrases(words)
                if self._is_postgres:
                    self.db.execute(
                        """INSERT INTO transcripts
                        (id, memory_id, owner_id, asset_id, revision, source, language, original_language, selected_language,
                         detected_language, text, words_json, phrases_json, created_at)
                        VALUES (?, ?, ?, NULL, 1, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                        (
                            tr_id, mid, owner_id, transcript_source, language, orig_lang, selected_language, detected_language,
                            norm_text,
                            json.dumps(words, ensure_ascii=False),
                            json.dumps(phrases, ensure_ascii=False),
                            ts,
                        ),
                        owner_id=owner_id,
                    )
                else:
                    self.db.execute(
                        """INSERT INTO transcripts
                        (id, memory_id, asset_id, revision, source, language, original_language, selected_language,
                         detected_language, text, words_json, phrases_json, created_at)
                        VALUES (?, ?, NULL, 1, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                        (
                            tr_id, mid, transcript_source, language, orig_lang, selected_language, detected_language,
                            norm_text,
                            json.dumps(words, ensure_ascii=False),
                            json.dumps(phrases, ensure_ascii=False),
                            ts,
                        ),
                        owner_id=owner_id,
                    )
                tr_obj = {
                    "id": tr_id,
                    "revision": 1,
                    "source": transcript_source,
                    "language": language,
                    "text": norm_text,
                    "words": words,
                    "phrases": phrases,
                    "created_at": ts,
                }
                revisions_list = [{"revision": 1, "source": transcript_source, "created_at": ts}]
            self._audit("create_memory", "ok", mid, owner_id)
        # Return the inserted record directly instead of reloading via 8-query get_memory()
        return {
            "id": mid,
            "title": title,
            "speaker_label": speaker_label,
            "kind": kind,
            "language": language,
            "original_language": orig_lang,
            "selected_language": selected_language,
            "detected_language": detected_language,
            "translation_target_language": "",
            "is_sample": False,
            "date_precision": precision,
            "approx_date": approx_date,
            "revision": 1,
            "notes": notes,
            "created_at": ts,
            "updated_at": ts,
            "asset": None,
            "transcript": tr_obj,
            "derivative": None,
            "followups": [],
            "translations": [],
            "grants": [],
            "revisions": revisions_list,
        }

    def _get_latest_transcript(self, memory_id: str, owner_id: str) -> dict[str, Any] | None:
        return self.db.query_one(
            "SELECT * FROM transcripts WHERE memory_id = ? ORDER BY revision DESC LIMIT 1",
            (memory_id,),
            owner_id=owner_id,
        )

    def _require_memory(self, memory_id: str, owner_id: str = "local") -> dict[str, Any]:
        row = self.db.query_one(
            "SELECT * FROM memories WHERE id = ? AND owner_id = ? AND deleted_at IS NULL",
            (memory_id, owner_id),
            owner_id=owner_id,
        )
        if not row:
            raise ServiceError(404, "not_found", "Memory not found or unavailable.")
        return row

    def get_memory(self, memory_id: str, owner_id: str = "local", *, include_private_controls: bool = True) -> dict[str, Any]:
        if self._is_postgres:
            for s in sample_records():
                if s["id"] == memory_id:
                    return self._static_sample_dict(s)
        if self._is_postgres:
            # Single-round-trip batched fetch for high-latency cross-region PostgreSQL connections
            with self.db.session(owner_id=owner_id):
                bundle = self.db.query_one(
                    """SELECT
                        m.id, m.title, m.speaker_label, m.kind, m.language,
                        m.original_language, m.selected_language, m.detected_language,
                        m.translation_target_language, m.is_sample, m.date_precision,
                        m.approx_date, m.revision, m.notes, m.created_at, m.updated_at,
                        (SELECT row_to_json(a_sub) FROM (
                            SELECT id, role, mime_type, byte_size, duration_ms, checksum, state, created_at
                            FROM assets WHERE memory_id = m.id ORDER BY created_at DESC LIMIT 1
                        ) a_sub) AS asset_json,
                        (SELECT row_to_json(t_sub) FROM (
                            SELECT id, asset_id, revision, source, language, text, words_json, phrases_json, created_at
                            FROM transcripts WHERE memory_id = m.id ORDER BY revision DESC LIMIT 1
                        ) t_sub) AS tr_json,
                        (SELECT row_to_json(d_sub) FROM (
                            SELECT id, kind, model, source_revision, payload_json, stale, approved, created_at
                            FROM derivatives WHERE memory_id = m.id ORDER BY created_at DESC LIMIT 1
                        ) d_sub) AS drv_json,
                        COALESCE((SELECT json_agg(f_sub ORDER BY f_sub.created_at DESC) FROM (
                            SELECT f.id, f.field_name, f.question_text, f.language, f.status,
                                   f.answer_memory_id, f.answer_text, f.created_at, f.updated_at,
                                   (SELECT a.id FROM assets a WHERE a.memory_id = f.answer_memory_id ORDER BY a.created_at DESC LIMIT 1) AS answer_asset_id,
                                   (SELECT a.duration_ms FROM assets a WHERE a.memory_id = f.answer_memory_id ORDER BY a.created_at DESC LIMIT 1) AS answer_duration_ms,
                                   (SELECT am.speaker_label FROM memories am WHERE am.id = f.answer_memory_id AND am.deleted_at IS NULL) AS answer_speaker_label
                            FROM followups f WHERE f.memory_id = m.id
                        ) f_sub), '[]'::json) AS followups_json,
                        COALESCE((SELECT json_agg(tr_sub ORDER BY tr_sub.created_at DESC) FROM (
                            SELECT id, transcript_revision, source_language, target_language, model,
                                   translation_version, translated_text, segments_json, stale, created_at
                            FROM translations WHERE memory_id = m.id AND owner_id = ?
                        ) tr_sub), '[]'::json) AS translations_json,
                        COALESCE((SELECT json_agg(g_sub ORDER BY g_sub.created_at DESC) FROM (
                            SELECT id, recipient_label, role, expires_at, revoked_at, created_at
                            FROM grants WHERE memory_id = m.id
                        ) g_sub), '[]'::json) AS grants_json,
                        COALESCE((SELECT json_agg(r_sub ORDER BY r_sub.revision DESC) FROM (
                            SELECT revision, source, created_at
                            FROM transcripts WHERE memory_id = m.id
                        ) r_sub), '[]'::json) AS revisions_json
                    FROM memories m
                    WHERE m.id = ? AND m.owner_id = ? AND m.deleted_at IS NULL""",
                    (owner_id, memory_id, owner_id),
                    owner_id=owner_id,
                )
            if not bundle:
                raise ServiceError(404, "not_found", "Memory not found or unavailable.")
            row = bundle
            asset = self.db.loads_json(bundle.get("asset_json"), None)
            tr = self.db.loads_json(bundle.get("tr_json"), None)
            drv = self.db.loads_json(bundle.get("drv_json"), None)
            followups = self.db.loads_json(bundle.get("followups_json"), []) or []
            translations = self.db.loads_json(bundle.get("translations_json"), []) or []
            grants = (self.db.loads_json(bundle.get("grants_json"), []) or []) if include_private_controls else []
            revisions = (self.db.loads_json(bundle.get("revisions_json"), []) or []) if include_private_controls else []
        else:
            with self.db.session(owner_id=owner_id):
                row = self._require_memory(memory_id, owner_id)
                asset = self.db.query_one(
                    "SELECT id, role, mime_type, byte_size, duration_ms, checksum, state, created_at FROM assets WHERE memory_id = ? ORDER BY created_at DESC LIMIT 1",
                    (memory_id,),
                    owner_id=owner_id,
                )
                tr = self.db.query_one(
                    "SELECT id, asset_id, revision, source, language, text, words_json, phrases_json, created_at FROM transcripts WHERE memory_id = ? ORDER BY revision DESC LIMIT 1",
                    (memory_id,),
                    owner_id=owner_id,
                )
                drv = self.db.query_one(
                    "SELECT id, kind, model, source_revision, payload_json, stale, approved, created_at FROM derivatives WHERE memory_id = ? ORDER BY created_at DESC, rowid DESC LIMIT 1",
                    (memory_id,),
                    owner_id=owner_id,
                )
                followups = self.db.query_all(
                    """SELECT f.id, f.field_name, f.question_text, f.language, f.status,
                              f.answer_memory_id, f.answer_text, f.created_at, f.updated_at,
                              (SELECT a.id FROM assets a WHERE a.memory_id = f.answer_memory_id ORDER BY a.created_at DESC LIMIT 1) AS answer_asset_id,
                              (SELECT a.duration_ms FROM assets a WHERE a.memory_id = f.answer_memory_id ORDER BY a.created_at DESC LIMIT 1) AS answer_duration_ms,
                              (SELECT am.speaker_label FROM memories am WHERE am.id = f.answer_memory_id AND am.deleted_at IS NULL) AS answer_speaker_label
                    FROM followups f WHERE f.memory_id = ? ORDER BY f.created_at DESC""",
                    (memory_id,),
                    owner_id=owner_id,
                )
                translations = self.db.query_all(
                    "SELECT id, transcript_revision, source_language, target_language, model, translation_version, translated_text, segments_json, stale, created_at FROM translations WHERE memory_id = ? AND owner_id = ? ORDER BY created_at DESC",
                    (memory_id, owner_id),
                    owner_id=owner_id,
                )
                grants = []
                revisions = []
                if include_private_controls:
                    grants = self.db.query_all(
                        "SELECT id, recipient_label, role, expires_at, revoked_at, created_at FROM grants WHERE memory_id = ? ORDER BY created_at DESC",
                        (memory_id,),
                        owner_id=owner_id,
                    )
                    revisions = self.db.query_all(
                        "SELECT revision, source, created_at FROM transcripts WHERE memory_id = ? ORDER BY revision DESC",
                        (memory_id,),
                        owner_id=owner_id,
                    )
        result: dict[str, Any] = {
            "id": row["id"],
            "title": row["title"],
            "speaker_label": row["speaker_label"],
            "kind": row["kind"],
            "language": row["language"],
            "original_language": row.get("original_language") or row["language"],
            "selected_language": row.get("selected_language") or "",
            "detected_language": row.get("detected_language") or "",
            "translation_target_language": row.get("translation_target_language") or "",
            "is_sample": bool(row["is_sample"]),
            "date_precision": row["date_precision"],
            "approx_date": row["approx_date"],
            "revision": row["revision"],
            "notes": row["notes"],
            "created_at": row["created_at"],
            "updated_at": row["updated_at"],
            "asset": asset,
            "transcript": {
                "id": tr["id"],
                "revision": tr["revision"],
                "source": tr["source"],
                "language": tr["language"],
                "text": tr["text"],
                "words": self.db.loads_json(tr["words_json"], []),
                "phrases": self.db.loads_json(tr["phrases_json"], []),
                "created_at": tr["created_at"],
            } if tr else None,
            "derivative": {
                "id": drv["id"],
                "kind": drv["kind"],
                "model": drv["model"],
                "source_revision": drv["source_revision"],
                "stale": bool(drv["stale"]),
                "approved": bool(drv["approved"]),
                "data": self.db.loads_json(drv["payload_json"], {}),
            } if drv else None,
            "followups": followups,
            "translations": [
                {
                    "id": t["id"],
                    "transcript_revision": t["transcript_revision"],
                    "source_language": t["source_language"],
                    "target_language": t["target_language"],
                    "model": t["model"],
                    "translation_version": t["translation_version"],
                    "translated_text": t["translated_text"],
                    "segments": self.db.loads_json(t["segments_json"], []),
                    "stale": bool(t["stale"]),
                    "created_at": t["created_at"],
                }
                for t in translations
            ],
        }
        if include_private_controls:
            result["grants"] = grants
            result["revisions"] = revisions
        return result

    def update_memory_metadata(
        self,
        memory_id: str,
        *,
        owner_id: str = "local",
        expected_revision: int | None = None,
        title: str | None = None,
        speaker_label: str | None = None,
        kind: str | None = None,
        language: str | None = None,
        notes: str | None = None,
    ) -> dict[str, Any]:
        row = self._require_memory(memory_id, owner_id)
        if expected_revision is not None and row["revision"] != expected_revision:
            raise ServiceError(409, "revision_conflict", "This memory was updated elsewhere. Reload before saving.")
        new_rev = row["revision"] + 1
        ts = now_ms()
        self.db.execute(
            """UPDATE memories SET title=?, speaker_label=?, kind=?, language=?, notes=?, revision=?, updated_at=?
            WHERE id=? AND owner_id=?""",
            (
                (title.strip()[:160] if title is not None else row["title"]),
                (speaker_label.strip()[:80] if speaker_label is not None else row["speaker_label"]),
                (kind if kind in ALLOWED_KINDS else row["kind"]),
                (language.strip()[:16] if language is not None else row["language"]),
                (notes.strip()[:4000] if notes is not None else row["notes"]),
                new_rev, ts, memory_id, owner_id,
            ),
            owner_id=owner_id,
        )
        return self.get_memory(memory_id, owner_id=owner_id)

    # ---------- Immutable audio asset ----------
    def attach_audio(
        self,
        memory_id: str,
        data: bytes,
        mime_type: str,
        *,
        owner_id: str = "local",
        duration_ms: int | None = None,
    ) -> dict[str, Any]:
        clean_mime = (mime_type or "").split(";")[0].strip().lower()
        if clean_mime not in ALLOWED_MIME:
            raise ServiceError(415, "unsupported_media", "Use WAV, MP3, WebM, Ogg, AAC, or M4A audio.")
        if not data or len(data) > MAX_AUDIO_BYTES:
            raise ServiceError(413, "payload_too_large", "Audio file must be between 1 byte and 6 MiB.")
        with self.db.session(owner_id=owner_id):
            self._require_memory(memory_id, owner_id)
            used_row = self.db.query_one(
                """SELECT COALESCE(SUM(a.byte_size), 0) AS total
                FROM assets a JOIN memories m ON a.memory_id = m.id
                WHERE m.owner_id = ? AND m.deleted_at IS NULL""",
                (owner_id,),
                owner_id=owner_id,
            )
        quota_bytes = get_max_storage_bytes_per_user()
        if quota_bytes > 0 and (int((used_row or {}).get("total") or 0) + len(data)) > quota_bytes:
            raise ServiceError(
                413,
                "storage_quota_exceeded",
                f"Storage quota ({quota_bytes // (1024 * 1024)} MiB) reached. Delete or export older recordings first.",
            )
        asset_id = _new_id("ast")
        ext = ALLOWED_MIME[clean_mime]
        object_key = f"{owner_id}/{asset_id}.{ext}" if self._is_postgres else f"{asset_id}.{ext}"
        # Upload OUTSIDE any open DB transaction so pooled connections are never held during HTTP I/O
        checksum, byte_size = self.blobs.put(object_key, data, mime_type=clean_mime)
        # Skip redundant full download-after-upload on remote object storage (HTTP 200 already confirmed write)
        if getattr(self.blobs, "backend_name", "local") == "local":
            if not self.blobs.verify(object_key, checksum):
                raise ServiceError(500, "integrity_failed", "Saved audio failed checksum verification.")
        ts = now_ms()
        with self.db.session(owner_id=owner_id):
            if self._is_postgres:
                self.db.execute(
                    """INSERT INTO assets
                    (id, memory_id, owner_id, role, object_key, mime_type, byte_size, duration_ms, checksum, state, created_at)
                    VALUES (?, ?, ?, 'original', ?, ?, ?, ?, ?, 'verified', ?)""",
                    (asset_id, memory_id, owner_id, object_key, clean_mime, byte_size, duration_ms, checksum, ts),
                    owner_id=owner_id,
                )
            else:
                self.db.execute(
                    """INSERT INTO assets
                    (id, memory_id, role, object_key, mime_type, byte_size, duration_ms, checksum, state, created_at)
                    VALUES (?, ?, 'original', ?, ?, ?, ?, ?, 'verified', ?)""",
                    (asset_id, memory_id, object_key, clean_mime, byte_size, duration_ms, checksum, ts),
                    owner_id=owner_id,
                )
            self.db.execute("UPDATE memories SET updated_at=? WHERE id=?", (ts, memory_id), owner_id=owner_id)
            self._audit("attach_audio", "ok", memory_id, owner_id)
        return {
            "id": asset_id,
            "memory_id": memory_id,
            "mime_type": clean_mime,
            "byte_size": byte_size,
            "checksum": checksum,
            "state": "verified",
        }

    def read_asset_bytes(self, asset_id: str, owner_id: str = "local") -> tuple[bytes, str]:
        row = self.db.query_one(
            """SELECT a.object_key, a.mime_type, m.deleted_at, m.owner_id
            FROM assets a JOIN memories m ON a.memory_id = m.id WHERE a.id = ?""",
            (asset_id,),
            owner_id=owner_id,
        )
        if not row or row["deleted_at"] is not None or str(row["owner_id"]) != str(owner_id):
            raise ServiceError(404, "not_found", "Audio asset not found.")
        return self.blobs.get(row["object_key"]), row["mime_type"]

    # ---------- Consent & transcription ----------
    def record_consent(self, memory_id: str, operation: str, granted: bool, owner_id: str = "local") -> None:
        self._require_memory(memory_id, owner_id)
        self.db.execute(
            """INSERT INTO consent_events (id, memory_id, actor_id, operation, granted, created_at)
            VALUES (?, ?, ?, ?, ?, ?)""",
            (_new_id("cns"), memory_id, owner_id, operation, bool(granted), now_ms()),
        )

    def transcribe_memory(
        self,
        memory_id: str,
        *,
        owner_id: str = "local",
        consent_granted: bool = False,
        language_code: str = "",
    ) -> dict[str, Any]:
        if not consent_granted:
            raise ServiceError(403, "consent_required", "Confirm permission before sending audio for transcription.")
        row = self._require_memory(memory_id, owner_id)
        asset = self.db.query_one(
            "SELECT * FROM assets WHERE memory_id = ? ORDER BY created_at DESC LIMIT 1",
            (memory_id,),
            owner_id=owner_id,
        )
        if not asset:
            raise ServiceError(400, "no_audio", "Attach or record an audio clip first.")
        self.record_consent(memory_id, "transcribe_saaras", True, owner_id)
        lang_eff = language_code or row["language"]
        data = self.blobs.get(asset["object_key"])
        audio_sha = hashlib.sha256(data).hexdigest()
        cache_key = self.make_stt_cache_key(audio_sha, owner_id=owner_id, model="saaras:v4", language=lang_eff)
        cached_stt = self.get_stt_cache(cache_key, owner_id=owner_id)
        if cached_stt is not None:
            res = cached_stt
            res_id = ""
        else:
            est_cost = estimate_stt_inr(asset.get("duration_ms"), conservative=True)
            self._acquire_inflight(memory_id, "transcribe")
            res_id = ""
            try:
                res_id = self._reserve_budget("transcribe", "saaras:v4", est_cost, memory_id)
                res = self.sarvam.transcribe_saaras(data, asset["mime_type"], lang_eff)
                self.put_stt_cache(cache_key, audio_sha, res, owner_id=owner_id, memory_id=memory_id, model="saaras:v4", language=lang_eff)
            except ProviderError as e:
                if res_id:
                    # Timeouts / 5xx after submission leave cost uncertain instead of assuming zero
                    is_uncertain = (e.status_code >= 500 or "timeout" in e.message.lower() or "unavailable" in e.message.lower())
                    if is_uncertain:
                        self._settle_budget(res_id, "uncertain", 0, None)
                    else:
                        self._settle_budget(res_id, f"error_{e.status_code}", 0, 0.0)
                raise ServiceError(502 if e.status_code >= 400 else e.status_code, "provider_error", e.message) from e
            except ServiceError:
                raise
            except Exception as e:
                if res_id:
                    self._settle_budget(res_id, "uncertain", 0, None)
                raise ServiceError(502, "provider_error", "Transcription failed. Original preserved.") from e
            finally:
                self._release_inflight(memory_id, "transcribe")

        new_rev = row["revision"] + 1
        ts = now_ms()
        self.db.execute(
            """INSERT INTO transcripts
            (id, memory_id, asset_id, revision, source, language, text, words_json, phrases_json, created_at)
            VALUES (?, ?, ?, ?, 'saaras:v4', ?, ?, ?, ?, ?)""",
            (
                _new_id("tr"), memory_id, asset["id"], new_rev, res["language"],
                res["transcript"],
                json.dumps(res["words"], ensure_ascii=False),
                json.dumps(res["phrases"], ensure_ascii=False),
                ts,
            ),
        )
        self.db.execute("UPDATE derivatives SET stale=TRUE WHERE memory_id=?", (memory_id,))
        self.db.execute("DELETE FROM ai_cache WHERE memory_id=?", (memory_id,))
        self.db.execute(
            "UPDATE memories SET revision=?, language=COALESCE(NULLIF(?, ''), language), updated_at=? WHERE id=?",
            (new_rev, res["language"], ts, memory_id),
        )
        if res_id:
            self._settle_budget(res_id, "ok", res.get("latency_ms", 0), estimate_stt_inr(asset.get("duration_ms"), conservative=False))
        self._audit("transcribe", "ok", memory_id, owner_id)
        return self.get_memory(memory_id, owner_id=owner_id)

    # ---------- Transcript edit (immutable raw revision + optimistic lock) ----------
    def edit_transcript(
        self,
        memory_id: str,
        new_text: str,
        *,
        expected_revision: int,
        owner_id: str = "local",
    ) -> dict[str, Any]:
        row = self._require_memory(memory_id, owner_id)
        if row["revision"] != expected_revision:
            raise ServiceError(409, "revision_conflict", "Transcript changed in another view. Reload before saving.")
        clean = normalize_text(new_text)
        if not clean:
            raise ServiceError(422, "empty_transcript", "Transcript cannot be empty.")
        prev = self.db.query_one(
            "SELECT * FROM transcripts WHERE memory_id = ? ORDER BY revision DESC LIMIT 1",
            (memory_id,),
        )
        new_rev = row["revision"] + 1
        ts = now_ms()
        # Safe word tokens for the edited revision (never falsify timestamps by text length)
        words = ingest_words(None, clean)
        phrases = build_phrases(words)
        asset_id = prev["asset_id"] if prev else None
        self.db.execute(
            """INSERT INTO transcripts
            (id, memory_id, asset_id, revision, source, language, text, words_json, phrases_json, created_at)
            VALUES (?, ?, ?, ?, 'owner_edit', ?, ?, ?, ?, ?)""",
            (
                _new_id("tr"), memory_id, asset_id, new_rev, row["language"],
                clean,
                json.dumps(words, ensure_ascii=False),
                json.dumps(phrases, ensure_ascii=False),
                ts,
            ),
        )
        self.db.execute("UPDATE derivatives SET stale=TRUE WHERE memory_id=?", (memory_id,))
        self.db.execute("UPDATE translations SET stale=TRUE WHERE memory_id=?", (memory_id,))
        self.db.execute("DELETE FROM ai_cache WHERE memory_id=?", (memory_id,))
        self.db.execute("UPDATE memories SET revision=?, updated_at=? WHERE id=?", (new_rev, ts, memory_id))
        self._audit("edit_transcript", "ok", memory_id, owner_id)
        return self.get_memory(memory_id, owner_id=owner_id)

    # ---------- Organise into recipe / skill / story via single-call AgentCoordinator ----------
    def organise_memory(
        self,
        memory_id: str,
        *,
        kind: str | None = None,
        use_live_llm: bool = False,
        owner_id: str = "local",
    ) -> dict[str, Any]:
        with self.db.session(owner_id=owner_id):
            row = self._require_memory(memory_id, owner_id)
            tr = self._get_latest_transcript(memory_id, owner_id)
            if not tr:
                raise ServiceError(400, "no_transcript", "Add or transcribe text before organising.")
            target_kind = kind if kind in ALLOWED_KINDS else row["kind"]
            words = self.db.loads_json(tr["words_json"], [])
            phrases = self.db.loads_json(tr["phrases_json"], [])
            asset_id = tr["asset_id"]
            existing_fus = self.db.query_all("SELECT * FROM followups WHERE memory_id = ?", (memory_id,), owner_id=owner_id)

            selected_llm = get_llm_model()
            requested_model = selected_llm if (use_live_llm and self.sarvam.configured and not row["is_sample"]) else "offline-deterministic-v1"
            cache_reasoning = "none" if requested_model == "sarvam-105b" else "disabled_by_model"
            cache_key = make_cache_key(
                "organise",
                tr["text"],
                requested_model,
                target_kind,
                row["revision"],
                reasoning_effort=cache_reasoning,
            )
            cached_row = self.db.query_one("SELECT response_json, model FROM ai_cache WHERE cache_key = ?", (cache_key,), owner_id=owner_id)
        cached_payload = self.db.loads_json(cached_row["response_json"], {}) if cached_row else None
        # Never reuse a poisoned empty cache entry for recipe/skill memories
        cache_usable = bool(
            cached_payload is not None
            and (target_kind not in ("recipe", "skill") or len(cached_payload.get("steps") or []) > 0)
        )
        if cache_usable and cached_row:
            payload = cached_payload
            model_used = cached_row["model"]
            payload["cached"] = True
        else:
            res_id = ""
            est_llm = 0.0
            if requested_model in ALLOWED_LLM_MODELS:
                est_llm = estimate_llm_inr(max(500, len(tr["text"]) * 2), 2048, conservative=True)
                res_id = self._reserve_budget("organise", requested_model, est_llm, memory_id, owner_id=owner_id)
            self._acquire_inflight(memory_id, "organise")
            try:
                coord = self.coordinator.coordinate_memory(
                    memory={
                        "id": memory_id,
                        "title": row["title"],
                        "language": row["language"],
                        "revision": row["revision"],
                        "asset_id": asset_id,
                        "is_sample": bool(row["is_sample"]),
                    },
                    words=words,
                    phrases=phrases,
                    transcript_text=tr["text"],
                    kind_hint=target_kind,
                    existing_followups=existing_fus,
                    use_live_llm=use_live_llm,
                )
            except Exception:
                if res_id:
                    self._settle_budget(res_id, "error_unexpected", 0, 0.0, owner_id=owner_id)
                raise
            finally:
                self._release_inflight(memory_id, "organise")
            payload = coord["derivative"]
            payload["decision"] = coord["decision"]
            payload["rejected_spans_count"] = len(coord["rejected_spans"])
            payload["cached"] = False
            model_used = coord["model_used"]
            p_diag = dict(payload.get("provider_diagnostics") or {})
            provider_http_ok = (p_diag.get("http_status") == 200)
            # Compute actual token-based estimate if provider returned token counts
            in_tok = p_diag.get("prompt_tokens")
            out_tok = p_diag.get("completion_tokens")
            actual_est_inr = 0.0
            if requested_model in ALLOWED_LLM_MODELS and (model_used in ALLOWED_LLM_MODELS or provider_http_ok):
                if isinstance(in_tok, int) and isinstance(out_tok, int):
                    actual_est_inr = estimate_llm_inr(in_tok, out_tok, conservative=False)
                else:
                    actual_est_inr = estimate_llm_inr(max(500, len(tr["text"]) * 2), 800, conservative=False)

            # Attach sanitized observability diagnostics (no API keys, transcripts, or raw audio)
            diag = dict(payload.get("diagnostics") or {})
            for k in (
                "http_status", "num_choices", "finish_reason", "has_content", "content_chars",
                "prompt_tokens", "completion_tokens", "total_tokens", "reasoning_tokens",
                "request_id", "error_code", "returned_steps", "rejection_reasons",
            ):
                if k in p_diag and p_diag[k] is not None:
                    diag[k] = p_diag[k]
            diag.update({
                "requested_model": requested_model,
                "actual_model": model_used,
                "cache_status": "MISS",
                "latency_ms": coord["latency_ms"],
                "fallback_reason": coord.get("fallback_reason"),
                "validated_steps": len(payload.get("steps") or []),
                "rejected_steps": max(int(diag.get("rejected_steps") or 0), len(coord["rejected_spans"])),
                "estimated_inr": round(actual_est_inr, 4),
            })
            payload["diagnostics"] = diag
            if res_id:
                if model_used in ALLOWED_LLM_MODELS:
                    self._settle_budget(res_id, "ok", coord["latency_ms"], actual_est_inr, owner_id=owner_id)
                elif provider_http_ok:
                    # HTTP 200 succeeded but parsing/validation failed: preserve latency & estimated cost
                    self._settle_budget(res_id, "fallback_after_http_200", coord["latency_ms"], actual_est_inr, owner_id=owner_id)
                else:
                    fb_reason = (coord.get("fallback_reason") or "").lower()
                    if "unavailable" in fb_reason or "timeout" in fb_reason:
                        self._settle_budget(res_id, "uncertain", 0, None, owner_id=owner_id)
                    else:
                        self._settle_budget(res_id, "fallback_offline", 0, 0.0, owner_id=owner_id)
            # NEVER cache fallback results as successful live responses
            should_cache = (
                model_used == requested_model
                and not coord.get("fallback_reason")
                and (target_kind not in ("recipe", "skill") or len(payload.get("steps") or []) > 0)
            )
            if should_cache:
                if self._is_postgres:
                    self.db.execute(
                        "INSERT OR REPLACE INTO ai_cache (cache_key, owner_id, memory_id, operation, model, response_json, created_at) VALUES (?, ?, ?, 'organise', ?, ?, ?)",
                        (cache_key, owner_id, memory_id, model_used, json.dumps(payload, ensure_ascii=False), now_ms()),
                        owner_id=owner_id,
                    )
                else:
                    self.db.execute(
                        "INSERT OR REPLACE INTO ai_cache (cache_key, memory_id, operation, model, response_json, created_at) VALUES (?, ?, 'organise', ?, ?, ?)",
                        (cache_key, memory_id, model_used, json.dumps(payload, ensure_ascii=False), now_ms()),
                        owner_id=owner_id,
                    )

        ts = now_ms()
        self.db.execute("UPDATE derivatives SET stale=TRUE WHERE memory_id=?", (memory_id,), owner_id=owner_id)
        if self._is_postgres:
            self.db.execute(
                """INSERT INTO derivatives
                (id, memory_id, owner_id, kind, model, source_revision, payload_json, stale, approved, created_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, FALSE, FALSE, ?)""",
                (_new_id("drv"), memory_id, owner_id, target_kind, model_used, row["revision"], json.dumps(payload, ensure_ascii=False), ts),
                owner_id=owner_id,
            )
        else:
            self.db.execute(
                """INSERT INTO derivatives
                (id, memory_id, kind, model, source_revision, payload_json, stale, approved, created_at)
                VALUES (?, ?, ?, ?, ?, ?, FALSE, FALSE, ?)""",
                (_new_id("drv"), memory_id, target_kind, model_used, row["revision"], json.dumps(payload, ensure_ascii=False), ts),
                owner_id=owner_id,
            )
        self.db.execute("UPDATE memories SET kind=?, updated_at=? WHERE id=?", (target_kind, ts, memory_id), owner_id=owner_id)
        self._audit("organise", "ok", memory_id, owner_id)
        return self.get_memory(memory_id, owner_id=owner_id)

    # ---------- Permission-scoped grounded search ----------
    def search(
        self,
        query: str,
        *,
        owner_id: str = "local",
        speaker_filter: str | None = None,
        include_samples: bool = True,
    ) -> dict[str, Any]:
        sql = "SELECT * FROM memories WHERE owner_id = ? AND deleted_at IS NULL"
        params: list[Any] = [owner_id]
        if not include_samples:
            sql += " AND is_sample = FALSE"
        mems = self.db.query_all(sql, tuple(params), owner_id=owner_id)
        records: list[dict[str, Any]] = []
        for m in mems:
            tr = self._get_latest_transcript(m["id"], owner_id)
            asset = self.db.query_one(
                "SELECT duration_ms FROM assets WHERE memory_id = ? ORDER BY created_at DESC LIMIT 1",
                (m["id"],),
                owner_id=owner_id,
            )
            records.append({
                "id": m["id"],
                "title": m["title"],
                "speaker_label": m["speaker_label"],
                "kind": m["kind"],
                "language": m["language"],
                "is_sample": bool(m["is_sample"]),
                "transcript": tr["text"] if tr else "",
                "phrases": self.db.loads_json(tr["phrases_json"], []) if tr else [],
                "duration_ms": asset["duration_ms"] if asset else None,
            })
        if self._is_postgres and include_samples:
            for s in sample_records():
                records.append({
                    "id": s["id"],
                    "title": s["title"],
                    "speaker_label": s["speaker_label"],
                    "kind": s["kind"],
                    "language": s["language"],
                    "is_sample": True,
                    "transcript": s["transcript"],
                    "phrases": s["phrases"],
                    "duration_ms": None,
                })
        return search_phrases(query, records, speaker_filter=speaker_filter)

    # ---------- Follow-ups (separate answers, never overwrite original) ----------
    def add_followup(
        self,
        memory_id: str,
        question_text: str,
        *,
        field_name: str = "",
        language: str = "en-IN",
        owner_id: str = "local",
    ) -> dict[str, Any]:
        self._require_memory(memory_id, owner_id)
        q = (question_text or "").strip()[:300]
        if not q:
            raise ServiceError(422, "empty_question", "Question text is required.")
        fid = _new_id("fu")
        ts = now_ms()
        if self._is_postgres:
            self.db.execute(
                """INSERT INTO followups
                (id, memory_id, owner_id, field_name, question_text, language, status, created_at, updated_at)
                VALUES (?, ?, ?, ?, ?, ?, 'open', ?, ?)""",
                (fid, memory_id, owner_id, field_name[:80], q, language, ts, ts),
                owner_id=owner_id,
            )
        else:
            self.db.execute(
                """INSERT INTO followups
                (id, memory_id, field_name, question_text, language, status, created_at, updated_at)
                VALUES (?, ?, ?, ?, ?, 'open', ?, ?)""",
                (fid, memory_id, field_name[:80], q, language, ts, ts),
                owner_id=owner_id,
            )
        return self.db.query_one(
            "SELECT id, memory_id, field_name, question_text, language, status, answer_memory_id, answer_text, created_at, updated_at FROM followups WHERE id = ?",
            (fid,),
            owner_id=owner_id,
        ) or {}

    def answer_followup(
        self,
        followup_id: str,
        answer_text: str,
        *,
        owner_id: str = "local",
        speaker_label: str = "Follow-up speaker",
        answer_memory_id: str | None = None,
    ) -> dict[str, Any]:
        with self.db.session(owner_id=owner_id):
            fu = self.db.query_one(
                """SELECT f.id, f.memory_id, f.field_name, f.question_text, f.language, f.status
                FROM followups f JOIN memories m ON f.memory_id = m.id
                WHERE f.id = ? AND m.owner_id = ? AND m.deleted_at IS NULL""",
                (followup_id, owner_id),
                owner_id=owner_id,
            )
            if not fu:
                raise ServiceError(404, "not_found", "Follow-up question not found.")
            ans = (answer_text or "").strip()[:2000]
            if not ans and not answer_memory_id:
                raise ServiceError(422, "empty_answer", "Answer text or recording is required.")
            linked_id = answer_memory_id
            if linked_id:
                self._require_memory(linked_id, owner_id)
            else:
                # Save as a SEPARATE linked answer memory so the original recording stays intact
                child = self.create_memory(
                    owner_id=owner_id,
                    title=f"Follow-up · {fu['field_name'] or 'Answer'}",
                    speaker_label=speaker_label,
                    kind="plain",
                    language=fu["language"],
                    transcript_text=ans,
                    transcript_source="followup_note",
                )
                linked_id = child["id"]
            self.db.execute(
                "UPDATE followups SET status='answered', answer_memory_id=?, answer_text=?, updated_at=? WHERE id=?",
                (linked_id, ans or "Voice clarification attached", now_ms(), followup_id),
                owner_id=owner_id,
            )
            return self.db.query_one(
                "SELECT id, memory_id, field_name, question_text, language, status, answer_memory_id, answer_text, created_at, updated_at FROM followups WHERE id = ?",
                (followup_id,),
                owner_id=owner_id,
            ) or {}

    def skip_followup(self, followup_id: str, *, owner_id: str = "local") -> dict[str, Any]:
        with self.db.session(owner_id=owner_id):
            fu = self.db.query_one(
                """SELECT f.id FROM followups f JOIN memories m ON f.memory_id = m.id
                WHERE f.id = ? AND m.owner_id = ? AND m.deleted_at IS NULL""",
                (followup_id, owner_id),
                owner_id=owner_id,
            )
            if not fu:
                raise ServiceError(404, "not_found", "Follow-up question not found.")
            self.db.execute(
                "UPDATE followups SET status='skipped', updated_at=? WHERE id=?",
                (now_ms(), followup_id),
                owner_id=owner_id,
            )
            return self.db.query_one(
                "SELECT id, memory_id, field_name, question_text, language, status, answer_memory_id, answer_text, created_at, updated_at FROM followups WHERE id = ?",
                (followup_id,),
                owner_id=owner_id,
            ) or {}

    def defer_followup(self, followup_id: str, *, owner_id: str = "local") -> dict[str, Any]:
        with self.db.session(owner_id=owner_id):
            fu = self.db.query_one(
                """SELECT f.id FROM followups f JOIN memories m ON f.memory_id = m.id
                WHERE f.id = ? AND m.owner_id = ? AND m.deleted_at IS NULL""",
                (followup_id, owner_id),
                owner_id=owner_id,
            )
            if not fu:
                raise ServiceError(404, "not_found", "Follow-up question not found.")
            self.db.execute(
                "UPDATE followups SET status='later', updated_at=? WHERE id=?",
                (now_ms(), followup_id),
                owner_id=owner_id,
            )
            return self.db.query_one(
                "SELECT id, memory_id, field_name, question_text, language, status, answer_memory_id, answer_text, created_at, updated_at FROM followups WHERE id = ?",
                (followup_id,),
                owner_id=owner_id,
            ) or {}

    # ---------- Persistent Batched Translation (Mayura / Sarvam Translate) ----------
    def translate_memory(
        self,
        memory_id: str,
        target_language: str,
        *,
        owner_id: str = "local",
        model: str = "sarvam-translate:v1",
        consent_granted: bool = False,
    ) -> dict[str, Any]:
        if not consent_granted:
            raise ServiceError(403, "consent_required", "Confirm permission before sending text for translation.")
        row = self._require_memory(memory_id, owner_id)
        cap = "translate_mayura" if model == "mayura:v1" else "translate_sarvam"
        if not is_supported_language(target_language, capability=cap):
            raise ServiceError(400, "unsupported_language", f"Translation to '{target_language}' is not supported by {model}.")
        tr = self._get_latest_transcript(memory_id, owner_id)
        if not tr or not (tr.get("text") or "").strip():
            raise ServiceError(400, "no_transcript", "No transcript available to translate.")
        src_lang = tr.get("language") or row.get("language") or "auto"
        phrases = self.db.loads_json(tr["phrases_json"], [])
        source_text = tr["text"].strip()
        # Use numbered newline batching in ONE call to avoid 1 call per step
        if phrases:
            batched = "\n".join(p.get("text", "").strip() for p in phrases if p.get("text", "").strip())
        else:
            batched = source_text
        src_hash = hashlib.sha256(batched.encode("utf-8")).hexdigest()

        existing = self.db.query_one(
            """SELECT * FROM translations
            WHERE memory_id=? AND owner_id=? AND transcript_revision=? AND target_language=?
              AND model=? AND source_text_hash=? AND stale=FALSE
            ORDER BY created_at DESC LIMIT 1""",
            (memory_id, owner_id, tr["revision"], target_language, model, src_hash),
            owner_id=owner_id,
        )
        if existing:
            return {
                "cached": True,
                "id": existing["id"],
                "memory_id": memory_id,
                "transcript_revision": existing["transcript_revision"],
                "source_language": existing["source_language"],
                "target_language": existing["target_language"],
                "model": existing["model"],
                "translated_text": existing["translated_text"],
                "segments": self.db.loads_json(existing["segments_json"], []),
                "stale": False,
                "diagnostics": {
                    "provider": "sarvam",
                    "requested_model": model,
                    "actual_model": model,
                    "operation": "translate",
                    "cache_status": "HIT",
                    "latency_ms": 0,
                    "estimated_inr": 0.0,
                },
            }

        if not self.sarvam.configured:
            raise ServiceError(503, "offline", "Translation requires a configured Sarvam API key.")

        est_cost = estimate_translate_inr(len(batched), conservative=True)
        self._acquire_inflight(memory_id, f"translate:{target_language}")
        res_id = ""
        try:
            res_id = self._reserve_budget("translate", model, est_cost, memory_id, owner_id=owner_id)
            translated_text, latency_ms, diag = self.sarvam.translate_text(
                batched, src_lang, target_language, model=model
            )
        except ProviderError as e:
            if res_id:
                if e.status_code >= 500 or "timeout" in e.message.lower():
                    self._settle_budget(res_id, "uncertain", 0, None, owner_id=owner_id)
                else:
                    self._settle_budget(res_id, f"error_{e.status_code}", 0, 0.0, owner_id=owner_id)
            raise ServiceError(502 if e.status_code >= 400 else e.status_code, e.code, e.message) from e
        finally:
            self._release_inflight(memory_id, f"translate:{target_language}")

        final_cost = estimate_translate_inr(len(batched), conservative=False)
        self._settle_budget(res_id, "ok", latency_ms, final_cost, owner_id=owner_id)
        diag["cache_status"] = "MISS"
        diag["estimated_inr"] = final_cost

        # Align translated lines back to source phrases (preserving timestamps & evidence IDs)
        out_lines = [ln.strip() for ln in translated_text.splitlines() if ln.strip()]
        segments: list[dict[str, Any]] = []
        aligned = (len(out_lines) == len(phrases) and len(phrases) > 0)
        if aligned:
            for p, line in zip(phrases, out_lines):
                segments.append({
                    "phrase_id": p.get("id"),
                    "source_text": p.get("text"),
                    "translated_text": line,
                    "start_ms": p.get("start_ms"),
                    "end_ms": p.get("end_ms"),
                })
        else:
            segments.append({
                "phrase_id": None,
                "source_text": source_text,
                "translated_text": translated_text,
                "start_ms": phrases[0].get("start_ms") if phrases else None,
                "end_ms": phrases[-1].get("end_ms") if phrases else None,
                "alignment_note": "Full text translation shown (segment count differed).",
            })

        tid = _new_id("trn")
        self.db.execute(
            """INSERT INTO translations
            (id, memory_id, owner_id, transcript_revision, source_language, target_language,
             model, source_text_hash, translation_version, translated_text, segments_json, stale, created_at)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, 1, ?, ?, FALSE, ?)""",
            (
                tid, memory_id, owner_id, tr["revision"], src_lang, target_language,
                model, src_hash, translated_text, json.dumps(segments, ensure_ascii=False), now_ms(),
            ),
            owner_id=owner_id,
        )
        self.db.execute("UPDATE memories SET translation_target_language=? WHERE id=?", (target_language, memory_id), owner_id=owner_id)
        return {
            "cached": False,
            "id": tid,
            "memory_id": memory_id,
            "transcript_revision": tr["revision"],
            "source_language": src_lang,
            "target_language": target_language,
            "model": model,
            "translated_text": translated_text,
            "segments": segments,
            "stale": False,
            "diagnostics": diag,
        }

    # ---------- Optional Bulbul TTS prompt (with persistent cache) ----------
    def speak_followup(
        self,
        text: str,
        language: str = "hi-IN",
        *,
        owner_id: str = "local",
        memory_id: str | None = None,
        speaker: str | None = None,
        model: str = "bulbul:v4-flash",
    ) -> dict[str, Any]:
        if not is_supported_language(language, capability="tts_bulbul"):
            raise ServiceError(400, "unsupported_language", f"Speech generation is not supported for {language}.")
        clean = (text or "").strip()[:300]
        if not clean:
            raise ServiceError(422, "empty_input", "Question text is empty.")
        chosen_speaker = speaker or get_bulbul_speaker(language)
        text_hash = hashlib.sha256(clean.encode("utf-8")).hexdigest()
        cache_key = hashlib.sha256(f"{owner_id}|{language}|{model}|{chosen_speaker}|{text_hash}".encode("utf-8")).hexdigest()

        cached = self.db.query_one(
            "SELECT audio_base64, mime_type, speaker, model FROM tts_cache WHERE cache_key = ? AND owner_id = ?",
            (cache_key, owner_id),
            owner_id=owner_id,
        )
        if cached:
            return {
                "cached": True,
                "audio_base64": cached["audio_base64"],
                "mime_type": cached["mime_type"],
                "label": "AI assistant voice (Bulbul) — not the speaker",
                "speaker": cached["speaker"],
                "model": cached["model"],
                "diagnostics": {
                    "provider": "sarvam",
                    "requested_model": model,
                    "actual_model": cached["model"],
                    "operation": "tts_prompt",
                    "cache_status": "HIT",
                    "latency_ms": 0,
                    "estimated_inr": 0.0,
                },
            }

        if not self.sarvam.configured:
            raise ServiceError(503, "offline", "Assistant voice requires a configured Sarvam API key.")
        est_tts = estimate_tts_inr(len(clean), conservative=True)
        res_id = self._reserve_budget("speak_prompt", model, est_tts, memory_id, owner_id=owner_id)
        try:
            audio_b64, latency_ms, diag = self.sarvam.speak_prompt_bulbul(
                clean, target_language=language, speaker=chosen_speaker, model=model
            )
        except ProviderError as e:
            if e.status_code >= 500 or "timeout" in e.message.lower():
                self._settle_budget(res_id, "uncertain", 0, None, owner_id=owner_id)
            else:
                self._settle_budget(res_id, f"error_{e.status_code}", 0, 0.0, owner_id=owner_id)
            raise ServiceError(502, e.code, e.message) from e
        except Exception as e:
            self._settle_budget(res_id, "uncertain", 0, None, owner_id=owner_id)
            raise ServiceError(502, "provider_error", "Assistant voice unavailable.") from e
        final_cost = estimate_tts_inr(len(clean), conservative=False)
        self._settle_budget(res_id, "ok", latency_ms, final_cost, owner_id=owner_id)
        self.db.execute(
            """INSERT OR REPLACE INTO tts_cache
            (cache_key, owner_id, memory_id, language_code, model, speaker, text_hash, audio_base64, mime_type, created_at)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, 'audio/wav', ?)""",
            (cache_key, owner_id, memory_id, language, model, chosen_speaker, text_hash, audio_b64, now_ms()),
            owner_id=owner_id,
        )
        diag["cache_status"] = "MISS"
        diag["estimated_inr"] = final_cost
        return {
            "cached": False,
            "audio_base64": audio_b64,
            "mime_type": "audio/wav",
            "label": "AI assistant voice (Bulbul) — not the speaker",
            "speaker": chosen_speaker,
            "model": model,
            "diagnostics": diag,
        }

    # ---------- Controlled read-only invitations with revocation ----------
    def create_grant(self, memory_id: str, recipient_label: str = "Family listener", ttl_hours: int = 72, owner_id: str = "local") -> dict[str, Any]:
        self._require_memory(memory_id, owner_id)
        raw_token = secrets.token_urlsafe(24)
        gid = _new_id("grt")
        ts = now_ms()
        expires_at = ts + max(1, min(ttl_hours, 720)) * 3600 * 1000
        self.db.execute(
            """INSERT INTO grants
            (id, memory_id, recipient_label, role, token_hash, expires_at, created_at)
            VALUES (?, ?, ?, 'listener', ?, ?, ?)""",
            (gid, memory_id, (recipient_label or "Family listener").strip()[:80], _hash_token(raw_token), expires_at, ts),
        )
        self._audit("create_grant", "ok", memory_id, owner_id)
        return {"id": gid, "memory_id": memory_id, "recipient_label": recipient_label, "token": raw_token, "expires_at": expires_at}

    def revoke_grant(self, grant_id: str, owner_id: str = "local") -> dict[str, Any]:
        row = self.db.query_one(
            """SELECT g.id, g.memory_id FROM grants g JOIN memories m ON g.memory_id = m.id
            WHERE g.id = ? AND m.owner_id = ?""",
            (grant_id, owner_id),
        )
        if not row:
            raise ServiceError(404, "not_found", "Invitation not found.")
        self.db.execute("UPDATE grants SET revoked_at=? WHERE id=?", (now_ms(), grant_id))
        self._audit("revoke_grant", "ok", row["memory_id"], owner_id)
        return {"id": grant_id, "revoked": True}

    def resolve_invite(self, raw_token: str) -> dict[str, Any]:
        if not raw_token or len(raw_token) < 12:
            raise ServiceError(404, "unavailable", "This invitation is unavailable or expired.")
        th = _hash_token(raw_token)
        grant = self.db.query_one(
            """SELECT g.*, m.deleted_at, m.owner_id FROM grants g
            JOIN memories m ON g.memory_id = m.id WHERE g.token_hash = ?""",
            (th,),
        )
        if not grant or grant["revoked_at"] is not None or grant["deleted_at"] is not None:
            raise ServiceError(404, "unavailable", "This invitation is unavailable or expired.")
        if grant["expires_at"] and now_ms() > grant["expires_at"]:
            raise ServiceError(404, "unavailable", "This invitation is unavailable or expired.")
        mem = self.get_memory(grant["memory_id"], owner_id=grant["owner_id"], include_private_controls=False)
        mem["access_role"] = "read_only_listener"
        mem["access_note"] = "Read-only invitation. Listeners cannot edit or delete this recording."
        return mem

    def resolve_invite_asset(self, raw_token: str, asset_id: str) -> tuple[bytes, str]:
        """Validate invitation grant on EVERY playback / HTTP Range request (immediate revocation)."""
        if not raw_token or len(raw_token) < 12:
            raise ServiceError(404, "unavailable", "This invitation is unavailable or expired.")
        th = _hash_token(raw_token)
        grant = self.db.query_one(
            """SELECT g.*, m.deleted_at, m.owner_id FROM grants g
            JOIN memories m ON g.memory_id = m.id WHERE g.token_hash = ?""",
            (th,),
        )
        if not grant or grant["revoked_at"] is not None or grant["deleted_at"] is not None:
            raise ServiceError(404, "unavailable", "This invitation is unavailable or expired.")
        if grant["expires_at"] and now_ms() > grant["expires_at"]:
            raise ServiceError(404, "unavailable", "This invitation is unavailable or expired.")
        asset = self.db.query_one(
            "SELECT object_key, mime_type FROM assets WHERE id = ? AND memory_id = ?",
            (asset_id, grant["memory_id"]),
        )
        if not asset:
            raise ServiceError(404, "not_found", "Audio asset not found for this invitation.")
        return self.blobs.get(asset["object_key"]), asset["mime_type"]

    # ---------- Portable export, storage summary, grants & durable deletion ----------
    def storage_summary(self, owner_id: str = "local") -> dict[str, Any]:
        # Single batched SQL query (1 round-trip instead of 6 sequential cross-region queries)
        row = self.db.query_one(
            """SELECT
                (SELECT COUNT(*) FROM memories m
                 WHERE m.owner_id = ? AND m.is_sample = FALSE AND m.deleted_at IS NULL
                   AND NOT EXISTS (
                       SELECT 1 FROM followups f
                       JOIN memories mp ON f.memory_id = mp.id
                       WHERE f.answer_memory_id = m.id AND mp.deleted_at IS NULL
                   )) AS rec_count,
                (SELECT COUNT(*) FROM memories m
                 WHERE m.owner_id = ? AND m.is_sample = FALSE AND m.deleted_at IS NULL
                   AND EXISTS (
                       SELECT 1 FROM followups f
                       JOIN memories mp ON f.memory_id = mp.id
                       WHERE f.answer_memory_id = m.id AND mp.deleted_at IS NULL
                   )) AS linked_count,
                (SELECT COALESCE(SUM(a.byte_size), 0)
                 FROM assets a JOIN memories m ON a.memory_id = m.id
                 WHERE m.owner_id = ? AND m.deleted_at IS NULL) AS audio_bytes,
                (SELECT COUNT(*)
                 FROM assets a JOIN memories m ON a.memory_id = m.id
                 WHERE m.owner_id = ? AND m.deleted_at IS NULL) AS asset_count,
                (SELECT COALESCE(SUM(LENGTH(audio_base64)), 0)
                 FROM tts_cache WHERE owner_id = ?) AS tts_b64_len,
                (SELECT COUNT(*)
                 FROM deletion_jobs WHERE owner_id = ? AND status = 'pending') AS pending_jobs,
                (SELECT COUNT(*)
                 FROM grants g JOIN memories m ON g.memory_id = m.id
                 WHERE m.owner_id = ? AND m.deleted_at IS NULL AND g.revoked_at IS NULL) AS active_grants""",
            (owner_id, owner_id, owner_id, owner_id, owner_id, owner_id, owner_id),
            owner_id=owner_id,
        ) or {}
        audio_bytes = int(row.get("audio_bytes") or 0)
        tts_est_bytes = int((row.get("tts_b64_len") or 0) * 3 // 4)
        quota_bytes = get_max_storage_bytes_per_user()
        rec_count = int(row.get("rec_count") or 0)
        asset_count = int(row.get("asset_count") or 0)
        return {
            "storage_mode": get_storage_mode(),
            "recording_count": rec_count,
            "linked_answer_count": int(row.get("linked_count") or 0),
            "asset_count": asset_count,
            "text_only_count": max(0, rec_count - asset_count),
            "audio_bytes": audio_bytes,
            "tts_cache_bytes_est": tts_est_bytes,
            "total_bytes": audio_bytes + tts_est_bytes,
            "quota_bytes": quota_bytes,
            "percent_used": round(min(100.0, ((audio_bytes + tts_est_bytes) / quota_bytes) * 100.0), 1) if quota_bytes else 0.0,
            "active_grants": int(row.get("active_grants") or 0),
            "pending_deletion_jobs": int(row.get("pending_jobs") or 0),
            "encryption_note": "BolPotli does not claim end-to-end encryption. Data is protected by local filesystem / HTTPS + RLS + private buckets.",
            "guest_warning": "Clearing browser data permanently removes IndexedDB guest recordings.",
        }

    def list_grants(self, owner_id: str = "local") -> list[dict[str, Any]]:
        return self.db.query_all(
            """SELECT g.id, g.memory_id, m.title AS memory_title, g.recipient_label, g.role,
                      g.expires_at, g.revoked_at, g.created_at
            FROM grants g JOIN memories m ON g.memory_id = m.id
            WHERE m.owner_id = ? AND g.revoked_at IS NULL AND m.deleted_at IS NULL
            ORDER BY g.created_at DESC""",
            (owner_id,),
            owner_id=owner_id,
        )

    def revoke_all_grants(self, owner_id: str = "local") -> dict[str, Any]:
        ts = now_ms()
        cur = self.db.execute(
            """UPDATE grants SET revoked_at = ?
            WHERE revoked_at IS NULL AND memory_id IN (SELECT id FROM memories WHERE owner_id = ?)""",
            (ts, owner_id),
            owner_id=owner_id,
        )
        self._audit("revoke_all_grants", "ok", None, owner_id)
        return {"revoked_count": cur.rowcount or 0}

    def clear_ai_caches(self, owner_id: str = "local") -> dict[str, Any]:
        with self.db.session(owner_id=owner_id):
            if self._is_postgres:
                c1 = self.db.execute(
                    "DELETE FROM ai_cache WHERE owner_id = ?",
                    (owner_id,),
                    owner_id=owner_id,
                ).rowcount or 0
            else:
                c1 = self.db.execute(
                    "DELETE FROM ai_cache WHERE memory_id IS NULL OR memory_id IN (SELECT id FROM memories WHERE owner_id = ?)",
                    (owner_id,),
                    owner_id=owner_id,
                ).rowcount or 0
            c2 = self.db.execute("DELETE FROM stt_cache WHERE owner_id = ?", (owner_id,), owner_id=owner_id).rowcount or 0
            c3 = self.db.execute("DELETE FROM tts_cache WHERE owner_id = ?", (owner_id,), owner_id=owner_id).rowcount or 0
            self._audit("clear_ai_caches", "ok", None, owner_id)
        return {"cleared": True, "ai_cache_removed": c1, "stt_cache_removed": c2, "tts_cache_removed": c3}

    def export_memory(self, memory_id: str, owner_id: str = "local", *, include_audio: bool = False) -> dict[str, Any]:
        mem = self.get_memory(memory_id, owner_id=owner_id)
        if include_audio:
            assets_with_audio = []
            for a in self.db.query_all("SELECT id, object_key, mime_type, checksum, byte_size FROM assets WHERE memory_id = ?", (memory_id,), owner_id=owner_id):
                entry = dict(a)
                try:
                    entry["audio_base64"] = base64.b64encode(self.blobs.get(a["object_key"])).decode("ascii")
                except Exception:
                    entry["audio_base64"] = None
                assets_with_audio.append(entry)
            mem["exported_assets"] = assets_with_audio
        return {
            "format": "bolpotli.export.v1",
            "exported_at": now_ms(),
            "memory": mem,
        }

    def export_archive(self, owner_id: str = "local", *, include_audio: bool = True) -> dict[str, Any]:
        rows = self.db.query_all(
            "SELECT id FROM memories WHERE owner_id = ? AND is_sample = FALSE AND deleted_at IS NULL ORDER BY created_at ASC",
            (owner_id,),
        )
        items = [self.export_memory(r["id"], owner_id=owner_id, include_audio=include_audio)["memory"] for r in rows]
        return {
            "format": "bolpotli.archive.v1",
            "exported_at": now_ms(),
            "owner_id": owner_id,
            "count": len(items),
            "includes_audio": include_audio,
            "memories": items,
        }

    def _is_object_key_referenced(self, object_key: str, excluding_memory_id: str, owner_id: str = "local") -> bool:
        row = self.db.query_one(
            """SELECT COUNT(*) AS cnt FROM assets a JOIN memories m ON a.memory_id = m.id
            WHERE a.object_key = ? AND a.memory_id != ? AND m.deleted_at IS NULL""",
            (object_key, excluding_memory_id),
            owner_id=owner_id,
        )
        return int((row or {}).get("cnt") or 0) > 0

    def delete_memory(
        self,
        memory_id: str,
        owner_id: str = "local",
        *,
        delete_linked_followups: bool = False,
    ) -> dict[str, Any]:
        ts = now_ms()
        # Phase 1: Single atomic transactional outbox commit — logical deletion + cache/share
        # cleanup + durable deletion_jobs rows are persisted BEFORE any external storage call.
        # Eliminates the crash window between DB commit and external storage deletion.
        with self.db.session(owner_id=owner_id):
            row = self._require_memory(memory_id, owner_id)
            if row["is_sample"]:
                raise ServiceError(400, "sample_protected", "Built-in demo samples cannot be deleted.")
            linked_fu_mems = self.db.query_all(
                "SELECT answer_memory_id FROM followups WHERE memory_id = ? AND answer_memory_id IS NOT NULL",
                (memory_id,),
                owner_id=owner_id,
            )
            assets = self.db.query_all(
                "SELECT id, object_key, bucket FROM assets WHERE memory_id = ?",
                (memory_id,),
                owner_id=owner_id,
            )
            self.db.execute("UPDATE memories SET deleted_at=?, updated_at=? WHERE id=?", (ts, ts, memory_id), owner_id=owner_id)
            self.db.execute("UPDATE grants SET revoked_at=? WHERE memory_id=? AND revoked_at IS NULL", (ts, memory_id), owner_id=owner_id)
            self.db.execute("DELETE FROM derivatives WHERE memory_id=?", (memory_id,), owner_id=owner_id)
            self.db.execute("DELETE FROM transcripts WHERE memory_id=?", (memory_id,), owner_id=owner_id)
            self.db.execute("DELETE FROM followups WHERE memory_id=?", (memory_id,), owner_id=owner_id)
            self.db.execute("DELETE FROM ai_cache WHERE memory_id=?", (memory_id,), owner_id=owner_id)
            self.db.execute("DELETE FROM stt_cache WHERE memory_id=?", (memory_id,), owner_id=owner_id)
            self.db.execute("DELETE FROM translations WHERE memory_id=?", (memory_id,), owner_id=owner_id)
            self.db.execute("DELETE FROM tts_cache WHERE memory_id=?", (memory_id,), owner_id=owner_id)
            self.db.execute("DELETE FROM search_index WHERE memory_id=?", (memory_id,), owner_id=owner_id)
            queued_jobs: list[tuple[str, str, str]] = []
            retained_shared = 0
            for a in assets:
                key = a["object_key"]
                bkt = a.get("bucket") or "bolpotli-originals"
                if self._is_object_key_referenced(key, memory_id, owner_id=owner_id):
                    retained_shared += 1
                    continue
                jid = _new_id("del")
                self.db.execute(
                    """INSERT INTO deletion_jobs
                    (id, owner_id, memory_id, object_key, bucket, status, attempts, next_retry_at, last_error, created_at, updated_at)
                    VALUES (?, ?, ?, ?, ?, 'pending', 0, ?, '', ?, ?)""",
                    (jid, owner_id, memory_id, key, bkt, ts, ts, ts),
                    owner_id=owner_id,
                )
                queued_jobs.append((jid, key, bkt))
            self._audit("delete_memory", "pending_cleanup" if queued_jobs else "deleted", memory_id, owner_id)

        # Phase 2: Attempt external storage deletion OUTSIDE any open DB transaction.
        purged = 0
        completed_ids: list[str] = []
        failed_jobs: list[tuple[str, str]] = []
        for jid, key, bkt in queued_jobs:
            try:
                self.blobs.delete(key)
                purged += 1
                completed_ids.append(jid)
            except Exception as e:
                failed_jobs.append((jid, str(e)[:240]))

        # Phase 3: Mark completed/failed jobs in one short session.
        # If the process crashes before Phase 3 finishes, the pending jobs from Phase 1
        # remain durable and the background worker safely retries idempotent storage deletes.
        if completed_ids or failed_jobs:
            done_ts = now_ms()
            with self.db.session(owner_id=owner_id):
                for jid in completed_ids:
                    self.db.execute(
                        "UPDATE deletion_jobs SET status='completed', attempts=1, last_error='', updated_at=? WHERE id=?",
                        (done_ts, jid),
                        owner_id=owner_id,
                    )
                for jid, err_msg in failed_jobs:
                    self.db.execute(
                        "UPDATE deletion_jobs SET status='pending', attempts=1, next_retry_at=?, last_error=?, updated_at=? WHERE id=?",
                        (done_ts, err_msg, done_ts, jid),
                        owner_id=owner_id,
                    )

        pending_ids = [jid for jid, _ in failed_jobs]
        deleted_followups = 0
        if delete_linked_followups:
            for fu in linked_fu_mems:
                child_id = fu.get("answer_memory_id")
                if child_id and child_id != memory_id:
                    try:
                        self.delete_memory(child_id, owner_id=owner_id, delete_linked_followups=False)
                        deleted_followups += 1
                    except ServiceError:
                        pass

        status = "pending_cleanup" if pending_ids else "deleted"
        return {
            "id": memory_id,
            "deleted": not pending_ids,
            "status": status,
            "assets_purged": purged,
            "assets_retained_shared": retained_shared,
            "pending_deletion_jobs": pending_ids,
            "linked_followups_deleted": deleted_followups,
        }

    def retry_deletion_jobs(self, owner_id: str | None = "local", *, force: bool = False) -> dict[str, Any]:
        """Retry pending deletion jobs with bounded exponential backoff.

        In PostgreSQL cloud mode, MUST use the dedicated restricted worker_db
        (BOLPOTLI_WORKER_DATABASE_URL) invoking SECURITY DEFINER worker functions.
        Never reuses the ordinary application connection.
        """
        ts = now_ms()
        if self._is_postgres:
            if self.worker_db is None:
                raise RuntimeError(
                    "PostgreSQL deletion worker requires a dedicated BOLPOTLI_WORKER_DATABASE_URL connection."
                )
            jobs = self.worker_db.query_all(
                "SELECT id, owner_id_snapshot, bucket, object_key, attempts, max_attempts, claim_token, lease_expires_at "
                "FROM public.bolpotli_claim_due_deletion_jobs(?, ?, ?)",
                (ts, 25, 60_000),
            )
            completed = 0
            remaining = 0
            failed_permanent = 0
            for j in jobs:
                claim_tok = j.get("claim_token") or ""
                try:
                    self.blobs.delete(j["object_key"], bucket=j.get("bucket") or "bolpotli-originals")
                    self.worker_db.query_one(
                        "SELECT public.bolpotli_mark_deletion_job(?, ?, 'completed', ?, ?, '', ?)",
                        (j["id"], claim_tok, int(j.get("attempts") or 0) + 1, 0, ts),
                    )
                    completed += 1
                except Exception as e:
                    new_attempts = int(j.get("attempts") or 0) + 1
                    max_att = int(j.get("max_attempts") or 8)
                    if new_attempts >= max_att:
                        self.worker_db.query_one(
                            "SELECT public.bolpotli_mark_deletion_job(?, ?, 'failed_permanent', ?, ?, ?, ?)",
                            (j["id"], claim_tok, new_attempts, 0, str(e)[:240], ts),
                        )
                        failed_permanent += 1
                    else:
                        delay_ms = min(300_000, 1000 * (2 ** new_attempts))
                        self.worker_db.query_one(
                            "SELECT public.bolpotli_mark_deletion_job(?, ?, 'pending', ?, ?, ?, ?)",
                            (j["id"], claim_tok, new_attempts, ts + delay_ms, str(e)[:240], ts),
                        )
                        remaining += 1
            return {
                "retried": len(jobs),
                "completed": completed,
                "remaining_pending": remaining,
                "failed_permanent": failed_permanent,
            }

        if owner_id is None:
            if force:
                jobs = self.db.query_all("SELECT * FROM deletion_jobs WHERE status = 'pending' ORDER BY created_at ASC")
            else:
                jobs = self.db.query_all(
                    "SELECT * FROM deletion_jobs WHERE status = 'pending' AND next_retry_at <= ? ORDER BY created_at ASC",
                    (ts,),
                )
        elif force:
            jobs = self.db.query_all(
                "SELECT * FROM deletion_jobs WHERE owner_id = ? AND status = 'pending' ORDER BY created_at ASC",
                (owner_id,),
            )
        else:
            jobs = self.db.query_all(
                "SELECT * FROM deletion_jobs WHERE owner_id = ? AND status = 'pending' AND next_retry_at <= ? ORDER BY created_at ASC",
                (owner_id, ts),
            )
        completed = 0
        remaining = 0
        failed_permanent = 0
        for j in jobs:
            try:
                self.blobs.delete(j["object_key"])
                self.db.execute(
                    "UPDATE deletion_jobs SET status='completed', attempts=attempts+1, last_error='', updated_at=? WHERE id=?",
                    (ts, j["id"]),
                )
                completed += 1
            except Exception as e:
                new_attempts = int(j.get("attempts") or 0) + 1
                max_att = int(j.get("max_attempts") or 8)
                if new_attempts >= max_att:
                    self.db.execute(
                        "UPDATE deletion_jobs SET status='failed_permanent', attempts=?, last_error=?, updated_at=? WHERE id=?",
                        (new_attempts, str(e)[:240], ts, j["id"]),
                    )
                    failed_permanent += 1
                else:
                    # Bounded exponential backoff: 2s, 4s, 8s, ... capped at 5 min
                    delay_ms = min(300_000, 1000 * (2 ** new_attempts))
                    self.db.execute(
                        "UPDATE deletion_jobs SET attempts=?, next_retry_at=?, last_error=?, updated_at=? WHERE id=?",
                        (new_attempts, ts + delay_ms, str(e)[:240], ts, j["id"]),
                    )
                    remaining += 1
        return {
            "retried": len(jobs),
            "completed": completed,
            "remaining_pending": remaining,
            "failed_permanent": failed_permanent,
        }

    def start_deletion_worker(self, interval_seconds: float = 30.0) -> threading.Event:
        """Start a daemon background worker that retries due deletion jobs across restarts."""
        stop_evt = threading.Event()

        def _loop() -> None:
            while not stop_evt.is_set():
                try:
                    self.retry_deletion_jobs(owner_id=None, force=False)
                except Exception:
                    pass
                stop_evt.wait(max(1.0, interval_seconds))

        t = threading.Thread(target=_loop, name="bolpotli-deletion-worker", daemon=True)
        t.start()
        return stop_evt

    def delete_all_recordings(self, owner_id: str = "local", *, confirm_text: str = "") -> dict[str, Any]:
        if confirm_text.strip().upper() != "DELETE ALL":
            raise ServiceError(400, "confirmation_required", "Type 'DELETE ALL' to confirm deleting all personal recordings.")
        ts = now_ms()
        # Phase 1: Single bulk atomic transaction for ALL eligible owner memories
        # (eliminates per-memory transaction multiplication and guarantees crash-safe outbox jobs).
        with self.db.session(owner_id=owner_id):
            rows = self.db.query_all(
                "SELECT id FROM memories WHERE owner_id = ? AND is_sample = FALSE AND deleted_at IS NULL",
                (owner_id,),
                owner_id=owner_id,
            )
            mem_ids = [r["id"] for r in rows]
            queued_jobs: list[tuple[str, str, str, str]] = []  # (job_id, memory_id, object_key, bucket)
            if mem_ids:
                placeholders = ", ".join("?" for _ in mem_ids)
                mp = tuple(mem_ids)
                assets = self.db.query_all(
                    f"SELECT memory_id, object_key, bucket FROM assets WHERE memory_id IN ({placeholders})",
                    mp,
                    owner_id=owner_id,
                )
                self.db.execute(
                    f"UPDATE memories SET deleted_at=?, updated_at=? WHERE owner_id=? AND id IN ({placeholders})",
                    (ts, ts, owner_id) + mp,
                    owner_id=owner_id,
                )
                self.db.execute(
                    f"UPDATE grants SET revoked_at=? WHERE revoked_at IS NULL AND memory_id IN ({placeholders})",
                    (ts,) + mp,
                    owner_id=owner_id,
                )
                for tbl in ("derivatives", "transcripts", "followups", "ai_cache", "stt_cache", "translations", "tts_cache", "search_index"):
                    self.db.execute(f"DELETE FROM {tbl} WHERE memory_id IN ({placeholders})", mp, owner_id=owner_id)
                seen_keys: set[str] = set()
                for a in assets:
                    key = a["object_key"]
                    if key in seen_keys:
                        continue
                    seen_keys.add(key)
                    bkt = a.get("bucket") or "bolpotli-originals"
                    jid = _new_id("del")
                    self.db.execute(
                        """INSERT INTO deletion_jobs
                        (id, owner_id, memory_id, object_key, bucket, status, attempts, next_retry_at, last_error, created_at, updated_at)
                        VALUES (?, ?, ?, ?, ?, 'pending', 0, ?, '', ?, ?)""",
                        (jid, owner_id, a["memory_id"], key, bkt, ts, ts, ts),
                        owner_id=owner_id,
                    )
                    queued_jobs.append((jid, a["memory_id"], key, bkt))
                self._audit("delete_all_recordings", "pending_cleanup" if queued_jobs else "deleted", None, owner_id)

        # Phase 2: Delete storage objects OUTSIDE any open DB transaction.
        completed_ids: list[str] = []
        failed_jobs: list[tuple[str, str, str]] = []  # (job_id, memory_id, err)
        for jid, mid, key, bkt in queued_jobs:
            try:
                self.blobs.delete(key)
                completed_ids.append(jid)
            except Exception as e:
                failed_jobs.append((jid, mid, str(e)[:240]))

        # Phase 3: Single short transaction to mark completed/failed jobs and verify remaining_count.
        failed_mem_ids = {mid for _, mid, _ in failed_jobs}
        with self.db.session(owner_id=owner_id):
            if completed_ids or failed_jobs:
                done_ts = now_ms()
                for jid in completed_ids:
                    self.db.execute(
                        "UPDATE deletion_jobs SET status='completed', attempts=1, last_error='', updated_at=? WHERE id=?",
                        (done_ts, jid),
                        owner_id=owner_id,
                    )
                for jid, _mid, err_msg in failed_jobs:
                    self.db.execute(
                        "UPDATE deletion_jobs SET status='pending', attempts=1, next_retry_at=?, last_error=?, updated_at=? WHERE id=?",
                        (done_ts, err_msg, done_ts, jid),
                        owner_id=owner_id,
                    )
            rem_row = self.db.query_one(
                "SELECT COUNT(*) AS cnt FROM memories WHERE owner_id = ? AND is_sample = FALSE AND deleted_at IS NULL",
                (owner_id,),
                owner_id=owner_id,
            )
        remaining_count = int((rem_row or {}).get("cnt") or 0)
        pending_count = len(failed_mem_ids)
        deleted_count = max(0, len(mem_ids) - pending_count)
        return {
            "status": "pending_cleanup" if pending_count else "deleted",
            "deleted_count": deleted_count,
            "pending_cleanup_count": pending_count,
            "remaining_count": remaining_count,
        }

    def delete_account(
        self,
        owner_id: str = "local",
        *,
        confirm_text: str = "",
        reauth_confirmed: bool = False,
        auth_delete_fn: Any | None = None,
    ) -> dict[str, Any]:
        """Delete all user data and optionally remove the verified Supabase Auth user.

        Callers MUST pass a server-verified reauth result — never a raw browser boolean.
        """
        if not reauth_confirmed:
            raise ServiceError(403, "reauth_required", "Server-verified recent sign-in is required before deleting an account.")
        if confirm_text.strip().upper() != "DELETE MY ACCOUNT":
            raise ServiceError(400, "confirmation_required", "Type 'DELETE MY ACCOUNT' to confirm permanent account deletion.")
        res = self.delete_all_recordings(owner_id=owner_id, confirm_text="DELETE ALL")
        grants = self.revoke_all_grants(owner_id=owner_id)
        caches = self.clear_ai_caches(owner_id=owner_id)
        auth_deleted = False
        if auth_delete_fn is not None:
            auth_res = auth_delete_fn(owner_id)
            auth_deleted = bool((auth_res or {}).get("auth_user_deleted"))
        self._audit("delete_account", res["status"], None, owner_id)
        return {
            "status": res["status"],
            "recordings_deleted": res["deleted_count"],
            "pending_cleanup_count": res["pending_cleanup_count"],
            "grants_revoked": grants["revoked_count"],
            "caches_cleared": caches,
            "auth_user_deleted": auth_deleted,
        }

    def migrate_local_to_cloud(
        self,
        owner_id: str,
        *,
        consent_granted: bool = False,
        target_storage: Any | None = None,
    ) -> dict[str, Any]:
        """Explicitly consent-gated migration of local recordings to cloud storage."""
        if not consent_granted:
            raise ServiceError(
                403,
                "consent_required",
                "Explicit user consent is required before transferring local recordings to cloud storage.",
            )
        if target_storage is None or not getattr(target_storage, "configured", False):
            raise ServiceError(
                503,
                "supabase_not_configured",
                "Cloud storage is not configured. Your local recordings remain safely on this device.",
            )
        rows = self.db.query_all(
            "SELECT id FROM memories WHERE owner_id = 'local' AND is_sample = FALSE AND deleted_at IS NULL",
        )
        uploaded = 0
        for r in rows:
            for a in self.db.query_all("SELECT id, object_key, mime_type, bucket FROM assets WHERE memory_id = ?", (r["id"],)):
                data = self.blobs.get(a["object_key"])
                scoped_key = f"{owner_id}/{a['object_key']}"
                target_storage.put(scoped_key, data, mime_type=a["mime_type"], bucket=a.get("bucket") or "bolpotli-originals")
                uploaded += 1
        self._audit("migrate_local_to_cloud", "ok", None, owner_id)
        return {"migrated": True, "recordings_scanned": len(rows), "objects_uploaded": uploaded}

    # ---------- Sarvam Memory Intelligence (Ask, Document AI, Dictate) ----------
    def intelligent_ask(
        self,
        query: str,
        *,
        owner_id: str = "local",
        include_samples: bool = False,
        use_embeddings: bool = False,
        use_prism: bool = False,
        use_generation: bool = False,
        consent_granted: bool = False,
        conversation_context: dict[str, Any] | None = None,
        top_k: int = 5,
    ) -> dict[str, Any]:
        """Unified owner-scoped Ask combining lexical search, follow-up answers,
        session-scoped conversational context, optional Token Factory embeddings,
        query-aware contradiction/ambiguity detection (or Prism), and optional
        Sarvam 105B grounded synthesis with deterministic claim validation.

        Never fabricates answers or timestamps. Zero paid API calls by default.
        """
        q = (query or "").strip()
        if not q:
            return {
                "status": "absent",
                "answer": "Please ask a question about your saved memories.",
                "matches": [],
                "decision": None,
                "suggested_followup": None,
                "used_embeddings": False,
                "used_prism": False,
                "used_generation": False,
                "generation_validated": False,
                "conversation_context": None,
            }

        # Structured query understanding — explicitly named ingredients/recipes override prior context
        intent_info = parse_query_intent(q)
        effective_query = q
        ctx = conversation_context if isinstance(conversation_context, dict) else {}
        ctx_mem_id = str(ctx.get("last_memory_id") or "").strip()
        ctx_title = str(ctx.get("last_title") or "").strip()
        is_followup_turn = bool(ctx_title or ctx_mem_id) and bool(intent_info.get("is_incomplete_followup"))
        if is_followup_turn and ctx_title:
            effective_query = f"{q} {ctx_title}"

        segments: list[dict[str, Any]] = []
        with self.db.session(owner_id=owner_id):
            mem_rows = self.db.query_all(
                """SELECT m.id, m.title, m.speaker_label, m.kind, m.language, m.is_sample,
                          m.revision,
                          (SELECT a.id FROM assets a WHERE a.memory_id = m.id ORDER BY a.created_at DESC LIMIT 1) AS asset_id,
                          (SELECT t.text FROM transcripts t WHERE t.memory_id = m.id ORDER BY t.revision DESC LIMIT 1) AS tr_text,
                          (SELECT t.phrases_json FROM transcripts t WHERE t.memory_id = m.id ORDER BY t.revision DESC LIMIT 1) AS phrases_json
                FROM memories m
                WHERE m.owner_id = ? AND m.deleted_at IS NULL"""
                + ("" if include_samples else " AND m.is_sample = FALSE"),
                (owner_id,),
                owner_id=owner_id,
            )
            fu_rows = self.db.query_all(
                """SELECT f.id, f.memory_id, f.field_name, f.question_text, f.answer_text,
                          f.answer_memory_id,
                          mp.title AS parent_title, mp.speaker_label AS parent_speaker,
                          (SELECT a.id FROM assets a WHERE a.memory_id = f.answer_memory_id ORDER BY a.created_at DESC LIMIT 1) AS answer_asset_id,
                          (SELECT a.duration_ms FROM assets a WHERE a.memory_id = f.answer_memory_id ORDER BY a.created_at DESC LIMIT 1) AS answer_duration_ms
                FROM followups f
                JOIN memories mp ON f.memory_id = mp.id
                WHERE mp.owner_id = ? AND mp.deleted_at IS NULL AND f.status = 'answered'""",
                (owner_id,),
                owner_id=owner_id,
            )

        def _expand_aliases(txt: str) -> str:
            low = (txt or "").lower()
            extra = []
            for grp in _ENTITY_GROUPS.values():
                if any(g in low for g in grp):
                    extra.extend(grp)
            for grp in (
                ("grandmother", "dadi", "दादी"),
                ("nani", "नानी"),
                ("bicycle", "cycle", "साइकिल"),
                ("childhood", "bachpan", "बचपन"),
            ):
                if any(g in low for g in grp):
                    extra.extend(grp)
            return " ".join(extra)

        # Exclude follow-up answer memories from top-level mem_rows so they are NOT duplicated
        linked_answer_ids = {str(f.get("answer_memory_id")) for f in fu_rows if f.get("answer_memory_id")}
        for r in mem_rows:
            if str(r.get("id")) in linked_answer_ids:
                continue
            phrases = self.db.loads_json(r.get("phrases_json"), []) or []
            if phrases:
                for i, p in enumerate(phrases):
                    ptxt = str(p.get("text") or "")
                    segments.append({
                        "memory_id": r["id"],
                        "owner_id": owner_id,
                        "transcript_revision": r.get("revision") or 1,
                        "segment_id": str(p.get("id") or f"p{i}"),
                        "first_word": p.get("first_word"),
                        "last_word": p.get("last_word"),
                        "start_ms": p.get("start_ms"),
                        "end_ms": p.get("end_ms"),
                        "source_type": "document" if r.get("kind") == "document" else "original",
                        "source_asset_id": r.get("asset_id"),
                        "title": r.get("title") or "Untitled memory",
                        "speaker_label": r.get("speaker_label") or "Unnamed speaker",
                        "text": ptxt,
                        "aliases": _expand_aliases(ptxt + " " + str(r.get("title") or "")),
                    })
            elif (r.get("tr_text") or "").strip():
                rtxt = str(r.get("tr_text") or "")
                segments.append({
                    "memory_id": r["id"],
                    "owner_id": owner_id,
                    "transcript_revision": r.get("revision") or 1,
                    "segment_id": "p0",
                    "first_word": None,
                    "last_word": None,
                    "start_ms": None,
                    "end_ms": None,
                    "source_type": "document" if r.get("kind") == "document" else "original",
                    "source_asset_id": r.get("asset_id"),
                    "title": r.get("title") or "Untitled memory",
                    "speaker_label": r.get("speaker_label") or "Unnamed speaker",
                    "text": rtxt,
                    "aliases": _expand_aliases(rtxt + " " + str(r.get("title") or "")),
                })

        for f in fu_rows:
            ans_txt = (f.get("answer_text") or "").strip()
            if not ans_txt:
                continue
            segments.append({
                "memory_id": f["memory_id"],
                "owner_id": owner_id,
                "transcript_revision": 1,
                "segment_id": f"fu_{f['id']}",
                "first_word": None,
                "last_word": None,
                "start_ms": 0 if f.get("answer_asset_id") else None,
                "end_ms": f.get("answer_duration_ms") if f.get("answer_asset_id") else None,
                "source_type": "followup_answer",
                "source_asset_id": f.get("answer_asset_id"),
                "answer_memory_id": f.get("answer_memory_id"),
                "title": f.get("parent_title") or "Memory",
                "speaker_label": f.get("parent_speaker") or "Follow-up speaker",
                "text": ans_txt,
                "aliases": _expand_aliases(ans_txt + " " + str(f.get("field_name") or "")),
            })

        if include_samples:
            for s in sample_records():
                segments.append({
                    "memory_id": s["id"],
                    "owner_id": owner_id,
                    "transcript_revision": 1,
                    "segment_id": "sample_p0",
                    "first_word": None,
                    "last_word": None,
                    "start_ms": None,
                    "end_ms": None,
                    "source_type": "sample",
                    "source_asset_id": None,
                    "title": s["title"],
                    "speaker_label": s["speaker_label"],
                    "text": s["transcript"],
                    "aliases": s["title"] + " " + _expand_aliases(s["transcript"] + " " + s["title"]),
                })

        # Optional Token Factory semantic embeddings (strictly opt-in + consented)
        query_emb = None
        used_embeddings = False
        if use_embeddings and consent_granted and feature_enabled("BOLPOTLI_ENABLE_EMBEDDINGS") and self.sarvam.api_key and segments:
            emb_cli = TokenFactoryEmbeddingsClient(self.sarvam.api_key)
            res_id = ""
            try:
                est = estimate_embedding_inr(len(q) + sum(len(s["text"]) for s in segments[:20]))
                res_id = self._reserve_budget("embeddings", emb_cli.MODEL, est, None, owner_id=owner_id)
                texts = [emb_cli.format_query(q)] + [emb_cli.format_document(s["text"]) for s in segments[:20]]
                emb_res = emb_cli.embed(texts, consent_granted=True)
                vecs = emb_res.get("embeddings") or []
                if len(vecs) == len(texts):
                    query_emb = vecs[0]
                    for s, v in zip(segments[:20], vecs[1:]):
                        s["embedding"] = v
                    used_embeddings = True
                if res_id:
                    self._settle_budget(res_id, "ok", emb_res.get("latency_ms", 0), estimate_embedding_inr(emb_res.get("prompt_tokens", 10)), owner_id=owner_id)
            except Exception:
                if res_id:
                    self._settle_budget(res_id, "uncertain", 0, None, owner_id=owner_id)

        # 1. Retrieve candidates (hybrid lexical + optional semantic embeddings)
        ranked = hybrid_rank_segments(effective_query, segments, owner_id=owner_id, query_embedding=query_emb, top_k=max(top_k, 10))

        # 2. Deduplicate repeated evidence while preserving parent memory links
        ranked = deduplicate_evidence(ranked)

        # Preserve aliases for eligibility check by enriching from source segments
        seg_alias_map = {
            (str(s.get("memory_id") or ""), str(s.get("segment_id") or "")): str(s.get("aliases") or "")
            for s in segments
        }
        for m in ranked:
            m["_aliases"] = seg_alias_map.get((str(m.get("memory_id") or ""), str(m.get("segment_id") or "")), "")

        # 3. Separate retrieval from answer eligibility (entity + intent + recipe context gates)
        elig_in = [dict(m, aliases=m.get("_aliases", "")) for m in ranked]
        elig = check_evidence_eligibility(intent_info, elig_in)
        for m in ranked:
            m.pop("_aliases", None)

        # If this is a conversational follow-up referencing a specific prior memory, prefer matches from that memory first
        eligible_ranked = [
            {k: v for k, v in c.items() if k != "aliases"}
            for c in elig["eligible"]
        ][:top_k]
        if is_followup_turn and ctx_mem_id and eligible_ranked:
            same_mem = [m for m in eligible_ranked if str(m.get("memory_id") or "") == ctx_mem_id]
            if same_mem:
                other_mem = [m for m in eligible_ranked if str(m.get("memory_id") or "") != ctx_mem_id]
                eligible_ranked = same_mem + other_mem

        # If NO candidate is eligible to answer the question -> honest ABSENT (never present unrelated evidence!)
        if elig["status_override"] == "absent" or not eligible_ranked:
            return {
                "status": "absent",
                "status_label": _FRIENDLY_STATUS_LABELS["absent"],
                "answer": elig["abstention_message"] or "I couldn't find that in your saved memories.",
                "matches": [],
                "decision": {
                    "model": "evidence-eligibility-v1",
                    "sufficiency": "insufficient",
                    "followup_action": "ask_clarification",
                    "fallback": True,
                    "note": "No candidate evidence satisfied entity and question-intent eligibility.",
                },
                "query_intent": {
                    "entities": intent_info.get("entities") or [],
                    "intent": intent_info.get("intent") or "general",
                    "recipes": intent_info.get("recipes") or [],
                },
                "suggested_followup": "Record a short note with this detail so you can find it later.",
                "used_embeddings": used_embeddings,
                "used_prism": False,
                "used_generation": False,
                "generation_validated": False,
                "conversation_context": None,
            }

        ranked = eligible_ranked

        # Prism evidence verification (optional live, otherwise query-aware deterministic fallback)
        prism_cli = PrismDecisionClient(self.sarvam.api_key if (use_prism and consent_granted and feature_enabled("BOLPOTLI_ENABLE_PRISM")) else "")
        state = {
            "question": q,
            "sources": [
                {
                    "memory_id": m["memory_id"],
                    "title": m.get("title") or "",
                    "speaker_label": m.get("speaker_label") or "",
                    "text": m["text"],
                    "source_type": m["source_type"],
                }
                for m in ranked
            ],
            "followup_answer": next((m["text"] for m in ranked if m["source_type"] == "followup_answer"), ""),
        }
        used_prism = False
        if use_prism and consent_granted and feature_enabled("BOLPOTLI_ENABLE_PRISM") and self.sarvam.api_key and ranked:
            res_id = ""
            try:
                res_id = self._reserve_budget("prism_decision", prism_cli.MODEL, estimate_prism_inr(len(str(state))), None, owner_id=owner_id)
                decision = prism_cli.evaluate(state, consent_granted=True)
                used_prism = not decision.get("fallback", True)
                if res_id:
                    self._settle_budget(res_id, "ok", decision.get("latency_ms", 0), estimate_prism_inr(len(str(state)) // 4), owner_id=owner_id)
            except Exception:
                if res_id:
                    self._settle_budget(res_id, "uncertain", 0, None, owner_id=owner_id)
                decision = prism_cli.deterministic_fallback(state)
        else:
            decision = prism_cli.deterministic_fallback(state)

        suff = ((decision.get("decisions") or {}).get("evidence_sufficiency") or {}).get("choice") or "insufficient"
        if not ranked:
            return {
                "status": "absent",
                "answer": "I could not find supporting evidence for that in your saved memories.",
                "matches": [],
                "decision": decision,
                "suggested_followup": "Record a short note with this detail so you can find it later.",
                "used_embeddings": used_embeddings,
                "used_prism": used_prism,
                "used_generation": False,
                "generation_validated": False,
                "conversation_context": None,
            }

        top = ranked[0]
        used_generation = False
        generation_validated = False
        nat_speaker = natural_speaker_name(top.get("speaker_label"))
        if suff == "contradictory":
            status = "contradictory"
            answer = "I found different answers in your memories. Please check both sources below."
            suggested = "Which of these recorded details should be kept?"
        elif suff == "ambiguous":
            status = "ambiguous"
            answer = "Different recipes mention different measurements. Which recipe or speaker did you mean?"
            suggested = "Which recipe or speaker did you want to check?"
        else:
            status = "supported"
            answer = f"{nat_speaker} mentioned: {top['text']}"
            suggested = None

            # Optional Sarvam 105B grounded synthesis (safe default: OFF)
            # Skips LLM for simple single-source direct extraction unless explicitly opted in.
            if (
                use_generation
                and consent_granted
                and feature_enabled("BOLPOTLI_ENABLE_ASK_GENERATION")
                and self.sarvam.api_key
            ):
                import hashlib
                rev_sig = "|".join(
                    sorted(
                        f"{m.get('memory_id')}:{m.get('segment_id')}:{m.get('source_type')}:"
                        f"{m.get('transcript_revision', 1)}:"
                        f"{hashlib.sha256(str(m.get('text') or '').encode('utf-8')).hexdigest()[:16]}"
                        for m in ranked[:6]
                    )
                )
                cache_key = hashlib.sha256(
                    f"askgen|{owner_id}|{q.lower()}|{rev_sig}|{get_llm_model()}".encode("utf-8")
                ).hexdigest()
                if not hasattr(self, "_ask_gen_cache"):
                    self._ask_gen_cache: dict[str, str] = {}
                cached_ans = self._ask_gen_cache.get(cache_key)
                if cached_ans:
                    answer = cached_ans
                    used_generation = True
                    generation_validated = True
                else:
                    res_id = ""
                    try:
                        est_llm = estimate_llm_inr(600, 384)
                        res_id = self._reserve_budget("ask_generation", get_llm_model(), est_llm, None, owner_id=owner_id)
                        gen_text, lat_ms, diag = self.sarvam.answer_grounded_ask(q, ranked[:6])
                        ok, _reason = validate_generated_answer(gen_text, ranked[:6])
                        if res_id:
                            self._settle_budget(
                                res_id,
                                "ok" if ok else "validation_fallback",
                                lat_ms,
                                estimate_llm_inr(diag.get("prompt_tokens", 300), diag.get("completion_tokens", 120)),
                                owner_id=owner_id,
                            )
                        if ok and gen_text:
                            answer = gen_text
                            used_generation = True
                            generation_validated = True
                            self._ask_gen_cache[cache_key] = gen_text
                    except Exception:
                        if res_id:
                            self._settle_budget(res_id, "uncertain", 0, None, owner_id=owner_id)

        next_ctx = {
            "last_memory_id": top.get("memory_id"),
            "last_title": top.get("title"),
            "last_speaker": top.get("speaker_label"),
        }
        return {
            "status": status,
            "status_label": _FRIENDLY_STATUS_LABELS.get(status, status),
            "answer": answer,
            "matches": ranked,
            "decision": {
                "model": decision.get("model"),
                "sufficiency": suff,
                "followup_action": ((decision.get("decisions") or {}).get("followup_necessity") or {}).get("choice"),
                "fallback": bool(decision.get("fallback")),
                "note": decision.get("note") or "",
            },
            "query_intent": {
                "entities": intent_info.get("entities") or [],
                "intent": intent_info.get("intent") or "general",
                "recipes": intent_info.get("recipes") or [],
            },
            "suggested_followup": suggested,
            "used_embeddings": used_embeddings,
            "used_prism": used_prism,
            "used_generation": used_generation,
            "generation_validated": generation_validated,
            "conversation_context": next_ctx,
        }

    def resolve_workflow_plan(
        self,
        memory_id: str,
        action: str,
        *,
        owner_id: str = "local",
        target_language: str = "en-IN",
    ) -> dict[str, Any]:
        """Central prerequisite resolver shared across recording, detail, Ask, document, and journal workflows.

        Returns exact required steps, estimated cost, and reuse flags without invoking any paid provider.
        """
        act = (action or "").strip().lower()
        if act not in ("transcribe", "organise", "translate", "ask"):
            raise ServiceError(400, "invalid_action", "Supported actions are transcribe, organise, translate, and ask.")
        mem = self.get_memory(memory_id, owner_id=owner_id)
        has_audio = bool(mem.get("asset"))
        tr = mem.get("transcript") or {}
        tr_text = str(tr.get("text") or "").strip()
        notes = str(mem.get("notes") or "").strip()
        has_text = bool(tr_text or notes)
        is_document = mem.get("kind") == "document"
        derivs = mem.get("derivatives") or []
        has_valid_deriv = any(not d.get("stale") for d in derivs)
        translations = mem.get("translations") or {}
        has_valid_trans = bool(translations.get(target_language) and not (translations.get(target_language) or {}).get("stale"))
        duration_ms = (mem.get("asset") or {}).get("duration_ms")
        est_stt = estimate_stt_inr(duration_ms, conservative=True) if has_audio else 0.0
        est_org = estimate_llm_inr(600, 600)
        est_tr = estimate_translate_inr(max(20, len(tr_text or notes)))
        budget_rem = max(0.0, get_daily_budget_inr() - self.daily_spend_inr())

        steps: list[dict[str, Any]] = []
        label = act.capitalize()
        est_total = 0.0
        requires_consent = False

        if not has_audio and not has_text:
            return {
                "memory_id": memory_id,
                "action": act,
                "ready": False,
                "blocked_reason": "missing_content",
                "message": "Add text or record an audio clip first.",
                "label": "Add text manually",
                "steps": [],
                "estimated_inr": 0.0,
                "budget_remaining_inr": round(budget_rem, 4),
                "requires_consent": False,
            }

        if act == "transcribe":
            if has_text and not has_audio:
                return {"memory_id": memory_id, "action": act, "ready": True, "label": "Text already available", "steps": [], "estimated_inr": 0.0, "budget_remaining_inr": round(budget_rem, 4), "requires_consent": False, "reuse_existing": True}
            if has_text:
                return {"memory_id": memory_id, "action": act, "ready": True, "label": "Transcript already ready", "steps": [], "estimated_inr": 0.0, "budget_remaining_inr": round(budget_rem, 4), "requires_consent": False, "reuse_existing": True}
            steps.append({"step": "transcribe", "message": "Turning speech into text…", "estimated_inr": est_stt})
            est_total += est_stt
            requires_consent = True
            label = "Transcribe"
        elif act == "organise":
            if has_valid_deriv:
                return {"memory_id": memory_id, "action": act, "ready": True, "label": "Already organised", "steps": [], "estimated_inr": 0.0, "budget_remaining_inr": round(budget_rem, 4), "requires_consent": False, "reuse_existing": True}
            if not has_text and has_audio and not is_document:
                steps.append({"step": "transcribe", "message": "Turning speech into text…", "estimated_inr": est_stt})
                est_total += est_stt
                label = "Transcribe & Organise"
            else:
                label = "Organise"
            steps.append({"step": "organise", "message": "Organising your recipe…", "estimated_inr": est_org})
            est_total += est_org
            requires_consent = True
        elif act == "translate":
            if has_valid_trans:
                return {"memory_id": memory_id, "action": act, "ready": True, "label": "Translation ready", "steps": [], "estimated_inr": 0.0, "budget_remaining_inr": round(budget_rem, 4), "requires_consent": False, "reuse_existing": True}
            if not has_text and has_audio and not is_document:
                steps.append({"step": "transcribe", "message": "Turning speech into text…", "estimated_inr": est_stt})
                est_total += est_stt
                label = "Transcribe & Translate"
            else:
                label = "Translate"
            steps.append({"step": "translate", "message": "Translating your memory…", "estimated_inr": est_tr})
            est_total += est_tr
            requires_consent = True
        elif act == "ask":
            if not has_text and has_audio and not is_document:
                steps.append({"step": "transcribe", "message": "Turning speech into text…", "estimated_inr": est_stt})
                est_total += est_stt
                requires_consent = True
                label = "Transcribe & Ask"
            steps.append({"step": "ask", "message": "Searching your memory…", "estimated_inr": 0.0})

        budget_ok = (est_total <= budget_rem) or (est_total == 0.0)
        return {
            "memory_id": memory_id,
            "action": act,
            "ready": budget_ok,
            "blocked_reason": None if budget_ok else "budget_exhausted",
            "message": None if budget_ok else "Daily AI budget is full. Your recording is safe — you can still add or edit text manually.",
            "label": label,
            "steps": steps,
            "estimated_inr": round(est_total, 4),
            "budget_remaining_inr": round(budget_rem, 4),
            "requires_consent": requires_consent,
            "reuse_existing": False,
        }

    def scan_document(
        self,
        data: bytes,
        mime_type: str,
        *,
        owner_id: str = "local",
        consent_granted: bool = False,
    ) -> dict[str, Any]:
        if not consent_granted:
            raise ServiceError(403, "consent_required", "Confirm permission before sending a document to Document AI.")
        cli = DocumentAIClient(self.sarvam.api_key)
        try:
            clean_mime = cli.validate_document(data, mime_type)
        except ProviderError as e:
            raise ServiceError(e.status_code, e.code, e.message) from e
        if not feature_enabled("BOLPOTLI_ENABLE_DOCUMENT_AI"):
            raise ServiceError(503, "feature_disabled", "Document AI is disabled on this server. Enable BOLPOTLI_ENABLE_DOCUMENT_AI=1 to submit OCR jobs.")
        res_id = self._reserve_budget("document_ai", "doc-ai-parse", 0.50, None, owner_id=owner_id)
        try:
            res = cli.submit_parse_job(data, clean_mime, consent_granted=True)
            self._settle_budget(res_id, "ok", res.get("latency_ms", 0), 0.50, owner_id=owner_id)
            jid = res.get("job_id") or ""
            if jid:
                if not hasattr(self, "_doc_job_owners"):
                    self._doc_job_owners: dict[str, str] = {}
                self._doc_job_owners[jid] = str(owner_id)
                self._audit("document_ai_submit", jid, None, owner_id)
            return res
        except ProviderError as e:
            self._settle_budget(res_id, f"error_{e.status_code}", 0, 0.0, owner_id=owner_id)
            raise ServiceError(e.status_code if e.status_code < 500 else 502, e.code, e.message) from e

    def get_document_job(self, job_id: str, *, owner_id: str = "local") -> dict[str, Any]:
        # Strictly enforce owner scope before polling provider job status
        owners = getattr(self, "_doc_job_owners", {})
        rec_owner = owners.get(job_id)
        if rec_owner is None:
            row = self.db.query_one(
                "SELECT actor_id FROM audit_events WHERE action = 'document_ai_submit' AND result = ? ORDER BY created_at DESC LIMIT 1",
                (job_id,),
                owner_id=owner_id,
            )
            rec_owner = str(row["actor_id"]) if row and row.get("actor_id") else None
        if rec_owner is None or str(rec_owner) != str(owner_id):
            raise ServiceError(404, "not_found", "Document job not found or unavailable.")
        if not feature_enabled("BOLPOTLI_ENABLE_DOCUMENT_AI"):
            raise ServiceError(503, "feature_disabled", "Document AI is disabled on this server.")
        cli = DocumentAIClient(self.sarvam.api_key)
        try:
            st = cli.get_job_status(job_id)
            if str(st.get("status") or "").lower() in ("completed", "done", "succeeded"):
                results = cli.get_job_results(job_id)
                return {"job_id": job_id, "status": "completed", "results": results, "source_type": "document"}
            return {"job_id": job_id, "status": st.get("status") or "processing", "source_type": "document"}
        except ProviderError as e:
            raise ServiceError(e.status_code, e.code, e.message) from e

    def dictate_journal(
        self,
        data: bytes,
        mime_type: str,
        *,
        owner_id: str = "local",
        language_code: str = "auto",
        mode: str = "transcribe",
        consent_granted: bool = False,
    ) -> dict[str, Any]:
        if not consent_granted:
            raise ServiceError(403, "consent_required", "Confirm permission before sending audio to Sarvam Dictate.")
        if not feature_enabled("BOLPOTLI_ENABLE_DICTATE"):
            raise ServiceError(503, "feature_disabled", "Voice Journal (Dictate) is disabled on this server. Enable BOLPOTLI_ENABLE_DICTATE=1.")
        cli = DictateClient(self.sarvam.api_key)
        res_id = self._reserve_budget("dictate", "dictate", estimate_stt_inr(None, conservative=True), None, owner_id=owner_id)
        try:
            res = cli.dictate(data, mime_type, language_code=language_code, mode=mode, consent_granted=True)
            self._settle_budget(res_id, "ok", res.get("latency_ms", 0), estimate_stt_inr(None, conservative=False), owner_id=owner_id)
            return res
        except ProviderError as e:
            self._settle_budget(res_id, f"error_{e.status_code}", 0, 0.0, owner_id=owner_id)
            raise ServiceError(e.status_code if e.status_code < 500 else 502, e.code, e.message) from e
