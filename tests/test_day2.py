"""Day 2 tests: coordinator, evidence validation, caching, budgets, multilingual search & follow-ups.

All provider calls are mocked — zero real Sarvam API credits consumed.
"""
from __future__ import annotations

import http.client
import json
from pathlib import Path
import tempfile
import threading
import unittest
from unittest.mock import patch

import server
from bolpotli.coordinator import (
    AgentCoordinator,
    classify_memory,
    generate_followup,
    identify_missing_information,
    validate_evidence,
)
from bolpotli.db import Database
from bolpotli.evidence import build_phrases, ingest_words
from bolpotli.sarvam import ProviderError, SarvamClient
from bolpotli.service import BolPotliService, ServiceError
from bolpotli.storage import LocalBlobStore


class TestDay2Coordinator(unittest.TestCase):
    def test_story_gets_no_recipe_followup(self):
        text = "पहली बार पटना की ट्रेन शायद 1985 के आसपास पकड़ी थी।"
        cls = classify_memory(text, "story")
        self.assertEqual(cls["kind"], "story")
        self.assertFalse(cls["needs_structuring"])

        words = ingest_words(None, text)
        phrases = build_phrases(words)
        coord = AgentCoordinator(SarvamClient("")).coordinate_memory(
            memory={"id": "m_story", "title": "Train", "language": "hi-IN", "revision": 1, "asset_id": None},
            words=words,
            phrases=phrases,
            transcript_text=text,
            kind_hint="story",
            use_live_llm=False,
        )
        self.assertIsNone(coord["followup"])
        self.assertEqual(coord["missing"], [])
        self.assertEqual(coord["decision"], "none")

    def test_rejects_hallucinated_cross_memory_and_stale_evidence(self):
        words = ingest_words([
            {"text": "थोड़ा", "start": 1.0, "end": 1.4},
            {"text": "तेल", "start": 1.4, "end": 1.8},
        ])
        draft = {
            "steps": [
                {"instruction": "Valid step", "evidence": [{"memory_id": "m1", "asset_id": "a1", "transcript_version": 2, "first_word": 0, "last_word": 1}]},
                {"instruction": "Wrong memory", "evidence": [{"memory_id": "m_other", "asset_id": "a1", "transcript_version": 2, "first_word": 0, "last_word": 1}]},
                {"instruction": "Stale rev", "evidence": [{"memory_id": "m1", "asset_id": "a1", "transcript_version": 1, "first_word": 0, "last_word": 1}]},
                {"instruction": "Out of bounds", "evidence": [{"memory_id": "m1", "asset_id": "a1", "transcript_version": 2, "first_word": 0, "last_word": 9}]},
            ],
            "asides": [],
            "timeline": [],
        }
        clean, rejected = validate_evidence(
            draft, memory_id="m1", asset_id="a1", transcript_revision=2, words=words
        )
        self.assertEqual(len(clean["steps"]), 1)
        self.assertEqual(clean["steps"][0]["start_ms"], 1000)
        self.assertEqual(clean["steps"][0]["end_ms"], 1800)
        self.assertEqual(len(rejected), 3)

    def test_single_followup_and_suppresses_answered_or_skipped(self):
        missing = [
            {"field": "mustard oil", "reason": "vague_measure", "prompt_hi": "कितना?", "prompt_en": "How much?"},
            {"field": "salt", "reason": "absent_in_recording", "prompt_hi": "नमक?", "prompt_en": "Salt?"},
        ]
        first = generate_followup(missing, "recipe", [])
        self.assertEqual(first["field"], "mustard oil")

        second = generate_followup(missing, "recipe", [{"field_name": "mustard oil", "status": "skipped"}])
        self.assertEqual(second["field"], "salt")

        none_left = generate_followup(missing, "recipe", [
            {"field_name": "mustard oil", "status": "answered"},
            {"field_name": "salt", "status": "skipped"},
        ])
        self.assertIsNone(none_left)


class TestDay2ServiceAndCostControl(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        base = Path(self.tmp.name)
        self.db = Database(base / "d2.db")
        self.blobs = LocalBlobStore(base / "blobs")
        self.sarvam = SarvamClient("mock-key")
        self.svc = BolPotliService(self.db, self.blobs, self.sarvam)

    def tearDown(self) -> None:
        self.db.close()
        self.tmp.cleanup()

    def test_ai_cache_prevents_second_llm_call(self):
        mem = self.svc.create_memory(
            title="Jeera tadka",
            speaker_label="Maa",
            kind="recipe",
            language="hi-IN",
            transcript_text="पहले जीरा डालो। फिर थोड़ा सरसों का तेल डालना।",
        )
        fake_llm_out = (
            {
                "kind": "recipe",
                "title": "Jeera tadka",
                "language": "hi-IN",
                "steps": [
                    {"instruction": "Add cumin first", "evidence": [{"asset_id": None, "transcript_version": 1, "first_word": 0, "last_word": 2}]},
                ],
                "ingredients": [{"name": "mustard oil", "amount_spoken": "थोड़ा", "normalized_amount": None, "source_step": "s1"}],
                "asides": [],
                "timeline": [],
                "open_questions": [],
            },
            110,
        )
        with patch.object(self.sarvam, "organise_with_105b", return_value=fake_llm_out) as mock_llm:
            r1 = self.svc.organise_memory(mem["id"], kind="recipe", use_live_llm=True)
            r2 = self.svc.organise_memory(mem["id"], kind="recipe", use_live_llm=True)
            self.assertEqual(mock_llm.call_count, 1)
            self.assertFalse(r1["derivative"]["data"]["cached"])
            self.assertTrue(r2["derivative"]["data"]["cached"])

    def test_provider_429_falls_back_offline_cleanly(self):
        mem = self.svc.create_memory(
            title="Fallback test",
            speaker_label="Maa",
            kind="recipe",
            transcript_text="थोड़ा तेल डालना। स्वादानुसार नमक।",
        )
        with patch.object(self.sarvam, "organise_with_105b", side_effect=ProviderError(429, "Rate limited", True)):
            res = self.svc.organise_memory(mem["id"], kind="recipe", use_live_llm=True)
        self.assertEqual(res["derivative"]["model"], "offline-deterministic-v1")
        self.assertIn("Rate limited", res["derivative"]["data"]["fallback_reason"])

    def test_daily_budget_limit_blocks_paid_call(self):
        mem = self.svc.create_memory(title="Budget test", transcript_text="पहले जीरा।")
        self.svc.attach_audio(mem["id"], b"AUDIOBYTES", "audio/wav")
        with patch.dict("os.environ", {"BOLPOTLI_DAILY_BUDGET_INR": "0.10"}):
            with self.assertRaises(ServiceError) as ctx:
                self.svc.transcribe_memory(mem["id"], consent_granted=True)
            self.assertEqual(ctx.exception.status, 429)
            self.assertEqual(ctx.exception.code, "budget_exceeded")

    def test_romanized_hindi_search_and_ambiguous_state(self):
        self.svc.create_memory(title="Tadka A", speaker_label="Maa", kind="recipe", transcript_text="पहले जीरा डालो।")
        self.svc.create_memory(title="Tadka B", speaker_label="Chachi", kind="recipe", transcript_text="गरम तेल में जीरा डालना।")
        res = self.svc.search("Maa ne jeera kab dalne ko kaha tha?")
        self.assertEqual(res["status"], "ambiguous")
        self.assertEqual(res["distinct_memories"], 2)

    def test_followup_defer_and_edit_invalidates_evidence(self):
        mem = self.svc.create_memory(title="Dal", speaker_label="Maa", kind="recipe", transcript_text="थोड़ा सरसों का तेल डालना।")
        self.svc.organise_memory(mem["id"], kind="recipe", use_live_llm=False)
        fu = self.svc.add_followup(mem["id"], "How much oil?", field_name="mustard oil")
        deferred = self.svc.defer_followup(fu["id"])
        self.assertEqual(deferred["status"], "later")

        # Edit transcript invalidates previous derivative
        updated = self.svc.edit_transcript(mem["id"], "एक छोटा चम्मच सरसों का तेल डालना।", expected_revision=1)
        self.assertTrue(updated["derivative"]["stale"])
        self.assertEqual(updated["followups"][0]["status"], "later")


class TestDay2HTTPCostGuards(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        base = Path(self.tmp.name)
        self.db = Database(base / "h2.db")
        self.blobs = LocalBlobStore(base / "blobs")
        server.reset_service_for_tests(BolPotliService(self.db, self.blobs, SarvamClient("")))
        server.TRANSCRIBE_CACHE.clear()
        self.http = server.ThreadingHTTPServer(("127.0.0.1", 0), server.App)
        threading.Thread(target=self.http.serve_forever, daemon=True).start()
        self.client = http.client.HTTPConnection(*self.http.server_address, timeout=5)
        self.h = {"Host": server.HOST, "Origin": "http://" + server.HOST, "X-BolPotli": "1"}

    def tearDown(self) -> None:
        self.client.close()
        self.http.shutdown()
        self.http.server_close()
        server.reset_service_for_tests(None)
        self.db.close()
        self.tmp.cleanup()

    def test_zero_paid_calls_on_load_and_double_click_dedupe(self):
        # /mode makes zero paid calls
        self.client.request("GET", "/mode", headers={"Host": server.HOST})
        r = self.client.getresponse()
        body = json.loads(r.read())
        self.assertEqual(r.status, 200)
        self.assertEqual(body["daily_spend_inr"], 0.0)

        # Duplicate POST /transcribe with same audio hits SHA-256 cache (1 call total)
        with patch.object(server, "KEY", "unit-key"), patch.object(server, "transcribe", return_value={"transcript": "ok", "rows": []}) as mock_stt:
            hdrs = dict(self.h, **{"Content-Type": "audio/wav"})
            self.client.request("POST", "/transcribe", body=b"IDENTICAL_AUDIO", headers=hdrs)
            r1 = self.client.getresponse(); r1.read()
            self.assertEqual(r1.getheader("X-BolPotli-Cache"), "MISS")

            self.client.request("POST", "/transcribe", body=b"IDENTICAL_AUDIO", headers=hdrs)
            r2 = self.client.getresponse(); r2.read()
            self.assertEqual(r2.getheader("X-BolPotli-Cache"), "HIT")
            self.assertEqual(mock_stt.call_count, 1)

    def test_idempotency_key_deduplicates_memory_creation(self):
        hdrs = dict(self.h, **{"Content-Type": "application/json", "X-Idempotency-Key": "idem-123"})
        payload = json.dumps({"title": "Once", "transcript_text": "hello"}).encode("utf-8")
        self.client.request("POST", "/v1/memories", body=payload, headers=hdrs)
        r1 = self.client.getresponse(); m1 = json.loads(r1.read())
        self.client.request("POST", "/v1/memories", body=payload, headers=hdrs)
        r2 = self.client.getresponse(); m2 = json.loads(r2.read())
        self.assertEqual(m1["id"], m2["id"])


if __name__ == "__main__":
    unittest.main()
