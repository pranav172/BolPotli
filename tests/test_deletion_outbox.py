"""Crash/restart durability and bulk-transaction tests for delete_memory & delete_all_recordings."""
from __future__ import annotations

import os
import tempfile
import unittest

from bolpotli.db import Database
from bolpotli.perf import perf_context
from bolpotli.service import BolPotliService
from bolpotli.storage import LocalBlobStore


class _CrashingBlobStore(LocalBlobStore):
    def __init__(self, base_dir):
        super().__init__(base_dir)
        self.crash_on_delete = False

    def delete(self, key: str, *, bucket: str = "") -> bool:
        if self.crash_on_delete:
            raise SystemExit("simulated SIGKILL after Phase 1 DB commit")
        return super().delete(key, bucket=bucket)


class TestDeletionTransactionalOutbox(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.db_path = os.path.join(self._tmp.name, "outbox.db")
        self.blob_dir = os.path.join(self._tmp.name, "blobs")

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_crash_after_db_commit_leaves_durable_job_recovered_on_restart(self) -> None:
        db = Database(self.db_path)
        blobs = _CrashingBlobStore(self.blob_dir)
        svc = BolPotliService(db=db, blobs=blobs, sarvam=None)

        mem = svc.create_memory(
            title="Crash test memory",
            speaker_label="Maa",
            kind="recipe",
            language="hi-IN",
            transcript_text="थोड़ा नमक डालो।",
            owner_id="owner_x",
        )
        asset = svc.attach_audio(mem["id"], b"RIFF" + b"\x00" * 64, mime_type="audio/wav", duration_ms=1000, owner_id="owner_x")
        key = f"{asset['id']}.wav"
        self.assertTrue(blobs.exists(key))

        # Simulate sudden process crash right after Phase 1 DB commit, during external storage delete
        blobs.crash_on_delete = True
        with self.assertRaises(SystemExit):
            svc.delete_memory(mem["id"], owner_id="owner_x")
        db.close()

        # Simulate server restart with fresh DB connection & healthy storage backend
        db2 = Database(self.db_path)
        blobs2 = _CrashingBlobStore(self.blob_dir)
        svc2 = BolPotliService(db=db2, blobs=blobs2, sarvam=None)
        try:
            # Memory is already logically deleted
            self.assertEqual(svc2.list_memories(owner_id="owner_x", include_samples=False), [])
            # Storage object still exists pre-recovery, AND durable pending job exists
            self.assertTrue(blobs2.exists(key))
            pending = db2.query_all("SELECT id, status, object_key FROM deletion_jobs WHERE status = 'pending'")
            self.assertEqual(len(pending), 1)
            self.assertEqual(pending[0]["object_key"], key)

            # Worker recovery cleans up storage and marks job completed
            rec = svc2.retry_deletion_jobs(owner_id="owner_x", force=True)
            self.assertEqual(rec["completed"], 1)
            self.assertEqual(rec["remaining_pending"], 0)
            self.assertFalse(blobs2.exists(key))
            done = db2.query_all("SELECT status FROM deletion_jobs WHERE id = ?", (pending[0]["id"],))
            self.assertEqual(done[0]["status"], "completed")
        finally:
            db2.close()

    def test_delete_all_uses_bulk_transactions_not_per_memory_loop(self) -> None:
        db = Database(self.db_path)
        blobs = LocalBlobStore(self.blob_dir)
        svc = BolPotliService(db=db, blobs=blobs, sarvam=None)
        try:
            for i in range(15):
                m = svc.create_memory(
                    title=f"Bulk {i}",
                    speaker_label="Maa",
                    kind="plain",
                    language="hi-IN",
                    transcript_text=f"note {i}",
                    owner_id="owner_bulk",
                )
                svc.attach_audio(m["id"], f"DATA{i}".encode(), mime_type="audio/wav", duration_ms=500, owner_id="owner_bulk")

            with perf_context("POST", "/v1/memories/delete-all", emit_log=False) as tr:
                res = svc.delete_all_recordings(owner_id="owner_bulk", confirm_text="DELETE ALL")

            self.assertEqual(res["deleted_count"], 15)
            self.assertEqual(res["remaining_count"], 0)
            # Bulk Phase 1 + Bulk Phase 3 = 2 transactions total (NOT 30!)
            self.assertEqual(tr.transactions, 2)
            # Repeated delete_all is safe and idempotent
            res2 = svc.delete_all_recordings(owner_id="owner_bulk", confirm_text="DELETE ALL")
            self.assertEqual(res2["deleted_count"], 0)
            self.assertEqual(res2["remaining_count"], 0)
        finally:
            db.close()


if __name__ == "__main__":
    unittest.main()
