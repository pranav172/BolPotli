"""Tests for Supabase refresh-token rotation, single-flight refresh, and /transcribe body draining."""
from __future__ import annotations

import http.client
import json
import os
import tempfile
import threading
import unittest
from http.server import ThreadingHTTPServer
from pathlib import Path
from unittest import mock

import server
from bolpotli.db import Database
from bolpotli.sarvam import SarvamClient
from bolpotli.service import BolPotliService
from bolpotli.storage import LocalBlobStore

try:
    from playwright.sync_api import sync_playwright
    HAS_PLAYWRIGHT = True
except ImportError:
    HAS_PLAYWRIGHT = False


class TestAuthLifecycleAndTranscribeDrain(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        root = Path(self.tmp.name)
        self.db = Database(root / "t.db")
        self.svc = BolPotliService(self.db, LocalBlobStore(root / "blobs"), SarvamClient("k"))
        self._prev_svc = server._SERVICE
        self._prev_host = server.HOST
        self._prev_key = server.KEY
        server.reset_service_for_tests(self.svc)
        server.KEY = "k"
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
        server.KEY = self._prev_key
        self.db.close()
        self.tmp.cleanup()

    def test_rejected_transcribe_drains_large_audio_and_returns_clean_401_json(self):
        big_audio = b"WEBM" + b"\x00" * 300_000
        with mock.patch.dict(os.environ, {"BOLPOTLI_STORAGE_MODE": "cloud"}, clear=False):
            c = http.client.HTTPConnection("127.0.0.1", self.port, timeout=10)
            c.request(
                "POST",
                "/transcribe",
                body=big_audio,
                headers={
                    "Content-Type": "audio/webm",
                    "Origin": f"http://127.0.0.1:{self.port}",
                    "X-BolPotli": "1",
                },
            )
            r = c.getresponse()
            body = json.loads(r.read().decode("utf-8"))
            c.close()
        self.assertEqual(r.status, 401)
        self.assertEqual(body.get("code"), "auth_required")

    @unittest.skipUnless(HAS_PLAYWRIGHT, "playwright not installed")
    def test_concurrent_requests_share_single_refresh_and_invalid_refresh_clears_session(self):
        with sync_playwright() as p:
            browser = p.chromium.launch()
            ctx = browser.new_context()
            page = ctx.new_page()

            refresh_calls = 0

            def handle_token(route):
                nonlocal refresh_calls
                refresh_calls += 1
                req_body = json.loads(route.request.post_data or "{}")
                if req_body.get("refresh_token") == "rt_valid":
                    route.fulfill(
                        status=200,
                        content_type="application/json",
                        body=json.dumps({
                            "access_token": "at_rotated_new",
                            "refresh_token": "rt_rotated_new",
                            "expires_in": 3600,
                            "user": {"email": "family@example.test"},
                        }),
                    )
                else:
                    route.fulfill(status=400, content_type="application/json", body='{"error":"invalid_grant"}')

            page.route("https://mock.supabase.co/auth/v1/token*", handle_token)
            seen_auth: list[str | None] = []
            page.on("request", lambda req: seen_auth.append(req.headers.get("authorization")) if "/v1/memories" in req.url else None)

            page.goto(self.base_url, wait_until="networkidle")
            seen_auth.clear()

            # 1. Expired access token + valid refresh token -> single refresh shared by 3 concurrent requests
            page.evaluate("""async () => {
                supabaseCfg = { url: 'https://mock.supabase.co', anonKey: 'sb_publishable_demo', configured: true };
                saveStoredSession({
                    access_token: 'at_expired',
                    refresh_token: 'rt_valid',
                    expires_at: Date.now() - 1000,
                    user: { email: 'family@example.test' },
                });
                await Promise.all([
                    apiFetch('/v1/memories?samples=0'),
                    apiFetch('/v1/memories?samples=0'),
                    apiFetch('/v1/memories?samples=0'),
                ]);
            }""")
            self.assertEqual(refresh_calls, 1)
            self.assertEqual(seen_auth, ["Bearer at_rotated_new", "Bearer at_rotated_new", "Bearer at_rotated_new"])

            # Verify rotated refresh_token was persisted
            saved = page.evaluate("() => JSON.parse(localStorage.getItem('bolpotli_auth_session'))")
            self.assertEqual(saved["refresh_token"], "rt_rotated_new")

            # 2. Invalid refresh token -> clears session & shows expired notice, sends NO Bearer header
            seen_auth.clear()
            page.evaluate("""async () => {
                saveStoredSession({
                    access_token: 'at_expired_2',
                    refresh_token: 'rt_invalid',
                    expires_at: Date.now() - 1000,
                    user: { email: 'family@example.test' },
                });
                await apiFetch('/v1/memories?samples=0');
            }""")
            self.assertEqual(refresh_calls, 2)
            self.assertEqual(seen_auth, [None])
            self.assertIsNone(page.evaluate("() => localStorage.getItem('bolpotli_auth_session')"))
            self.assertIn("session expired", page.locator("#status").inner_text().lower())
            self.assertTrue(page.locator("#rev-download-btn").count() == 1)
            browser.close()


if __name__ == "__main__":
    unittest.main()
