"""Day 2 ORGANISE v3 quality tests: atomic steps, shared phrase IDs, bilingual output & dedupe.

All provider calls are mocked — zero live Sarvam API credits consumed.
"""
from __future__ import annotations

import json
import unittest
from unittest.mock import patch

from bolpotli.coordinator import identify_missing_information, make_cache_key
from bolpotli.evidence import build_phrases, ingest_words
from bolpotli.sarvam import SarvamClient


class TestOrganiseV3Quality(unittest.TestCase):
    def setUp(self) -> None:
        self.client = SarvamClient("mock-key")
        self.words = ingest_words([
            {"text": "पहले", "start": 0.5, "end": 0.8},
            {"text": "दो", "start": 0.8, "end": 1.1},
            {"text": "कटे", "start": 1.1, "end": 1.4},
            {"text": "आलू", "start": 1.4, "end": 1.7},
            {"text": "डालो,", "start": 1.7, "end": 2.1},
            {"text": "फिर", "start": 2.1, "end": 2.4},
            {"text": "थोड़ा", "start": 2.4, "end": 2.8},
            {"text": "तेल", "start": 2.8, "end": 3.1},
            {"text": "डालो,", "start": 3.1, "end": 3.5},
            {"text": "फिर", "start": 3.5, "end": 3.8},
            {"text": "सबको", "start": 3.8, "end": 4.2},
            {"text": "मिला", "start": 4.2, "end": 4.6},
            {"text": "दो।", "start": 4.6, "end": 5.0},
            {"text": "पापा", "start": 6.0, "end": 6.3},
            {"text": "को", "start": 6.3, "end": 6.5},
            {"text": "पसंद", "start": 6.5, "end": 6.9},
            {"text": "है।", "start": 6.9, "end": 7.3},
        ])
        self.phrases = build_phrases(self.words)

    def test_atomic_steps_sharing_one_phrase_id_and_bilingual_fields(self):
        body = json.dumps({
            "kind": "recipe",
            "steps": [
                {"instruction_en": "Add two chopped potatoes.", "instruction_hi": "दो कटे आलू डालो।", "source_phrase_ids": ["p0"]},
                {"instruction_en": "Add a little oil.", "instruction_hi": "थोड़ा तेल डालो।", "source_phrase_ids": ["p0"]},
                {"instruction_en": "Mix everything thoroughly.", "instruction_hi": "सबको अच्छे से मिला दो।", "source_phrase_ids": ["p0"]},
            ],
            "ingredients": [
                {"name": "potatoes", "amount_spoken": "दो कटे", "source_phrase_ids": ["p0"]},
                {"name": "oil", "amount_spoken": "थोड़ा", "source_phrase_ids": ["p0"]},
            ],
            "asides": [
                {"text": "Papa likes it this way.", "source_phrase_ids": ["p1"]},
            ],
            "open_questions": [
                {"field": "oil", "prompt_hi": "तेल कितना डालना है?", "prompt_en": "How much oil should I use?", "source_phrase_ids": ["p0"]},
            ],
        }, ensure_ascii=False)

        with patch.object(self.client, "_post_json", return_value=({"id": "r1", "model": "sarvam-105b", "choices": [{"finish_reason": "stop", "message": {"content": body}}], "usage": {"prompt_tokens": 200, "completion_tokens": 180, "total_tokens": 380}}, 400)):
            out, _ = self.client.organise_with_105b(
                kind="recipe", title="Aloo", language="hi-IN",
                phrases=self.phrases, words=self.words, asset_id="a1", revision=1,
            )

        self.assertEqual(len(out["steps"]), 3)
        self.assertEqual(out["steps"][0]["instruction_en"], "Add two chopped potatoes.")
        self.assertEqual(out["steps"][0]["instruction_hi"], "दो कटे आलू डालो।")
        # All three atomic steps share the same real source phrase timestamp
        self.assertEqual(out["steps"][0]["start_ms"], 500)
        self.assertEqual(out["steps"][1]["start_ms"], 500)
        self.assertEqual(out["steps"][2]["start_ms"], 500)
        self.assertEqual(len(out["ingredients"]), 2)
        self.assertEqual(out["ingredients"][1]["amount_spoken"], "थोड़ा")
        self.assertIsNone(out["ingredients"][1]["normalized_amount"])
        self.assertEqual(len(out["asides"]), 1)

    def test_english_followup_translates_hindi_ingredient_name(self):
        draft = {"ingredients": [{"name": "तेल", "amount_spoken": "थोड़ा", "source_step": "s1"}]}
        gaps = identify_missing_information(draft, self.phrases, "recipe")
        self.assertEqual(gaps[0]["prompt_en"], "How much oil should I use?")
        self.assertNotIn("तेल", gaps[0]["prompt_en"])

    def test_v3_cache_key_differs_from_v2(self):
        k_v2 = make_cache_key("organise", "text", "sarvam-105b", "recipe", 1, prompt_version="ORGANISE_v2", schema_version="phrase_ids_v1")
        k_v3 = make_cache_key("organise", "text", "sarvam-105b", "recipe", 1)
        self.assertNotEqual(k_v2, k_v3)


if __name__ == "__main__":
    unittest.main()
