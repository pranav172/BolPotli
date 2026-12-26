"""Domain tests covering DB, storage, revisions, evidence, search, follow-ups, grants, export & delete."""
from __future__ import annotations

import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from bolpotli.db import Database
from bolpotli.sarvam import SarvamClient
from bolpotli.service import BolPotliService, ServiceError
from bolpotli.storage import LocalBlobStore


class TestBolPotliDomain(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        base = Path(self.tmp.name)
        self.db = Database(base / "test.db")
        self.blobs = LocalBlobStore(base / "blobs")
        self.svc = BolPotliService(self.db, self.blobs, SarvamClient(""))

    def tearDown(self) -> None:
        self.db.close()
        self.tmp.cleanup()

    def test_samples_seeded(self):
        mems = self.svc.list_memories()
        ids = {m["id"] for m in mems}
        self.assertIn("sample_aloo_chokha", ids)
        self.assertIn("sample_patna_train", ids)

    def test_create_attach_audio_and_verify(self):
        mem = self.svc.create_memory(
            title="Test pickle",
            speaker_label="Maa",
            kind="recipe",
            language="hi-IN",
            transcript_text="पहले आलू उबालकर मैश कर लो। फिर थोड़ा सरसों का तेल डालना।",
        )
        asset = self.svc.attach_audio(mem["id"], b"FAKE_WAV_BYTES", "audio/wav", duration_ms=5000)
        self.assertEqual(asset["state"], "verified")
        raw, mime = self.svc.read_asset_bytes(asset["id"])
        self.assertEqual(raw, b"FAKE_WAV_BYTES")
        self.assertEqual(mime, "audio/wav")

    def test_audio_rejects_bad_mime_and_traversal(self):
        mem = self.svc.create_memory(title="X")
        with self.assertRaises(ServiceError) as ctx:
            self.svc.attach_audio(mem["id"], b"data", "text/html")
        self.assertEqual(ctx.exception.status, 415)
        with self.assertRaises(ValueError):
            self.blobs.get("../secret")

    def test_transcript_edit_creates_revision_and_blocks_stale(self):
        mem = self.svc.create_memory(title="Recipe", transcript_text="पहले जीरा डालो।")
        updated = self.svc.edit_transcript(mem["id"], "पहले थोड़ा जीरा डालो।", expected_revision=1)
        self.assertEqual(updated["revision"], 2)
        self.assertEqual(len(updated["revisions"]), 2)
        with self.assertRaises(ServiceError) as ctx:
            self.svc.edit_transcript(mem["id"], "stale write", expected_revision=1)
        self.assertEqual(ctx.exception.status, 409)

    def test_consent_required_before_transcribe(self):
        mem = self.svc.create_memory(title="Needs consent")
        self.svc.attach_audio(mem["id"], b"abc", "audio/wav")
        with self.assertRaises(ServiceError) as ctx:
            self.svc.transcribe_memory(mem["id"], consent_granted=False)
        self.assertEqual(ctx.exception.status, 403)

    def test_transcribe_with_mocked_saaras(self):
        mem = self.svc.create_memory(title="Mock STT")
        self.svc.attach_audio(mem["id"], b"abc", "audio/wav")
        fake_res = {
            "transcript": "पहले जीरा डालो।",
            "language": "hi-IN",
            "words": [
                {"word_id": 0, "text": "पहले", "start_ms": 100, "end_ms": 400},
                {"word_id": 1, "text": "जीरा", "start_ms": 420, "end_ms": 800},
                {"word_id": 2, "text": "डालो।", "start_ms": 820, "end_ms": 1200},
            ],
            "phrases": [{"id": "p0", "first_word": 0, "last_word": 2, "start_ms": 100, "end_ms": 1200, "start": 0.1, "end": 1.2, "text": "पहले जीरा डालो।"}],
            "rows": [],
            "latency_ms": 120,
        }
        with patch.object(self.svc.sarvam, "transcribe_saaras", return_value=fake_res):
            res = self.svc.transcribe_memory(mem["id"], consent_granted=True)
        self.assertEqual(res["revision"], 2)
        self.assertEqual(res["transcript"]["source"], "saaras:v4")
        self.assertEqual(res["transcript"]["words"][0]["start_ms"], 100)

    def test_organise_preserves_vagueness_asides_and_missing_salt(self):
        res = self.svc.organise_memory("sample_aloo_chokha", kind="recipe", use_live_llm=False)
        d = res["derivative"]["data"]
        self.assertTrue(len(d["steps"]) >= 2)
        self.assertTrue(len(d["asides"]) >= 1)
        self.assertEqual(len(d["open_questions"]), 1)
        self.assertTrue(any(q["field"] == "salt" for q in d["missing_fields"]))
        oil_ings = [i for i in d["ingredients"] if "oil" in i["name"]]
        self.assertTrue(oil_ings and oil_ings[0]["amount_spoken"] == "थोड़ा")
        self.assertIsNone(oil_ings[0]["normalized_amount"])

    def test_search_bilingual_and_honest_abstention(self):
        hit = self.svc.search("When does the chilli go in?")
        self.assertEqual(hit["status"], "supported")
        self.assertTrue(any("हरी मिर्च" in m["excerpt"] for m in hit["matches"]))

        miss = self.svc.search("How much salt?")
        self.assertEqual(miss["status"], "absent")
        self.assertEqual(miss["matches"], [])

    def test_followup_saved_separately(self):
        fu = self.svc.add_followup("sample_aloo_chokha", "How much salt?", field_name="salt")
        answered = self.svc.answer_followup(fu["id"], "One pinch at the end.", speaker_label="Maa")
        self.assertEqual(answered["status"], "answered")
        self.assertIsNotNone(answered["answer_memory_id"])
        # Original sample unchanged
        orig = self.svc.get_memory("sample_aloo_chokha")
        self.assertNotIn("One pinch", orig["transcript"]["text"])

    def test_grant_resolve_and_revoke(self):
        mem = self.svc.create_memory(title="Shared recipe", transcript_text="थोड़ा तेल।")
        g = self.svc.create_grant(mem["id"], recipient_label="Sister")
        resolved = self.svc.resolve_invite(g["token"])
        self.assertEqual(resolved["access_role"], "read_only_listener")
        self.assertNotIn("grants", resolved)
        self.svc.revoke_grant(g["id"])
        with self.assertRaises(ServiceError) as ctx:
            self.svc.resolve_invite(g["token"])
        self.assertEqual(ctx.exception.status, 404)

    def test_export_and_tombstone_delete(self):
        mem = self.svc.create_memory(title="To delete", transcript_text="secret words")
        self.svc.attach_audio(mem["id"], b"AUDIO", "audio/wav")
        bundle = self.svc.export_memory(mem["id"])
        self.assertEqual(bundle["format"], "bolpotli.export.v1")

        out = self.svc.delete_memory(mem["id"])
        self.assertTrue(out["deleted"])
        self.assertEqual(out["assets_purged"], 1)
        with self.assertRaises(ServiceError):
            self.svc.get_memory(mem["id"])
        self.assertEqual(self.svc.search("secret words")["status"], "absent")


if __name__ == "__main__":
    unittest.main()
