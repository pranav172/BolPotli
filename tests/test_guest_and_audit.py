"""Audit & Guest E2E tests: fail-closed cloud mode, reauth, immediate revocation, backoff, IndexedDB."""
from __future__ import annotations

import os
import tempfile
import threading
import time
import unittest
from http.server import ThreadingHTTPServer
from pathlib import Path
from unittest import mock

import server
from bolpotli.auth import AuthenticatedUser
from bolpotli.db import Database
from bolpotli.sarvam import SarvamClient
from bolpotli.service import BolPotliService, ServiceError
from bolpotli.storage import LocalBlobStore

try:
    from playwright.sync_api import sync_playwright
    HAS_PLAYWRIGHT = True
except ImportError:
    HAS_PLAYWRIGHT = False


class AlwaysFailDeleteStore(LocalBlobStore):
    def delete(self, key: str, *, bucket: str = "") -> bool:
        raise RuntimeError("persistent cloud delete failure")


class TestCloudFailClosedAndSecurity(unittest.TestCase):
    def test_cloud_mode_fails_closed_without_config_or_postgres(self):
        prev = server._SERVICE
        server.reset_service_for_tests(None)
        try:
            with mock.patch.dict(
                os.environ,
                {
                    "BOLPOTLI_STORAGE_MODE": "cloud",
                    "DATABASE_URL": "",
                    "SUPABASE_URL": "",
                    "SUPABASE_ANON_KEY": "",
                    "SUPABASE_SERVICE_ROLE_KEY": "",
                },
                clear=False,
            ):
                with self.assertRaises(RuntimeError) as ctx:
                    server.get_service()
                self.assertIn("fail-closed", str(ctx.exception).lower())
        finally:
            server.reset_service_for_tests(prev)

    def test_has_recent_auth_rejects_missing_stale_and_local_bypass(self):
        now_ms = int(time.time() * 1000)
        fresh = AuthenticatedUser(owner_id="u1", provider="supabase", is_authenticated=True, auth_time_ms=now_ms - 5000)
        stale = AuthenticatedUser(owner_id="u1", provider="supabase", is_authenticated=True, auth_time_ms=now_ms - 600_000)
        local_u = AuthenticatedUser(owner_id="local", provider="local", is_authenticated=True, auth_time_ms=now_ms)
        missing_ts = AuthenticatedUser(owner_id="u1", provider="supabase", is_authenticated=True, auth_time_ms=None)
        self.assertTrue(fresh.has_recent_auth(max_age_seconds=300))
        self.assertFalse(stale.has_recent_auth(max_age_seconds=300))
        self.assertFalse(local_u.has_recent_auth(max_age_seconds=300))
        self.assertFalse(missing_ts.has_recent_auth(max_age_seconds=300))

    def test_invite_asset_stream_revokes_immediately(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            db = Database(root / "t.db")
            svc = BolPotliService(db, LocalBlobStore(root / "blobs"), SarvamClient(""))
            mem = svc.create_memory(owner_id="owner_1", title="Secret clip")
            asset = svc.attach_audio(mem["id"], b"RIFF" + b"0" * 64, "audio/wav", owner_id="owner_1")
            grant = svc.create_grant(mem["id"], recipient_label="Guest", owner_id="owner_1")
            data, mime = svc.resolve_invite_asset(grant["token"], asset["id"])
            self.assertEqual(mime, "audio/wav")
            self.assertTrue(data.startswith(b"RIFF"))

            svc.revoke_grant(grant["id"], owner_id="owner_1")
            with self.assertRaises(ServiceError) as ctx:
                svc.resolve_invite_asset(grant["token"], asset["id"])
            self.assertEqual(ctx.exception.status, 404)
            db.close()

    def test_durable_deletion_backoff_and_permanent_failure(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            db = Database(root / "t.db")
            store = AlwaysFailDeleteStore(root / "blobs")
            svc = BolPotliService(db, store, SarvamClient(""))
            mem = svc.create_memory(owner_id="u1", title="Retry me")
            svc.attach_audio(mem["id"], b"RIFF" + b"x" * 32, "audio/wav", owner_id="u1")
            res = svc.delete_memory(mem["id"], owner_id="u1")
            self.assertEqual(res["status"], "pending_cleanup")
            job = db.query_one("SELECT * FROM deletion_jobs WHERE id=?", (res["pending_deletion_jobs"][0],))
            self.assertEqual(job["attempts"], 1)

            # Force retry until max_attempts -> failed_permanent
            for _ in range(8):
                svc.retry_deletion_jobs(owner_id="u1", force=True)
            job_after = db.query_one("SELECT status, attempts FROM deletion_jobs WHERE id=?", (job["id"],))
            self.assertEqual(job_after["status"], "failed_permanent")
            self.assertGreaterEqual(job_after["attempts"], 8)
            db.close()


@unittest.skipUnless(HAS_PLAYWRIGHT, "playwright not installed")
class TestGuestIndexedDBE2E(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        root = Path(self.tmp.name)
        self.db = Database(root / "e2e.db")
        self.svc = BolPotliService(self.db, LocalBlobStore(root / "blobs"), SarvamClient(""))
        self._prev_svc = server._SERVICE
        self._prev_host = server.HOST
        server.reset_service_for_tests(self.svc)
        server.KEY = ""
        self.httpd = ThreadingHTTPServer(("127.0.0.1", 0), server.App)
        self.port = self.httpd.server_address[1]
        server.HOST = f"127.0.0.1:{self.port}"
        self.base_url = f"http://127.0.0.1:{self.port}"
        self.thread = threading.Thread(target=self.httpd.serve_forever, daemon=True)
        self.thread.start()

    def tearDown(self):
        self.httpd.shutdown()
        self.httpd.server_close()
        server.reset_service_for_tests(self._prev_svc)
        server.HOST = self._prev_host
        self.db.close()
        self.tmp.cleanup()

    def test_guest_indexeddb_persistence_and_zero_uploads(self):
        forbidden_calls: list[str] = []
        with sync_playwright() as p:
            browser = p.chromium.launch()
            ctx = browser.new_context(viewport={"width": 1280, "height": 800})
            page = ctx.new_page()

            def _track(req):
                if req.method == "POST" and ("/v1/memories" in req.url or "/transcribe" in req.url or "/v1/search" in req.url):
                    forbidden_calls.append(f"{req.method} {req.url}")
                if "/v1/memories/guest_" in req.url:
                    forbidden_calls.append(f"{req.method} {req.url}")

            page.on("request", _track)
            page.goto(self.base_url, wait_until="networkidle")
            # Switch to guest mode in Settings
            page.click("#settings-btn")
            page.click("#auth-guest-btn")
            page.wait_for_function("clientMode === 'guest'")

            # Save a guest recording directly through GuestDB + verify it survives reload
            page.evaluate("""async () => {
                const blob = new Blob(['RIFFtestdata'], {type: 'audio/wav'});
                await GuestDB.save({
                    id: 'guest_e2e_1',
                    title: 'Guest kitchen note',
                    speaker_label: 'Maa',
                    kind: 'recipe',
                    language: 'hi-IN',
                    notes: 'Keep flame low for jeera',
                    transcript_text: '',
                    audio_blob: blob,
                    mime_type: 'audio/wav',
                    byte_size: blob.size,
                    duration_ms: 2000,
                    is_guest: true,
                    created_at: Date.now(),
                    updated_at: Date.now(),
                });
            }""")
            page.reload(wait_until="networkidle")
            page.wait_for_function("document.body.innerText.includes('Guest kitchen note')")

            # Open saved guest recording into detail view (must NEVER call /v1/memories/guest_*)
            page.click('#personal-list button.mem-info:has-text("Guest kitchen note")')
            page.wait_for_selector("#detail-more-btn")
            page.click("#detail-more-btn")
            page.wait_for_selector("#detail-edit-btn:not([hidden])")
            self.assertIn("Guest kitchen note", page.locator("#detail-title").inner_text())
            self.assertTrue(page.locator("#detail-organise-btn").is_hidden())

            # Edit guest metadata inline and verify update persists across reload
            page.click("#detail-edit-btn")
            page.fill("#gedit-title", "Guest jeera tadka")
            page.fill("#gedit-notes", "Updated local note")
            page.click("#gedit-save-btn")
            page.wait_for_function("document.getElementById('detail-title')?.innerText === 'Guest jeera tadka'")
            page.reload(wait_until="networkidle")
            page.wait_for_function("document.body.innerText.includes('Guest jeera tadka')")

            # Local Ask search finds guest note with zero backend POSTs
            page.click("#dnav-ask")
            page.fill("#ask-input", "jeera")
            page.click('#ask-form button[type="submit"]')
            page.wait_for_function("document.getElementById('ask-results')?.innerText.includes('Guest jeera tadka')")

            # Verify zero guest data ever left the browser
            self.assertEqual(forbidden_calls, [], f"Unexpected guest network calls: {forbidden_calls}")

            # Delete guest recording
            page.evaluate("async () => { await GuestDB.remove('guest_e2e_1'); }")
            page.reload(wait_until="networkidle")
            self.assertNotIn("Guest jeera tadka", page.inner_text("body"))
            browser.close()

    def test_api_fetch_attaches_bearer_token_and_skips_expired(self):
        with sync_playwright() as p:
            browser = p.chromium.launch()
            ctx = browser.new_context()
            page = ctx.new_page()
            seen_auth: dict[str, str | None] = {}

            def _capture(req):
                if req.url.endswith("/transcribe") or req.url.endswith("/v1/memories"):
                    seen_auth[req.url.split("/")[-1]] = req.headers.get("authorization")

            page.on("request", _capture)
            page.goto(self.base_url, wait_until="networkidle")
            # Valid unexpired token -> MUST attach Bearer header
            page.evaluate("""async () => {
                localStorage.setItem('bolpotli_auth_session', JSON.stringify({
                    access_token: 'tok_valid_abc',
                    expires_at: Date.now() + 60000,
                    user: { email: 'u@example.test' }
                }));
                await apiFetch('/transcribe', { method: 'POST', headers: { 'Content-Type': 'audio/wav', 'X-BolPotli': '1' }, body: new Blob(['RIFF']) });
                await apiFetch('/v1/memories', { method: 'POST', headers: { 'Content-Type': 'application/json', 'X-BolPotli': '1' }, body: JSON.stringify({ title: 'Test' }) });
            }""")
            self.assertEqual(seen_auth.get("transcribe"), "Bearer tok_valid_abc")
            self.assertEqual(seen_auth.get("memories"), "Bearer tok_valid_abc")

            # Expired token -> MUST NOT attach Authorization header
            seen_auth.clear()
            page.evaluate("""async () => {
                localStorage.setItem('bolpotli_auth_session', JSON.stringify({
                    access_token: 'tok_expired_xyz',
                    expires_at: Date.now() - 5000,
                    user: { email: 'u@example.test' }
                }));
                await apiFetch('/transcribe', { method: 'POST', headers: { 'Content-Type': 'audio/wav', 'X-BolPotli': '1' }, body: new Blob(['RIFF']) });
            }""")
            self.assertIsNone(seen_auth.get("transcribe"))
            browser.close()


if __name__ == "__main__":
    unittest.main()
