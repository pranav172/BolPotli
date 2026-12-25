"""HTTP integration tests for BolPotli v1 API, Range playback, CSRF guards, and deletion."""
from __future__ import annotations

import http.client
import json
from pathlib import Path
import tempfile
import threading
import unittest

import server
from bolpotli.db import Database
from bolpotli.sarvam import SarvamClient
from bolpotli.service import BolPotliService
from bolpotli.storage import LocalBlobStore


class TestBolPotliHTTP(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        base = Path(self.tmp.name)
        self.db = Database(base / "http.db")
        self.blobs = LocalBlobStore(base / "blobs")
        server.reset_service_for_tests(BolPotliService(self.db, self.blobs, SarvamClient("")))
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

    def _req(self, method: str, path: str, body=None, headers=None):
        hdrs = dict(self.h)
        if headers:
            hdrs.update(headers)
        if isinstance(body, dict):
            body = json.dumps(body).encode("utf-8")
            hdrs.setdefault("Content-Type", "application/json")
        self.client.request(method, path, body=body, headers=hdrs)
        r = self.client.getresponse()
        raw = r.read()
        return r.status, raw, dict(r.getheaders())

    def test_full_v1_lifecycle_and_range_audio(self):
        # 1. Create memory
        code, raw, _ = self._req("POST", "/v1/memories", {
            "title": "Jeera tadka",
            "speaker_label": "Demo",
            "kind": "recipe",
            "transcript_text": "पहले जीरा डालो। फिर थोड़ा तेल।",
        })
        self.assertEqual(code, 201)
        mem = json.loads(raw)
        mid = mem["id"]

        # 2. Attach audio and probe HTTP 206 Range playback
        code, raw, _ = self._req("POST", f"/v1/memories/{mid}/audio", body=b"0123456789ABCDEF", headers={"Content-Type": "audio/wav"})
        self.assertEqual(code, 201)
        aid = json.loads(raw)["id"]

        code, raw, hdrs = self._req("GET", f"/v1/assets/{aid}/play", headers={"Range": "bytes=0-3"})
        self.assertEqual(code, 206)
        self.assertEqual(raw, b"0123")
        self.assertEqual(hdrs.get("Content-Range"), "bytes 0-3/16")

        # 3. Organise
        code, raw, _ = self._req("POST", f"/v1/memories/{mid}/organise", {"kind": "recipe"})
        self.assertEqual(code, 200)
        org = json.loads(raw)
        self.assertEqual(len(org["derivative"]["data"]["steps"]), 2)

        # 4. Search (hit + honest miss)
        code, raw, _ = self._req("POST", "/v1/search", {"query": "cumin"})
        self.assertEqual(code, 200)
        self.assertEqual(json.loads(raw)["status"], "supported")

        code, raw, _ = self._req("POST", "/v1/search", {"query": "How much vanilla?"})
        self.assertEqual(code, 200)
        self.assertEqual(json.loads(raw)["status"], "absent")

        # 5. CSRF guard blocks foreign origin on DELETE
        code, _, _ = self._req("DELETE", f"/v1/memories/{mid}", headers={"Origin": "https://evil.example"})
        self.assertEqual(code, 403)

        # 6. Delete succeeds with valid origin
        code, raw, _ = self._req("DELETE", f"/v1/memories/{mid}")
        self.assertEqual(code, 200)
        self.assertTrue(json.loads(raw)["deleted"])


if __name__ == "__main__":
    unittest.main()
