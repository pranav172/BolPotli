"""BolPotli local server — Day 1 Saaras STT + full v1 archive, recipes, search & sharing."""
from __future__ import annotations

from getpass import getpass
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from collections import OrderedDict
import hashlib
import json
import os
from pathlib import Path
import re
import threading
import time
import urllib.error
import urllib.parse
import urllib.request

from bolpotli.auth import AuthError, AuthVerifier, AuthenticatedUser
from bolpotli.config import (
    ALLOWED_MIME,
    DEFAULT_PORT,
    HOST_ADDR,
    MAX_AUDIO_BYTES,
    ROOT,
    get_daily_budget_inr,
    get_data_dir,
    get_max_storage_bytes_per_user,
    get_storage_mode,
    get_supabase_config,
    get_user_daily_budget_inr,
    load_env_file,
)
from bolpotli.db import Database
from bolpotli.pg_db import PostgresDatabase
from bolpotli.evidence import legacy_phrases_from_raw, time_ok  # noqa: F401
from bolpotli.languages import list_languages
from bolpotli.intelligence import feature_enabled
from bolpotli.perf import get_tracker, perf_context
from bolpotli.pricing import estimate_stt_inr
from bolpotli.sarvam import SarvamClient, build_multipart_stt
from bolpotli.service import BolPotliService, ServiceError
from bolpotli.storage import LocalBlobStore, SupabaseStorageAdapter

_AUTH = AuthVerifier()

# ---- Day 1 backwards-compatible globals & helpers ----
HOST = f"{HOST_ADDR}:{DEFAULT_PORT}"
KEY = ""
MAX = MAX_AUDIO_BYTES
TYPES = ALLOWED_MIME
BUSY = threading.Lock()
TRANSCRIBE_CACHE: OrderedDict[str, dict] = OrderedDict()
CACHE_MAX = 256
CACHE_LOCK = threading.Lock()
SESSION_API_CALLS = 0

_SERVICE: BolPotliService | None = None
_SERVICE_LOCK = threading.Lock()


def get_service() -> BolPotliService:
    global _SERVICE
    with _SERVICE_LOCK:
        if _SERVICE is None:
            mode = get_storage_mode()
            if mode == "cloud":
                cfg = get_supabase_config()
                db_url = os.environ.get("DATABASE_URL", "").strip()
                if not (cfg["url"] and cfg["anon_key"] and cfg["service_role_key"] and db_url):
                    raise RuntimeError(
                        "Cloud mode fail-closed: DATABASE_URL, SUPABASE_URL, SUPABASE_ANON_KEY, and "
                        "SUPABASE_SERVICE_ROLE_KEY are required. Refusing to fall back to local SQLite."
                    )
                pg_db = PostgresDatabase(db_url)
                worker_url = os.environ.get("BOLPOTLI_WORKER_DATABASE_URL", "").strip()
                worker_db = PostgresDatabase(worker_url) if worker_url else None
                supa_blobs = SupabaseStorageAdapter()
                _SERVICE = BolPotliService(pg_db, supa_blobs, SarvamClient(KEY), worker_db=worker_db)  # type: ignore[arg-type]
            else:
                data_dir = get_data_dir()
                db = Database(data_dir / "bolpotli.db")
                blobs = LocalBlobStore(data_dir / "blobs")
                _SERVICE = BolPotliService(db, blobs, SarvamClient(KEY))
        else:
            _SERVICE.sarvam.api_key = KEY
        return _SERVICE


def reset_service_for_tests(service: BolPotliService | None) -> None:
    global _SERVICE
    with _SERVICE_LOCK:
        _SERVICE = service


def phrases(words):
    return legacy_phrases_from_raw(words)


def multipart(content, kind):
    return build_multipart_stt(content, kind)


def transcribe(data, kind):
    body, ct = multipart(data, kind)
    req = urllib.request.Request(
        "https://api.sarvam.ai/speech-to-text",
        data=body,
        headers={"Content-Type": ct, "api-subscription-key": KEY},
    )
    with urllib.request.urlopen(req, timeout=35) as r:
        j = json.load(r)
    raw_words = j.get("words") if isinstance(j.get("words"), list) else []
    has_timed_words = any(
        isinstance(w, dict)
        and time_ok(w.get("start"))
        and time_ok(w.get("end"))
        and float(w.get("end")) > float(w.get("start"))
        for w in raw_words
    )
    return dict(
        transcript=j.get("transcript") or "",
        language=j.get("language_code"),
        words=raw_words,
        rows=phrases(raw_words),
        timestamp_granularity="word" if has_timed_words else "none",
    )


def _match(pattern: str, path: str):
    return re.fullmatch(pattern, path)


class App(BaseHTTPRequestHandler):
    def log_message(self, *_):
        pass

    def _base_headers(self, content_type: str, length: int) -> None:
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(length))
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Frame-Options", "DENY")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Referrer-Policy", "no-referrer")

    def send(self, status: int, data, content_type: str | None = None, extra_headers: dict[str, str] | None = None) -> None:
        tr = get_tracker()
        t_ser = time.perf_counter()
        if isinstance(data, (bytes, bytearray)):
            body = bytes(data)
            ct = content_type or "text/html; charset=utf-8"
        else:
            body = json.dumps(data, ensure_ascii=False, default=str).encode("utf-8")
            ct = content_type or "application/json; charset=utf-8"
        if tr is not None:
            tr.status = status
            tr.serialization_ms += (time.perf_counter() - t_ser) * 1000.0
            tr.response_bytes = len(body)
        try:
            self.send_response(status)
            self._base_headers(ct, len(body))
            allowed_origin = os.environ.get("BOLPOTLI_ALLOWED_ORIGIN", "").strip()
            if allowed_origin and self.headers.get("Origin") == allowed_origin:
                self.send_header("Access-Control-Allow-Origin", allowed_origin)
                self.send_header("Vary", "Origin")
            for k, v in (extra_headers or {}).items():
                self.send_header(k, v)
            self.end_headers()
            self.wfile.write(body)
        except (BrokenPipeError, ConnectionAbortedError, ConnectionResetError):
            # Browser cancelled an in-flight request (e.g. navigation or reload)
            pass

    def _check_host(self) -> bool:
        h = self.headers.get("Host")
        allowed = os.environ.get("BOLPOTLI_ALLOWED_ORIGIN", "").strip()
        if allowed:
            allowed_host = urllib.parse.urlsplit(allowed).netloc
            if allowed_host and h == allowed_host:
                return True
        return h == HOST

    def _check_csrf(self) -> bool:
        origin = self.headers.get("Origin")
        allowed = os.environ.get("BOLPOTLI_ALLOWED_ORIGIN", "").strip()
        origin_ok = (origin == "http://" + HOST) or (bool(allowed) and origin == allowed)
        return self._check_host() and origin_ok and self.headers.get("X-BolPotli") == "1"

    def _read_json(self) -> dict:
        try:
            n = int(self.headers.get("Content-Length", "0"))
        except ValueError:
            raise ServiceError(400, "bad_length", "Invalid content length.")
        if n <= 0 or n > 2 * 1024 * 1024:
            raise ServiceError(400, "bad_body", "Request body must be valid JSON under 2 MiB.")
        raw = self.rfile.read(n)
        try:
            obj = json.loads(raw.decode("utf-8"))
        except Exception as e:
            raise ServiceError(400, "invalid_json", "Invalid JSON payload.") from e
        if not isinstance(obj, dict):
            raise ServiceError(400, "invalid_json", "JSON body must be an object.")
        return obj

    def _read_binary(self) -> tuple[bytes, str]:
        try:
            n = int(self.headers.get("Content-Length", "0"))
        except ValueError:
            n = 0
        kind = self.headers.get_content_type()
        if kind not in TYPES or not 0 < n <= MAX:
            raise ServiceError(400, "bad_audio", "Use a short audio file under 6 MiB.")
        data = self.rfile.read(n)
        if len(data) != n:
            raise ServiceError(400, "upload_interrupted", "Upload interrupted.")
        return data, kind

    def _send_error(self, err: ServiceError) -> None:
        self.send(err.status, {"error": err.message, "code": err.code})

    def _serve_audio_range(self, data: bytes, mime: str) -> None:
        tr = get_tracker()
        total = len(data)
        rng = self.headers.get("Range")
        if rng and rng.startswith("bytes="):
            spec = rng[6:].split(",")[0].strip()
            parts = spec.split("-")
            try:
                start = int(parts[0]) if parts[0] else 0
                end = int(parts[1]) if (len(parts) > 1 and parts[1]) else total - 1
            except ValueError:
                return self.send(416, {"error": "Invalid Range header."})
            start = max(0, min(start, total - 1))
            end = max(start, min(end, total - 1))
            chunk = data[start : end + 1]
            try:
                self.send_response(206)
                self._base_headers(mime, len(chunk))
                self.send_header("Accept-Ranges", "bytes")
                self.send_header("Content-Range", f"bytes {start}-{end}/{total}")
                self.end_headers()
                self.wfile.write(chunk)
                if tr is not None:
                    tr.status = 206
                    tr.response_bytes = len(chunk)
            except (BrokenPipeError, ConnectionAbortedError, ConnectionResetError):
                if tr is not None:
                    tr.status = 499
            return
        try:
            self.send_response(200)
            self._base_headers(mime, total)
            self.send_header("Accept-Ranges", "bytes")
            self.end_headers()
            self.wfile.write(data)
            if tr is not None:
                tr.status = 200
                tr.response_bytes = total
        except (BrokenPipeError, ConnectionAbortedError, ConnectionResetError):
            if tr is not None:
                tr.status = 499

    def _resolve_user(self) -> AuthenticatedUser:
        return _AUTH.resolve_request_user(dict(self.headers.items()))

    def _block_guest_paid_ai(self, user: AuthenticatedUser) -> None:
        if user.is_guest:
            raise ServiceError(
                403,
                "guest_ai_restricted",
                "Sign in to use paid AI endpoints. Guest mode includes local recording and fictional demos.",
            )

    def _send_auth_error(self, err: AuthError) -> None:
        self.send(err.status, {"error": err.message, "code": err.code})

    # ---------- GET ----------
    def do_GET(self) -> None:
        parsed = urllib.parse.urlsplit(self.path)
        path = parsed.path
        if path == "/favicon.ico":
            fav = ROOT / "static" / "icons" / "favicon-32.png"
            if fav.is_file():
                return self.send(200, fav.read_bytes(), "image/png", extra_headers={"Cache-Control": "public, max-age=86400"})
            self.send_response(204)
            self.send_header("Cache-Control", "public, max-age=86400")
            self.end_headers()
            return
        if path == "/manifest.webmanifest":
            mf = ROOT / "manifest.webmanifest"
            if mf.is_file():
                return self.send(200, mf.read_bytes(), "application/manifest+json; charset=utf-8", extra_headers={"Cache-Control": "public, max-age=3600"})
        if path == "/sw.js":
            sw = ROOT / "sw.js"
            if sw.is_file():
                return self.send(200, sw.read_bytes(), "application/javascript; charset=utf-8", extra_headers={"Cache-Control": "no-cache", "Service-Worker-Allowed": "/"})
        if path.startswith("/static/icons/") or path.startswith("/static/brand/"):
            subdir = "icons" if path.startswith("/static/icons/") else "brand"
            asset_name = path[len(f"/static/{subdir}/"):]
            mime_map = {".png": "image/png", ".svg": "image/svg+xml", ".ico": "image/x-icon"}
            if re.fullmatch(r"[a-zA-Z0-9._-]+\.(?:png|svg|ico)", asset_name):
                asset_path = ROOT / "static" / subdir / asset_name
                if asset_path.is_file():
                    ct = mime_map.get(asset_path.suffix.lower(), "application/octet-stream")
                    return self.send(200, asset_path.read_bytes(), ct, extra_headers={"Cache-Control": "public, max-age=604800"})
            return self.send(404, {"error": "Asset not found."})
        if path in ("/healthz", "/health"):
            return self.send(200, {"status": "ok", "version": "0.8.0", "storage_mode": get_storage_mode()})
        if not self._check_host():
            return self.send(403, {})
        qs = urllib.parse.parse_qs(parsed.query)

        if path == "/":
            return self.send(200, (ROOT / "index.html").read_bytes(), "text/html; charset=utf-8")
        if path == "/mode":
            with CACHE_LOCK:
                calls = SESSION_API_CALLS
                cached_count = len(TRANSCRIBE_CACHE)
            cfg = get_supabase_config()
            mode = get_storage_mode()
            svc = get_service()
            return self.send(200, {
                "configured": bool(KEY),
                "version": "0.8.0",
                "storage_mode": mode,
                "embeddings_enabled": feature_enabled("BOLPOTLI_ENABLE_EMBEDDINGS"),
                "prism_enabled": feature_enabled("BOLPOTLI_ENABLE_PRISM"),
                "document_ai_enabled": feature_enabled("BOLPOTLI_ENABLE_DOCUMENT_AI"),
                "dictate_enabled": feature_enabled("BOLPOTLI_ENABLE_DICTATE"),
                "ask_generation_enabled": feature_enabled("BOLPOTLI_ENABLE_ASK_GENERATION"),
                "supabase_configured": bool(cfg["url"] and cfg["anon_key"]),
                "supabase_url": cfg["url"] if cfg["url"] else "",
                "supabase_anon_key": cfg["anon_key"] if cfg["anon_key"] else "",
                "session_api_calls": calls,
                "cached_fingerprints": cached_count,
                "daily_spend_inr": svc.daily_spend_inr(),
                "daily_budget_inr": get_daily_budget_inr(),
                "user_daily_budget_inr": get_user_daily_budget_inr(),
                "max_storage_mb_per_user": get_max_storage_bytes_per_user() // (1024 * 1024),
            })
        if path == "/v1/languages":
            return self.send(200, {"languages": list_languages()})

        m_inv_play = _match(r"/v1/invites/([a-zA-Z0-9_-]+)/assets/([a-zA-Z0-9_-]+)/play", path)
        if m_inv_play:
            try:
                data, mime = get_service().resolve_invite_asset(m_inv_play.group(1), m_inv_play.group(2))
                return self._serve_audio_range(data, mime)
            except ServiceError as e:
                return self._send_error(e)

        m_inv = _match(r"/v1/invites/([a-zA-Z0-9_-]+)", path)
        if m_inv:
            try:
                return self.send(200, get_service().resolve_invite(m_inv.group(1)))
            except ServiceError as e:
                return self._send_error(e)

        svc = get_service()
        with perf_context("GET", path):
            try:
                user = self._resolve_user()
                owner_id = user.owner_id
                if path == "/v1/storage/summary":
                    return self.send(200, svc.storage_summary(owner_id=owner_id))

                if path == "/v1/grants":
                    return self.send(200, {"grants": svc.list_grants(owner_id=owner_id)})

                if path == "/v1/export":
                    inc_audio = (qs.get("audio") or ["1"])[0] != "0"
                    return self.send(200, svc.export_archive(owner_id=owner_id, include_audio=inc_audio))

                if path == "/v1/memories":
                    kind = (qs.get("kind") or [None])[0]
                    inc_samples = (qs.get("samples") or ["1"])[0] != "0"
                    sort_by = (qs.get("sort") or ["updated_desc"])[0]
                    return self.send(200, {"memories": svc.list_memories(owner_id=owner_id, include_samples=inc_samples, kind=kind, sort=sort_by)})

                m = _match(r"/v1/memories/([a-zA-Z0-9_-]+)", path)
                if m:
                    return self.send(200, svc.get_memory(m.group(1), owner_id=owner_id))

                m = _match(r"/v1/memories/([a-zA-Z0-9_-]+)/export", path)
                if m:
                    inc_audio = (qs.get("audio") or ["1"])[0] != "0"
                    return self.send(200, svc.export_memory(m.group(1), owner_id=owner_id, include_audio=inc_audio))

                m = _match(r"/v1/assets/([a-zA-Z0-9_-]+)/play", path)
                if m:
                    data, mime = svc.read_asset_bytes(m.group(1), owner_id=owner_id)
                    return self._serve_audio_range(data, mime)

                m = _match(r"/v1/documents/jobs/([a-zA-Z0-9_-]+)", path)
                if m:
                    return self.send(200, svc.get_document_job(m.group(1), owner_id=owner_id))

                if path == "/v1/usage":
                    rows = svc.db.query_all(
                        "SELECT operation, product, status, latency_ms, estimated_inr, created_at FROM usage_ledger WHERE owner_id = ? ORDER BY created_at DESC LIMIT 50",
                        (owner_id,),
                        owner_id=owner_id,
                    )
                    total = sum(float(r["estimated_inr"] or 0.0) for r in rows)
                    return self.send(200, {"events": rows, "estimated_total_inr": round(total, 4)})

                self.send(404, {"error": "Not found."})
            except AuthError as ae:
                self._send_auth_error(ae)
            except ServiceError as e:
                self._send_error(e)
            except Exception as exc:
                import re as _re
                safe_msg = _re.sub(r"://[^@\s]+@", "://<redacted>@", str(exc))[:180]
                print(f"[BolPotli] 500 {type(exc).__name__}: {safe_msg}", flush=True)
                self.send(500, {"error": "A server error occurred. Your recording is safe.", "code": "internal_error"})

    # ---------- POST ----------
    def do_POST(self) -> None:
        if not self._check_csrf():
            return self.send(403, {"error": "Open the local page again."})
        path = urllib.parse.urlsplit(self.path).path
        global SESSION_API_CALLS

        # Legacy Day 1 endpoint preserved verbatim with stage-level sanitized diagnostics
        if path == "/transcribe":
            def _drain_and_send(status: int, payload: dict):
                # Drain bounded unread binary request body so Windows TCP sends clean HTTP JSON instead of RST (ERR_CONNECTION_RESET)
                try:
                    rem = int(self.headers.get("Content-Length", "0"))
                except ValueError:
                    rem = 0
                remaining = min(max(rem, 0), MAX)
                while remaining > 0:
                    chunk = self.rfile.read(min(remaining, 65536))
                    if not chunk:
                        break
                    remaining -= len(chunk)
                return self.send(status, payload, extra_headers={"Connection": "close"})

            if not KEY:
                return _drain_and_send(503, {"error": "Restart the local server with a key."})
            stage = "audio_validation"
            req_owner = ""
            res_id = ""
            try:
                n = int(self.headers.get("Content-Length", "0"))
            except ValueError:
                n = 0
            kind = self.headers.get_content_type()
            if kind not in TYPES or not 0 < n <= MAX:
                return _drain_and_send(400, {"error": "Use a short audio file under 6 MiB."})
            if not BUSY.acquire(False):
                return _drain_and_send(429, {"error": "One clip is processing. Please wait."})
            try:
                stage = "auth"
                user = self._resolve_user()
                self._block_guest_paid_ai(user)
                req_owner = user.owner_id
                if get_storage_mode() == "cloud" and (not req_owner or req_owner == "local"):
                    raise AuthError(401, "auth_required", "Verified cloud user identity is required.")

                stage = "audio_validation"
                data = self.rfile.read(n)
                if len(data) != n:
                    return self.send(400, {"error": "Upload interrupted."})
                digest = hashlib.sha256(data).hexdigest()
                svc_budget = get_service()

                stage = "stt_cache_lookup"
                cache_key = svc_budget.make_stt_cache_key(digest, owner_id=req_owner, model="saaras:v4", language="")
                persistent_hit = svc_budget.get_stt_cache(cache_key, owner_id=req_owner)
                if persistent_hit is not None:
                    return self.send(200, persistent_hit, extra_headers={"X-BolPotli-Cache": "HIT"})
                with CACHE_LOCK:
                    if digest in TRANSCRIBE_CACHE:
                        TRANSCRIBE_CACHE.move_to_end(digest)
                        return self.send(200, dict(TRANSCRIBE_CACHE[digest]), extra_headers={"X-BolPotli-Cache": "HIT"})

                stage = "budget_reserve"
                res_id = svc_budget._reserve_budget("transcribe_legacy", "saaras:v4", estimate_stt_inr(None, conservative=True), None, owner_id=req_owner)

                stage = "sarvam_http"
                result = transcribe(data, kind)

                stage = "budget_settle"
                svc_budget._settle_budget(res_id, "ok", 0, estimate_stt_inr(None, conservative=False), owner_id=req_owner)

                stage = "stt_cache_write"
                svc_budget.put_stt_cache(cache_key, digest, result, owner_id=req_owner, memory_id=None, model="saaras:v4", language="")
                with CACHE_LOCK:
                    SESSION_API_CALLS += 1
                    TRANSCRIBE_CACHE[digest] = dict(result)
                    TRANSCRIBE_CACHE.move_to_end(digest)
                    while len(TRANSCRIBE_CACHE) > CACHE_MAX:
                        TRANSCRIBE_CACHE.popitem(last=False)
                cache_header = {"X-BolPotli-Cache": "MISS"}
                stage = "json_serialize"
                return self.send(200, result, extra_headers=cache_header)
            except AuthError as ae:
                if stage == "auth":
                    return _drain_and_send(ae.status, {"error": ae.message, "code": ae.code})
                return self._send_auth_error(ae)
            except ServiceError as se:
                if stage == "auth":
                    return _drain_and_send(se.status, {"error": se.message, "code": se.code})
                return self.send(se.status, {"error": se.message, "code": se.code})
            except urllib.error.HTTPError as e:
                print(f"[BolPotli] /transcribe stage={stage} provider_http={e.code}", flush=True)
                if res_id and req_owner:
                    try:
                        if e.code >= 500:
                            get_service()._settle_budget(res_id, "uncertain", 0, None, owner_id=req_owner)
                        else:
                            get_service()._settle_budget(res_id, f"error_{e.code}", 0, 0.0, owner_id=req_owner)
                    except Exception:
                        pass
                message = {
                    400: "Check clip format and duration.",
                    401: "Check the server key.",
                    403: "Check account access.",
                    402: "Check remaining credits.",
                    422: "Check clip format and duration.",
                    429: "Rate limited. Wait before retrying.",
                }.get(e.code, "Service unavailable.")
                return self.send(502, {"error": f"Sarvam HTTP {e.code}. " + message})
            except Exception as exc:
                import traceback as _tb
                tb_last = _tb.extract_tb(exc.__traceback__)[-1] if exc.__traceback__ else None
                line_info = f"{Path(tb_last.filename).name}:{tb_last.lineno}" if tb_last else "unknown"
                sqlstate = getattr(exc, "sqlstate", None)
                print(
                    f"[BolPotli] /transcribe stage={stage} exc={type(exc).__name__} sqlstate={sqlstate} loc={line_info}",
                    flush=True,
                )
                if res_id and req_owner and stage == "sarvam_http":
                    try:
                        get_service()._settle_budget(res_id, "uncertain", 0, None, owner_id=req_owner)
                    except Exception:
                        pass
                if stage in ("stt_cache_lookup", "budget_reserve", "budget_settle", "stt_cache_write"):
                    return self.send(500, {"error": "Internal storage error during transcription. Your audio is safe.", "code": "internal_error", "stage": stage})
                return self.send(502, {"error": "Transcription unavailable. Keep your original and try later.", "stage": stage})
            finally:
                BUSY.release()

        svc = get_service()
        with perf_context("POST", path):
            return self._handle_post_v1(path, svc)

    def _handle_post_v1(self, path: str, svc: BolPotliService) -> None:
        global SESSION_API_CALLS
        try:
            if path == "/v1/memories":
                user = self._resolve_user()
                if get_storage_mode() == "cloud" and (not user.owner_id or user.owner_id == "local"):
                    raise AuthError(401, "auth_required", "Verified cloud user identity is required.")
                idem = (self.headers.get("X-Idempotency-Key") or "").strip()[:120]
                if idem:
                    prev = svc.db.query_one(
                        "SELECT response_json, status_code FROM idempotency_keys WHERE idem_key = ? AND endpoint = '/v1/memories'",
                        (idem,),
                        owner_id=user.owner_id,
                    )
                    if prev:
                        raw_resp = prev["response_json"]
                        return self.send(prev["status_code"], json.loads(raw_resp) if isinstance(raw_resp, str) else raw_resp)
                body = self._read_json()
                mem = svc.create_memory(
                    owner_id=user.owner_id,
                    title=body.get("title", "Untitled memory"),
                    speaker_label=body.get("speaker_label", "Unnamed speaker"),
                    kind=body.get("kind", "plain"),
                    language=body.get("language", ""),
                    selected_language=body.get("selected_language", ""),
                    detected_language=body.get("detected_language", ""),
                    notes=body.get("notes", ""),
                    transcript_text=body.get("transcript_text", ""),
                    transcript_source="saaras" if body.get("transcript_source") == "saaras" else "manual",
                    raw_words=body.get("words"),
                    approx_date=body.get("approx_date"),
                )
                if idem:
                    svc.db.execute(
                        "INSERT OR IGNORE INTO idempotency_keys (idem_key, owner_id, endpoint, response_json, status_code, created_at) VALUES (?, ?, '/v1/memories', ?, 201, ?)",
                        (idem, user.owner_id, json.dumps(mem, ensure_ascii=False), 0),
                        owner_id=user.owner_id,
                    )
                return self.send(201, mem)

            m = _match(r"/v1/memories/([a-zA-Z0-9_-]+)/audio", path)
            if m:
                user = self._resolve_user()
                data, mime = self._read_binary()
                dur_hdr = self.headers.get("X-Duration-Ms")
                dur = int(dur_hdr) if (dur_hdr and dur_hdr.isdigit()) else None
                asset = svc.attach_audio(m.group(1), data, mime, owner_id=user.owner_id, duration_ms=dur)
                return self.send(201, asset)

            m = _match(r"/v1/memories/([a-zA-Z0-9_-]+)/transcribe", path)
            if m:
                user = self._resolve_user()
                self._block_guest_paid_ai(user)
                body = self._read_json()
                mem = svc.transcribe_memory(
                    m.group(1),
                    owner_id=user.owner_id,
                    consent_granted=bool(body.get("consent")),
                    language_code=str(body.get("language_code") or ""),
                )
                return self.send(200, mem)

            m = _match(r"/v1/memories/([a-zA-Z0-9_-]+)/transcribe", path)
            if m:
                user = self._resolve_user()
                self._block_guest_paid_ai(user)
                body = self._read_json()
                res = svc.transcribe_memory(
                    m.group(1),
                    owner_id=user.owner_id,
                    consent_granted=bool(body.get("consent")),
                    language_code=str(body.get("language") or body.get("language_code") or ""),
                )
                return self.send(200, res)

            m = _match(r"/v1/memories/([a-zA-Z0-9_-]+)/plan", path)
            if m:
                user = self._resolve_user()
                body = self._read_json()
                res = svc.resolve_workflow_plan(
                    m.group(1),
                    str(body.get("action") or "organise"),
                    owner_id=user.owner_id,
                    target_language=str(body.get("target_language") or "en-IN"),
                )
                return self.send(200, res)

            m = _match(r"/v1/memories/([a-zA-Z0-9_-]+)/organise", path)
            if m:
                user = self._resolve_user()
                body = self._read_json()
                use_live = bool(body.get("use_live_llm", False))
                if use_live:
                    self._block_guest_paid_ai(user)
                mem = svc.organise_memory(
                    m.group(1),
                    owner_id=user.owner_id,
                    kind=body.get("kind"),
                    use_live_llm=use_live,
                )
                drv_data = (mem.get("derivative") or {}).get("data") or {}
                diag = drv_data.get("diagnostics") or {}
                # Count external Sarvam 105B attempts even if parsing/validation fell back after HTTP 200
                if use_live and not drv_data.get("cached") and diag.get("http_status") == 200:
                    with CACHE_LOCK:
                        SESSION_API_CALLS += 1
                return self.send(200, mem)

            if path == "/v1/search":
                user = self._resolve_user()
                body = self._read_json()
                res = svc.search(
                    str(body.get("query") or ""),
                    owner_id=user.owner_id,
                    speaker_filter=body.get("speaker_filter"),
                    include_samples=bool(body.get("include_samples", True)),
                )
                return self.send(200, res)

            m = _match(r"/v1/memories/([a-zA-Z0-9_-]+)/followups", path)
            if m:
                user = self._resolve_user()
                body = self._read_json()
                fu = svc.add_followup(
                    m.group(1),
                    str(body.get("question_text") or ""),
                    field_name=str(body.get("field_name") or ""),
                    language=str(body.get("language") or "en-IN"),
                    owner_id=user.owner_id,
                )
                return self.send(201, fu)

            m = _match(r"/v1/followups/([a-zA-Z0-9_-]+)/answer", path)
            if m:
                user = self._resolve_user()
                body = self._read_json()
                fu = svc.answer_followup(
                    m.group(1),
                    str(body.get("answer_text") or ""),
                    owner_id=user.owner_id,
                    speaker_label=str(body.get("speaker_label") or "Follow-up speaker"),
                    answer_memory_id=body.get("answer_memory_id"),
                )
                return self.send(200, fu)

            m = _match(r"/v1/followups/([a-zA-Z0-9_-]+)/skip", path)
            if m:
                user = self._resolve_user()
                fu = svc.skip_followup(m.group(1), owner_id=user.owner_id)
                return self.send(200, fu)

            m = _match(r"/v1/followups/([a-zA-Z0-9_-]+)/defer", path)
            if m:
                user = self._resolve_user()
                fu = svc.defer_followup(m.group(1), owner_id=user.owner_id)
                return self.send(200, fu)

            m = _match(r"/v1/memories/([a-zA-Z0-9_-]+)/translate", path)
            if m:
                user = self._resolve_user()
                self._block_guest_paid_ai(user)
                body = self._read_json()
                res = svc.translate_memory(
                    m.group(1),
                    str(body.get("target_language") or ""),
                    owner_id=user.owner_id,
                    model=str(body.get("model") or "sarvam-translate:v1"),
                    consent_granted=bool(body.get("consent")),
                )
                if not res.get("cached"):
                    with CACHE_LOCK:
                        SESSION_API_CALLS += 1
                return self.send(200, res)

            if path == "/v1/assistant/speak":
                user = self._resolve_user()
                self._block_guest_paid_ai(user)
                body = self._read_json()
                res = svc.speak_followup(
                    str(body.get("text") or ""),
                    str(body.get("language") or "hi-IN"),
                    owner_id=user.owner_id,
                    memory_id=body.get("memory_id"),
                    speaker=body.get("speaker"),
                    model=str(body.get("model") or "bulbul:v4-flash"),
                )
                if not res.get("cached"):
                    with CACHE_LOCK:
                        SESSION_API_CALLS += 1
                return self.send(200, res)

            m = _match(r"/v1/memories/([a-zA-Z0-9_-]+)/delete", path)
            if m:
                user = self._resolve_user()
                body = self._read_json()
                return self.send(
                    200,
                    svc.delete_memory(
                        m.group(1),
                        owner_id=user.owner_id,
                        delete_linked_followups=bool(body.get("delete_linked_followups")),
                    ),
                )

            if path == "/v1/deletion-jobs/retry":
                user = self._resolve_user()
                return self.send(200, svc.retry_deletion_jobs(owner_id=user.owner_id))

            if path == "/v1/cache/clear":
                user = self._resolve_user()
                return self.send(200, svc.clear_ai_caches(owner_id=user.owner_id))

            if path == "/v1/grants/revoke-all":
                user = self._resolve_user()
                return self.send(200, svc.revoke_all_grants(owner_id=user.owner_id))

            if path == "/v1/memories/delete-all":
                user = self._resolve_user()
                body = self._read_json()
                return self.send(
                    200,
                    svc.delete_all_recordings(
                        owner_id=user.owner_id,
                        confirm_text=str(body.get("confirm") or ""),
                    ),
                )

            if path == "/v1/account/delete":
                user = self._resolve_user()
                body = self._read_json()
                # NEVER trust X-Reauth-Confirmed or any client boolean.
                # Require server-verified recent sign-in timestamp from auth provider.
                recent_ok = user.has_recent_auth(max_age_seconds=300)
                auth_del = _AUTH.delete_supabase_user if user.provider == "supabase" else None
                return self.send(
                    200,
                    svc.delete_account(
                        owner_id=user.owner_id,
                        confirm_text=str(body.get("confirm") or ""),
                        reauth_confirmed=recent_ok,
                        auth_delete_fn=auth_del,
                    ),
                )

            if path == "/v1/migrate/local-to-cloud":
                user = self._resolve_user()
                body = self._read_json()
                return self.send(
                    200,
                    svc.migrate_local_to_cloud(
                        owner_id=user.owner_id,
                        consent_granted=bool(body.get("consent")),
                        target_storage=SupabaseStorageAdapter(),
                    ),
                )

            if path == "/v1/ask":
                user = self._resolve_user()
                body = self._read_json()
                use_emb = bool(body.get("use_embeddings"))
                use_prism = bool(body.get("use_prism"))
                use_gen = bool(body.get("use_generation"))
                if use_emb or use_prism or use_gen:
                    self._block_guest_paid_ai(user)
                return self.send(
                    200,
                    svc.intelligent_ask(
                        str(body.get("query") or ""),
                        owner_id=user.owner_id,
                        include_samples=bool(body.get("include_samples")),
                        use_embeddings=use_emb,
                        use_prism=use_prism,
                        use_generation=use_gen,
                        consent_granted=bool(body.get("consent")),
                        conversation_context=body.get("conversation_context") if isinstance(body.get("conversation_context"), dict) else None,
                    ),
                )

            if path == "/v1/documents/scan":
                user = self._resolve_user()
                self._block_guest_paid_ai(user)
                try:
                    n = int(self.headers.get("Content-Length", "0"))
                except ValueError:
                    n = 0
                mime = self.headers.get_content_type()
                if not 0 < n <= 10 * 1024 * 1024:
                    raise ServiceError(400, "bad_document", "Use a PDF, JPEG, or PNG file under 10 MiB.")
                raw_doc = self.rfile.read(n)
                consent_ok = self.headers.get("X-Consent") == "1"
                return self.send(202, svc.scan_document(raw_doc, mime, owner_id=user.owner_id, consent_granted=consent_ok))

            if path == "/v1/dictate":
                user = self._resolve_user()
                self._block_guest_paid_ai(user)
                data, mime = self._read_binary()
                consent_ok = self.headers.get("X-Consent") == "1"
                lang = str(self.headers.get("X-Language") or "auto").strip()
                d_mode = str(self.headers.get("X-Mode") or "transcribe").strip()
                return self.send(200, svc.dictate_journal(data, mime, owner_id=user.owner_id, language_code=lang, mode=d_mode, consent_granted=consent_ok))

            m = _match(r"/v1/memories/([a-zA-Z0-9_-]+)/grants", path)
            if m:
                user = self._resolve_user()
                body = self._read_json()
                grant = svc.create_grant(
                    m.group(1),
                    recipient_label=str(body.get("recipient_label") or "Family listener"),
                    ttl_hours=int(body.get("ttl_hours") or 72),
                    owner_id=user.owner_id,
                )
                return self.send(201, grant)

            self.send(404, {"error": "Not found."})
        except AuthError as ae:
            self._send_auth_error(ae)
        except ServiceError as e:
            self._send_error(e)
        except Exception as exc:
            import re as _re
            import traceback as _tb
            tb_last = _tb.extract_tb(exc.__traceback__)[-1] if exc.__traceback__ else None
            loc = f"{Path(tb_last.filename).name}:{tb_last.lineno}" if tb_last else "unknown"
            sqlstate = getattr(exc, "sqlstate", None)
            safe_msg = _re.sub(r"://[^@\s]+@", "://<redacted>@", str(exc))[:180]
            print(f"[BolPotli] 500 path={path} exc={type(exc).__name__} sqlstate={sqlstate} loc={loc}: {safe_msg}", flush=True)
            self.send(500, {"error": "A server error occurred. Your recording is safe.", "code": "internal_error"})

    # ---------- PATCH ----------
    def do_PATCH(self) -> None:
        if not self._check_csrf():
            return self.send(403, {"error": "Open the local page again."})
        path = urllib.parse.urlsplit(self.path).path
        global SESSION_API_CALLS
        svc = get_service()
        with perf_context("PATCH", path):
            return self._handle_patch_v1(path, svc)

    def _handle_patch_v1(self, path: str, svc: BolPotliService) -> None:
        try:
            user = self._resolve_user()
            m = _match(r"/v1/memories/([a-zA-Z0-9_-]+)", path)
            if m:
                body = self._read_json()
                mem = svc.update_memory_metadata(
                    m.group(1),
                    owner_id=user.owner_id,
                    expected_revision=body.get("expected_revision"),
                    title=body.get("title"),
                    speaker_label=body.get("speaker_label"),
                    kind=body.get("kind"),
                    language=body.get("language"),
                    notes=body.get("notes"),
                )
                return self.send(200, mem)

            m = _match(r"/v1/memories/([a-zA-Z0-9_-]+)/transcript", path)
            if m:
                body = self._read_json()
                if "expected_revision" not in body:
                    raise ServiceError(422, "missing_revision", "expected_revision is required.")
                mem = svc.edit_transcript(
                    m.group(1),
                    str(body.get("text") or ""),
                    expected_revision=int(body["expected_revision"]),
                    owner_id=user.owner_id,
                )
                return self.send(200, mem)

            self.send(404, {"error": "Not found."})
        except AuthError as ae:
            self._send_auth_error(ae)
        except ServiceError as e:
            self._send_error(e)
        except Exception as exc:
            import re as _re
            import traceback as _tb
            tb_last = _tb.extract_tb(exc.__traceback__)[-1] if exc.__traceback__ else None
            loc = f"{Path(tb_last.filename).name}:{tb_last.lineno}" if tb_last else "unknown"
            sqlstate = getattr(exc, "sqlstate", None)
            safe_msg = _re.sub(r"://[^@\s]+@", "://<redacted>@", str(exc))[:180]
            print(f"[BolPotli] 500 path={path} exc={type(exc).__name__} sqlstate={sqlstate} loc={loc}: {safe_msg}", flush=True)
            self.send(500, {"error": "A server error occurred. Your recording is safe.", "code": "internal_error"})

    # ---------- DELETE ----------
    def do_DELETE(self) -> None:
        if not self._check_csrf():
            return self.send(403, {"error": "Open the local page again."})
        path = urllib.parse.urlsplit(self.path).path
        global SESSION_API_CALLS
        svc = get_service()
        with perf_context("DELETE", path):
            return self._handle_delete_v1(path, svc)

    def _handle_delete_v1(self, path: str, svc: BolPotliService) -> None:
        try:
            user = self._resolve_user()
            m = _match(r"/v1/memories/([a-zA-Z0-9_-]+)", path)
            if m:
                return self.send(200, svc.delete_memory(m.group(1), owner_id=user.owner_id))

            m = _match(r"/v1/grants/([a-zA-Z0-9_-]+)", path)
            if m:
                return self.send(200, svc.revoke_grant(m.group(1), owner_id=user.owner_id))

            self.send(404, {"error": "Not found."})
        except AuthError as ae:
            self._send_auth_error(ae)
        except ServiceError as e:
            self._send_error(e)
        except Exception as exc:
            import re as _re
            import traceback as _tb
            tb_last = _tb.extract_tb(exc.__traceback__)[-1] if exc.__traceback__ else None
            loc = f"{Path(tb_last.filename).name}:{tb_last.lineno}" if tb_last else "unknown"
            sqlstate = getattr(exc, "sqlstate", None)
            safe_msg = _re.sub(r"://[^@\s]+@", "://<redacted>@", str(exc))[:180]
            print(f"[BolPotli] 500 path={path} exc={type(exc).__name__} sqlstate={sqlstate} loc={loc}: {safe_msg}", flush=True)
            self.send(500, {"error": "A server error occurred. Your recording is safe.", "code": "internal_error"})


if __name__ == "__main__":
    import signal
    import sys

    load_env_file()
    bind_host = os.environ.get("BOLPOTLI_BIND_HOST", HOST_ADDR).strip() or HOST_ADDR
    port = int(os.environ.get("PORT", str(DEFAULT_PORT)))
    if bind_host != HOST_ADDR:
        HOST = os.environ.get("BOLPOTLI_PUBLIC_HOST", f"{bind_host}:{port}").strip()
    non_interactive = (
        os.environ.get("BOLPOTLI_NON_INTERACTIVE") == "1"
        or os.environ.get("RENDER", "").lower() == "true"
        or not sys.stdin.isatty()
    )
    KEY = os.environ.get("SARVAM_API_KEY", "").strip() or (
        "" if non_interactive else getpass("Sarvam key (hidden, Enter for offline mode): ").strip()
    )
    svc = get_service()
    stop_worker = svc.start_deletion_worker(interval_seconds=30.0)
    with ThreadingHTTPServer((bind_host, port), App) as srv:
        srv.daemon_threads = True

        def _handle_sigterm(_signum, _frame):
            threading.Thread(target=srv.shutdown, daemon=True).start()

        if hasattr(signal, "SIGTERM"):
            signal.signal(signal.SIGTERM, _handle_sigterm)

        print(f"Open http://{HOST}   |   mode={get_storage_mode()}   |   " + ("Key configured" if KEY else "Offline") + "   |   Ctrl+C to stop", flush=True)
        try:
            srv.serve_forever()
        except KeyboardInterrupt:
            print("\nBolPotli stopped cleanly.", flush=True)
        finally:
            stop_worker.set()
            try:
                svc.db.close()
            except Exception:
                pass
            if svc.worker_db is not None:
                try:
                    svc.worker_db.close()
                except Exception:
                    pass
