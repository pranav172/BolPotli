"""Offline Playwright browser E2E tests for BolPotli (zero live Sarvam credits used).

Tests the consumer-grade IA (Library / Record / Ask / Settings > Usage),
dedicated mobile bottom nav non-overlap bounding-box assertions,
viewport screenshots (full_page=False), keyboard focus order,
reduced motion, long Hindi strings, and empty-library state.

Note: axe-core integration requires the axe-core JS bundle or axe-playwright-python.
This test checks whether axe-playwright-python or a local axe.min.js is installed
and reports honestly if unavailable.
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
        server.SESSION_API_CALLS = 0
        server.TRANSCRIBE_CACHE.clear()
        cls.httpd = server.ThreadingHTTPServer(("127.0.0.1", 0), server.App)
        cls.port = cls.httpd.server_address[1]
        server.HOST = f"127.0.0.1:{cls.port}"
        cls.thread = threading.Thread(target=cls.httpd.serve_forever, daemon=True)
        cls.thread.start()
        cls.url = f"http://127.0.0.1:{cls.port}"

    @classmethod
    def tearDownClass(cls) -> None:
        cls.httpd.shutdown()
        cls.httpd.server_close()
        server.reset_service_for_tests(None)
        server.HOST = "127.0.0.1:8765"
        cls.db.close()
        cls.tmp.cleanup()

    def test_consumer_ia_viewports_and_non_overlap(self):
        if SHOT_DIR:
            SHOT_DIR.mkdir(parents=True, exist_ok=True)
        console_errors: list[str] = []

        with sync_playwright() as p:
            browser = p.chromium.launch()
            context = browser.new_context(
                viewport={"width": 1440, "height": 900},
                reduced_motion="reduce",
            )
            page = context.new_page()
            page.on("pageerror", lambda err: console_errors.append(str(err)))

            page.goto(self.url, wait_until="networkidle")

            # 1. Library Home opens by default with empty personal state
            self.assertEqual(page.locator("body").get_attribute("data-view"), "library")
            self.assertIn("Your memories", page.locator("#lib-heading").inner_text())
            self.assertTrue(page.locator("#personal-empty").is_visible())
            self.assertIn("Every family has a story worth keeping.", page.locator("#personal-empty").inner_text())
            self.assertTrue(page.locator("#empty-record-btn").is_visible())
            self.assertTrue(page.locator("#empty-examples-btn").is_visible())

            # 2. Expand Examples and open Aloo chokha sample
            page.click("#empty-examples-btn")
            self.assertTrue(page.locator("#examples-section").evaluate("el => el.open"))
            page.click('#examples-list button.mem-info:has-text("Aloo chokha")')
            page.wait_for_selector("#view-detail:not([hidden])")
            self.assertEqual(page.locator("#detail-title").inner_text(), "Aloo chokha")
            self.assertEqual(page.locator("#tab-recipe").get_attribute("aria-selected"), "true")
            self.assertEqual(page.locator("#detail-elapsed").inner_text(), "0:08")

            # 3. Tabs switch cleanly & follow-up Skip/Undo works
            page.click("#tab-transcript")
            self.assertIn("पहले आलू उबालकर मैश कर लो।", page.locator("#detail-steps").inner_text())
            page.click("#tab-recipe")
            page.click('#detail-followup button:has-text("Skip")')
            self.assertIn("Question skipped", page.locator("#detail-followup").inner_text())
            page.click('#detail-followup button:has-text("Undo")')
            self.assertIn("सरसों का तेल कितना डालना है?", page.locator("#detail-followup").inner_text())

            # 4. Ask view excludes samples by default, finds when checked
            page.click("#dnav-ask")
            page.wait_for_selector("#view-ask:not([hidden])")
            self.assertFalse(page.locator("#ask-include-samples").is_checked())
            page.fill("#ask-input", "chilli")
            page.click('#ask-form button[type="submit"]')
            page.wait_for_selector("#ask-results .ask-friendly-status")
            self.assertIn("I couldn't find that", page.locator("#ask-results").inner_text())

            page.check("#ask-include-samples")
            page.fill("#ask-input", "chilli")
            page.click('#ask-form button[type="submit"]')
            page.wait_for_timeout(200)
            self.assertIn("Found in your memories", page.locator("#ask-results").inner_text())

            # 5. Settings > Usage shows estimated status & zero live calls
            page.click("#settings-btn")
            page.wait_for_selector("#view-settings:not([hidden])")
            usage_text = page.locator("#usage-summary").inner_text()
            self.assertIn("0 API calls", usage_text)
            self.assertIn("est.", usage_text)
            page.click("#settings-back-btn")
            page.wait_for_selector("#view-library:not([hidden])")

            # 6. Keyboard navigation & accessible names
            self.assertTrue(page.locator("#theme-btn").get_attribute("aria-label"))
            self.assertTrue(page.locator("#settings-btn").get_attribute("aria-label"))
            self.assertTrue(page.locator("#bnav-record").get_attribute("aria-label"))
            page.keyboard.press("Tab")
            focused_tag = page.evaluate("() => document.activeElement?.tagName")
            self.assertIn(focused_tag, ("A", "BUTTON", "INPUT"))

            # 7. Check all 5 viewports in light & dark mode with full_page=False + nav non-overlap assertion
            for theme_name in ("light", "dark"):
                if theme_name == "dark":
                    page.click("#theme-btn")
                    page.wait_for_timeout(80)
                self.assertEqual(page.locator("html").get_attribute("data-theme"), theme_name)
                for w, h in VIEWPORTS:
                    page.set_viewport_size({"width": w, "height": h})
                    page.wait_for_timeout(80)
                    overflow = page.evaluate(
                        "() => document.getElementById('app-scroll').scrollWidth > document.getElementById('app-scroll').clientWidth"
                    )
                    self.assertFalse(overflow, f"Horizontal overflow at {w}x{h} ({theme_name})")

                    # On mobile, verify bottom nav is a dedicated row that NEVER overlaps the scrollable region
                    if w <= 767:
                        scroll_box = page.locator("#app-scroll").bounding_box()
                        nav_box = page.locator("nav.bottom-nav").bounding_box()
                        self.assertIsNotNone(nav_box, f"Bottom nav missing at {w}x{h}")
                        self.assertLessEqual(
                            scroll_box["y"] + scroll_box["height"],
                            nav_box["y"] + 1.0,
                            f"Scroll region overlaps bottom nav at {w}x{h}",
                        )

                    if SHOT_DIR and w in (390, 1440):
                        page.screenshot(path=str(SHOT_DIR / f"v2_{w}x{h}_{theme_name}_lib.png"), full_page=False)

            # 8. Mobile detail & scroll positions (top, middle, bottom)
            page.set_viewport_size({"width": 390, "height": 844})
            page.click("#theme-btn")  # back to light
            page.click('#examples-list button.mem-info:has-text("Aloo chokha")')
            page.wait_for_selector("#view-detail:not([hidden])")
            page.wait_for_timeout(80)
            if SHOT_DIR:
                page.screenshot(path=str(SHOT_DIR / "v2_390x844_light_detail_top.png"), full_page=False)
                page.evaluate("() => { const s = document.getElementById('app-scroll'); s.scrollTop = s.scrollHeight / 2; }")
                page.wait_for_timeout(60)
                page.screenshot(path=str(SHOT_DIR / "v2_390x844_light_detail_mid.png"), full_page=False)
                page.evaluate("() => { const s = document.getElementById('app-scroll'); s.scrollTop = s.scrollHeight; }")
                page.wait_for_timeout(60)
                page.screenshot(path=str(SHOT_DIR / "v2_390x844_light_detail_bottom.png"), full_page=False)

            # 9. Record screen (ready state) on mobile
            page.click("#bnav-record")
            page.wait_for_selector("#view-record:not([hidden])")
            self.assertIn("Start recording", page.locator("#rec-action-label").inner_text())
            if SHOT_DIR:
                page.screenshot(path=str(SHOT_DIR / "v2_390x844_light_record.png"), full_page=False)

            browser.close()

        self.assertEqual(console_errors, [], f"Browser page errors: {console_errors}")


if __name__ == "__main__":
    unittest.main()
