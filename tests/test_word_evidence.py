"""Regression tests for true word-level evidence preservation from Saaras provider output."""
from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import server
from bolpotli.db import Database
from bolpotli.sarvam import SarvamClient
from bolpotli.service import BolPotliService
from bolpotli.storage import LocalBlobStore


class TestWordLevelEvidencePreservation(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        root = Path(self.tmp.name)
        self.db = Database(root / "w.db")
        self.svc = BolPotliService(self.db, LocalBlobStore(root / "blobs"), SarvamClient(""))

    def tearDown(self):
        self.db.close()
        self.tmp.cleanup()

    def test_transcribe_preserves_ungrouped_words_and_grouped_rows(self):
        provider_payload = {
            "transcript": "पहले आलू उबाल लो। फिर थोड़ा तेल डालना।",
            "language_code": "hi-IN",
            "words": [
                {"text": "पहले", "start": 0.10, "end": 0.45},
                {"text": "आलू", "start": 0.50, "end": 0.85},
                {"text": "उबाल", "start": 0.90, "end": 1.30},
                {"text": "लो।", "start": 1.32, "end": 1.60},
                {"text": "फिर", "start": 2.10, "end": 2.35},
                {"text": "थोड़ा", "start": 2.40, "end": 2.80},
                {"text": "तेल", "start": 2.85, "end": 3.15},
                {"text": "डालना।", "start": 3.20, "end": 3.70},
            ],
        }
        with patch("server.urllib.request.urlopen") as m_open:
            m_open.return_value.__enter__.return_value.read.return_value = json.dumps(provider_payload).encode("utf-8")
            out = server.transcribe(b"RIFFdata", "audio/wav")

        self.assertEqual(out["timestamp_granularity"], "word")
        self.assertEqual(len(out["words"]), 8)
        self.assertEqual(out["words"][0]["text"], "पहले")
        self.assertEqual(out["words"][5]["text"], "थोड़ा")
        # Grouped display rows remain backward compatible
        self.assertEqual(len(out["rows"]), 2)
        self.assertEqual(out["rows"][0]["start"], 0.10)
        self.assertEqual(out["rows"][1]["end"], 3.70)

    def test_saved_words_json_keeps_individual_word_ids_and_never_interpolates(self):
        raw_words = [
            {"text": "पहले", "start": 0.10, "end": 0.45},
            {"text": "आलू", "start": 0.50, "end": 0.85},
            {"text": "उबाल", "start": None, "end": None},  # untimed: must stay None
            {"text": "लो।", "start": 1.30, "end": 1.60},
            {"text": "थोड़ा", "start": 2.10, "end": 2.50},
            {"text": "सरसों", "start": 2.55, "end": 2.95},
            {"text": "तेल", "start": 3.00, "end": 3.30},
            {"text": "डालना।", "start": 3.35, "end": 3.80},
        ]
        mem = self.svc.create_memory(
            title="Aloo chokha live",
            speaker_label="Maa",
            kind="recipe",
            language="hi-IN",
            transcript_text="पहले आलू उबाल लो। थोड़ा सरसों तेल डालना।",
            raw_words=raw_words,
            transcript_source="saaras",
        )
        got = self.svc.get_memory(mem["id"])
        saved_words = got["transcript"]["words"]
        saved_phrases = got["transcript"]["phrases"]

        self.assertEqual(len(saved_words), 8)
        self.assertEqual([w["word_id"] for w in saved_words], list(range(8)))
        self.assertEqual(saved_words[0]["start_ms"], 100)
        self.assertEqual(saved_words[0]["end_ms"], 450)
        # Untimed word is never interpolated
        self.assertIsNone(saved_words[2]["start_ms"])
        self.assertIsNone(saved_words[2]["end_ms"])
        # Grouped phrases reference original word_id boundaries
        self.assertGreaterEqual(len(saved_phrases), 2)
        self.assertEqual(saved_phrases[0]["first_word"], 0)
        self.assertEqual(saved_phrases[-1]["last_word"], 7)

        # Search resolves real millisecond window from preserved phrase/word bounds (with optional pre-roll)
        sr = self.svc.search("mustard oil", include_samples=False)
        self.assertEqual(sr["status"], "supported")
        self.assertTrue(sr["matches"][0]["window"]["available"])
        self.assertEqual(sr["matches"][0]["window"]["start_ms"], 1920)
        self.assertGreaterEqual(sr["matches"][0]["window"]["end_ms"], 3800)

        # Organise produces recipe steps anchored to valid word IDs
        org = self.svc.organise_memory(mem["id"], kind="recipe", use_live_llm=False)
        steps = org["derivative"]["data"]["steps"]
        self.assertGreaterEqual(len(steps), 1)
        for st in steps:
            self.assertTrue(st.get("evidence"))
            ev = st["evidence"][0]
            self.assertIn("first_word", ev)
            self.assertIn("last_word", ev)
            self.assertGreaterEqual(ev["first_word"], 0)
            self.assertLess(ev["last_word"], len(saved_words))

    def test_backward_compatible_with_legacy_phrase_level_rows(self):
        legacy_rows = [
            {"text": "पहले आलू उबाल लो।", "start": 0.0, "end": 1.6},
            {"text": "फिर थोड़ा तेल डालना।", "start": 2.0, "end": 3.8},
        ]
        mem = self.svc.create_memory(
            title="Legacy clip",
            kind="recipe",
            language="hi-IN",
            transcript_text="पहले आलू उबाल लो। फिर थोड़ा तेल डालना।",
            raw_words=legacy_rows,
            transcript_source="saaras",
        )
        got = self.svc.get_memory(mem["id"])
        self.assertEqual(len(got["transcript"]["words"]), 2)
        self.assertEqual(got["transcript"]["phrases"][0]["start_ms"], 0)
        self.assertEqual(got["transcript"]["phrases"][1]["end_ms"], 3800)


if __name__ == "__main__":
    unittest.main()
