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

    def __init__(self, db: Database, blobs: LocalBlobStore, sarvam: SarvamClient | None = None):
        self.db = db
        self.blobs = blobs
        self.sarvam = sarvam or SarvamClient("")
        self.coordinator = AgentCoordinator(self.sarvam)
        self._inflight_lock = threading.Lock()
        self._inflight: set[tuple[str, str]] = set()
        self.ensure_samples()

    def daily_spend_inr(self) -> float:
        day_start = int(time.time() // 86400) * 86400 * 1000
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
        )

    def prune_stale_cache(self, max_age_hours: int = 24) -> int:
        """Delete abandoned unattached STT cache entries older than max_age_hours."""
        cutoff = now_ms() - (max(1, max_age_hours) * 3600 * 1000)
        cur = self.db.execute(
            "DELETE FROM stt_cache WHERE memory_id IS NULL AND created_at < ?",
            (cutoff,),
        )
        return cur.rowcount or 0

    def _settle_budget(self, res_id: str, status: str, latency_ms: int, final_inr: float | None = None) -> None:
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

    # ---------- Seed labelled fictional samples ----------
    def ensure_samples(self) -> None:
        for s in sample_records():
            existing = self.db.query_one("SELECT id FROM memories WHERE id = ?", (s["id"],))
            if existing:
                continue
            ts = now_ms()
            self.db.execute(
                """INSERT INTO memories
                (id, owner_id, title, speaker_label, kind, language, is_sample, date_precision,
                 approx_date, revision, notes, created_at, updated_at)
                VALUES (?, 'local', ?, ?, ?, ?, 1, ?, ?, 1, ?, ?, ?)""",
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
                VALUES (?, ?, ?, 'saved-sample-v1', 1, ?, 0, 1, ?)""",
                (_new_id("drv"), s["id"], s["kind"], json.dumps(draft, ensure_ascii=False), ts),
            )

    def _audit(self, action: str, result: str, memory_id: str | None = None, actor_id: str = "local") -> None:
        self.db.execute(
            "INSERT INTO audit_events (id, actor_id, memory_id, action, result, created_at) VALUES (?, ?, ?, ?, ?, ?)",
            (_new_id("aud"), actor_id, memory_id, action, result, now_ms()),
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
        sql = "SELECT * FROM memories WHERE owner_id = ? AND deleted_at IS NULL"
        params: list[Any] = [owner_id]
        if not include_samples:
            sql += " AND is_sample = 0"
        if kind and kind in ALLOWED_KINDS:
            sql += " AND kind = ?"
            params.append(kind)
        sql += " ORDER BY is_sample ASC, updated_at DESC"
        rows = self.db.query_all(sql, tuple(params))
        out = []
        for r in rows:
            asset = self.db.query_one("SELECT id, mime_type, byte_size, duration_ms, state FROM assets WHERE memory_id = ? ORDER BY created_at DESC LIMIT 1", (r["id"],))
            tr = self.db.query_one("SELECT revision, text, source FROM transcripts WHERE memory_id = ? ORDER BY revision DESC LIMIT 1", (r["id"],))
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
                "has_audio": asset is not None,
                "asset_id": asset["id"] if asset else None,
                "byte_size": int(asset["byte_size"]) if asset else 0,
                "duration_ms": asset["duration_ms"] if asset else None,
                "transcript_preview": (tr["text"][:140] if tr else ""),
                "transcript_source": (tr["source"] if tr else None),
                "updated_at": r["updated_at"],
                "created_at": r["created_at"],
            })
        if sort == "size_desc":
            out.sort(key=lambda m: (m["is_sample"], -m["byte_size"], -m["updated_at"]))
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

        self.db.execute(
            """INSERT INTO memories
            (id, owner_id, title, speaker_label, kind, language, original_language, selected_language,
             detected_language, is_sample, date_precision, approx_date, revision, notes, created_at, updated_at)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, 0, ?, ?, 1, ?, ?, ?)""",
            (mid, owner_id, title, speaker_label, kind, language, orig_lang, selected_language, detected_language, precision, approx_date, notes, ts, ts),
        )
        if transcript_text.strip():
            words = ingest_words(raw_words, transcript_text)
            phrases = build_phrases(words)
            self.db.execute(
                """INSERT INTO transcripts
                (id, memory_id, asset_id, revision, source, language, original_language, selected_language,
                 detected_language, text, words_json, phrases_json, created_at)
                VALUES (?, ?, NULL, 1, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                (
                    _new_id("tr"), mid, transcript_source, language, orig_lang, selected_language, detected_language,
                    normalize_text(transcript_text),
                    json.dumps(words, ensure_ascii=False),
                    json.dumps(phrases, ensure_ascii=False),
                    ts,
                ),
            )
        self._audit("create_memory", "ok", mid, owner_id)
        return self.get_memory(mid, owner_id=owner_id)

    def _require_memory(self, memory_id: str, owner_id: str = "local") -> dict[str, Any]:
        row = self.db.query_one(
            "SELECT * FROM memories WHERE id = ? AND owner_id = ? AND deleted_at IS NULL",
            (memory_id, owner_id),
        )
        if not row:
            raise ServiceError(404, "not_found", "Memory not found or unavailable.")
        return row

    def get_memory(self, memory_id: str, owner_id: str = "local", *, include_private_controls: bool = True) -> dict[str, Any]:
        row = self._require_memory(memory_id, owner_id)
        asset = self.db.query_one(
            "SELECT id, role, mime_type, byte_size, duration_ms, checksum, state, created_at FROM assets WHERE memory_id = ? ORDER BY created_at DESC LIMIT 1",
            (memory_id,),
        )
        tr = self.db.query_one(
            "SELECT id, asset_id, revision, source, language, text, words_json, phrases_json, created_at FROM transcripts WHERE memory_id = ? ORDER BY revision DESC LIMIT 1",
            (memory_id,),
        )
        drv = self.db.query_one(
            "SELECT id, kind, model, source_revision, payload_json, stale, approved, created_at FROM derivatives WHERE memory_id = ? ORDER BY created_at DESC, rowid DESC LIMIT 1",
            (memory_id,),
        )
        followups = self.db.query_all(
            "SELECT id, field_name, question_text, language, status, answer_memory_id, answer_text, created_at, updated_at FROM followups WHERE memory_id = ? ORDER BY created_at DESC",
            (memory_id,),
        )
        translations = self.db.query_all(
            "SELECT id, transcript_revision, source_language, target_language, model, translation_version, translated_text, segments_json, stale, created_at FROM translations WHERE memory_id = ? AND owner_id = ? ORDER BY created_at DESC",
            (memory_id, owner_id),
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
            grants = self.db.query_all(
                "SELECT id, recipient_label, role, expires_at, revoked_at, created_at FROM grants WHERE memory_id = ? ORDER BY created_at DESC",
                (memory_id,),
            )
            result["grants"] = grants
            result["revisions"] = self.db.query_all(
                "SELECT revision, source, created_at FROM transcripts WHERE memory_id = ? ORDER BY revision DESC",
                (memory_id,),
            )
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
        self._require_memory(memory_id, owner_id)
        clean_mime = (mime_type or "").split(";")[0].strip().lower()
        if clean_mime not in ALLOWED_MIME:
            raise ServiceError(415, "unsupported_media", "Use WAV, MP3, WebM, Ogg, AAC, or M4A audio.")
        if not data or len(data) > MAX_AUDIO_BYTES:
            raise ServiceError(413, "payload_too_large", "Audio file must be between 1 byte and 6 MiB.")
        used_row = self.db.query_one(
            """SELECT COALESCE(SUM(a.byte_size), 0) AS total
            FROM assets a JOIN memories m ON a.memory_id = m.id
            WHERE m.owner_id = ? AND m.deleted_at IS NULL""",
            (owner_id,),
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
        object_key = f"{asset_id}.{ext}"
        checksum, byte_size = self.blobs.put(object_key, data)
        if not self.blobs.verify(object_key, checksum):
            raise ServiceError(500, "integrity_failed", "Saved audio failed checksum verification.")
        ts = now_ms()
        self.db.execute(
            """INSERT INTO assets
            (id, memory_id, role, object_key, mime_type, byte_size, duration_ms, checksum, state, created_at)
            VALUES (?, ?, 'original', ?, ?, ?, ?, ?, 'verified', ?)""",
            (asset_id, memory_id, object_key, clean_mime, byte_size, duration_ms, checksum, ts),
        )
        self.db.execute("UPDATE memories SET updated_at=? WHERE id=?", (ts, memory_id))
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
        )
        if not row or row["deleted_at"] is not None or row["owner_id"] != owner_id:
            raise ServiceError(404, "not_found", "Audio asset not found.")
        return self.blobs.get(row["object_key"]), row["mime_type"]

    # ---------- Consent & transcription ----------
    def record_consent(self, memory_id: str, operation: str, granted: bool, owner_id: str = "local") -> None:
        self._require_memory(memory_id, owner_id)
        self.db.execute(
            """INSERT INTO consent_events (id, memory_id, actor_id, operation, granted, created_at)
            VALUES (?, ?, ?, ?, ?, ?)""",
            (_new_id("cns"), memory_id, owner_id, operation, 1 if granted else 0, now_ms()),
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
        self.db.execute("UPDATE derivatives SET stale=1 WHERE memory_id=?", (memory_id,))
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
        self.db.execute("UPDATE derivatives SET stale=1 WHERE memory_id=?", (memory_id,))
        self.db.execute("UPDATE translations SET stale=1 WHERE memory_id=?", (memory_id,))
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
        row = self._require_memory(memory_id, owner_id)
        tr = self.db.query_one(
            "SELECT * FROM transcripts WHERE memory_id = ? ORDER BY revision DESC LIMIT 1",
            (memory_id,),
        )
        if not tr:
            raise ServiceError(400, "no_transcript", "Add or transcribe text before organising.")
        target_kind = kind if kind in ALLOWED_KINDS else row["kind"]
        words = self.db.loads_json(tr["words_json"], [])
        phrases = self.db.loads_json(tr["phrases_json"], [])
        asset_id = tr["asset_id"]
        existing_fus = self.db.query_all("SELECT * FROM followups WHERE memory_id = ?", (memory_id,))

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
        cached_row = self.db.query_one("SELECT response_json, model FROM ai_cache WHERE cache_key = ?", (cache_key,))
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
                res_id = self._reserve_budget("organise", requested_model, est_llm, memory_id)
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
                    self._settle_budget(res_id, "error_unexpected", 0, 0.0)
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
                    self._settle_budget(res_id, "ok", coord["latency_ms"], actual_est_inr)
                elif provider_http_ok:
                    # HTTP 200 succeeded but parsing/validation failed: preserve latency & estimated cost
                    self._settle_budget(res_id, "fallback_after_http_200", coord["latency_ms"], actual_est_inr)
                else:
                    fb_reason = (coord.get("fallback_reason") or "").lower()
                    if "unavailable" in fb_reason or "timeout" in fb_reason:
                        self._settle_budget(res_id, "uncertain", 0, None)
                    else:
                        self._settle_budget(res_id, "fallback_offline", 0, 0.0)
            # NEVER cache fallback results as successful live responses
            should_cache = (
                model_used == requested_model
                and not coord.get("fallback_reason")
                and (target_kind not in ("recipe", "skill") or len(payload.get("steps") or []) > 0)
            )
            if should_cache:
                self.db.execute(
                    "INSERT OR REPLACE INTO ai_cache (cache_key, memory_id, operation, model, response_json, created_at) VALUES (?, ?, 'organise', ?, ?, ?)",
                    (cache_key, memory_id, model_used, json.dumps(payload, ensure_ascii=False), now_ms()),
                )

        ts = now_ms()
        self.db.execute("UPDATE derivatives SET stale=1 WHERE memory_id=?", (memory_id,))
        self.db.execute(
            """INSERT INTO derivatives
            (id, memory_id, kind, model, source_revision, payload_json, stale, approved, created_at)
            VALUES (?, ?, ?, ?, ?, ?, 0, 0, ?)""",
            (_new_id("drv"), memory_id, target_kind, model_used, row["revision"], json.dumps(payload, ensure_ascii=False), ts),
        )
        self.db.execute("UPDATE memories SET kind=?, updated_at=? WHERE id=?", (target_kind, ts, memory_id))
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
            sql += " AND is_sample = 0"
        mems = self.db.query_all(sql, tuple(params))
        records: list[dict[str, Any]] = []
        for m in mems:
            tr = self.db.query_one(
                "SELECT text, phrases_json FROM transcripts WHERE memory_id = ? ORDER BY revision DESC LIMIT 1",
                (m["id"],),
            )
            asset = self.db.query_one(
                "SELECT duration_ms FROM assets WHERE memory_id = ? ORDER BY created_at DESC LIMIT 1",
                (m["id"],),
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
        self.db.execute(
            """INSERT INTO followups
            (id, memory_id, field_name, question_text, language, status, created_at, updated_at)
            VALUES (?, ?, ?, ?, ?, 'open', ?, ?)""",
            (fid, memory_id, field_name[:80], q, language, ts, ts),
        )
        return self.db.query_one("SELECT * FROM followups WHERE id = ?", (fid,)) or {}

    def answer_followup(
        self,
        followup_id: str,
        answer_text: str,
        *,
        owner_id: str = "local",
        speaker_label: str = "Follow-up speaker",
        answer_memory_id: str | None = None,
    ) -> dict[str, Any]:
        fu = self.db.query_one(
            """SELECT f.* FROM followups f JOIN memories m ON f.memory_id = m.id
            WHERE f.id = ? AND m.owner_id = ? AND m.deleted_at IS NULL""",
            (followup_id, owner_id),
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
            # Save as a SEPARATE memory so the original recording stays intact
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
        )
        return self.db.query_one("SELECT * FROM followups WHERE id = ?", (followup_id,)) or {}

    def skip_followup(self, followup_id: str, *, owner_id: str = "local") -> dict[str, Any]:
        fu = self.db.query_one(
            """SELECT f.* FROM followups f JOIN memories m ON f.memory_id = m.id
            WHERE f.id = ? AND m.owner_id = ? AND m.deleted_at IS NULL""",
            (followup_id, owner_id),
        )
        if not fu:
            raise ServiceError(404, "not_found", "Follow-up question not found.")
        self.db.execute(
            "UPDATE followups SET status='skipped', updated_at=? WHERE id=?",
            (now_ms(), followup_id),
        )
        return self.db.query_one("SELECT * FROM followups WHERE id = ?", (followup_id,)) or {}

    def defer_followup(self, followup_id: str, *, owner_id: str = "local") -> dict[str, Any]:
        fu = self.db.query_one(
            """SELECT f.* FROM followups f JOIN memories m ON f.memory_id = m.id
            WHERE f.id = ? AND m.owner_id = ? AND m.deleted_at IS NULL""",
            (followup_id, owner_id),
        )
        if not fu:
            raise ServiceError(404, "not_found", "Follow-up question not found.")
        self.db.execute(
            "UPDATE followups SET status='later', updated_at=? WHERE id=?",
            (now_ms(), followup_id),
        )
        return self.db.query_one("SELECT * FROM followups WHERE id = ?", (followup_id,)) or {}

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
        tr = self.db.query_one(
            "SELECT * FROM transcripts WHERE memory_id = ? ORDER BY revision DESC LIMIT 1",
            (memory_id,),
        )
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
              AND model=? AND source_text_hash=? AND stale=0
            ORDER BY created_at DESC LIMIT 1""",
            (memory_id, owner_id, tr["revision"], target_language, model, src_hash),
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
            res_id = self._reserve_budget("translate", model, est_cost, memory_id)
            translated_text, latency_ms, diag = self.sarvam.translate_text(
                batched, src_lang, target_language, model=model
            )
        except ProviderError as e:
            if res_id:
                if e.status_code >= 500 or "timeout" in e.message.lower():
                    self._settle_budget(res_id, "uncertain", 0, None)
                else:
                    self._settle_budget(res_id, f"error_{e.status_code}", 0, 0.0)
            raise ServiceError(502 if e.status_code >= 400 else e.status_code, e.code, e.message) from e
        finally:
            self._release_inflight(memory_id, f"translate:{target_language}")

        final_cost = estimate_translate_inr(len(batched), conservative=False)
        self._settle_budget(res_id, "ok", latency_ms, final_cost)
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
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, 1, ?, ?, 0, ?)""",
            (
                tid, memory_id, owner_id, tr["revision"], src_lang, target_language,
                model, src_hash, translated_text, json.dumps(segments, ensure_ascii=False), now_ms(),
            ),
        )
        self.db.execute("UPDATE memories SET translation_target_language=? WHERE id=?", (target_language, memory_id))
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
        res_id = self._reserve_budget("speak_prompt", model, est_tts, memory_id)
        try:
            audio_b64, latency_ms, diag = self.sarvam.speak_prompt_bulbul(
                clean, target_language=language, speaker=chosen_speaker, model=model
            )
        except ProviderError as e:
            if e.status_code >= 500 or "timeout" in e.message.lower():
                self._settle_budget(res_id, "uncertain", 0, None)
            else:
                self._settle_budget(res_id, f"error_{e.status_code}", 0, 0.0)
            raise ServiceError(502, e.code, e.message) from e
        except Exception as e:
            self._settle_budget(res_id, "uncertain", 0, None)
            raise ServiceError(502, "provider_error", "Assistant voice unavailable.") from e
        final_cost = estimate_tts_inr(len(clean), conservative=False)
        self._settle_budget(res_id, "ok", latency_ms, final_cost)
        self.db.execute(
            """INSERT OR REPLACE INTO tts_cache
            (cache_key, owner_id, memory_id, language_code, model, speaker, text_hash, audio_base64, mime_type, created_at)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, 'audio/wav', ?)""",
            (cache_key, owner_id, memory_id, language, model, chosen_speaker, text_hash, audio_b64, now_ms()),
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
        mem_row = self.db.query_one(
            "SELECT COUNT(*) AS cnt FROM memories WHERE owner_id = ? AND is_sample = 0 AND deleted_at IS NULL",
            (owner_id,),
        )
        asset_row = self.db.query_one(
            """SELECT COALESCE(SUM(a.byte_size), 0) AS total, COUNT(*) AS asset_cnt
            FROM assets a JOIN memories m ON a.memory_id = m.id
            WHERE m.owner_id = ? AND m.deleted_at IS NULL""",
            (owner_id,),
        )
        tts_row = self.db.query_one(
            "SELECT COALESCE(SUM(LENGTH(audio_base64)), 0) AS b64_len, COUNT(*) AS cnt FROM tts_cache WHERE owner_id = ?",
            (owner_id,),
        )
        pending_jobs = self.db.query_one(
            "SELECT COUNT(*) AS cnt FROM deletion_jobs WHERE owner_id = ? AND status = 'pending'",
            (owner_id,),
        )
        active_grants = self.db.query_one(
            """SELECT COUNT(*) AS cnt FROM grants g JOIN memories m ON g.memory_id = m.id
            WHERE m.owner_id = ? AND m.deleted_at IS NULL AND g.revoked_at IS NULL""",
            (owner_id,),
        )
        audio_bytes = int((asset_row or {}).get("total") or 0)
        tts_est_bytes = int(((tts_row or {}).get("b64_len") or 0) * 3 // 4)
        quota_bytes = get_max_storage_bytes_per_user()
        return {
            "storage_mode": get_storage_mode(),
            "recording_count": int((mem_row or {}).get("cnt") or 0),
            "asset_count": int((asset_row or {}).get("asset_cnt") or 0),
            "audio_bytes": audio_bytes,
            "tts_cache_bytes_est": tts_est_bytes,
            "total_bytes": audio_bytes + tts_est_bytes,
            "quota_bytes": quota_bytes,
            "percent_used": round(min(100.0, ((audio_bytes + tts_est_bytes) / quota_bytes) * 100.0), 1) if quota_bytes else 0.0,
            "active_grants": int((active_grants or {}).get("cnt") or 0),
            "pending_deletion_jobs": int((pending_jobs or {}).get("cnt") or 0),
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
        )

    def revoke_all_grants(self, owner_id: str = "local") -> dict[str, Any]:
        ts = now_ms()
        cur = self.db.execute(
            """UPDATE grants SET revoked_at = ?
            WHERE revoked_at IS NULL AND memory_id IN (SELECT id FROM memories WHERE owner_id = ?)""",
            (ts, owner_id),
        )
        self._audit("revoke_all_grants", "ok", None, owner_id)
        return {"revoked_count": cur.rowcount or 0}

    def clear_ai_caches(self, owner_id: str = "local") -> dict[str, Any]:
        c1 = self.db.execute(
            "DELETE FROM ai_cache WHERE memory_id IS NULL OR memory_id IN (SELECT id FROM memories WHERE owner_id = ?)",
            (owner_id,),
        ).rowcount or 0
        c2 = self.db.execute("DELETE FROM stt_cache WHERE owner_id = ?", (owner_id,)).rowcount or 0
        c3 = self.db.execute("DELETE FROM tts_cache WHERE owner_id = ?", (owner_id,)).rowcount or 0
        self._audit("clear_ai_caches", "ok", None, owner_id)
        return {"cleared": True, "ai_cache_removed": c1, "stt_cache_removed": c2, "tts_cache_removed": c3}

    def export_memory(self, memory_id: str, owner_id: str = "local", *, include_audio: bool = False) -> dict[str, Any]:
        mem = self.get_memory(memory_id, owner_id=owner_id)
        if include_audio:
            assets_with_audio = []
            for a in self.db.query_all("SELECT id, object_key, mime_type, checksum, byte_size FROM assets WHERE memory_id = ?", (memory_id,)):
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
            "SELECT id FROM memories WHERE owner_id = ? AND is_sample = 0 AND deleted_at IS NULL ORDER BY created_at ASC",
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

    def _is_object_key_referenced(self, object_key: str, excluding_memory_id: str) -> bool:
        row = self.db.query_one(
            """SELECT COUNT(*) AS cnt FROM assets a JOIN memories m ON a.memory_id = m.id
            WHERE a.object_key = ? AND a.memory_id != ? AND m.deleted_at IS NULL""",
            (object_key, excluding_memory_id),
        )
        return int((row or {}).get("cnt") or 0) > 0

    def delete_memory(
        self,
        memory_id: str,
        owner_id: str = "local",
        *,
        delete_linked_followups: bool = False,
    ) -> dict[str, Any]:
        row = self._require_memory(memory_id, owner_id)
        if row["is_sample"]:
            raise ServiceError(400, "sample_protected", "Built-in demo samples cannot be deleted.")
        ts = now_ms()
        linked_fu_mems = self.db.query_all(
            "SELECT answer_memory_id FROM followups WHERE memory_id = ? AND answer_memory_id IS NOT NULL",
            (memory_id,),
        )
        assets = self.db.query_all("SELECT id, object_key, bucket FROM assets WHERE memory_id = ?", (memory_id,))
        self.db.execute("UPDATE memories SET deleted_at=?, updated_at=? WHERE id=?", (ts, ts, memory_id))
        self.db.execute("UPDATE grants SET revoked_at=? WHERE memory_id=? AND revoked_at IS NULL", (ts, memory_id))
        self.db.execute("DELETE FROM derivatives WHERE memory_id=?", (memory_id,))
        self.db.execute("DELETE FROM transcripts WHERE memory_id=?", (memory_id,))
        self.db.execute("DELETE FROM followups WHERE memory_id=?", (memory_id,))
        self.db.execute("DELETE FROM ai_cache WHERE memory_id=?", (memory_id,))
        self.db.execute("DELETE FROM stt_cache WHERE memory_id=?", (memory_id,))
        self.db.execute("DELETE FROM translations WHERE memory_id=?", (memory_id,))
        self.db.execute("DELETE FROM tts_cache WHERE memory_id=?", (memory_id,))
        self.db.execute("DELETE FROM search_index WHERE memory_id=?", (memory_id,))

        purged = 0
        retained_shared = 0
        pending_jobs: list[str] = []
        for a in assets:
            key = a["object_key"]
            bkt = a.get("bucket") or "bolpotli-originals"
            if self._is_object_key_referenced(key, memory_id):
                retained_shared += 1
                continue
            try:
                self.blobs.delete(key)
                purged += 1
            except Exception as e:
                jid = _new_id("del")
                self.db.execute(
                    """INSERT INTO deletion_jobs
                    (id, owner_id, memory_id, object_key, bucket, status, attempts, last_error, created_at, updated_at)
                    VALUES (?, ?, ?, ?, ?, 'pending', 1, ?, ?, ?)""",
                    (jid, owner_id, memory_id, key, bkt, str(e)[:240], ts, ts),
                )
                pending_jobs.append(jid)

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

        status = "pending_cleanup" if pending_jobs else "deleted"
        self._audit("delete_memory", status, memory_id, owner_id)
        return {
            "id": memory_id,
            "deleted": not pending_jobs,
            "status": status,
            "assets_purged": purged,
            "assets_retained_shared": retained_shared,
            "pending_deletion_jobs": pending_jobs,
            "linked_followups_deleted": deleted_followups,
        }

    def retry_deletion_jobs(self, owner_id: str | None = "local", *, force: bool = False) -> dict[str, Any]:
        """Retry pending deletion jobs with bounded exponential backoff.

        If owner_id is None, processes due jobs across all owners (background worker).
        """
        ts = now_ms()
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
        rows = self.db.query_all(
            "SELECT id FROM memories WHERE owner_id = ? AND is_sample = 0 AND deleted_at IS NULL",
            (owner_id,),
        )
        deleted_count = 0
        pending_count = 0
        for r in rows:
            res = self.delete_memory(r["id"], owner_id=owner_id, delete_linked_followups=False)
            if res["status"] == "pending_cleanup":
                pending_count += 1
            else:
                deleted_count += 1
        return {
            "status": "pending_cleanup" if pending_count else "deleted",
            "deleted_count": deleted_count,
            "pending_cleanup_count": pending_count,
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
            "SELECT id FROM memories WHERE owner_id = 'local' AND is_sample = 0 AND deleted_at IS NULL",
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
