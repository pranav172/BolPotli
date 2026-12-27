"""Regression tests for Organise steps on a REAL personal Hindi recipe (zero live API calls)."""
from __future__ import annotations

import tempfile
import threading
import unittest
from pathlib import Path
from unittest.mock import patch

from playwright.sync_api import sync_playwright

import server
from bolpotli.db import Database
from bolpotli.sarvam import ProviderError, SarvamClient
from bolpotli.service import BolPotliService
from bolpotli.storage import LocalBlobStore


class TestOrganisePersonalMemoryE2E(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        base = Path(self.tmp.name)
        self.db = Database(base / "reg.db")
        self.blobs = LocalBlobStore(base / "blobs")
        self.sarvam = SarvamClient("mock-key")
        self.svc = BolPotliService(self.db, self.blobs, self.sarvam)
        server.reset_service_for_tests(self.svc)
        server.KEY = "mock-key"
        self.httpd = server.ThreadingHTTPServer(("127.0.0.1", 0), server.App)
        self.port = self.httpd.server_address[1]
        server.HOST = f"127.0.0.1:{self.port}"
        threading.Thread(target=self.httpd.serve_forever, daemon=True).start()
        self.url = f"http://127.0.0.1:{self.port}"

        self.mem = self.svc.create_memory(
            title="Recipe",
            speaker_label="Maa",
            kind="recipe",
            language="hi-IN",
            transcript_text="पहले दो कट्टे आलू डालो। फिर थोड़ा सा सरसों का तेल डालो। फिर दो कट्टे हरी मिर्च डालो। पापा को ऐसा ही पसंद है।",
            raw_words=[
                {"text": "पहले", "start": 1.0, "end": 1.4},
                {"text": "दो", "start": 1.4, "end": 1.7},
                {"text": "कट्टे", "start": 1.7, "end": 2.1},
                {"text": "आलू", "start": 2.1, "end": 2.4},
                {"text": "डालो।", "start": 2.4, "end": 2.9},
                {"text": "फिर", "start": 5.0, "end": 5.3},
                {"text": "थोड़ा", "start": 5.3, "end": 5.7},
                {"text": "सा", "start": 5.7, "end": 5.9},
                {"text": "सरसों", "start": 5.9, "end": 6.4},
                {"text": "का", "start": 6.4, "end": 6.6},
                {"text": "तेल", "start": 6.6, "end": 6.9},
                {"text": "डालो।", "start": 6.9, "end": 7.4},
                {"text": "फिर", "start": 8.0, "end": 8.3},
                {"text": "दो", "start": 8.3, "end": 8.6},
                {"text": "कट्टे", "start": 8.6, "end": 9.0},
                {"text": "हरी", "start": 9.0, "end": 9.3},
                {"text": "मिर्च", "start": 9.3, "end": 9.7},
                {"text": "डालो।", "start": 9.7, "end": 10.2},
                {"text": "पापा", "start": 12.0, "end": 12.4},
                {"text": "को", "start": 12.4, "end": 12.6},
                {"text": "ऐसा", "start": 12.6, "end": 12.9},
                {"text": "ही", "start": 12.9, "end": 13.1},
                {"text": "पसंद", "start": 13.1, "end": 13.5},
                {"text": "है।", "start": 13.5, "end": 13.9},
            ],
        )

    def tearDown(self) -> None:
        self.httpd.shutdown()
        self.httpd.server_close()
        server.reset_service_for_tests(None)
        server.HOST = "127.0.0.1:8765"
        server.KEY = ""
        self.db.close()
        self.tmp.cleanup()

    def test_organise_dialog_local_cached_fallback_and_reload(self):
        with sync_playwright() as p:
            browser = p.chromium.launch()
            page = browser.new_page(viewport={"width": 1280, "height": 800})
            page.goto(self.url, wait_until="networkidle")

            # Open the real personal memory
            page.click('#personal-list button.mem-info:has-text("Recipe")')
            page.wait_for_selector("#view-detail:not([hidden])")
            self.assertTrue(page.locator("#tab-recipe").is_hidden())

            # 1. Cancel performs NO processing
            page.click("#detail-organise-btn")
            page.wait_for_selector("#organise-dialog[open]")
            self.assertTrue(page.locator("#org-live-btn").is_visible())
            self.assertTrue(page.locator("#org-local-btn").is_visible())
            page.click("#org-cancel-btn")
            self.assertTrue(page.locator("#tab-recipe").is_hidden())

            # 2. Organise locally shows Recipe tab, auto-selects it, renders steps + follow-up + feedback
            page.click("#detail-organise-btn")
            page.click("#org-local-btn")
            page.wait_for_selector("#tab-recipe:not([hidden])")
            self.assertEqual(page.locator("#tab-recipe").get_attribute("aria-selected"), "true")
            self.assertIn("Recipe organised successfully", page.locator("#detail-feedback").inner_text())
            self.assertIn("पहले दो कट्टे आलू डालो।", page.locator("#detail-steps").inner_text())
            self.assertIn("0:01", page.locator("#detail-steps").inner_text())
            self.assertFalse(page.locator("#detail-followup").is_hidden())
            self.assertIn("सरसों का तेल कितना डालना है?", page.locator("#detail-followup").inner_text())

            # 3. Cached second run shows cached message
            page.click("#detail-organise-btn")
            page.click("#org-local-btn")
            page.wait_for_function("document.getElementById('detail-feedback')?.innerText.includes('Loaded previously organised recipe')", timeout=5000)
            self.assertIn("Loaded previously organised recipe", page.locator("#detail-feedback").inner_text())

            # 4. Reload persists Recipe tab & steps
            page.reload(wait_until="networkidle")
            page.click('#personal-list button.mem-info:has-text("Recipe")')
            page.wait_for_selector("#tab-recipe:not([hidden])")
            self.assertEqual(page.locator("#tab-recipe").get_attribute("aria-selected"), "true")
            self.assertIn("सरसों का तेल कितना डालना है?", page.locator("#detail-followup").inner_text())

            # 5. Provider failure falls back cleanly with visible banner
            with patch.object(self.sarvam, "organise_with_105b", side_effect=ProviderError(502, "Timeout", True)):
                page.click("#detail-organise-btn")
                page.click("#org-live-btn")
                page.wait_for_function("document.getElementById('detail-feedback')?.innerText.includes('AI unavailable')", timeout=5000)
                self.assertIn("AI unavailable. Showing locally organised steps.", page.locator("#detail-feedback").inner_text())
                self.assertFalse(page.locator("#tab-recipe").is_hidden())

            browser.close()

    def test_empty_105b_steps_rejected_and_not_cached(self):
        with patch.object(self.sarvam, "_post_json", return_value=({"choices": [{"message": {"content": '{"steps":[]}'}}]}, 50)):
            with self.assertRaises(ProviderError):
                self.sarvam.organise_with_105b(
                    kind="recipe",
                    title="Recipe",
                    language="hi-IN",
                    phrases=self.svc.get_memory(self.mem["id"])["transcript"]["phrases"],
                    words=self.svc.get_memory(self.mem["id"])["transcript"]["words"],
                    asset_id=None,
                    revision=1,
                )
        # Ensure nothing poisoned ai_cache
        self.assertEqual(self.db.query_all("SELECT * FROM ai_cache WHERE memory_id=?", (self.mem["id"],)), [])


if __name__ == "__main__":
    unittest.main()
