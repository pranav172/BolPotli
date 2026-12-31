"""Real Playwright E2E tests for workflow orchestration, bookmarks, draft recovery, and mini-player.
Uses mocked provider HTTP responses (zero paid API calls) and an isolated temporary SQLite DB.
"""
from __future__ import annotations

import json
import os
import tempfile
import threading
import unittest
from http.server import ThreadingHTTPServer
from pathlib import Path

from playwright.sync_api import sync_playwright

import server
from bolpotli.db import Database
from bolpotli.service import BolPotliService
from bolpotli.storage import LocalBlobStore


def _minimal_wav() -> bytes:
    """Valid tiny 0.1s 8kHz mono PCM WAV fixture."""
    import struct
    sr = 8000
    n = 800
    data = b"\x00\x00" * n
    hdr = struct.pack("<4sI4s4sIHHIIHH4sI", b"RIFF", 36 + len(data), b"WAVE", b"fmt ", 16, 1, 1, sr, sr * 2, 2, 16, b"data", len(data))
    return hdr + data


class TestWorkflowsBrowserE2E(unittest.TestCase):
    def setUp(self) -> None:
        self._td = tempfile.TemporaryDirectory()
        self._prev_env = {k: os.environ.get(k) for k in ("BOLPOTLI_STORAGE_MODE", "BOLPOTLI_DISABLE_DOTENV", "SARVAM_API_KEY", "NO_PROXY", "no_proxy")}
        os.environ["BOLPOTLI_STORAGE_MODE"] = "local"
        os.environ["BOLPOTLI_DISABLE_DOTENV"] = "1"
        os.environ["SARVAM_API_KEY"] = ""
        os.environ["NO_PROXY"] = "127.0.0.1,localhost"
        os.environ["no_proxy"] = "127.0.0.1,localhost"

        self.db = Database(str(Path(self._td.name) / "b.db"))
        self.blobs = LocalBlobStore(str(Path(self._td.name) / "m"))
        self.svc = BolPotliService(db=self.db, blobs=self.blobs)
        m = self.svc.create_memory(title="Audio Only Recipe", speaker_label="Maa", kind="recipe", language="hi-IN", owner_id="local")
        self.mem_id = m["id"]
        self.svc.attach_audio(self.mem_id, _minimal_wav(), "audio/wav", duration_ms=4000, owner_id="local")

        self._orig_svc = server._SERVICE
        self._orig_host = server.HOST
        server._SERVICE = self.svc
        self.httpd = ThreadingHTTPServer(("127.0.0.1", 0), server.App)
        self.port = self.httpd.server_address[1]
        server.HOST = f"127.0.0.1:{self.port}"
        self.thread = threading.Thread(target=self.httpd.serve_forever, daemon=True)
        self.thread.start()
        self.url = f"http://127.0.0.1:{self.port}/"

    def tearDown(self) -> None:
        self.httpd.shutdown()
        self.httpd.server_close()
        server._SERVICE = self._orig_svc
        server.HOST = self._orig_host
        self.db._conn.close()
        for k, v in self._prev_env.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v
        self._td.cleanup()

    def test_workflows_bookmarks_draft_and_mini_player(self) -> None:
        calls: list[str] = []
        fail_organise_once = {"flag": True}

        with sync_playwright() as p:
            browser = p.chromium.launch()
            page = browser.new_page(viewport={"width": 1280, "height": 800})
            page.on("dialog", lambda d: d.accept())

            def handle_route(route):
                u = route.request.url
                if f"/v1/memories/{self.mem_id}/plan" in u:
                    body = json.loads(route.request.post_data or "{}")
                    act = body.get("action", "organise")
                    if act == "organise" and "/transcribe" in calls:
                        route.fulfill(status=200, content_type="application/json", body=json.dumps({
                            "ready": True, "requires_consent": True, "label": "Organise",
                            "estimated_inr": 0.12, "steps": [{"step": "organise", "message": "Organising your recipe…"}],
                        }))
                        return
                    steps = [{"step": "transcribe", "message": "Turning speech into text…", "estimated_inr": 0.05}]
                    if act == "organise":
                        steps.append({"step": "organise", "message": "Organising your recipe…", "estimated_inr": 0.12})
                    elif act == "translate":
                        steps.append({"step": "translate", "message": "Translating your memory…", "estimated_inr": 0.08})
                    route.fulfill(status=200, content_type="application/json", body=json.dumps({
                        "ready": True, "requires_consent": True,
                        "label": f"Transcribe & {act.capitalize()}",
                        "estimated_inr": 0.17, "steps": steps,
                    }))
                    return
                if f"/v1/memories/{self.mem_id}/transcribe" in u:
                    calls.append("/transcribe")
                    route.fulfill(status=200, content_type="application/json", body=json.dumps({"ok": True, "transcript": "2 चम्मच जीरा डालना।"}))
                    return
                if f"/v1/memories/{self.mem_id}/organise" in u:
                    calls.append("/organise")
                    if fail_organise_once["flag"]:
                        fail_organise_once["flag"] = False
                        route.fulfill(status=500, content_type="application/json", body=json.dumps({"error": "Temporary AI error."}))
                        return
                    route.fulfill(status=200, content_type="application/json", body=json.dumps({"ok": True}))
                    return
                if f"/v1/memories/{self.mem_id}/translate" in u:
                    calls.append("/translate")
                    route.fulfill(status=200, content_type="application/json", body=json.dumps({"ok": True}))
                    return
                route.continue_()

            page.route("**/v1/memories/**", handle_route)
            page.goto(self.url, wait_until="networkidle")

            # 1. Audio-only -> Transcribe & Organise (organise fails first)
            r1 = page.evaluate(f"() => window.runMemoryWorkflow('{self.mem_id}', 'organise')")
            self.assertIsNone(r1)
            self.assertEqual(calls, ["/transcribe", "/organise"])

            # 2. Retry Organise -> does NOT re-transcribe!
            r2 = page.evaluate(f"() => window.runMemoryWorkflow('{self.mem_id}', 'organise')")
            self.assertTrue(r2 and r2.get("ok"))
            self.assertEqual(calls, ["/transcribe", "/organise", "/organise"])

            # 3. Transcribe & Translate
            r3 = page.evaluate(f"() => window.runMemoryWorkflow('{self.mem_id}', 'translate')")
            self.assertTrue(r3 and r3.get("ok"))
            self.assertEqual(calls[-2:], ["/transcribe", "/translate"])

            # 4. Open memory -> add timestamp bookmark -> verify persists across reload -> delete
            page.locator("text=Audio Only Recipe").first.click()
            page.wait_for_selector("#detail-bookmarks-box:not([hidden])")
            page.fill("#bm-label-input", "Tadka timing")
            page.click("#bm-add-btn")
            page.wait_for_timeout(120)
            self.assertIn("Tadka timing", page.locator("#bm-list").inner_text())
            page.reload(wait_until="networkidle")
            page.locator("text=Audio Only Recipe").first.click()
            page.wait_for_selector("#detail-bookmarks-box:not([hidden])")
            self.assertIn("Tadka timing", page.locator("#bm-list").inner_text())
            # Single underlying audio element verified
            self.assertEqual(page.locator("#detail-audio").count(), 1)
            page.locator("#bm-list button:has-text('Remove')").first.click()
            self.assertNotIn("Tadka timing", page.locator("#bm-list").inner_text())

            # 5. Recording draft recovery (IndexedDB) across reload -> Resume -> Discard
            page.evaluate("() => window.saveRecordingDraft({title:'Recovered Draft', speaker:'Maa', transcript:'Draft note text'})")
            page.wait_for_timeout(200)
            page.reload(wait_until="networkidle")
            page.click("#dnav-record")
            page.wait_for_selector("#rec-draft-banner:not([hidden])")
            page.click("#draft-resume-btn")
            page.wait_for_timeout(150)
            self.assertEqual(page.input_value("#rev-title"), "Recovered Draft")
            self.assertEqual(page.input_value("#rev-speaker"), "Maa")
            page.evaluate("() => window.clearRecordingDraft()")
            page.reload(wait_until="networkidle")
            page.click("#dnav-record")
            page.wait_for_timeout(200)
            self.assertTrue(page.locator("#rec-draft-banner").is_hidden())

            browser.close()


if __name__ == "__main__":
    unittest.main()
