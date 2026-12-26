"""Day 2 hardening tests: persistent STT cache, semantic drift guards, pricing & concurrency.

All external provider calls are mocked — zero live Sarvam API credits consumed.
"""
from __future__ import annotations

import threading
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from bolpotli.coordinator import check_semantic_support, validate_evidence
from bolpotli.db import Database, now_ms
from bolpotli.evidence import ingest_words
from bolpotli.pricing import estimate_llm_inr, estimate_stt_inr, estimate_translate_inr, estimate_tts_inr
from bolpotli.sarvam import ProviderError, SarvamClient
from bolpotli.service import BolPotliService, ServiceError
from bolpotli.storage import LocalBlobStore


class TestHardening(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.base = Path(self.tmp.name)
        self.db = Database(self.base / "harden.db")
        self.blobs = LocalBlobStore(self.base / "blobs")
        self.sarvam = SarvamClient("mock-key")
        self.svc = BolPotliService(self.db, self.blobs, self.sarvam)

    def tearDown(self) -> None:
        self.db.close()
        self.tmp.cleanup()

    def test_persistent_stt_cache_survives_restart_and_scopes_owner(self):
        mem = self.svc.create_memory(title="Restart clip", language="hi-IN")
        self.svc.attach_audio(mem["id"], b"PERSIST_AUDIO", "audio/wav", duration_ms=10000)

        fake_res = {
            "transcript": "पहले जीरा डालो।",
            "language": "hi-IN",
            "words": [{"word_id": 0, "text": "जीरा", "start_ms": 100, "end_ms": 500}],
            "phrases": [{"id": "p0", "first_word": 0, "last_word": 0, "start_ms": 100, "end_ms": 500, "start": 0.1, "end": 0.5, "text": "जीरा"}],
            "rows": [],
            "latency_ms": 80,
        }
        with patch.object(self.sarvam, "transcribe_saaras", return_value=fake_res) as mock_stt:
            self.svc.transcribe_memory(mem["id"], consent_granted=True)
            self.assertEqual(mock_stt.call_count, 1)

        # Simulate full server restart
        self.db.close()
        self.db = Database(self.base / "harden.db")
        reopened = BolPotliService(self.db, self.blobs, self.sarvam)

        # Same owner + audio + params hits SQLite cache (0 extra provider calls)
        with patch.object(self.sarvam, "transcribe_saaras", return_value=fake_res) as mock_stt2:
            reopened.transcribe_memory(mem["id"], consent_granted=True)
            self.assertEqual(mock_stt2.call_count, 0)

        # Different owner scope misses cache
        key_a = reopened.make_stt_cache_key("abc", owner_id="alice", model="saaras:v4", language="hi-IN")
        key_b = reopened.make_stt_cache_key("abc", owner_id="bob", model="saaras:v4", language="hi-IN")
        key_c = reopened.make_stt_cache_key("abc", owner_id="alice", model="saaras:v4", language="bn-IN")
        self.assertNotEqual(key_a, key_b)
        self.assertNotEqual(key_a, key_c)

    def test_delete_purges_stt_cache_and_prune_removes_abandoned(self):
        mem = self.svc.create_memory(title="Del STT", language="hi-IN")
        self.svc.put_stt_cache("k_mem", "sha1", {"transcript": "secret"}, memory_id=mem["id"])
        self.svc.put_stt_cache("k_old", "sha2", {"transcript": "abandoned"}, memory_id=None)
        self.db.execute("UPDATE stt_cache SET created_at=? WHERE cache_key='k_old'", (now_ms() - 48 * 3600 * 1000,))

        self.svc.delete_memory(mem["id"])
        self.assertEqual(self.db.query_all("SELECT * FROM stt_cache WHERE cache_key='k_mem'"), [])

        pruned = self.svc.prune_stale_cache(max_age_hours=24)
        self.assertEqual(pruned, 1)
        self.assertEqual(self.db.query_all("SELECT * FROM stt_cache WHERE cache_key='k_old'"), [])

    def test_semantic_validation_rejects_invented_qty_unit_neg_temp_duration_order(self):
        self.assertIn("invented_quantity", check_semantic_support("थोड़ा सरसों का तेल डालना।", "Add three tablespoons of mustard oil."))
        self.assertIn("changed_or_invented_unit", check_semantic_support("थोड़ा तेल।", "Add 2 tbsp oil."))
        self.assertIn("removed_negation", check_semantic_support("नमक मत डालना।", "Add salt gently."))
        self.assertIn("unsupported_temperature", check_semantic_support("धीमी आँच पर पकाओ।", "Bake at 200°C."))
        self.assertIn("invented_duration", check_semantic_support("हल्का भूरा होने तक भूनो।", "Cook for 15 minutes."))
        self.assertIn("reversed_ordering", check_semantic_support("पहले जीरा डालो।", "Add cumin at the last."))

        # validate_evidence preserves original quote and marks needs_review
        words = ingest_words([
            {"text": "थोड़ा", "start": 0.1, "end": 0.5},
            {"text": "सरसों", "start": 0.5, "end": 0.9},
            {"text": "तेल", "start": 0.9, "end": 1.2},
        ])
        draft = {
            "steps": [{
                "instruction": "Add 3 tablespoons mustard oil",
                "evidence": [{"memory_id": "m1", "asset_id": "a1", "transcript_version": 1, "first_word": 0, "last_word": 2}],
            }],
            "asides": [],
            "timeline": [],
        }
        clean, rejected = validate_evidence(draft, memory_id="m1", asset_id="a1", transcript_revision=1, words=words)
        self.assertEqual(clean["steps"][0]["status"], "needs_review")
        self.assertEqual(clean["steps"][0]["instruction"], "थोड़ा सरसों तेल")
        self.assertTrue(any(r["reason"] == "semantic_unsupported" for r in rejected))

    def test_timeout_records_uncertain_cost_not_zero(self):
        mem = self.svc.create_memory(title="Timeout test", language="hi-IN")
        self.svc.attach_audio(mem["id"], b"TIMEOUT_AUDIO", "audio/wav", duration_ms=15000)
        with patch.object(self.sarvam, "transcribe_saaras", side_effect=ProviderError(502, "Transcription unavailable timeout", True)):
            with self.assertRaises(ServiceError):
                self.svc.transcribe_memory(mem["id"], consent_granted=True)

        rows = self.db.query_all("SELECT status, estimated_inr FROM usage_ledger WHERE memory_id=?", (mem["id"],))
        self.assertEqual(rows[0]["status"], "uncertain")
        self.assertGreater(rows[0]["estimated_inr"], 0.0)
        # Uncertain spend still counts toward daily budget cap
        self.assertGreater(self.svc.daily_spend_inr(), 0.0)

    def test_concurrent_budget_reservations_never_exceed_cap(self):
        successes = []
        blocked = []
        lock = threading.Lock()

        def worker():
            try:
                self.svc._reserve_budget("transcribe", "saaras:v4", 0.25, None)
                with lock:
                    successes.append(1)
            except ServiceError as e:
                if e.code == "budget_exceeded":
                    with lock:
                        blocked.append(1)

        with patch.dict("os.environ", {"BOLPOTLI_DAILY_BUDGET_INR": "0.50"}):
            threads = [threading.Thread(target=worker) for _ in range(10)]
            for t in threads:
                t.start()
            for t in threads:
                t.join()

        self.assertEqual(len(successes), 2)
        self.assertEqual(len(blocked), 8)
        self.assertEqual(self.svc.daily_spend_inr(), 0.50)

    def test_centralized_pricing_helpers(self):
        self.assertGreater(estimate_stt_inr(25000, conservative=True), 0.0)
        self.assertGreater(estimate_llm_inr(1000, 500, conservative=True), 0.0)
        self.assertGreater(estimate_tts_inr(120, conservative=True), 0.0)
        self.assertGreater(estimate_translate_inr(300, conservative=True), 0.0)


if __name__ == "__main__":
    unittest.main()
