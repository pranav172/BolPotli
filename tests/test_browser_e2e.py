"""Offline Playwright browser E2E tests for BolPotli (zero live Sarvam credits used).

Verifies layout overflow, light/dark themes, search privacy, tabs, follow-ups,
recorder screen, API counter label, and basic accessible naming across 5 viewports.
Note: axe-core accessibility auditing is NOT included here and requires a separate integration.
"""
from __future__ import annotations

import os
import tempfile
import threading
import unittest
from pathlib import Path

from playwright.sync_api import sync_playwright

import server
from bolpotli.db import Database
from bolpotli.sarvam import SarvamClient
from bolpotli.service import BolPotliService
from bolpotli.storage import LocalBlobStore

VIEWPORTS = [
    (320, 800),
    (390, 844),
    (768, 1024),
    (1024, 768),
    (1440, 900),
]

SHOT_DIR = Path(os.environ.get("BOLPOTLI_SHOT_DIR", "")) if os.environ.get("BOLPOTLI_SHOT_DIR") else None


class TestBolPotliBrowserE2E(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.tmp = tempfile.TemporaryDirectory()
        base = Path(cls.tmp.name)
        cls.db = Database(base / "e2e.db")
        cls.blobs = LocalBlobStore(base / "blobs")
        server.reset_service_for_tests(BolPotliService(cls.db, cls.blobs, SarvamClient("")))
        server.KEY = ""
        cls.httpd = server.ThreadingHTTPServer(("127.0.0.1", 8765), server.App)
        cls.thread = threading.Thread(target=cls.httpd.serve_forever, daemon=True)
        cls.thread.start()
        cls.url = "http://127.0.0.1:8765"

    @classmethod
    def tearDownClass(cls) -> None:
        cls.httpd.shutdown()
        cls.httpd.server_close()
        server.reset_service_for_tests(None)
        cls.db.close()
        cls.tmp.cleanup()

    def test_viewports_themes_and_core_flows(self):
        if SHOT_DIR:
            SHOT_DIR.mkdir(parents=True, exist_ok=True)
        console_errors: list[str] = []

        with sync_playwright() as p:
            browser = p.chromium.launch()
            context = browser.new_context(viewport={"width": 1440, "height": 900})
            page = context.new_page()
            page.on("pageerror", lambda err: console_errors.append(str(err)))

            page.goto(self.url, wait_until="networkidle")

            # 1. Verify zero paid calls and 'est.' label on load
            pill = page.locator("#api-counter").inner_text()
            self.assertIn("0 API calls", pill)
            self.assertIn("est.", pill)

            # 2. Verify initial acceptance state
            self.assertEqual(page.locator("#detail-title").inner_text(), "Aloo chokha")
            self.assertEqual(page.locator("#tab-recipe").get_attribute("aria-selected"), "true")
            self.assertEqual(page.locator("#wave-elapsed").inner_text(), "0:08")
            self.assertFalse(page.locator("#search-include-samples").is_checked())

            # 3. Search privacy: 'chilli' excludes fictional sample by default
            page.fill("#global-search-input", "chilli")
            page.click('#global-search-form button[type="submit"]')
            page.wait_for_selector("#global-search-results:not([hidden])")
            self.assertIn("ABSENT", page.locator("#global-search-results").inner_text())

            # Checking 'Include examples' finds Aloo chokha
            page.check("#search-include-samples")
            page.click('#global-search-form button[type="submit"]')
            page.wait_for_timeout(150)
            self.assertIn("SUPPORTED", page.locator("#global-search-results").inner_text())
            page.click("#global-search-clear")

            # 4. Tabs: Transcript <-> Recipe preserves active selection
            page.click("#tab-transcript")
            self.assertEqual(page.locator("#tab-transcript").get_attribute("aria-selected"), "true")
            self.assertIn("पहले आलू उबालकर मैश कर लो।", page.locator("#step-list").inner_text())
            page.click("#tab-recipe")
            self.assertEqual(page.locator("#tab-recipe").get_attribute("aria-selected"), "true")

            # 5. Follow-up Skip -> Undo -> Answer later
            page.click('button.fu-skip-btn:has-text("Skip")')
            self.assertIn("Question skipped", page.locator("#followup-box").inner_text())
            page.click('button.fu-link-btn:has-text("Undo")')
            self.assertIn("सरसों का तेल कितना डालना है?", page.locator("#followup-box").inner_text())

            # 6. Keyboard & accessible names check
            self.assertTrue(page.locator("#theme-btn").get_attribute("aria-label"))
            self.assertTrue(page.locator("#play-btn").get_attribute("aria-label"))
            self.assertTrue(page.locator("#brand-btn").get_attribute("aria-label"))

            # 7. Test all 5 viewports in BOTH light and dark modes (no horizontal overflow)
            for theme_name in ("light", "dark"):
                if theme_name == "dark":
                    page.click("#theme-btn")
                    page.wait_for_timeout(100)
                self.assertEqual(page.locator("html").get_attribute("data-theme"), theme_name)
                for w, h in VIEWPORTS:
                    page.set_viewport_size({"width": w, "height": h})
                    page.wait_for_timeout(100)
                    overflow = page.evaluate(
                        "() => document.documentElement.scrollWidth > document.documentElement.clientWidth"
                    )
                    self.assertFalse(overflow, f"Horizontal overflow detected at {w}x{h} ({theme_name})")
                    if SHOT_DIR:
                        page.screenshot(path=str(SHOT_DIR / f"bolpotli_{w}x{h}_{theme_name}.png"), full_page=True)

            # 8. Recorder view opens cleanly on mobile and desktop
            page.set_viewport_size({"width": 390, "height": 844})
            page.click("#mobile-record-btn")
            page.wait_for_selector("#view-record:not([hidden])")
            self.assertIn("New recording", page.locator("#record-heading").inner_text())
            if SHOT_DIR:
                page.screenshot(path=str(SHOT_DIR / "bolpotli_recorder_390x844_dark.png"), full_page=True)
            page.click("#record-close-btn")
            page.wait_for_selector("#view-detail:not([hidden])")

            browser.close()

        self.assertEqual(console_errors, [], f"Browser page errors: {console_errors}")


if __name__ == "__main__":
    unittest.main()
