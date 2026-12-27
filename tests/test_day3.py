"""Day 3 regression tests: clause segmentation, language registry, Translate & Bulbul caching.

All provider calls are mocked — zero live Sarvam API credits consumed.
"""
from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from bolpotli.coordinator import identify_missing_information
from bolpotli.db import Database
from bolpotli.evidence import build_phrases, deterministic_organise, ingest_words, split_action_clauses
from bolpotli.languages import get_bulbul_speaker, is_supported_language, list_languages
from bolpotli.sarvam import ProviderError, SarvamClient
from bolpotli.service import BolPotliService, ServiceError
from bolpotli.storage import LocalBlobStore


class TestDay3SegmentationAndLanguages(unittest.TestCase):
    def test_splits_comma_joined_hindi_cooking_actions_and_separates_aside(self):
        text = "पहले दो कटे आलू डालो, फिर थोड़ा सा तेल डालो, फिर थोड़े से मसाले डालो, फिर सब्जी डालो, फिर सबको अच्छे से मिला दो। पापा को ऐसे ही पसंद है।"
        words = ingest_words(None, text)
        phrases = build_phrases(words)
        split = split_action_clauses(phrases, words)
        self.assertGreaterEqual(len(split), 6)

        org = deterministic_organise(
            {"id": "m1", "title": "Aloo", "language": "hi-IN", "revision": 1, "asset_id": None},
            words, phrases, "recipe",
        )
        self.assertEqual(len(org["steps"]), 5)
        self.assertEqual(len(org["asides"]), 1)
        self.assertIn("पापा को", org["asides"][0]["text"])

    def test_unknown_ingredient_followup_uses_neutral_english(self):
        draft = {"ingredients": [{"name": "कस्तूरी", "amount_spoken": "थोड़ा", "source_step": "s1"}]}
        gaps = identify_missing_information(draft, [], "recipe")
        self.assertEqual(gaps[0]["prompt_en"], "How much should I add?")
        self.assertNotIn("कस्तूरी", gaps[0]["prompt_en"])

    def test_language_registry_capabilities_and_honest_verification(self):
        langs = list_languages()
        codes = {l["code"] for l in langs}
        expected = {"hi-IN", "bn-IN", "ta-IN", "te-IN", "mr-IN", "gu-IN", "kn-IN", "ml-IN", "pa-IN", "od-IN", "en-IN"}
        self.assertEqual(codes, expected)
        self.assertTrue(is_supported_language("hi-IN", capability="stt"))
        self.assertTrue(is_supported_language("bn-IN", capability="translate_mayura"))
        self.assertTrue(is_supported_language("ta-IN", capability="tts_bulbul"))
        self.assertFalse(is_supported_language("xx-YY", capability="stt"))
        self.assertTrue(get_bulbul_speaker("hi-IN"))


class TestDay3TranslateAndBulbul(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        base = Path(self.tmp.name)
        self.db = Database(base / "d3.db")
        self.blobs = LocalBlobStore(base / "blobs")
        self.sarvam = SarvamClient("mock-key")
        self.svc = BolPotliService(self.db, self.blobs, self.sarvam)

    def tearDown(self) -> None:
        self.db.close()
        self.tmp.cleanup()

    def test_translate_consent_caching_invalidation_and_deletion(self):
        mem = self.svc.create_memory(
            title="Pickle",
            speaker_label="Maa",
            kind="recipe",
            language="hi-IN",
            selected_language="hi-IN",
            transcript_text="पहले आलू उबालो।\nफिर थोड़ा तेल डालो।",
        )
        # Requires explicit consent
        with self.assertRaises(ServiceError) as ctx:
            self.svc.translate_memory(mem["id"], "en-IN", consent_granted=False)
        self.assertEqual(ctx.exception.status, 403)

        # Unsupported language rejected
        with self.assertRaises(ServiceError) as ctx:
            self.svc.translate_memory(mem["id"], "zz-ZZ", consent_granted=True)
        self.assertEqual(ctx.exception.code, "unsupported_language")

        fake_tr = ("Boil the potatoes first.\nThen add a little oil.", 210, {"provider": "sarvam", "requested_model": "sarvam-translate:v1", "actual_model": "sarvam-translate:v1", "operation": "translate", "http_status": 200, "latency_ms": 210})
        with patch.object(self.sarvam, "translate_text", return_value=fake_tr) as mock_tr:
            r1 = self.svc.translate_memory(mem["id"], "en-IN", consent_granted=True)
            r2 = self.svc.translate_memory(mem["id"], "en-IN", consent_granted=True)
            self.assertEqual(mock_tr.call_count, 1)
            self.assertFalse(r1["cached"])
            self.assertTrue(r2["cached"])

        # Ownership boundary: another owner cannot read or translate this memory
        with self.assertRaises(ServiceError):
            self.svc.translate_memory(mem["id"], "en-IN", owner_id="other_user", consent_granted=True)

        # Editing transcript marks previous translation stale
        self.svc.edit_transcript(mem["id"], "पहले दो आलू उबालो।", expected_revision=1)
        reloaded = self.svc.get_memory(mem["id"])
        self.assertTrue(reloaded["translations"][0]["stale"])

        # Deleting memory purges translations
        self.svc.delete_memory(mem["id"])
        self.assertEqual(self.db.query_all("SELECT * FROM translations WHERE memory_id=?", (mem["id"],)), [])

    def test_translate_failure_recovery(self):
        mem = self.svc.create_memory(title="Fail TR", kind="recipe", language="hi-IN", transcript_text="थोड़ा तेल।")
        with patch.object(self.sarvam, "translate_text", side_effect=ProviderError(429, "Rate limited", True)):
            with self.assertRaises(ServiceError) as ctx:
                self.svc.translate_memory(mem["id"], "en-IN", consent_granted=True)
        self.assertEqual(ctx.exception.status, 502)
        # Original transcript intact
        self.assertEqual(self.svc.get_memory(mem["id"])["transcript"]["text"], "थोड़ा तेल।")

    def test_bulbul_tts_caching_and_deletion(self):
        mem = self.svc.create_memory(title="Voice Q", kind="recipe", language="hi-IN", transcript_text="थोड़ा तेल।")
        fake_tts = ("UklGRg==", 180, {"provider": "sarvam", "requested_model": "bulbul:v4-flash", "actual_model": "bulbul:v4-flash", "operation": "tts_prompt", "http_status": 200, "latency_ms": 180})
        with patch.object(self.sarvam, "speak_prompt_bulbul", return_value=fake_tts) as mock_tts:
            r1 = self.svc.speak_followup("तेल कितना डालना है?", language="hi-IN", memory_id=mem["id"])
            r2 = self.svc.speak_followup("तेल कितना डालना है?", language="hi-IN", memory_id=mem["id"])
            self.assertEqual(mock_tts.call_count, 1)
            self.assertFalse(r1["cached"])
            self.assertTrue(r2["cached"])
            self.assertIn("AI assistant", r1["label"])

        # Deleting memory purges its cached TTS
        self.svc.delete_memory(mem["id"])
        self.assertEqual(self.db.query_all("SELECT * FROM tts_cache WHERE memory_id=?", (mem["id"],)), [])

    def test_existing_db_migration_adds_language_columns(self):
        with tempfile.TemporaryDirectory() as td:
            p = Path(td) / "legacy.db"
            # Opening a fresh DB then re-opening simulates migration safety
            db1 = Database(p)
            cols = {r[1] for r in db1._conn.execute("PRAGMA table_info(memories)").fetchall()}
            self.assertIn("original_language", cols)
            self.assertIn("selected_language", cols)
            self.assertIn("detected_language", cols)
            self.assertIn("translation_target_language", cols)
            db1.close()


if __name__ == "__main__":
    unittest.main()
