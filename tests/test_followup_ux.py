"""Regression tests for P0 follow-up answer linking and P1 storage statistics.

All tests run offline against an isolated temporary SQLite database.
No live Sarvam or Supabase network calls are made.
"""
from __future__ import annotations

import os
import tempfile
import unittest

from bolpotli.db import Database
from bolpotli.service import BolPotliService, ServiceError
from bolpotli.storage import LocalBlobStore


def _make_service(tmpdir: str) -> BolPotliService:
    db = Database(os.path.join(tmpdir, "bolpotli.db"))
    blobs = LocalBlobStore(os.path.join(tmpdir, "blobs"))
    return BolPotliService(db=db, blobs=blobs, sarvam=None)


class FollowupUxTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.svc = _make_service(self._tmp.name)

    def tearDown(self) -> None:
        self.svc.db.close()
        self._tmp.cleanup()

    def test_linked_followup_answer_excluded_from_library_and_counted_in_storage(self) -> None:
        parent = self.svc.create_memory(
            title="Maa ki kheer",
            speaker_label="Maa",
            kind="recipe",
            language="hi-IN",
            transcript_text="पहले दूध उबालो फिर चीनी डालो।",
            transcript_source="manual",
            owner_id="owner_a",
        )
        parent_id = parent["id"]
        parent_audio = b"PARENTA" * 100
        self.svc.attach_audio(
            parent_id,
            parent_audio,
            mime_type="audio/webm",
            duration_ms=4000,
            owner_id="owner_a",
        )

        fu = self.svc.add_followup(
            parent_id,
            field_name="sugar",
            question_text="चीनी कितनी डालनी है?",
            owner_id="owner_a",
        )

        # Before answering
        lib_before = self.svc.list_memories(include_samples=False, owner_id="owner_a")
        self.assertEqual(len(lib_before), 1)
        self.assertEqual(lib_before[0]["answer_count"], 0)

        # Create linked answer memory with its own independent audio
        ans_mem = self.svc.create_memory(
            title="Answer: sugar",
            speaker_label="Maa",
            kind="plain",
            language="hi-IN",
            transcript_text="दो चम्मच चीनी डालनी है।",
            transcript_source="manual",
            owner_id="owner_a",
        )
        ans_audio = b"ANSWERB" * 150
        self.svc.attach_audio(
            ans_mem["id"],
            ans_audio,
            mime_type="audio/webm",
            duration_ms=2500,
            owner_id="owner_a",
        )
        self.svc.answer_followup(
            fu["id"],
            answer_text="दो चम्मच चीनी डालनी है।",
            answer_memory_id=ans_mem["id"],
            owner_id="owner_a",
        )

        # Top-level library must still show ONLY the parent memory, with answer_count == 1
        lib_after = self.svc.list_memories(include_samples=False, owner_id="owner_a")
        self.assertEqual(len(lib_after), 1)
        self.assertEqual(lib_after[0]["id"], parent_id)
        self.assertEqual(lib_after[0]["answer_count"], 1)

        # Parent detail must include the enriched answered followup with answer_asset_id
        detail = self.svc.get_memory(parent_id, owner_id="owner_a")
        self.assertIsNotNone(detail)
        self.assertEqual(len(detail["followups"]), 1)
        saved_fu = detail["followups"][0]
        self.assertEqual(saved_fu["status"], "answered")
        self.assertEqual(saved_fu["answer_text"], "दो चम्मच चीनी डालनी है।")
        self.assertEqual(saved_fu["answer_memory_id"], ans_mem["id"])
        self.assertTrue(saved_fu["answer_asset_id"])
        self.assertEqual(saved_fu["answer_duration_ms"], 2500)
        self.assertEqual(saved_fu["answer_speaker_label"], "Maa")

        # Original parent transcript must remain untouched
        self.assertEqual(detail["transcript"]["text"], "पहले दूध उबालो फिर चीनी डालो।")

        # Storage summary must count top-level recordings separately, track linked_answer_count,
        # and include bytes from BOTH parent and linked answer audio.
        summary = self.svc.storage_summary(owner_id="owner_a")
        self.assertEqual(summary["recording_count"], 1)
        self.assertEqual(summary["linked_answer_count"], 1)
        self.assertEqual(summary["audio_bytes"], len(parent_audio) + len(ans_audio))

        # Cross-owner isolation: owner_b cannot see owner_a's memory or storage
        lib_b = self.svc.list_memories(include_samples=False, owner_id="owner_b")
        self.assertEqual(lib_b, [])
        with self.assertRaises(ServiceError) as ctx:
            self.svc.get_memory(parent_id, owner_id="owner_b")
        self.assertEqual(ctx.exception.status, 404)
        summary_b = self.svc.storage_summary(owner_id="owner_b")
        self.assertEqual(summary_b["recording_count"], 0)
        self.assertEqual(summary_b["linked_answer_count"], 0)
        self.assertEqual(summary_b["audio_bytes"], 0)

    def test_typed_followup_answer_does_not_create_library_entry(self) -> None:
        parent = self.svc.create_memory(
            title="Nani ki chai",
            speaker_label="Nani",
            kind="recipe",
            language="hi-IN",
            transcript_text="अदरक कूटकर डालो।",
            transcript_source="manual",
            owner_id="owner_a",
        )
        fu = self.svc.add_followup(
            parent["id"],
            field_name="ginger",
            question_text="अदरक कितना डालना है?",
            owner_id="owner_a",
        )
        self.svc.answer_followup(
            fu["id"],
            answer_text="एक छोटा टुकड़ा।",
            owner_id="owner_a",
        )

        lib = self.svc.list_memories(include_samples=False, owner_id="owner_a")
        self.assertEqual(len(lib), 1)
        self.assertEqual(lib[0]["answer_count"], 1)
        detail = self.svc.get_memory(parent["id"], owner_id="owner_a")
        self.assertEqual(detail["followups"][0]["status"], "answered")
        self.assertEqual(detail["followups"][0]["answer_text"], "एक छोटा टुकड़ा।")
        self.assertIsNone(detail["followups"][0]["answer_asset_id"])


if __name__ == "__main__":
    unittest.main()
