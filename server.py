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
import urllib.error
import urllib.parse
import urllib.request

from bolpotli.config import ALLOWED_MIME, DEFAULT_PORT, HOST_ADDR, MAX_AUDIO_BYTES, ROOT, get_daily_budget_inr, get_data_dir
from bolpotli.db import Database
from bolpotli.evidence import legacy_phrases_from_raw, time_ok  # noqa: F401
from bolpotli.pricing import estimate_stt_inr
from bolpotli.sarvam import SarvamClient, build_multipart_stt
from bolpotli.service import BolPotliService, ServiceError
from bolpotli.storage import LocalBlobStore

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
    return dict(
        transcript=j.get("transcript") or "",
        language=j.get("language_code"),
        rows=phrases(j.get("words")),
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
        if isinstance(data, (bytes, bytearray)):
            body = bytes(data)
            ct = content_type or "text/html; charset=utf-8"
        else:
            body = json.dumps(data, ensure_ascii=False).encode("utf-8")
            ct = content_type or "application/json; charset=utf-8"
        self.send_response(status)
        self._base_headers(ct, len(body))
        for k, v in (extra_headers or {}).items():
            self.send_header(k, v)
        self.end_headers()
        self.wfile.write(body)

    def _check_host(self) -> bool:
        return self.headers.get("Host") == HOST

    def _check_csrf(self) -> bool:
        return (
            self._check_host()
            and self.headers.get("Origin") == "http://" + HOST
            and self.headers.get("X-BolPotli") == "1"
        )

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
            self.send_response(206)
            self._base_headers(mime, len(chunk))
            self.send_header("Accept-Ranges", "bytes")
            self.send_header("Content-Range", f"bytes {start}-{end}/{total}")
            self.end_headers()
            self.wfile.write(chunk)
            return
        self.send_response(200)
        self._base_headers(mime, total)
        self.send_header("Accept-Ranges", "bytes")
        self.end_headers()
        self.wfile.write(data)

    # ---------- GET ----------
    def do_GET(self) -> None:
        if not self._check_host():
            return self.send(403, {})
        parsed = urllib.parse.urlsplit(self.path)
        path = parsed.path
        qs = urllib.parse.parse_qs(parsed.query)

        if path == "/":
            return self.send(200, (ROOT / "index.html").read_bytes(), "text/html; charset=utf-8")
        if path == "/mode":
            with CACHE_LOCK:
                calls = SESSION_API_CALLS
                cached_count = len(TRANSCRIBE_CACHE)
            svc = get_service()
            return self.send(200, {
                "configured": bool(KEY),
                "version": "0.7.0",
                "session_api_calls": calls,
                "cached_fingerprints": cached_count,
                "daily_spend_inr": svc.daily_spend_inr(),
                "daily_budget_inr": get_daily_budget_inr(),
            })

        svc = get_service()
        try:
            if path == "/v1/memories":
                kind = (qs.get("kind") or [None])[0]
                inc_samples = (qs.get("samples") or ["1"])[0] != "0"
                return self.send(200, {"memories": svc.list_memories(include_samples=inc_samples, kind=kind)})

            m = _match(r"/v1/memories/([a-zA-Z0-9_-]+)", path)
            if m:
                return self.send(200, svc.get_memory(m.group(1)))

            m = _match(r"/v1/memories/([a-zA-Z0-9_-]+)/export", path)
            if m:
                return self.send(200, svc.export_memory(m.group(1)))

            m = _match(r"/v1/assets/([a-zA-Z0-9_-]+)/play", path)
            if m:
                data, mime = svc.read_asset_bytes(m.group(1))
                return self._serve_audio_range(data, mime)

            m = _match(r"/v1/invites/([a-zA-Z0-9_-]+)", path)
            if m:
                return self.send(200, svc.resolve_invite(m.group(1)))

            if path == "/v1/usage":
                rows = svc.db.query_all(
                    "SELECT operation, product, status, latency_ms, estimated_inr, created_at FROM usage_ledger ORDER BY created_at DESC LIMIT 50"
                )
                total = sum(float(r["estimated_inr"] or 0.0) for r in rows)
                return self.send(200, {"events": rows, "estimated_total_inr": round(total, 4)})

            self.send(404, {"error": "Not found."})
        except ServiceError as e:
            self._send_error(e)

    # ---------- POST ----------
    def do_POST(self) -> None:
        if not self._check_csrf():
            return self.send(403, {"error": "Open the local page again."})
        path = urllib.parse.urlsplit(self.path).path
        global SESSION_API_CALLS

        # Legacy Day 1 endpoint preserved verbatim
        if path == "/transcribe":
            if not KEY:
                return self.send(503, {"error": "Restart the local server with a key."})
            try:
                n = int(self.headers.get("Content-Length", "0"))
            except ValueError:
                n = 0
            kind = self.headers.get_content_type()
            if kind not in TYPES or not 0 < n <= MAX:
                return self.send(400, {"error": "Use a short audio file under 6 MiB."})
            if not BUSY.acquire(False):
                return self.send(429, {"error": "One clip is processing. Please wait."})
            res_id = ""
            try:
                data = self.rfile.read(n)
                if len(data) != n:
                    return self.send(400, {"error": "Upload interrupted."})
                digest = hashlib.sha256(data).hexdigest()
                svc_budget = get_service()
                cache_key = svc_budget.make_stt_cache_key(digest, owner_id="local", model="saaras:v4", language="")
                # Check persistent SQLite cache first (survives server restarts)
                persistent_hit = svc_budget.get_stt_cache(cache_key, owner_id="local")
                if persistent_hit is not None:
                    return self.send(200, persistent_hit, extra_headers={"X-BolPotli-Cache": "HIT"})
                with CACHE_LOCK:
                    if digest in TRANSCRIBE_CACHE:
                        TRANSCRIBE_CACHE.move_to_end(digest)
                        return self.send(200, dict(TRANSCRIBE_CACHE[digest]), extra_headers={"X-BolPotli-Cache": "HIT"})
                res_id = svc_budget._reserve_budget("transcribe_legacy", "saaras:v4", estimate_stt_inr(None, conservative=True), None)
                result = transcribe(data, kind)
                svc_budget._settle_budget(res_id, "ok", 0, estimate_stt_inr(None, conservative=False))
                svc_budget.put_stt_cache(cache_key, digest, result, owner_id="local", memory_id=None, model="saaras:v4", language="")
                with CACHE_LOCK:
                    SESSION_API_CALLS += 1
                    TRANSCRIBE_CACHE[digest] = dict(result)
                    TRANSCRIBE_CACHE.move_to_end(digest)
                    while len(TRANSCRIBE_CACHE) > CACHE_MAX:
                        TRANSCRIBE_CACHE.popitem(last=False)
                cache_header = {"X-BolPotli-Cache": "MISS"}
            except ServiceError as se:
                return self.send(se.status, {"error": se.message, "code": se.code})
            except urllib.error.HTTPError as e:
                if res_id:
                    if e.code >= 500:
                        get_service()._settle_budget(res_id, "uncertain", 0, None)
                    else:
                        get_service()._settle_budget(res_id, f"error_{e.code}", 0, 0.0)
                message = {
                    400: "Check clip format and duration.",
                    401: "Check the server key.",
                    403: "Check account access.",
                    402: "Check remaining credits.",
                    422: "Check clip format and duration.",
                    429: "Rate limited. Wait before retrying.",
                }.get(e.code, "Service unavailable.")
                return self.send(502, {"error": f"Sarvam HTTP {e.code}. " + message})
            except Exception:
                if res_id:
                    get_service()._settle_budget(res_id, "uncertain", 0, None)
                return self.send(502, {"error": "Transcription unavailable. Keep your original and try later."})
            finally:
                BUSY.release()
            return self.send(200, result, extra_headers=cache_header)

        svc = get_service()
        try:
            if path == "/v1/memories":
                idem = (self.headers.get("X-Idempotency-Key") or "").strip()[:120]
                if idem:
                    prev = svc.db.query_one("SELECT response_json, status_code FROM idempotency_keys WHERE idem_key = ? AND endpoint = '/v1/memories'", (idem,))
                    if prev:
                        return self.send(prev["status_code"], json.loads(prev["response_json"]))
                body = self._read_json()
                mem = svc.create_memory(
                    title=body.get("title", "Untitled memory"),
                    speaker_label=body.get("speaker_label", "Unnamed speaker"),
                    kind=body.get("kind", "plain"),
                    language=body.get("language", ""),
                    notes=body.get("notes", ""),
                    transcript_text=body.get("transcript_text", ""),
                    raw_words=body.get("words"),
                    approx_date=body.get("approx_date"),
                )
                if idem:
                    svc.db.execute(
                        "INSERT OR IGNORE INTO idempotency_keys (idem_key, endpoint, response_json, status_code, created_at) VALUES (?, '/v1/memories', ?, 201, ?)",
                        (idem, json.dumps(mem, ensure_ascii=False), 0),
                    )
                return self.send(201, mem)

            m = _match(r"/v1/memories/([a-zA-Z0-9_-]+)/audio", path)
            if m:
                data, mime = self._read_binary()
                dur_hdr = self.headers.get("X-Duration-Ms")
                dur = int(dur_hdr) if (dur_hdr and dur_hdr.isdigit()) else None
                asset = svc.attach_audio(m.group(1), data, mime, duration_ms=dur)
                return self.send(201, asset)

            m = _match(r"/v1/memories/([a-zA-Z0-9_-]+)/transcribe", path)
            if m:
                body = self._read_json()
                mem = svc.transcribe_memory(
                    m.group(1),
                    consent_granted=bool(body.get("consent")),
                    language_code=str(body.get("language_code") or ""),
                )
                return self.send(200, mem)

            m = _match(r"/v1/memories/([a-zA-Z0-9_-]+)/organise", path)
            if m:
                body = self._read_json()
                use_live = bool(body.get("use_live_llm", False))
                mem = svc.organise_memory(
                    m.group(1),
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
                body = self._read_json()
                res = svc.search(
                    str(body.get("query") or ""),
                    speaker_filter=body.get("speaker_filter"),
                    include_samples=bool(body.get("include_samples", True)),
                )
                return self.send(200, res)

            m = _match(r"/v1/memories/([a-zA-Z0-9_-]+)/followups", path)
            if m:
                body = self._read_json()
                fu = svc.add_followup(
                    m.group(1),
                    str(body.get("question_text") or ""),
                    field_name=str(body.get("field_name") or ""),
                    language=str(body.get("language") or "en-IN"),
                )
                return self.send(201, fu)

            m = _match(r"/v1/followups/([a-zA-Z0-9_-]+)/answer", path)
            if m:
                body = self._read_json()
                fu = svc.answer_followup(
                    m.group(1),
                    str(body.get("answer_text") or ""),
                    speaker_label=str(body.get("speaker_label") or "Follow-up speaker"),
                    answer_memory_id=body.get("answer_memory_id"),
                )
                return self.send(200, fu)

            m = _match(r"/v1/followups/([a-zA-Z0-9_-]+)/skip", path)
            if m:
                fu = svc.skip_followup(m.group(1))
                return self.send(200, fu)

            m = _match(r"/v1/followups/([a-zA-Z0-9_-]+)/defer", path)
            if m:
                fu = svc.defer_followup(m.group(1))
                return self.send(200, fu)

            if path == "/v1/assistant/speak":
                body = self._read_json()
                res = svc.speak_followup(str(body.get("text") or ""), str(body.get("language") or "hi-IN"))
                return self.send(200, res)

            m = _match(r"/v1/memories/([a-zA-Z0-9_-]+)/grants", path)
            if m:
                body = self._read_json()
                grant = svc.create_grant(
                    m.group(1),
                    recipient_label=str(body.get("recipient_label") or "Family listener"),
                    ttl_hours=int(body.get("ttl_hours") or 72),
                )
                return self.send(201, grant)

            self.send(404, {"error": "Not found."})
        except ServiceError as e:
            self._send_error(e)

    # ---------- PATCH ----------
    def do_PATCH(self) -> None:
        if not self._check_csrf():
            return self.send(403, {"error": "Open the local page again."})
        path = urllib.parse.urlsplit(self.path).path
        global SESSION_API_CALLS
        svc = get_service()
        try:
            m = _match(r"/v1/memories/([a-zA-Z0-9_-]+)", path)
            if m:
                body = self._read_json()
                mem = svc.update_memory_metadata(
                    m.group(1),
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
                )
                return self.send(200, mem)

            self.send(404, {"error": "Not found."})
        except ServiceError as e:
            self._send_error(e)

    # ---------- DELETE ----------
    def do_DELETE(self) -> None:
        if not self._check_csrf():
            return self.send(403, {"error": "Open the local page again."})
        path = urllib.parse.urlsplit(self.path).path
        global SESSION_API_CALLS
        svc = get_service()
        try:
            m = _match(r"/v1/memories/([a-zA-Z0-9_-]+)", path)
            if m:
                return self.send(200, svc.delete_memory(m.group(1)))

            m = _match(r"/v1/grants/([a-zA-Z0-9_-]+)", path)
            if m:
                return self.send(200, svc.revoke_grant(m.group(1)))

            self.send(404, {"error": "Not found."})
        except ServiceError as e:
            self._send_error(e)


if __name__ == "__main__":
    KEY = os.environ.get("SARVAM_API_KEY", "").strip() or getpass("Sarvam key (hidden, Enter for offline mode): ").strip()
    get_service()
    with ThreadingHTTPServer((HOST_ADDR, DEFAULT_PORT), App) as srv:
        print(f"Open http://{HOST}   |   " + ("Key configured" if KEY else "Offline") + "   |   Ctrl+C to stop")
        try:
            srv.serve_forever()
        except KeyboardInterrupt:
            print("\nBolPotli stopped cleanly.")
