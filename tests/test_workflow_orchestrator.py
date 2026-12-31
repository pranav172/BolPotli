"""Tests for Phase 1 intelligent workflow orchestrator and existing-memory /transcribe."""
from __future__ import annotations

import os
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from bolpotli.db import Database
from bolpotli.service import BolPotliService, ServiceError
from bolpotli.storage import LocalBlobStore


class WorkflowOrchestratorTests(unittest.TestCase):
    def setUp(self) -> None:
        self._td = tempfile.TemporaryDirectory()
        self.db = Database(str(Path(self._td.name) / "b.db"))
        self.blobs = LocalBlobStore(str(Path(self._td.name) / "m"))
        self.svc = BolPotliService(db=self.db, blobs=self.blobs)

    def tearDown(self) -> None:
        self.db._conn.close()
        self._td.cleanup()

    def test_audio_only_plans_transcribe_then_action(self) -> None:
        m = self.svc.create_memory(title="Audio Only", speaker_label="Maa", kind="recipe", language="hi-IN", owner_id="u1")
        self.svc.attach_audio(m["id"], b"RIFF" + b"\x00" * 64, "audio/wav", duration_ms=8000, owner_id="u1")

        p_org = self.svc.resolve_workflow_plan(m["id"], "organise", owner_id="u1")
        self.assertEqual(p_org["label"], "Transcribe & Organise")
        self.assertEqual([s["step"] for s in p_org["steps"]], ["transcribe", "organise"])
        self.assertTrue(p_org["requires_consent"])

        p_tr = self.svc.resolve_workflow_plan(m["id"], "translate", owner_id="u1", target_language="en-IN")
        self.assertEqual(p_tr["label"], "Transcribe & Translate")
        self.assertEqual([s["step"] for s in p_tr["steps"]], ["transcribe", "translate"])

        p_ask = self.svc.resolve_workflow_plan(m["id"], "ask", owner_id="u1")
        self.assertEqual(p_ask["label"], "Transcribe & Ask")
        self.assertEqual([s["step"] for s in p_ask["steps"]], ["transcribe", "ask"])

    def test_existing_transcript_reuses_without_retranscription(self) -> None:
        m = self.svc.create_memory(
            title="With Transcript",
            speaker_label="Maa",
            kind="recipe",
            language="hi-IN",
            transcript_text="2 चम्मच जीरा डालना।",
            owner_id="u1",
        )
        p_t = self.svc.resolve_workflow_plan(m["id"], "transcribe", owner_id="u1")
        self.assertTrue(p_t["reuse_existing"])
        self.assertEqual(p_t["steps"], [])

        p_org = self.svc.resolve_workflow_plan(m["id"], "organise", owner_id="u1")
        self.assertEqual([s["step"] for s in p_org["steps"]], ["organise"])

    def test_document_skips_speech_transcription(self) -> None:
        m = self.svc.create_memory(
            title="Recipe Card",
            speaker_label="Nani",
            kind="document",
            language="hi-IN",
            transcript_text="2 कप दूध और 1 कप पानी।",
            owner_id="u1",
        )
        p_org = self.svc.resolve_workflow_plan(m["id"], "organise", owner_id="u1")
        self.assertEqual([s["step"] for s in p_org["steps"]], ["organise"])

    def test_missing_content_blocks_with_manual_entry(self) -> None:
        m = self.svc.create_memory(title="Empty", speaker_label="Maa", kind="plain", language="hi-IN", owner_id="u1")
        p = self.svc.resolve_workflow_plan(m["id"], "organise", owner_id="u1")
        self.assertFalse(p["ready"])
        self.assertEqual(p["blocked_reason"], "missing_content")

    def test_budget_exhausted_preserves_recording(self) -> None:
        m = self.svc.create_memory(title="Clip", speaker_label="Maa", kind="recipe", language="hi-IN", owner_id="u1")
        self.svc.attach_audio(m["id"], b"RIFF" + b"\x00" * 64, "audio/wav", duration_ms=8000, owner_id="u1")
        with mock.patch.dict(os.environ, {"BOLPOTLI_DAILY_BUDGET_INR": "0"}):
            p = self.svc.resolve_workflow_plan(m["id"], "organise", owner_id="u1")
            self.assertFalse(p["ready"])
            self.assertEqual(p["blocked_reason"], "budget_exhausted")

    def test_transcribe_requires_consent_and_owner_isolation(self) -> None:
        m = self.svc.create_memory(title="Private Clip", speaker_label="Maa", kind="recipe", language="hi-IN", owner_id="u1")
        self.svc.attach_audio(m["id"], b"RIFF" + b"\x00" * 64, "audio/wav", duration_ms=5000, owner_id="u1")
        with self.assertRaises(ServiceError) as ctx_c:
            self.svc.transcribe_memory(m["id"], owner_id="u1", consent_granted=False)
        self.assertEqual(ctx_c.exception.status, 403)
        with self.assertRaises(ServiceError) as ctx_o:
            self.svc.transcribe_memory(m["id"], owner_id="u2", consent_granted=True)
        self.assertEqual(ctx_o.exception.status, 404)


if __name__ == "__main__":
    unittest.main()
