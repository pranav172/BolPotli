"""Offline unit tests for bolpotli/intelligence.py (mocked Sarvam REST contracts)."""
from __future__ import annotations

import io
import json
import unittest
from unittest import mock

from bolpotli.intelligence import (
    DictateClient,
    DocumentAIClient,
    PrismDecisionClient,
    TokenFactoryEmbeddingsClient,
    cosine_similarity,
    hybrid_rank_segments,
    make_embedding_cache_key,
)
from bolpotli.sarvam import ProviderError


class _FakeHTTPResp:
    def __init__(self, payload: dict):
        self._buf = io.BytesIO(json.dumps(payload).encode("utf-8"))

    def read(self, n=-1):
        return self._buf.read(n)

    def __enter__(self):
        return self

    def __exit__(self, *args):
        return False


class TestSarvamIntelligenceAdapters(unittest.TestCase):
    def test_embeddings_requires_consent_and_uses_official_contract(self) -> None:
        cli = TokenFactoryEmbeddingsClient(api_key="test_key")
        with self.assertRaises(ProviderError) as ctx:
            cli.embed(["hello"], consent_granted=False)
        self.assertEqual(ctx.exception.status_code, 403)

        captured = {}
        def fake_urlopen(req, timeout=20):
            captured["url"] = req.full_url
            captured["body"] = json.loads(req.data.decode("utf-8"))
            captured["auth"] = req.headers.get("Api-subscription-key")
            return _FakeHTTPResp({
                "object": "list",
                "model": "embeddinggemma-2",
                "data": [{"object": "embedding", "index": 0, "embedding": [1.0, 0.0, 0.0]}],
                "usage": {"prompt_tokens": 5, "total_tokens": 5},
            })

        with mock.patch("urllib.request.urlopen", side_effect=fake_urlopen):
            res = cli.embed([cli.format_query("milk in chai")], consent_granted=True)

        self.assertEqual(captured["url"], "https://api.sarvam.ai/v2/embeddings")
        self.assertEqual(captured["body"]["model"], "embeddinggemma-2")
        self.assertTrue(captured["body"]["input"][0].startswith("task: search result | query:"))
        self.assertEqual(res["embeddings"], [[1.0, 0.0, 0.0]])
        self.assertEqual(res["prompt_tokens"], 5)

    def test_embedding_cache_key_scopes_owner_model_and_revision(self) -> None:
        k1 = make_embedding_cache_key("owner_a", "दूध उबालो", transcript_revision=1)
        k2 = make_embedding_cache_key("owner_b", "दूध उबालो", transcript_revision=1)
        k3 = make_embedding_cache_key("owner_a", "दूध उबालो", transcript_revision=2)
        self.assertNotEqual(k1, k2)
        self.assertNotEqual(k1, k3)

    def test_hybrid_retrieval_enforces_owner_isolation_and_followup_source(self) -> None:
        segs = [
            {
                "memory_id": "mem_1", "owner_id": "owner_a", "transcript_revision": 1,
                "segment_id": "p0", "first_word": 0, "last_word": 3, "start_ms": 0, "end_ms": 2000,
                "source_type": "followup_answer", "source_asset_id": "ast_fu1",
                "title": "Maa ki chai", "speaker_label": "Maa",
                "text": "एक कप दूध डालो", "aliases": "milk doodh chai",
                "embedding": [0.9, 0.1, 0.0],
            },
            {
                "memory_id": "mem_secret", "owner_id": "owner_b", "transcript_revision": 1,
                "segment_id": "p0", "first_word": 0, "last_word": 3, "start_ms": 0, "end_ms": 1000,
                "source_type": "original", "source_asset_id": "ast_b1",
                "title": "Other user chai", "speaker_label": "Other",
                "text": "one cup milk chai", "aliases": "milk doodh chai",
                "embedding": [1.0, 0.0, 0.0],
            },
        ]
        hits = hybrid_rank_segments("How much milk in chai?", segs, owner_id="owner_a", query_embedding=[0.95, 0.05, 0.0])
        self.assertEqual(len(hits), 1)
        self.assertEqual(hits[0]["memory_id"], "mem_1")
        self.assertEqual(hits[0]["source_type"], "followup_answer")
        self.assertEqual(hits[0]["source_asset_id"], "ast_fu1")
        self.assertGreater(cosine_similarity([1.0, 0.0], [1.0, 0.0]), 0.99)

    def test_prism_requires_consent_and_detects_contradiction_deterministically(self) -> None:
        cli = PrismDecisionClient(api_key="test_key")
        with self.assertRaises(ProviderError):
            cli.evaluate({"sources": []}, consent_granted=False)

        fb = cli.deterministic_fallback({
            "question": "How much milk?",
            "sources": [
                {"text": "Add 2 cups of milk"},
                {"text": "Add 1 cup of milk"},
            ],
        })
        self.assertTrue(fb["fallback"])
        self.assertEqual(fb["decisions"]["evidence_sufficiency"]["choice"], "contradictory")
        self.assertEqual(fb["decisions"]["followup_necessity"]["choice"], "user_review")
        self.assertEqual(fb["decisions"]["has_contradiction"]["noul"], 1.0)

        captured = {}
        def fake_urlopen(req, timeout=20):
            captured["url"] = req.full_url
            captured["body"] = json.loads(req.data.decode("utf-8"))
            return _FakeHTTPResp({
                "model": "sarvam-prism",
                "answers": {
                    "evidence_sufficiency": {"type": "choice", "choice": "sufficient", "confidence": 0.91},
                },
            })

        with mock.patch("urllib.request.urlopen", side_effect=fake_urlopen):
            res = cli.evaluate({"question": "milk?", "sources": [{"text": "2 cups"}]}, consent_granted=True)
        self.assertEqual(captured["url"], "https://api.sarvam.ai/v2/systemone")
        self.assertEqual(captured["body"]["model"], "sarvam-prism")
        self.assertFalse(res["fallback"])

    def test_document_ai_validation_and_async_submit(self) -> None:
        cli = DocumentAIClient(api_key="test_key")
        with self.assertRaises(ProviderError):
            cli.submit_parse_job(b"%PDF-1.4", "application/pdf", consent_granted=False)
        with self.assertRaises(ProviderError) as bad_mime:
            cli.validate_document(b"abc", "text/html")
        self.assertEqual(bad_mime.exception.status_code, 415)

        def fake_urlopen(req, timeout=30):
            self.assertEqual(req.full_url, "https://api.sarvam.ai/doc-ai/v1/job/parse")
            return _FakeHTTPResp({"job_id": "job_123", "status": "queued"})

        with mock.patch("urllib.request.urlopen", side_effect=fake_urlopen):
            res = cli.submit_parse_job(b"\x89PNG\r\n\x1a\n", "image/png", consent_granted=True)
        self.assertEqual(res["job_id"], "job_123")
        self.assertEqual(res["source_type"], "document")

    def test_dictate_preserves_original_and_cleaned_text(self) -> None:
        cli = DictateClient(api_key="test_key")
        with self.assertRaises(ProviderError):
            cli.dictate(b"WAV", "audio/wav", consent_granted=False)

        def fake_urlopen(req, timeout=35):
            self.assertEqual(req.full_url, "https://api.sarvam.ai/v2/dictate")
            return _FakeHTTPResp({
                "text": "Let us meet on Wednesday.",
                "transcript": "um let us meet Tuesday no sorry Wednesday",
                "corrections": [],
                "degraded": None,
                "model": "dictate-v1-2026-11-11",
                "usage": {"audio_duration_s": 3.2},
            })

        with mock.patch("urllib.request.urlopen", side_effect=fake_urlopen):
            res = cli.dictate(b"RIFF", "audio/wav", language_code="en-IN", mode="transcribe", consent_granted=True)
        self.assertEqual(res["cleaned_text"], "Let us meet on Wednesday.")
        self.assertIn("Tuesday", res["original_transcript"])
        self.assertTrue(res["ai_cleaned"])


if __name__ == "__main__":
    unittest.main()
