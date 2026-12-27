"""Tests for storage modes, auth isolation, quotas, privacy, and durable deletion."""
from __future__ import annotations

import base64
import os
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from bolpotli.auth import AuthError, AuthVerifier, AuthenticatedUser
from bolpotli.db import Database
from bolpotli.sarvam import SarvamClient
from bolpotli.service import BolPotliService, ServiceError
from bolpotli.storage import LocalBlobStore


class FlakyDeleteBlobStore(LocalBlobStore):
    """Simulates transient cloud storage delete failure followed by recovery."""

    def __init__(self, base_dir: Path):
        super().__init__(base_dir)
        self.fail_delete = True

    def delete(self, key: str, *, bucket: str = "") -> bool:
        if self.fail_delete:
            raise RuntimeError("Simulated cloud storage outage")
        return super().delete(key, bucket=bucket)


class FakeCloudStorage:
    configured = True

    def __init__(self):
        self.objects: dict[str, bytes] = {}

    def put(self, key: str, data: bytes, *, mime_type: str = "audio/wav", bucket: str = "") -> tuple[str, int]:
        self.objects[f"{bucket}/{key}"] = data
        return "fake_sha", len(data)


class TestStorageAuthPrivacy(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        root = Path(self.tmp.name)
        self.db = Database(root / "test.db")
        self.blobs = LocalBlobStore(root / "blobs")
        self.svc = BolPotliService(self.db, self.blobs, SarvamClient(""))

    def tearDown(self):
        self.db.close()
        self.tmp.cleanup()

    def _create_audio_memory(self, owner_id: str, title: str = "Test note", size: int = 128) -> tuple[dict, str]:
        mem = self.svc.create_memory(
            owner_id=owner_id,
            title=title,
            speaker_label="Speaker",
            kind="plain",
            language="hi-IN",
            transcript_text="नमस्ते परिवार",
        )
        asset = self.svc.attach_audio(mem["id"], b"RIFF" + b"x" * (size - 4), "audio/wav", owner_id=owner_id, duration_ms=4000)
        return mem, asset["id"]

    def test_user_a_cannot_access_or_delete_user_b_recording(self):
        mem_b, asset_b = self._create_audio_memory("user_b", "User B private")
        with self.assertRaises(ServiceError) as ctx_get:
            self.svc.get_memory(mem_b["id"], owner_id="user_a")
        self.assertEqual(ctx_get.exception.status, 404)

        with self.assertRaises(ServiceError) as ctx_play:
            self.svc.read_asset_bytes(asset_b, owner_id="user_a")
        self.assertEqual(ctx_play.exception.status, 404)

        with self.assertRaises(ServiceError) as ctx_del:
            self.svc.delete_memory(mem_b["id"], owner_id="user_a")
        self.assertEqual(ctx_del.exception.status, 404)

        # User B's recording remains intact
        still = self.svc.get_memory(mem_b["id"], owner_id="user_b")
        self.assertEqual(still["title"], "User B private")

    def test_auth_verifier_cloud_and_guest_modes(self):
        verifier = AuthVerifier(
            token_verifier=lambda tok: AuthenticatedUser(owner_id="uid_123", provider="supabase", is_authenticated=True)
            if tok == "valid_tok"
            else (_ for _ in ()).throw(AuthError(401, "invalid_token", "bad token"))
        )
        with self.assertRaises(AuthError) as ctx_missing:
            verifier.resolve_request_user({}, mode="cloud")
        self.assertEqual(ctx_missing.exception.status, 401)

        with self.assertRaises(AuthError) as ctx_bad:
            verifier.resolve_request_user({"Authorization": "Bearer wrong"}, mode="cloud")
        self.assertEqual(ctx_bad.exception.status, 401)

        ok_user = verifier.resolve_request_user({"Authorization": "Bearer valid_tok"}, mode="cloud")
        self.assertEqual(ok_user.owner_id, "uid_123")
        self.assertTrue(ok_user.is_authenticated)

        guest_user = verifier.resolve_request_user({"Authorization": "Bearer valid_tok"}, mode="guest")
        self.assertEqual(guest_user.owner_id, "guest")
        self.assertTrue(guest_user.is_guest)

    def test_shared_links_revoked_and_deleted_playback_blocked(self):
        mem, asset_id = self._create_audio_memory("user_a", "Shared clip")
        grant = self.svc.create_grant(mem["id"], recipient_label="Aunt", owner_id="user_a")
        resolved = self.svc.resolve_invite(grant["token"])
        self.assertEqual(resolved["id"], mem["id"])

        self.svc.revoke_all_grants(owner_id="user_a")
        with self.assertRaises(ServiceError) as ctx_inv:
            self.svc.resolve_invite(grant["token"])
        self.assertEqual(ctx_inv.exception.status, 404)

        self.svc.delete_memory(mem["id"], owner_id="user_a")
        with self.assertRaises(ServiceError) as ctx_play:
            self.svc.read_asset_bytes(asset_id, owner_id="user_a")
        self.assertEqual(ctx_play.exception.status, 404)

    def test_partial_deletion_queues_durable_job_and_recovers(self):
        flaky = FlakyDeleteBlobStore(Path(self.tmp.name) / "flaky_blobs")
        svc = BolPotliService(self.db, flaky, SarvamClient(""))
        mem = svc.create_memory(owner_id="user_a", title="Cloud clip", transcript_text="test")
        svc.attach_audio(mem["id"], b"RIFF" + b"a" * 64, "audio/wav", owner_id="user_a")

        res = svc.delete_memory(mem["id"], owner_id="user_a")
        self.assertEqual(res["status"], "pending_cleanup")
        self.assertFalse(res["deleted"])
        self.assertEqual(len(res["pending_deletion_jobs"]), 1)

        summary = svc.storage_summary("user_a")
        self.assertEqual(summary["pending_deletion_jobs"], 1)

        # Recover when storage returns
        flaky.fail_delete = False
        retried = svc.retry_deletion_jobs(owner_id="user_a")
        self.assertEqual(retried["completed"], 1)
        self.assertEqual(retried["remaining_pending"], 0)
        self.assertEqual(svc.storage_summary("user_a")["pending_deletion_jobs"], 0)

    def test_reference_safe_deletion_for_deduplicated_object_key(self):
        mem1, _ = self._create_audio_memory("user_a", "Original", size=64)
        mem2 = self.svc.create_memory(owner_id="user_a", title="Reference", transcript_text="copy")
        row1 = self.db.query_one("SELECT object_key, mime_type, byte_size, checksum FROM assets WHERE memory_id=?", (mem1["id"],))
        self.db.execute(
            """INSERT INTO assets (id, memory_id, role, object_key, mime_type, byte_size, checksum, state, created_at)
            VALUES ('ast_shared', ?, 'original', ?, ?, ?, ?, 'verified', 1)""",
            (mem2["id"], row1["object_key"], row1["mime_type"], row1["byte_size"], row1["checksum"]),
        )
        res = self.svc.delete_memory(mem1["id"], owner_id="user_a")
        self.assertEqual(res["assets_retained_shared"], 1)
        self.assertTrue(self.blobs.exists(row1["object_key"]))

        # Deleting the final reference removes the blob
        res2 = self.svc.delete_memory(mem2["id"], owner_id="user_a")
        self.assertEqual(res2["assets_purged"], 1)
        self.assertFalse(self.blobs.exists(row1["object_key"]))

    def test_local_to_cloud_migration_requires_explicit_consent(self):
        self._create_audio_memory("local", "Local note", size=64)
        fake_cloud = FakeCloudStorage()
        with self.assertRaises(ServiceError) as ctx:
            self.svc.migrate_local_to_cloud("uid_cloud", consent_granted=False, target_storage=fake_cloud)
        self.assertEqual(ctx.exception.status, 403)
        self.assertEqual(len(fake_cloud.objects), 0)

        done = self.svc.migrate_local_to_cloud("uid_cloud", consent_granted=True, target_storage=fake_cloud)
        self.assertTrue(done["migrated"])
        self.assertEqual(done["objects_uploaded"], 1)

    def test_export_archive_includes_playable_original_audio(self):
        mem, _ = self._create_audio_memory("user_a", "Archive me", size=80)
        archive = self.svc.export_archive("user_a", include_audio=True)
        self.assertEqual(archive["count"], 1)
        exported_assets = archive["memories"][0]["exported_assets"]
        raw = base64.b64decode(exported_assets[0]["audio_base64"])
        self.assertTrue(raw.startswith(b"RIFF"))
        self.assertEqual(len(raw), 80)

    def test_storage_quota_and_per_user_ai_budget_enforced(self):
        with mock.patch.dict(os.environ, {"BOLPOTLI_MAX_STORAGE_MB_PER_USER": "1"}):
            # Exactly under 1 MiB succeeds
            mem = self.svc.create_memory(owner_id="user_q", title="Quota test")
            self.svc.attach_audio(mem["id"], b"a" * (900 * 1024), "audio/wav", owner_id="user_q")
            # Exceeding 1 MiB fails cleanly
            mem2 = self.svc.create_memory(owner_id="user_q", title="Too big")
            with self.assertRaises(ServiceError) as ctx:
                self.svc.attach_audio(mem2["id"], b"b" * (300 * 1024), "audio/wav", owner_id="user_q")
            self.assertEqual(ctx.exception.code, "storage_quota_exceeded")

        with mock.patch.dict(os.environ, {"BOLPOTLI_DAILY_BUDGET_INR": "50.0", "BOLPOTLI_USER_DAILY_BUDGET_INR": "1.0"}):
            self.svc._reserve_budget("organise", "sarvam-105b", 0.8, owner_id="user_q")
            with self.assertRaises(ServiceError) as ctx_u:
                self.svc._reserve_budget("organise", "sarvam-105b", 0.5, owner_id="user_q")
            self.assertEqual(ctx_u.exception.code, "user_quota_exceeded")

    def test_delete_all_and_delete_account_require_confirmation_and_reauth(self):
        self._create_audio_memory("user_del", "One")
        with self.assertRaises(ServiceError):
            self.svc.delete_all_recordings("user_del", confirm_text="no")
        with self.assertRaises(ServiceError) as ctx_reauth:
            self.svc.delete_account("user_del", confirm_text="DELETE MY ACCOUNT", reauth_confirmed=False)
        self.assertEqual(ctx_reauth.exception.status, 403)

        ok = self.svc.delete_account("user_del", confirm_text="DELETE MY ACCOUNT", reauth_confirmed=True)
        self.assertEqual(ok["recordings_deleted"], 1)
        self.assertEqual(self.svc.storage_summary("user_del")["recording_count"], 0)


if __name__ == "__main__":
    unittest.main()
