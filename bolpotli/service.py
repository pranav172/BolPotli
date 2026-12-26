"""Domain service orchestrating memories, audio assets, revisions, AI, search, and sharing."""
from __future__ import annotations

import hashlib
import json
import secrets
import threading
import time
from typing import Any

from .config import ALLOWED_KINDS, ALLOWED_LLM_MODELS, ALLOWED_MIME, MAX_AUDIO_BYTES, get_daily_budget_inr, get_llm_model
from .coordinator import AgentCoordinator, make_cache_key
from .db import Database, now_ms
from .evidence import (
    build_phrases,
    deterministic_organise,
    ingest_words,
    normalize_text,
    search_phrases,
)
from .pricing import estimate_llm_inr, estimate_stt_inr, estimate_tts_inr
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

    def _reserve_budget(self, operation: str, product: str, estimated_inr: float, memory_id: str | None = None) -> str:
        """Atomically check daily budget and insert a 'reserved' ledger row BEFORE any external HTTP call."""
        budget = get_daily_budget_inr()
        day_start = int(time.time() // 86400) * 86400 * 1000
        res_id = _new_id("use")

        def _tx(cur):
            row = cur.execute(
                "SELECT COALESCE(SUM(estimated_inr), 0.0) FROM usage_ledger WHERE created_at >= ? AND status IN ('ok', 'reserved', 'uncertain')",
                (day_start,),
            ).fetchone()
            spent = float(row[0] or 0.0)
            if budget > 0 and (spent + estimated_inr) > budget:
                raise ServiceError(
                    429,
                    "budget_exceeded",
                    f"Daily estimated spending limit (₹{budget:.2f}) reached. Current est. spend: ₹{spent:.2f}.",
                )
            cur.execute(
                """INSERT INTO usage_ledger
                (id, memory_id, operation, product, status, latency_ms, estimated_inr, created_at)
                VALUES (?, ?, ?, ?, 'reserved', 0, ?, ?)""",
                (res_id, memory_id, operation, product, estimated_inr, now_ms()),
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
    def list_memories(self, owner_id: str = "local", include_samples: bool = True, kind: str | None = None) -> list[dict[str, Any]]:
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
                "transcript_preview": (tr["text"][:140] if tr else ""),
                "transcript_source": (tr["source"] if tr else None),
                "updated_at": r["updated_at"],
                "created_at": r["created_at"],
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

        self.db.execute(
            """INSERT INTO memories
            (id, owner_id, title, speaker_label, kind, language, is_sample, date_precision,
             approx_date, revision, notes, created_at, updated_at)
            VALUES (?, ?, ?, ?, ?, ?, 0, ?, ?, 1, ?, ?, ?)""",
            (mid, owner_id, title, speaker_label, kind, language, precision, approx_date, notes, ts, ts),
        )
        if transcript_text.strip():
            words = ingest_words(raw_words, transcript_text)
            phrases = build_phrases(words)
            self.db.execute(
                """INSERT INTO transcripts
                (id, memory_id, asset_id, revision, source, language, text, words_json, phrases_json, created_at)
                VALUES (?, ?, NULL, 1, ?, ?, ?, ?, ?, ?)""",
                (
                    _new_id("tr"), mid, transcript_source, language,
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
        result: dict[str, Any] = {
            "id": row["id"],
            "title": row["title"],
            "speaker_label": row["speaker_label"],
            "kind": row["kind"],
            "language": row["language"],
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

    # ---------- Optional Bulbul TTS prompt ----------
    def speak_followup(self, text: str, language: str = "hi-IN") -> dict[str, Any]:
        if not self.sarvam.configured:
            raise ServiceError(503, "offline", "Assistant voice requires a configured Sarvam API key.")
        est_tts = estimate_tts_inr(len(text), conservative=True)
        res_id = self._reserve_budget("speak_prompt", "bulbul:v2", est_tts, None)
        try:
            audio_b64, latency_ms = self.sarvam.speak_prompt_bulbul(text, target_language=language)
        except ProviderError as e:
            if e.status_code >= 500 or "timeout" in e.message.lower():
                self._settle_budget(res_id, "uncertain", 0, None)
            else:
                self._settle_budget(res_id, f"error_{e.status_code}", 0, 0.0)
            raise ServiceError(502, "provider_error", e.message) from e
        except Exception as e:
            self._settle_budget(res_id, "uncertain", 0, None)
            raise ServiceError(502, "provider_error", "Assistant voice unavailable.") from e
        self._settle_budget(res_id, "ok", latency_ms, estimate_tts_inr(len(text), conservative=False))
        return {"audio_base64": audio_b64, "mime_type": "audio/wav", "label": "Assistant voice (Bulbul) — not the speaker"}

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

    # ---------- Portable export & tombstoned delete ----------
    def export_memory(self, memory_id: str, owner_id: str = "local") -> dict[str, Any]:
        mem = self.get_memory(memory_id, owner_id=owner_id)
        return {
            "format": "bolpotli.export.v1",
            "exported_at": now_ms(),
            "memory": mem,
        }

    def delete_memory(self, memory_id: str, owner_id: str = "local") -> dict[str, Any]:
        row = self._require_memory(memory_id, owner_id)
        if row["is_sample"]:
            raise ServiceError(400, "sample_protected", "Built-in demo samples cannot be deleted.")
        ts = now_ms()
        assets = self.db.query_all("SELECT id, object_key FROM assets WHERE memory_id = ?", (memory_id,))
        self.db.execute("UPDATE memories SET deleted_at=?, updated_at=? WHERE id=?", (ts, ts, memory_id))
        self.db.execute("UPDATE grants SET revoked_at=? WHERE memory_id=? AND revoked_at IS NULL", (ts, memory_id))
        self.db.execute("DELETE FROM derivatives WHERE memory_id=?", (memory_id,))
        self.db.execute("DELETE FROM transcripts WHERE memory_id=?", (memory_id,))
        self.db.execute("DELETE FROM followups WHERE memory_id=?", (memory_id,))
        self.db.execute("DELETE FROM ai_cache WHERE memory_id=?", (memory_id,))
        self.db.execute("DELETE FROM stt_cache WHERE memory_id=?", (memory_id,))
        for a in assets:
            self.blobs.delete(a["object_key"])
        self._audit("delete_memory", "tombstoned", memory_id, owner_id)
        return {"id": memory_id, "deleted": True, "assets_purged": len(assets)}
