"""Regression tests for Sarvam 105B reasoning_effort=None, token diagnostics & fallback accounting.

All external provider calls are mocked — zero live Sarvam API credits consumed.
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
from bolpotli.coordinator import make_cache_key
from bolpotli.db import Database
from bolpotli.evidence import build_phrases, ingest_words
from bolpotli.sarvam import ProviderError, SarvamClient
from bolpotli.service import BolPotliService
from bolpotli.storage import LocalBlobStore


class TestSarvamReasoningAndDiagnostics(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        base = Path(self.tmp.name)
        self.db = Database(base / "diag.db")
        self.blobs = LocalBlobStore(base / "blobs")
        self.sarvam = SarvamClient("mock-key")
        self.svc = BolPotliService(self.db, self.blobs, self.sarvam)
        self.words = ingest_words([
            {"text": "पहले", "start": 0.5, "end": 0.9},
            {"text": "जीरा", "start": 0.9, "end": 1.3},
            {"text": "डालो।", "start": 1.3, "end": 1.8},
        ])
        self.phrases = build_phrases(self.words)
        self.mem = self.svc.create_memory(
            title="Jeera test",
            speaker_label="Maa",
            kind="recipe",
            language="hi-IN",
            transcript_text="पहले जीरा डालो।",
            raw_words=[
                {"text": "पहले", "start": 0.5, "end": 0.9},
                {"text": "जीरा", "start": 0.9, "end": 1.3},
                {"text": "डालो।", "start": 1.3, "end": 1.8},
            ],
        )

    def tearDown(self) -> None:
        self.db.close()
        self.tmp.cleanup()

    def test_outgoing_payload_disables_reasoning_and_sets_2048_max_tokens(self):
        captured_bytes = {}

        class FakeResp:
            def __enter__(self):
                return self

            def __exit__(self, *args):
                return False

            def read(self):
                return json.dumps({
                    "id": "req_ok_1",
                    "model": "sarvam-105b",
                    "choices": [{
                        "finish_reason": "stop",
                        "message": {
                            "content": json.dumps({
                                "kind": "recipe",
                                "steps": [{"instruction": "Add cumin first.", "source_phrase_ids": ["p0"]}],
                            })
                        },
                    }],
                    "usage": {"prompt_tokens": 180, "completion_tokens": 42, "total_tokens": 222},
                }).encode("utf-8")

        def fake_urlopen(req, timeout=35):
            captured_bytes["url"] = req.full_url
            captured_bytes["raw"] = req.data
            return FakeResp()

        with patch("bolpotli.sarvam.urllib.request.urlopen", side_effect=fake_urlopen):
            out, _ = self.sarvam.organise_with_105b(
                kind="recipe", title="Jeera test", language="hi-IN",
                phrases=self.phrases, words=self.words, asset_id=None, revision=1,
            )

        payload = json.loads(captured_bytes["raw"].decode("utf-8"))
        self.assertEqual(captured_bytes["url"], "https://api.sarvam.ai/v2/chat/completions")
        self.assertEqual(payload["model"], "sarvam-105b")
        self.assertEqual(payload["max_tokens"], 2048)
        self.assertEqual(payload["temperature"], 0.1)
        self.assertEqual(payload["reasoning_effort"], "none")
        self.assertIsNotNone(payload["reasoning_effort"])
        self.assertEqual(out["diagnostics"]["request_id"], "req_ok_1")
        self.assertEqual(out["diagnostics"]["prompt_tokens"], 180)
        self.assertEqual(out["diagnostics"]["completion_tokens"], 42)
        self.assertEqual(out["diagnostics"]["total_tokens"], 222)
        self.assertEqual(out["diagnostics"]["finish_reason"], "stop")

    def test_conversations_model_selected_via_env(self):
        captured = {}

        def fake_post(url, payload):
            captured["payload"] = payload
            return ({
                "id": "req_conv_1",
                "model": "sarvam-105b-conversations",
                "choices": [{
                    "finish_reason": "stop",
                    "message": {
                        "content": json.dumps({
                            "kind": "recipe",
                            "steps": [{"instruction": "Add cumin first.", "source_phrase_ids": ["p0"]}],
                        })
                    },
                }],
                "usage": {"prompt_tokens": 120, "completion_tokens": 30, "total_tokens": 150},
            }, 210)

        with patch.dict("os.environ", {"BOLPOTLI_LLM_MODEL": "sarvam-105b-conversations"}), patch.object(self.sarvam, "_post_json", side_effect=fake_post):
            out, _ = self.sarvam.organise_with_105b(
                kind="recipe", title="Jeera test", language="hi-IN",
                phrases=self.phrases, words=self.words, asset_id=None, revision=1,
            )
        self.assertEqual(captured["payload"]["model"], "sarvam-105b-conversations")
        self.assertNotIn("reasoning_effort", captured["payload"])
        self.assertEqual(captured["payload"]["max_tokens"], 2048)
        self.assertEqual(captured["payload"]["temperature"], 0.1)
        self.assertEqual(out["source_model"], "sarvam-105b-conversations")

    def test_empty_content_with_finish_reason_length(self):
        fake_resp = ({
            "id": "req_len_1",
            "model": "sarvam-105b",
            "choices": [{
                "finish_reason": "length",
                "message": {"content": "", "reasoning_content": "secret internal trace"},
            }],
            "usage": {
                "prompt_tokens": 210,
                "completion_tokens": 900,
                "total_tokens": 1110,
                "completion_tokens_details": {"reasoning_tokens": 900},
            },
        }, 1820)
        with patch.object(self.sarvam, "_post_json", return_value=fake_resp):
            with self.assertRaises(ProviderError) as ctx:
                self.sarvam.organise_with_105b(
                    kind="recipe", title="Jeera test", language="hi-IN",
                    phrases=self.phrases, words=self.words, asset_id=None, revision=1,
                )
        err = ctx.exception
        self.assertEqual(err.code, "token_budget_exhausted")
        self.assertEqual(err.diagnostics["http_status"], 200)
        self.assertEqual(err.diagnostics["finish_reason"], "length")
        self.assertEqual(err.diagnostics["latency_ms"], 1820)
        self.assertEqual(err.diagnostics["reasoning_tokens"], 900)
        self.assertFalse(err.diagnostics["has_content"])
        self.assertNotIn("secret internal trace", json.dumps(err.diagnostics))

    def test_empty_content_with_finish_reason_stop(self):
        fake_resp = ({
            "id": "req_stop_1",
            "model": "sarvam-105b",
            "choices": [{"finish_reason": "stop", "message": {"content": "   "}}],
            "usage": {"prompt_tokens": 100, "completion_tokens": 5, "total_tokens": 105},
        }, 410)
        with patch.object(self.sarvam, "_post_json", return_value=fake_resp):
            with self.assertRaises(ProviderError) as ctx:
                self.sarvam.organise_with_105b(
                    kind="recipe", title="Jeera test", language="hi-IN",
                    phrases=self.phrases, words=self.words, asset_id=None, revision=1,
                )
        self.assertEqual(ctx.exception.code, "empty_visible_content")
        self.assertEqual(ctx.exception.diagnostics["finish_reason"], "stop")
        self.assertEqual(ctx.exception.diagnostics["http_status"], 200)

    def test_http_200_parse_failure_retains_diagnostics_tokens_and_cost(self):
        fake_resp = ({
            "id": "req_badjson_1",
            "model": "sarvam-105b",
            "choices": [{"finish_reason": "stop", "message": {"content": "not valid json"}}],
            "usage": {"prompt_tokens": 300, "completion_tokens": 120, "total_tokens": 420},
        }, 765)
        with patch.object(self.sarvam, "_post_json", return_value=fake_resp) as mock_post:
            res = self.svc.organise_memory(self.mem["id"], kind="recipe", use_live_llm=True)
            self.assertEqual(mock_post.call_count, 1)

        diag = res["derivative"]["data"]["diagnostics"]
        self.assertEqual(diag["requested_model"], "sarvam-105b")
        self.assertEqual(diag["actual_model"], "offline-deterministic-v1")
        self.assertEqual(diag["http_status"], 200)
        self.assertEqual(diag["error_code"], "invalid_json")
        self.assertEqual(diag["latency_ms"], 765)
        self.assertEqual(diag["prompt_tokens"], 300)
        self.assertEqual(diag["completion_tokens"], 120)
        self.assertEqual(diag["total_tokens"], 420)
        self.assertGreater(diag["estimated_inr"], 0.0)
        # Usage ledger records fallback_after_http_200 with non-zero cost
        ledger = self.db.query_one("SELECT status, latency_ms, estimated_inr FROM usage_ledger WHERE memory_id=? ORDER BY created_at DESC LIMIT 1", (self.mem["id"],))
        self.assertEqual(ledger["status"], "fallback_after_http_200")
        self.assertEqual(ledger["latency_ms"], 765)
        self.assertGreater(ledger["estimated_inr"], 0.0)

    def test_http_200_validation_failure_retains_diagnostics_and_not_cached(self):
        fake_resp = ({
            "id": "req_bad_ev_1",
            "model": "sarvam-105b",
            "choices": [{
                "finish_reason": "stop",
                "message": {"content": json.dumps({"kind": "recipe", "steps": [{"instruction": "Fake", "source_phrase_ids": ["p99"]}]})},
            }],
            "usage": {"prompt_tokens": 250, "completion_tokens": 60, "total_tokens": 310},
        }, 550)
        with patch.object(self.sarvam, "_post_json", return_value=fake_resp) as mock_post:
            res = self.svc.organise_memory(self.mem["id"], kind="recipe", use_live_llm=True)
            self.assertEqual(mock_post.call_count, 1)

        diag = res["derivative"]["data"]["diagnostics"]
        self.assertEqual(diag["http_status"], 200)
        self.assertEqual(diag["error_code"], "invalid_evidence")
        self.assertEqual(diag["latency_ms"], 550)
        self.assertEqual(diag["total_tokens"], 310)
        self.assertIn("invalid_phrase_id", diag["rejection_reasons"])
        self.assertEqual(self.db.query_all("SELECT * FROM ai_cache WHERE memory_id=?", (self.mem["id"],)), [])

    def test_api_call_counter_increments_on_failed_parse_after_http_200(self):
        server.reset_service_for_tests(self.svc)
        server.KEY = "mock-key"
        server.SESSION_API_CALLS = 0
        httpd = server.ThreadingHTTPServer(("127.0.0.1", 0), server.App)
        port = httpd.server_address[1]
        server.HOST = f"127.0.0.1:{port}"
        threading.Thread(target=httpd.serve_forever, daemon=True).start()
        conn = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
        try:
            fake_resp = ({
                "id": "req_http_cnt",
                "model": "sarvam-105b",
                "choices": [{"finish_reason": "length", "message": {"content": ""}}],
                "usage": {"prompt_tokens": 150, "completion_tokens": 2048, "total_tokens": 2198},
            }, 990)
            hdrs = {"Host": server.HOST, "Origin": "http://" + server.HOST, "X-BolPotli": "1", "Content-Type": "application/json"}
            with patch.object(self.sarvam, "_post_json", return_value=fake_resp) as mock_post:
                conn.request("POST", f"/v1/memories/{self.mem['id']}/organise", body=json.dumps({"kind": "recipe", "use_live_llm": True}), headers=hdrs)
                resp = conn.getresponse()
                resp.read()
                self.assertEqual(resp.status, 200)
                self.assertEqual(mock_post.call_count, 1)
            self.assertEqual(server.SESSION_API_CALLS, 1)
        finally:
            conn.close()
            httpd.shutdown()
            httpd.server_close()
            server.reset_service_for_tests(None)
            server.HOST = "127.0.0.1:8765"
            server.KEY = ""

    def test_cache_key_versions_prompt_reasoning_and_schema(self):
        k1 = make_cache_key("organise", "text", "sarvam-105b", "recipe", 1, prompt_version="ORGANISE_v1", reasoning_effort="default", schema_version="word_ids_v1")
        k2 = make_cache_key("organise", "text", "sarvam-105b", "recipe", 1, prompt_version="ORGANISE_v2", reasoning_effort="null", schema_version="phrase_ids_v1")
        k3 = make_cache_key("organise", "text", "sarvam-105b", "recipe", 1, prompt_version="ORGANISE_v2", reasoning_effort="low", schema_version="phrase_ids_v1")
        self.assertNotEqual(k1, k2)
        self.assertNotEqual(k2, k3)


if __name__ == "__main__":
    unittest.main()
