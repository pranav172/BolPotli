"""Phase 3–6 tests: Sarvam 105B source_phrase_ids resolution, aside classifier & diagnostics.

All provider calls are mocked — zero live Sarvam API credits consumed.
"""
from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from bolpotli.db import Database
from bolpotli.evidence import build_phrases, ingest_words, is_personal_aside
from bolpotli.sarvam import ProviderError, SarvamClient
from bolpotli.service import BolPotliService
from bolpotli.storage import LocalBlobStore


class TestAsideClassification(unittest.TestCase):
    def test_cooking_steps_not_misclassified_as_asides(self):
        self.assertFalse(is_personal_aside("फिर सबको अच्छे से मिला दो।"))
        self.assertFalse(is_personal_aside("सबको अच्छे से मिला दो"))
        self.assertFalse(is_personal_aside("सभी सब्जियों को काट लो"))
        self.assertFalse(is_personal_aside("पापा के लिए पहले आलू उबालो।"))

    def test_real_personal_asides_detected(self):
        self.assertTrue(is_personal_aside("सबको ये बहुत पसंद है"))
        self.assertTrue(is_personal_aside("पापा को ऐसा ही पसंद है।"))
        self.assertTrue(is_personal_aside("वैसे, बचपन में हम छत पर खाते थे।"))


class TestSarvam105BPhraseResolution(unittest.TestCase):
    def setUp(self) -> None:
        self.client = SarvamClient("mock-key")
        self.words = ingest_words([
            {"text": "पहले", "start": 1.0, "end": 1.4},
            {"text": "दो", "start": 1.4, "end": 1.7},
            {"text": "आलू", "start": 1.7, "end": 2.0},
            {"text": "डालो।", "start": 2.0, "end": 2.5},
            {"text": "थोड़ा", "start": 5.0, "end": 5.4},
            {"text": "तेल", "start": 5.4, "end": 5.8},
            {"text": "डालो।", "start": 5.8, "end": 6.2},
            {"text": "फिर", "start": 8.0, "end": 8.3},
            {"text": "सबको", "start": 8.3, "end": 8.7},
            {"text": "मिला", "start": 8.7, "end": 9.1},
            {"text": "दो।", "start": 9.1, "end": 9.5},
            {"text": "पापा", "start": 12.0, "end": 12.4},
            {"text": "को", "start": 12.4, "end": 12.6},
            {"text": "पसंद", "start": 12.6, "end": 13.0},
            {"text": "है।", "start": 13.0, "end": 13.4},
        ])
        self.phrases = build_phrases(self.words)

    def _mock_resp(self, content: str):
        return ({"choices": [{"message": {"content": content}}]}, 420)

    def test_valid_source_phrase_ids_and_timestamps(self):
        body = json.dumps({
            "kind": "recipe",
            "steps": [
                {"instruction": "Add two potatoes.", "source_phrase_ids": ["p0"]},
                {"instruction": "Add a little oil.", "source_phrase_ids": ["p1"]},
                {"instruction": "Mix everything well.", "source_phrase_ids": ["p2"]},
            ],
            "asides": [{"text": "Papa likes it.", "source_phrase_ids": ["p3"]}],
            "open_questions": [{"field": "oil", "prompt_hi": "कितना तेल?", "prompt_en": "How much oil?", "source_phrase_ids": ["p1"]}],
        }, ensure_ascii=False)
        with patch.object(self.client, "_post_json", return_value=self._mock_resp(body)):
            out, lat = self.client.organise_with_105b(
                kind="recipe", title="Test", language="hi-IN",
                phrases=self.phrases, words=self.words, asset_id="a1", revision=1,
            )
        self.assertEqual(lat, 420)
        self.assertEqual(len(out["steps"]), 3)
        self.assertEqual(out["steps"][0]["start_ms"], 1000)
        self.assertEqual(out["steps"][1]["start_ms"], 5000)
        self.assertEqual(out["steps"][2]["start_ms"], 8000)
        self.assertEqual(len(out["asides"]), 1)
        self.assertEqual(out["diagnostics"]["validated_steps"], 3)
        self.assertEqual(out["diagnostics"]["rejected_steps"], 0)

    def test_markdown_fenced_json_parses_cleanly(self):
        body = '```json\n{"kind":"recipe","steps":[{"instruction":"Add potatoes","source_phrase_ids":["p0"]}]}\n```'
        with patch.object(self.client, "_post_json", return_value=self._mock_resp(body)):
            out, _ = self.client.organise_with_105b(
                kind="recipe", title="Test", language="hi-IN",
                phrases=self.phrases, words=self.words, asset_id="a1", revision=1,
            )
        self.assertEqual(len(out["steps"]), 1)

    def test_partial_evidence_rejection_records_diagnostics(self):
        body = json.dumps({
            "kind": "recipe",
            "steps": [
                {"instruction": "Valid step", "source_phrase_ids": ["p0"]},
                {"instruction": "Bad phrase ID", "source_phrase_ids": ["p99"]},
                {"instruction": "Missing IDs"},
            ],
        })
        with patch.object(self.client, "_post_json", return_value=self._mock_resp(body)):
            out, _ = self.client.organise_with_105b(
                kind="recipe", title="Test", language="hi-IN",
                phrases=self.phrases, words=self.words, asset_id="a1", revision=1,
            )
        self.assertEqual(out["diagnostics"]["returned_steps"], 3)
        self.assertEqual(out["diagnostics"]["validated_steps"], 1)
        self.assertEqual(out["diagnostics"]["rejected_steps"], 2)
        self.assertIn("invalid_phrase_id", out["diagnostics"]["rejection_reasons"])
        self.assertIn("missing_phrase_ids", out["diagnostics"]["rejection_reasons"])

    def test_all_evidence_rejected_raises_provider_error(self):
        body = json.dumps({"kind": "recipe", "steps": [{"instruction": "Fake", "source_phrase_ids": ["p99"]}]})
        with patch.object(self.client, "_post_json", return_value=self._mock_resp(body)):
            with self.assertRaises(ProviderError):
                self.client.organise_with_105b(
                    kind="recipe", title="Test", language="hi-IN",
                    phrases=self.phrases, words=self.words, asset_id="a1", revision=1,
                )

    def test_empty_and_malformed_responses_raise_provider_error(self):
        with patch.object(self.client, "_post_json", return_value=self._mock_resp("")):
            with self.assertRaises(ProviderError):
                self.client.organise_with_105b(
                    kind="recipe", title="Test", language="hi-IN",
                    phrases=self.phrases, words=self.words, asset_id="a1", revision=1,
                )
        with patch.object(self.client, "_post_json", return_value=self._mock_resp("not json at all")):
            with self.assertRaises(ProviderError):
                self.client.organise_with_105b(
                    kind="recipe", title="Test", language="hi-IN",
                    phrases=self.phrases, words=self.words, asset_id="a1", revision=1,
                )

    def test_fallback_result_is_never_cached_as_live(self):
        tmp = tempfile.TemporaryDirectory()
        try:
            base = Path(tmp.name)
            db = Database(base / "fb.db")
            svc = BolPotliService(db, LocalBlobStore(base / "blobs"), self.client)
            mem = svc.create_memory(title="FB test", kind="recipe", language="hi-IN", transcript_text="पहले आलू डालो।")
            with patch.object(self.client, "organise_with_105b", side_effect=ProviderError(401, "Invalid API key", False)):
                res = svc.organise_memory(mem["id"], kind="recipe", use_live_llm=True)
            self.assertEqual(res["derivative"]["model"], "offline-deterministic-v1")
            self.assertEqual(db.query_all("SELECT * FROM ai_cache WHERE memory_id=?", (mem["id"],)), [])
            db.close()
        finally:
            tmp.cleanup()


if __name__ == "__main__":
    unittest.main()
