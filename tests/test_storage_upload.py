"""Targeted tests for Supabase Storage upload MIME normalization, error parsing, and provenance."""
from __future__ import annotations

import io
import json
import tempfile
import unittest
import urllib.error
from pathlib import Path
from unittest import mock

from bolpotli.db import Database
from bolpotli.sarvam import SarvamClient
from bolpotli.service import BolPotliService
from bolpotli.storage import StorageError, SupabaseStorageAdapter, normalize_mime_type


class _DummyResp:
    def __enter__(self):
        return self
    def __exit__(self, *args):
        return False
    def read(self):
        return b"{}"


class TestSupabaseStorageUpload(unittest.TestCase):
    def test_normalize_mime_type_strips_codecs(self):
        self.assertEqual(normalize_mime_type("audio/webm;codecs=opus"), "audio/webm")
        self.assertEqual(normalize_mime_type("audio/ogg;codecs=opus"), "audio/ogg")
        self.assertEqual(normalize_mime_type("audio/mp4;codecs=mp4a.40.2"), "audio/mp4")
        self.assertEqual(normalize_mime_type("  AUDIO/WAV ; rate=16000 "), "audio/wav")

    def test_put_constructs_valid_request_and_strips_duplicate_bucket(self):
        adapter = SupabaseStorageAdapter(
            url="https://demo.supabase.co",
            service_role_key="sb_secret_test_key_value",
            default_bucket="bolpotli-originals",
        )
        captured = {}

        def fake_urlopen(req, timeout=20):
            captured["url"] = req.full_url
            captured["method"] = req.get_method()
            captured["headers"] = {k.lower(): v for k, v in req.header_items()}
            captured["data"] = req.data
            return _DummyResp()

        with mock.patch("urllib.request.urlopen", side_effect=fake_urlopen):
            adapter.put(
                "bolpotli-originals/user-uuid/ast_123.webm",
                b"WEBM_BYTES",
                mime_type="audio/webm;codecs=opus",
            )
        self.assertEqual(captured["url"], "https://demo.supabase.co/storage/v1/object/bolpotli-originals/user-uuid/ast_123.webm")
        self.assertEqual(captured["method"], "POST")
        self.assertEqual(captured["headers"]["content-type"], "audio/webm")
        self.assertEqual(captured["headers"]["content-length"], str(len(b"WEBM_BYTES")))
        self.assertEqual(captured["headers"]["x-upsert"], "false")
        self.assertEqual(captured["headers"]["apikey"], "sb_secret_test_key_value")
        self.assertNotIn("authorization", captured["headers"])
        self.assertEqual(captured["data"], b"WEBM_BYTES")

    def test_put_reads_and_surfaces_http_400_body(self):
        adapter = SupabaseStorageAdapter(
            url="https://demo.supabase.co",
            service_role_key="sb_secret_test_key_value",
            default_bucket="bolpotli-originals",
        )
        err_body = json.dumps({
            "statusCode": "415",
            "error": "InvalidMimeType",
            "message": "mime type application/octet-stream is not supported",
        }).encode("utf-8")
        http_err = urllib.error.HTTPError(
            "https://demo.supabase.co/storage/v1/object/bolpotli-originals/u/a.webm",
            400, "Bad Request", {}, io.BytesIO(err_body),
        )
        with mock.patch("urllib.request.urlopen", side_effect=http_err):
            with self.assertRaises(StorageError) as ctx:
                adapter.put("u/a.webm", b"abc", mime_type="audio/webm")
        self.assertIn("InvalidMimeType", ctx.exception.message)
        self.assertIn("not supported", ctx.exception.message)

    def test_service_attach_audio_forwards_normalized_mime_type(self):
        seen_mimes = []

        class RecordingStore:
            def put(self, key, data, *, mime_type="application/octet-stream", bucket=""):
                seen_mimes.append(mime_type)
                import hashlib
                return hashlib.sha256(data).hexdigest(), len(data)
            def verify(self, key, checksum, *, bucket=""):
                return True

        with tempfile.TemporaryDirectory() as tmp:
            db = Database(Path(tmp) / "t.db")
            svc = BolPotliService(db, RecordingStore(), SarvamClient(""))
            mem = svc.create_memory(title="Test", transcript_text="नमस्ते", transcript_source="saaras")
            self.assertEqual(mem["transcript"]["source"], "saaras")
            svc.attach_audio(mem["id"], b"RIFF1234", "audio/webm;codecs=opus")
            self.assertEqual(seen_mimes, ["audio/webm"])
            db.close()


if __name__ == "__main__":
    unittest.main()
