"""Production-readiness audit regression tests (zero live API credits used)."""
from __future__ import annotations

import http.client
import json
from pathlib import Path
import tempfile
import threading
import unittest
from unittest.mock import patch

import server
from bolpotli.coordinator import AgentCoordinator, validate_evidence
from bolpotli.db import Database
from bolpotli.evidence import build_phrases, ingest_words
from bolpotli.sarvam import SarvamClient
from bolpotli.service import BolPotliService, ServiceError
from bolpotli.storage import LocalBlobStore


class TestAuditRegressions(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.base = Path(self.tmp.name)
        self.db = Database(self.base / "audit.db")
        self.blobs = LocalBlobStore(self.base / "blobs")
        self.sarvam = SarvamClient("mock-key")
        self.svc = BolPotliService(self.db, self.blobs, self.sarvam)

    def tearDown(self) -> None:
        self.db.close()
        self.tmp.cleanup()

    def test_atomic_budget_blocks_overspend_across_stt_105b_and_tts(self):
        mem = self.svc.create_memory(title="Test", transcript_text="पहले जीरा।")
        self.svc.attach_audio(mem["id"], b"WAV", "audio/wav")

        # Exhaust budget with a reserved row (simulating an in-flight call)
        with patch.dict("os.environ", {"BOLPOTLI_DAILY_BUDGET_INR": "0.20"}):
            res_id = self.svc._reserve_budget("transcribe", "saaras:v4", 0.20, mem["id"])
            self.assertEqual(self.svc.daily_spend_inr(), 0.20)

            with self.assertRaises(ServiceError) as e_tts:
                self.svc.speak_followup("test", "hi-IN")
            self.assertEqual(e_tts.exception.code, "budget_exceeded")

            with self.assertRaises(ServiceError) as e_stt:
                self.svc.transcribe_memory(mem["id"], consent_granted=True)
            self.assertEqual(e_stt.exception.code, "budget_exceeded")

            # Settling failure releases reserved spend back to 0.0
            self.svc._settle_budget(res_id, "error_429", 0, 0.0)
            self.assertEqual(self.svc.daily_spend_inr(), 0.0)

    def test_delete_purges_ai_cache_followups_and_search(self):
        mem = self.svc.create_memory(title="Private dal", speaker_label="Maa", kind="recipe", transcript_text="थोड़ा सरसों का तेल डालना।")
        self.svc.organise_memory(mem["id"], kind="recipe", use_live_llm=False)
        self.svc.add_followup(mem["id"], "How much oil?", field_name="mustard oil")

        self.assertEqual(len(self.db.query_all("SELECT * FROM ai_cache WHERE memory_id=?", (mem["id"],))), 1)
        self.assertEqual(len(self.db.query_all("SELECT * FROM followups WHERE memory_id=?", (mem["id"],))), 1)

        self.svc.delete_memory(mem["id"])
        self.assertEqual(self.db.query_all("SELECT * FROM ai_cache WHERE memory_id=?", (mem["id"],)), [])
        self.assertEqual(self.db.query_all("SELECT * FROM followups WHERE memory_id=?", (mem["id"],)), [])
        self.assertEqual(self.svc.search("Private dal", include_samples=False)["status"], "absent")

    def test_edit_transcript_invalidates_ai_cache_and_derivatives(self):
        mem = self.svc.create_memory(title="Soup", speaker_label="Papa", kind="recipe", transcript_text="थोड़ा तेल।")
        self.svc.organise_memory(mem["id"], kind="recipe", use_live_llm=False)
        self.assertEqual(len(self.db.query_all("SELECT * FROM ai_cache WHERE memory_id=?", (mem["id"],))), 1)

        updated = self.svc.edit_transcript(mem["id"], "एक चम्मच तेल और नमक।", expected_revision=1)
        self.assertTrue(updated["derivative"]["stale"])
        self.assertEqual(self.db.query_all("SELECT * FROM ai_cache WHERE memory_id=?", (mem["id"],)), [])

    def test_samples_excluded_from_personal_search(self):
        res = self.svc.search("chilli", include_samples=False)
        self.assertEqual(res["status"], "absent")
        self.assertEqual(res["matches"], [])

    def test_linked_followup_survives_db_reopen(self):
        mem = self.svc.create_memory(title="Pickle", speaker_label="Dadi", kind="recipe", transcript_text="थोड़ा तेल।")
        fu = self.svc.add_followup(mem["id"], "How much oil?", field_name="oil")
        self.svc.answer_followup(fu["id"], "Half katori", speaker_label="Dadi")

        # Simulate server restart by closing & reopening SQLite
        self.db.close()
        self.db = Database(self.base / "audit.db")
        reopened = BolPotliService(self.db, self.blobs, self.sarvam)
        loaded = reopened.get_memory(mem["id"])
        self.assertEqual(loaded["followups"][0]["status"], "answered")
        self.assertEqual(loaded["followups"][0]["answer_text"], "Half katori")

    def test_semantic_quote_mismatch_rejected(self):
        words = ingest_words([
            {"text": "आलू", "start": 0.1, "end": 0.5},
            {"text": "उबाल", "start": 0.5, "end": 0.9},
            {"text": "लो", "start": 0.9, "end": 1.2},
        ])
        draft = {
            "steps": [
                {
                    "instruction": "Add cinnamon",
                    "quote": "दालचीनी डालो",
                    "evidence": [{"memory_id": "m1", "asset_id": "a1", "transcript_version": 1, "first_word": 0, "last_word": 2}],
                }
            ],
            "asides": [],
            "timeline": [],
        }
        clean, rejected = validate_evidence(draft, memory_id="m1", asset_id="a1", transcript_revision=1, words=words)
        self.assertEqual(clean["steps"], [])
        self.assertEqual(rejected[0]["reason"], "quote_mismatch")

    def test_unrelated_memory_types_bicycle_story_birthday_and_conflict(self):
        coord = AgentCoordinator(SarvamClient(""))

        # 1. Father repairing bicycle
        bike_text = "पहले चेन पर थोड़ा तेल लगाओ। फिर पैडल घुमाकर चेक करो।"
        w_bike = ingest_words(None, bike_text)
        r_bike = coord.coordinate_memory(
            memory={"id": "m_bike", "title": "Fix bicycle chain", "language": "hi-IN", "revision": 1, "asset_id": None},
            words=w_bike, phrases=build_phrases(w_bike), transcript_text=bike_text, kind_hint="skill",
        )
        self.assertEqual(r_bike["classification"]["kind"], "skill")
        self.assertIsNone(r_bike["followup"])  # No recipe salt question for a bicycle repair

        # 2. Grandmother childhood story
        story_text = "बचपन में हम सब छत पर सोते थे और दादी कहानी सुनाती थीं।"
        w_story = ingest_words(None, story_text)
        r_story = coord.coordinate_memory(
            memory={"id": "m_story", "title": "Rooftop nights", "language": "hi-IN", "revision": 1, "asset_id": None},
            words=w_story, phrases=build_phrases(w_story), transcript_text=story_text, kind_hint="story",
        )
        self.assertEqual(r_story["decision"], "none")
        self.assertIsNone(r_story["followup"])

        # 3. Personal birthday message
        msg_text = "जन्मदिन की बहुत शुभकामनाएँ, हमेशा खुश रहो।"
        w_msg = ingest_words(None, msg_text)
        r_msg = coord.coordinate_memory(
            memory={"id": "m_msg", "title": "Birthday wish", "language": "hi-IN", "revision": 1, "asset_id": None},
            words=w_msg, phrases=build_phrases(w_msg), transcript_text=msg_text, kind_hint="message",
        )
        self.assertIsNone(r_msg["followup"])

        # 4. Two conflicting versions surfaced as ambiguous
        self.svc.create_memory(title="Kheer", speaker_label="Maa", kind="recipe", transcript_text="दो चम्मच चीनी डालो।")
        self.svc.create_memory(title="Kheer", speaker_label="Bua", kind="recipe", transcript_text="चार चम्मच चीनी डालो।")
        hit = self.svc.search("sugar", include_samples=False)
        self.assertEqual(hit["status"], "ambiguous")
        self.assertEqual(hit["distinct_memories"], 2)

    def test_legacy_transcribe_enforces_budget(self):
        server.reset_service_for_tests(self.svc)
        server.TRANSCRIBE_CACHE.clear()
        http_srv = server.ThreadingHTTPServer(("127.0.0.1", 0), server.App)
        threading.Thread(target=http_srv.serve_forever, daemon=True).start()
        conn = http.client.HTTPConnection(*http_srv.server_address, timeout=5)
        try:
            with patch.dict("os.environ", {"BOLPOTLI_DAILY_BUDGET_INR": "0.10"}), patch.object(server, "KEY", "mock-key"):
                hdrs = {"Host": server.HOST, "Origin": "http://" + server.HOST, "X-BolPotli": "1", "Content-Type": "audio/wav"}
                conn.request("POST", "/transcribe", body=b"UNIQUE_CLIP_999", headers=hdrs)
                resp = conn.getresponse()
                body = json.loads(resp.read())
                self.assertEqual(resp.status, 429)
                self.assertEqual(body["code"], "budget_exceeded")
        finally:
            conn.close()
            http_srv.shutdown()
            http_srv.server_close()
            server.reset_service_for_tests(None)


if __name__ == "__main__":
    unittest.main()
