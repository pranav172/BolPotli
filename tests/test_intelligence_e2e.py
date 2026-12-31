"""End-to-end HTTP integration tests for /v1/ask, /v1/documents/scan, and /v1/dictate (mocked providers)."""
from __future__ import annotations

import http.client
import json
import os
import tempfile
import threading
import unittest
from pathlib import Path
from unittest import mock

import server
from bolpotli.db import Database
from bolpotli.sarvam import SarvamClient
from bolpotli.service import BolPotliService
from bolpotli.storage import LocalBlobStore


class TestIntelligenceEndpointsE2E(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        root = Path(self._tmp.name)
        self.db = Database(root / "intel.db")
        self.svc = BolPotliService(self.db, LocalBlobStore(root / "blobs"), SarvamClient("test_key"))
        self._prev_svc = server._SERVICE
        self._prev_host = server.HOST
        self._prev_key = server.KEY
        server.reset_service_for_tests(self.svc)
        server.KEY = "test_key"
        self.httpd = server.ThreadingHTTPServer(("127.0.0.1", 0), server.App)
        self.port = self.httpd.server_address[1]
        server.HOST = f"127.0.0.1:{self.port}"
        threading.Thread(target=self.httpd.serve_forever, daemon=True).start()

    def tearDown(self) -> None:
        self.httpd.shutdown()
        self.httpd.server_close()
        server.reset_service_for_tests(self._prev_svc)
        server.HOST = self._prev_host
        server.KEY = self._prev_key
        self.db.close()
        self._tmp.cleanup()

    def _post_json(self, path: str, body: dict) -> tuple[int, dict]:
        c = http.client.HTTPConnection("127.0.0.1", self.port, timeout=10)
        c.request(
            "POST",
            path,
            body=json.dumps(body),
            headers={"Content-Type": "application/json", "Origin": f"http://127.0.0.1:{self.port}", "X-BolPotli": "1"},
        )
        r = c.getresponse()
        data = json.loads(r.read().decode("utf-8"))
        c.close()
        return r.status, data

    def test_ask_returns_followup_audio_asset_and_abstains_on_missing(self) -> None:
        parent = self.svc.create_memory(
            title="Maa ki chai", speaker_label="Maa", kind="recipe", language="hi-IN",
            transcript_text="पहले पानी उबालो।", owner_id="local",
        )
        self.svc.attach_audio(parent["id"], b"PARENT" * 20, mime_type="audio/wav", duration_ms=3000, owner_id="local")
        fu = self.svc.add_followup(parent["id"], field_name="milk doodh", question_text="दूध कितना?", owner_id="local")
        ans_mem = self.svc.create_memory(
            title="Answer: milk", speaker_label="Maa", kind="plain", language="hi-IN",
            transcript_text="दो कप दूध डालो।", owner_id="local",
        )
        ans_asset = self.svc.attach_audio(ans_mem["id"], b"FOLLOWUP" * 20, mime_type="audio/wav", duration_ms=2000, owner_id="local")
        self.svc.answer_followup(fu["id"], answer_text="दो कप दूध डालो।", answer_memory_id=ans_mem["id"], owner_id="local")

        # Ask hits the FOLLOW-UP answer and cites the FOLLOW-UP audio asset ID!
        st, res = self._post_json("/v1/ask", {"query": "milk doodh"})
        self.assertEqual(st, 200)
        self.assertEqual(res["status"], "supported")
        fu_hit = next(m for m in res["matches"] if m["source_type"] == "followup_answer")
        self.assertEqual(fu_hit["source_asset_id"], ans_asset["id"])

        # Absent query abstains cleanly
        st2, res2 = self._post_json("/v1/ask", {"query": "quantum passport bitcoin"})
        self.assertEqual(st2, 200)
        self.assertEqual(res2["status"], "absent")
        self.assertEqual(res2["matches"], [])

    def test_scan_and_dictate_require_consent_and_respect_flags(self) -> None:
        c = http.client.HTTPConnection("127.0.0.1", self.port, timeout=10)
        c.request(
            "POST", "/v1/documents/scan", body=b"%PDF-1.4",
            headers={"Content-Type": "application/pdf", "Origin": f"http://127.0.0.1:{self.port}", "X-BolPotli": "1"},
        )
        r = c.getresponse()
        r.read()
        c.close()
        self.assertEqual(r.status, 403)

        c = http.client.HTTPConnection("127.0.0.1", self.port, timeout=10)
        c.request(
            "POST", "/v1/dictate", body=b"RIFF" + b"\x00" * 32,
            headers={"Content-Type": "audio/wav", "Origin": f"http://127.0.0.1:{self.port}", "X-BolPotli": "1"},
        )
        r = c.getresponse()
        r.read()
        c.close()
        self.assertEqual(r.status, 403)

        with mock.patch.dict(os.environ, {"BOLPOTLI_ENABLE_DOCUMENT_AI": "1"}, clear=False):
            with mock.patch("bolpotli.intelligence.DocumentAIClient.submit_parse_job", return_value={"job_id": "doc_1", "status": "queued", "source_type": "document", "latency_ms": 12}):
                c = http.client.HTTPConnection("127.0.0.1", self.port, timeout=10)
                c.request(
                    "POST", "/v1/documents/scan", body=b"%PDF-1.4",
                    headers={"Content-Type": "application/pdf", "Origin": f"http://127.0.0.1:{self.port}", "X-BolPotli": "1", "X-Consent": "1"},
                )
                r = c.getresponse()
                body = json.loads(r.read().decode("utf-8"))
                c.close()
                self.assertEqual(r.status, 202)
                self.assertEqual(body["job_id"], "doc_1")

        with mock.patch.dict(os.environ, {"BOLPOTLI_ENABLE_DICTATE": "1"}, clear=False):
            with mock.patch("bolpotli.intelligence.DictateClient.dictate", return_value={"cleaned_text": "Clean text.", "original_transcript": "um raw text", "ai_cleaned": True, "latency_ms": 15}):
                c = http.client.HTTPConnection("127.0.0.1", self.port, timeout=10)
                c.request(
                    "POST", "/v1/dictate", body=b"RIFF" + b"\x00" * 32,
                    headers={"Content-Type": "audio/wav", "Origin": f"http://127.0.0.1:{self.port}", "X-BolPotli": "1", "X-Consent": "1"},
                )
                r = c.getresponse()
                body = json.loads(r.read().decode("utf-8"))
                c.close()
                self.assertEqual(r.status, 200)
                self.assertEqual(body["cleaned_text"], "Clean text.")
                self.assertEqual(body["original_transcript"], "um raw text")


if __name__ == "__main__":
    unittest.main()
