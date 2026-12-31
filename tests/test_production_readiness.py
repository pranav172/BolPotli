"""Production-readiness regression tests for query-aware contradiction detection,
Sarvam 105B Ask generation, conversational follow-ups, and env precedence.
All external calls are mocked; zero paid API calls.
"""
from __future__ import annotations

import os
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from bolpotli.db import Database
from bolpotli.intelligence import detect_query_aware_contradictions, validate_generated_answer
from bolpotli.service import BolPotliService
from bolpotli.storage import LocalBlobStore


class ProductionReadinessTests(unittest.TestCase):
    def setUp(self) -> None:
        self._td = tempfile.TemporaryDirectory()
        self.db = Database(str(Path(self._td.name) / "b.db"))
        self.blobs = LocalBlobStore(str(Path(self._td.name) / "m"))
        self.svc = BolPotliService(db=self.db, blobs=self.blobs)

        # Shared DB containing BOTH conflicting milk recipes AND ginger/sugar/document memories
        self.m_maa = self.svc.create_memory(
            title="Maa ki Chai",
            speaker_label="Maa",
            kind="recipe",
            language="hi-IN",
            transcript_text="पहले पानी और 1 टुकड़ा अदरक उबालें। फिर 2 कप दूध डालकर 5 मिनट धीमी आंच पर पकाएं।",
            owner_id="local",
        )
        with self.db.session(owner_id="local"):
            self.db.execute(
                """INSERT INTO followups(id, memory_id, field_name, question_text, status, answer_text, created_at, updated_at)
                   VALUES('fu_s1', ?, 'sugar', 'How much sugar should be added?', 'answered', '2 spoons of sugar.', '2026-12-31T00:00:00Z', '2026-12-31T00:00:00Z')""",
                (self.m_maa["id"],),
                owner_id="local",
            )
        self.svc.create_memory(
            title="Papa ki Chai",
            speaker_label="Papa",
            kind="recipe",
            language="en-IN",
            transcript_text="Add 1 cup of milk for tea. Or maybe 3 cups of milk.",
            owner_id="local",
        )
        self.svc.create_memory(
            title="Dadi Chai Note",
            speaker_label="Dadi",
            kind="recipe",
            language="en-IN",
            transcript_text="Add 2 cups of milk for tea.",
            owner_id="local",
        )
        self.svc.create_memory(
            title="Handwritten Ginger Tea Page",
            speaker_label="Nani Notebook",
            kind="document",
            language="hi-IN",
            transcript_text="सामग्री: 2 कप दूध, 1 कप पानी, 2 चम्मच चीनी, 1 छोटा टुकड़ा अदरक।",
            owner_id="local",
        )
        self.svc.create_memory(
            title="Kheer Recipe",
            speaker_label="Maa",
            kind="recipe",
            language="en-IN",
            transcript_text="Add 4 cups of milk for kheer.",
            owner_id="local",
        )

    def tearDown(self) -> None:
        self.db._conn.close()
        self._td.cleanup()

    def test_milk_conflict_never_invalidates_sugar_or_ginger_question(self) -> None:
        res_sugar = self.svc.intelligent_ask("How much sugar should be added?", owner_id="local")
        self.assertEqual(res_sugar["status"], "supported")
        self.assertIn("followup_answer", [m["source_type"] for m in res_sugar["matches"]])

        res_ginger = self.svc.intelligent_ask("When to add ginger in tea?", owner_id="local")
        self.assertEqual(res_ginger["status"], "supported")

    def test_genuine_milk_conflict_in_same_recipe_is_contradictory(self) -> None:
        res = self.svc.intelligent_ask("How many cups of milk for tea?", owner_id="local")
        self.assertEqual(res["status"], "contradictory")

    def test_different_recipes_marked_ambiguous_not_contradictory(self) -> None:
        qc = detect_query_aware_contradictions(
            "How much milk should I add?",
            [
                {"memory_id": "m1", "title": "Chai Recipe", "text": "Add 2 cups of milk.", "source_type": "original"},
                {"memory_id": "m2", "title": "Kheer Recipe", "text": "Add 4 cups of milk.", "source_type": "original"},
            ],
        )
        self.assertEqual(qc["status"], "ambiguous")

    def test_self_correction_is_not_contradictory(self) -> None:
        qc = detect_query_aware_contradictions(
            "How much sugar?",
            [
                {"memory_id": "m1", "title": "Tea", "text": "Add 2 spoons of sugar, wait no, add 3 spoons of sugar.", "source_type": "original"},
                {"memory_id": "m2", "title": "Tea", "text": "Add 3 spoons of sugar.", "source_type": "followup_answer"},
            ],
        )
        self.assertEqual(qc["status"], "sufficient")

    def test_ask_generation_flag_off_by_default(self) -> None:
        with mock.patch.dict(os.environ, {"BOLPOTLI_ENABLE_ASK_GENERATION": "0"}):
            with mock.patch.object(self.svc.sarvam, "answer_grounded_ask") as mocked:
                res = self.svc.intelligent_ask(
                    "How much sugar should be added?",
                    owner_id="local",
                    use_generation=True,
                    consent_granted=True,
                )
                mocked.assert_not_called()
                self.assertFalse(res["used_generation"])

    def test_ask_generation_validates_and_caches_and_rejects_hallucinations(self) -> None:
        self.svc.sarvam.api_key = "test-key"
        with mock.patch.dict(os.environ, {"BOLPOTLI_ENABLE_ASK_GENERATION": "1"}):
            # 1. Valid grounded answer is used and cached on repeat
            with mock.patch.object(
                self.svc.sarvam,
                "answer_grounded_ask",
                return_value=("Add 2 spoons of sugar.", 120, {"prompt_tokens": 100, "completion_tokens": 12}),
            ) as mocked:
                r1 = self.svc.intelligent_ask("How much sugar should be added?", owner_id="local", use_generation=True, consent_granted=True)
                r2 = self.svc.intelligent_ask("How much sugar should be added?", owner_id="local", use_generation=True, consent_granted=True)
                self.assertTrue(r1["used_generation"])
                self.assertTrue(r1["generation_validated"])
                self.assertEqual(r1["answer"], "Add 2 spoons of sugar.")
                self.assertEqual(r2["answer"], "Add 2 spoons of sugar.")
                self.assertEqual(mocked.call_count, 1)

            # 2. Unsupported number falls back to extractive answer
            with mock.patch.object(
                self.svc.sarvam,
                "answer_grounded_ask",
                return_value=("Add 9 spoons of sugar.", 110, {"prompt_tokens": 100, "completion_tokens": 12}),
            ):
                r3 = self.svc.intelligent_ask("sugar quantity please", owner_id="local", use_generation=True, consent_granted=True)
                self.assertFalse(r3["used_generation"])
                self.assertFalse(r3["generation_validated"])
                self.assertTrue("2 spoons" in r3["answer"] or "2 चम्मच" in r3["answer"])

    def test_validation_rejects_dropped_negation(self) -> None:
        ok, reason = validate_generated_answer(
            "Add salt to the tea.",
            [{"text": "Do not add salt to the tea."}],
        )
        self.assertFalse(ok)
        self.assertEqual(reason, "dropped_negation")

    def test_conversational_followup_resolves_same_recipe(self) -> None:
        r1 = self.svc.intelligent_ask("Maa ki Chai", owner_id="local")
        self.assertEqual(r1["status"], "supported")
        ctx = r1["conversation_context"]
        self.assertIsNotNone(ctx)
        r2 = self.svc.intelligent_ask("And sugar?", owner_id="local", conversation_context=ctx)
        self.assertEqual(r2["status"], "supported")
        self.assertEqual(r2["matches"][0]["memory_id"], self.m_maa["id"])

    def test_ask_cache_invalidates_on_followup_edit(self) -> None:
        self.svc.sarvam.api_key = "test-key"
        with mock.patch.dict(os.environ, {"BOLPOTLI_ENABLE_ASK_GENERATION": "1"}):
            with mock.patch.object(
                self.svc.sarvam,
                "answer_grounded_ask",
                side_effect=[
                    ("Add 2 spoons of sugar.", 100, {"prompt_tokens": 50, "completion_tokens": 10}),
                    ("Add 5 spoons of sugar.", 100, {"prompt_tokens": 50, "completion_tokens": 10}),
                ],
            ) as mocked:
                # Use dedicated recipe with no conflicting sugar doc
                m = self.svc.create_memory(
                    title="Rose Lassi",
                    speaker_label="Nani",
                    kind="recipe",
                    language="en-IN",
                    transcript_text="Blend yogurt with rose syrup.",
                    owner_id="local",
                )
                with self.db.session(owner_id="local"):
                    self.db.execute(
                        """INSERT INTO followups(id, memory_id, field_name, question_text, status, answer_text, created_at, updated_at)
                           VALUES('fu_rl_1', ?, 'syrup', 'How much rose syrup?', 'answered', '2 spoons of rose syrup.', '2026-12-31T00:00:00Z', '2026-12-31T00:00:00Z')""",
                        (m["id"],),
                        owner_id="local",
                    )
                r1 = self.svc.intelligent_ask("How much rose syrup in Rose Lassi?", owner_id="local", use_generation=True, consent_granted=True)
                self.assertEqual(r1["answer"], "Add 2 spoons of sugar.")
                with self.db.session(owner_id="local"):
                    self.db.execute(
                        "UPDATE followups SET answer_text = ? WHERE id = 'fu_rl_1'",
                        ("5 spoons of rose syrup.",),
                        owner_id="local",
                    )
                r2 = self.svc.intelligent_ask("How much rose syrup in Rose Lassi?", owner_id="local", use_generation=True, consent_granted=True)
                self.assertEqual(mocked.call_count, 2)
                self.assertEqual(r2["answer"], "Add 5 spoons of sugar.")

    def test_ask_cache_invalidates_on_document_edit_and_delete(self) -> None:
        self.svc.sarvam.api_key = "test-key"
        doc = self.svc.create_memory(
            title="Halwa Card",
            speaker_label="Bua",
            kind="document",
            language="en-IN",
            transcript_text="Use 2 spoons of cardamom in halwa.",
            owner_id="local",
        )
        with mock.patch.dict(os.environ, {"BOLPOTLI_ENABLE_ASK_GENERATION": "1"}):
            with mock.patch.object(
                self.svc.sarvam,
                "answer_grounded_ask",
                side_effect=[
                    ("Use 2 spoons of cardamom.", 90, {"prompt_tokens": 40, "completion_tokens": 8}),
                    ("Use 4 spoons of cardamom.", 90, {"prompt_tokens": 40, "completion_tokens": 8}),
                ],
            ) as mocked:
                r1 = self.svc.intelligent_ask("cardamom halwa", owner_id="local", use_generation=True, consent_granted=True)
                self.assertEqual(r1["answer"], "Use 2 spoons of cardamom.")
                # Edit scanned document transcript via real phrases+text update
                with self.db.session(owner_id="local"):
                    self.db.execute(
                        "UPDATE transcripts SET text = ?, phrases_json = '[]', revision = revision + 1 WHERE memory_id = ?",
                        ("Use 4 spoons of cardamom in halwa.", doc["id"]),
                        owner_id="local",
                    )
                r2 = self.svc.intelligent_ask("cardamom halwa", owner_id="local", use_generation=True, consent_granted=True)
                self.assertEqual(mocked.call_count, 2)
                self.assertEqual(r2["answer"], "Use 4 spoons of cardamom.")
                # Delete source memory -> absent
                self.svc.delete_memory(doc["id"], owner_id="local")
                r3 = self.svc.intelligent_ask("cardamom halwa", owner_id="local", use_generation=True, consent_granted=True)
                self.assertEqual(r3["status"], "absent")

    def test_conversation_context_cannot_leak_across_owners(self) -> None:
        secret = self.svc.create_memory(
            title="Owner A Secret",
            speaker_label="Owner A",
            kind="story",
            language="en-IN",
            transcript_text="Hidden family heirloom key is under the brass lamp.",
            owner_id="owner_a",
        )
        fake_ctx = {
            "last_memory_id": secret["id"],
            "last_title": "Owner A Secret",
            "last_speaker": "Owner A",
        }
        res_b = self.svc.intelligent_ask("And lamp?", owner_id="owner_b", conversation_context=fake_ctx)
        self.assertEqual(res_b["status"], "absent")
        self.assertEqual(res_b["matches"], [])

    def test_document_kind_persists_and_returns_document_source_type_without_timestamps(self) -> None:
        doc = self.svc.create_memory(
            title="Scanned Card",
            speaker_label="Nani",
            kind="document",
            language="hi-IN",
            transcript_text="2 चम्मच चीनी और 1 छोटा टुकड़ा अदरक।",
            owner_id="owner_doc_a",
        )
        self.assertEqual(doc["kind"], "document")
        reopened = self.svc.get_memory(doc["id"], owner_id="owner_doc_a")
        self.assertEqual(reopened["kind"], "document")
        ask_a = self.svc.intelligent_ask("Nani चम्मच चीनी", owner_id="owner_doc_a")
        self.assertEqual(ask_a["status"], "supported")
        self.assertEqual(ask_a["matches"][0]["source_type"], "document")
        self.assertIsNone(ask_a["matches"][0]["start_ms"])
        self.assertIsNone(ask_a["matches"][0]["end_ms"])
        # Cross-owner Ask isolation for scanned documents
        ask_b = self.svc.intelligent_ask("Nani चम्मच चीनी", owner_id="owner_doc_b")
        self.assertEqual(ask_b["status"], "absent")
        self.assertEqual(ask_b["matches"], [])

    def test_document_job_ownership_survives_restart_using_audit_result_column(self) -> None:
        from bolpotli.service import ServiceError

        job_id = "docjob_persist_001"
        self.svc._audit("document_ai_submit", job_id, None, "owner_a")
        self.svc._doc_job_owners = {job_id: "owner_a"}

        mock_status = {"status": "completed"}
        mock_results = {"documents": [{"pages": [{"blocks": [{"text": "2 cups milk"}]}]}]}

        with mock.patch.dict(os.environ, {"BOLPOTLI_ENABLE_DOCUMENT_AI": "1"}):
            with mock.patch("bolpotli.service.DocumentAIClient") as mock_cli_cls:
                mock_cli = mock_cli_cls.return_value
                mock_cli.get_job_status.return_value = mock_status
                mock_cli.get_job_results.return_value = mock_results

                # Owner A before restart
                res_a_before = self.svc.get_document_job(job_id, owner_id="owner_a")
                self.assertEqual(res_a_before["status"], "completed")

                # Owner B before restart -> 404, no extra provider call
                calls_before_b = mock_cli.get_job_status.call_count
                with self.assertRaises(ServiceError) as ctx_b1:
                    self.svc.get_document_job(job_id, owner_id="owner_b")
                self.assertEqual(ctx_b1.exception.status, 404)
                self.assertEqual(mock_cli.get_job_status.call_count, calls_before_b)

                # Simulate server restart (new BolPotliService with empty in-memory _doc_job_owners)
                svc_restarted = BolPotliService(db=self.db, blobs=self.blobs)

                # Owner A after restart -> resolved via audit_events.result
                res_a_after = svc_restarted.get_document_job(job_id, owner_id="owner_a")
                self.assertEqual(res_a_after["status"], "completed")

                # Owner B after restart -> 404
                calls_before_b2 = mock_cli.get_job_status.call_count
                with self.assertRaises(ServiceError) as ctx_b2:
                    svc_restarted.get_document_job(job_id, owner_id="owner_b")
                self.assertEqual(ctx_b2.exception.status, 404)
                self.assertEqual(mock_cli.get_job_status.call_count, calls_before_b2)

                # Unknown job ID -> 404
                with self.assertRaises(ServiceError) as ctx_u:
                    svc_restarted.get_document_job("docjob_unknown_999", owner_id="owner_a")
                self.assertEqual(ctx_u.exception.status, 404)

                # Deleted job -> 404
                with self.db.session(owner_id="owner_a"):
                    self.db.execute(
                        "DELETE FROM audit_events WHERE action = 'document_ai_submit' AND result = ?",
                        (job_id,),
                        owner_id="owner_a",
                    )
                with self.assertRaises(ServiceError) as ctx_del:
                    svc_restarted.get_document_job(job_id, owner_id="owner_a")
                self.assertEqual(ctx_del.exception.status, 404)

    def test_deleted_memory_excluded_while_undeleted_hindi_ginger_doc_remains_searchable(self) -> None:
        m_chai = self.svc.create_memory(
            title="Maa ki Chai",
            speaker_label="Maa",
            kind="recipe",
            language="hi-IN",
            transcript_text="Add 2 cups of milk and ginger.",
            owner_id="del_user_a",
        )
        m_doc = self.svc.create_memory(
            title="Scanned Notebook Page",
            speaker_label="Nani",
            kind="document",
            language="hi-IN",
            transcript_text="2 चम्मच चीनी और 1 छोटा टुकड़ा अदरक।",
            owner_id="del_user_a",
        )
        m_b = self.svc.create_memory(
            title="Secret User B Memory",
            speaker_label="Bob",
            kind="story",
            language="en-IN",
            transcript_text="Confidential bicycle repair secret 999.",
            owner_id="del_user_b",
        )
        self.assertTrue(self.svc.delete_memory(m_chai["id"], owner_id="del_user_a")["deleted"])

        # Deleted memory MUST never appear in results; undeleted Hindi doc with अदरक (ginger) legitimately matches 'ginger'
        after_g = self.svc.intelligent_ask("ginger", owner_id="del_user_a")
        matched_ids = [m["memory_id"] for m in after_g["matches"]]
        self.assertNotIn(m_chai["id"], matched_ids)
        self.assertIn(m_doc["id"], matched_ids)

        # Compound query 'milk ginger' MUST abstain now that the only memory containing milk is deleted
        after_mg = self.svc.intelligent_ask("milk ginger", owner_id="del_user_a")
        self.assertEqual(after_mg["status"], "absent")
        self.assertNotIn(m_chai["id"], [m["memory_id"] for m in after_mg["matches"]])

        # Term unique to deleted memory ('milk') must be strictly absent
        after_milk = self.svc.intelligent_ask("milk", owner_id="del_user_a")
        self.assertEqual(after_milk["status"], "absent")
        self.assertEqual(after_milk["matches"], [])

        # Owner B's memory remains intact
        ask_b = self.svc.intelligent_ask("Confidential bicycle repair secret", owner_id="del_user_b")
        self.assertEqual(ask_b["status"], "supported")
        self.assertEqual(ask_b["matches"][0]["memory_id"], m_b["id"])

    def test_exact_cumin_sugar_production_bug_fixed(self) -> None:
        m_coffee = self.svc.create_memory(
            title="Morning Coffee",
            speaker_label="Myself",
            kind="recipe",
            language="hi-IN",
            transcript_text="कॉफी बनाओ।",
            owner_id="prod_bug_u1",
        )
        m_sugar_ans = self.svc.create_memory(
            title="Sugar answer",
            speaker_label="Myself",
            kind="plain",
            language="hi-IN",
            transcript_text="2 चम्मच चीनी डालनी है।",
            owner_id="prod_bug_u1",
        )
        with self.db.session(owner_id="prod_bug_u1"):
            self.db.execute(
                """INSERT INTO followups(id, memory_id, field_name, question_text, status, answer_text, answer_memory_id, created_at, updated_at)
                   VALUES('fu_prod_bug', ?, 'sugar', 'How much sugar should I add?', 'answered', '2 चम्मच चीनी डालनी है।', ?, 1000, 1000)""",
                (m_coffee["id"], m_sugar_ans["id"]),
                owner_id="prod_bug_u1",
            )
        # Cumin timing question MUST abstain (never return sugar follow-up!)
        res_cumin = self.svc.intelligent_ask("When should I add cumin?", owner_id="prod_bug_u1")
        self.assertEqual(res_cumin["status"], "absent")
        self.assertEqual(res_cumin["status_label"], "I couldn't find that")
        self.assertIn("cumin", res_cumin["answer"].lower())
        self.assertEqual(res_cumin["matches"], [])

        # Sugar quantity question MUST return exactly 1 deduplicated result with natural "You mentioned"
        res_sugar = self.svc.intelligent_ask("How much sugar?", owner_id="prod_bug_u1")
        self.assertEqual(res_sugar["status"], "supported")
        self.assertEqual(res_sugar["status_label"], "Found in your memories")
        self.assertEqual(len(res_sugar["matches"]), 1)
        self.assertTrue(res_sugar["answer"].startswith("You mentioned:"))

        # Sugar timing question MUST abstain (quantity-only evidence cannot answer timing!)
        res_sugar_when = self.svc.intelligent_ask("When should I add sugar?", owner_id="prod_bug_u1")
        self.assertEqual(res_sugar_when["status"], "absent")
        self.assertIn("doesn't mention when", res_sugar_when["answer"].lower())


if __name__ == "__main__":
    unittest.main()
