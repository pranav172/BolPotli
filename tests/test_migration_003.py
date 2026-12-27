"""Compatibility checks for additive Supabase migration 003_cloud_schema_completion.sql."""
from __future__ import annotations

import re
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
MIG_001 = ROOT / "supabase" / "migrations" / "001_bolpotli_schema.sql"
MIG_002 = ROOT / "supabase" / "migrations" / "002_storage_policies.sql"
MIG_003 = ROOT / "supabase" / "migrations" / "003_cloud_schema_completion.sql"


class TestMigration003Completion(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.sql_001 = MIG_001.read_text(encoding="utf-8")
        cls.sql_002 = MIG_002.read_text(encoding="utf-8")
        cls.sql_003 = MIG_003.read_text(encoding="utf-8")
        cls.combined = cls.sql_001 + "\n" + cls.sql_002 + "\n" + cls.sql_003

    def test_no_destructive_table_drops_or_truncates(self):
        code_only = re.sub(r"--.*", "", self.sql_003).lower()
        self.assertNotIn("drop table", code_only)
        self.assertNotIn("truncate ", code_only)
        self.assertNotIn("delete from ", code_only)

    def test_all_sqlite_tables_exist_across_001_and_003(self):
        required_tables = [
            "memories",
            "assets",
            "consent_events",
            "transcripts",
            "derivatives",
            "followups",
            "grants",
            "usage_ledger",
            "audit_events",
            "ai_cache",
            "idempotency_keys",
            "stt_cache",
            "translations",
            "tts_cache",
            "deletion_jobs",
            "search_index",
        ]
        for tbl in required_tables:
            self.assertRegex(
                self.combined.lower(),
                rf"create\s+table\s+if\s+not\s+exists\s+public\.{tbl}\b",
                f"Missing table public.{tbl} across migrations 001+003",
            )

    def test_deletion_jobs_columns_and_survives_account_deletion(self):
        lower = self.sql_003.lower()
        self.assertIn("add column if not exists next_retry_at", lower)
        self.assertIn("add column if not exists max_attempts", lower)
        self.assertIn("add column if not exists owner_id_snapshot", lower)
        self.assertIn("alter column owner_id drop not null", lower)
        self.assertIn("on delete set null", lower)

    def test_internal_tables_rls_and_write_revocation(self):
        lower = self.sql_003.lower()
        for tbl in ("ai_cache", "stt_cache", "idempotency_keys", "audit_events"):
            self.assertIn(f"alter table public.{tbl} enable row level security", lower)
        for tbl in ("usage_ledger", "ai_cache", "stt_cache", "tts_cache", "idempotency_keys", "deletion_jobs", "audit_events", "search_index"):
            self.assertIn(f"revoke insert, update, delete on public.{tbl} from anon, authenticated", lower)

    def test_storage_direct_insert_removed_and_imports_stays_audio_only(self):
        lower = self.sql_003.lower()
        self.assertIn('drop policy if exists "bolpotli_owner_insert" on storage.objects', lower)
        # Ensure we didn't prematurely add image/pdf MIMEs without a document validation pipeline
        self.assertNotIn("application/pdf", self.sql_002.lower())
        self.assertNotIn("image/jpeg", self.sql_003.lower())

    def test_least_privilege_backend_role_and_owner_scoped_fks(self):
        lower = self.sql_003.lower()
        self.assertIn("create role bolpotli_app nologin noinherit", lower)
        self.assertIn("uidx_memories_id_owner", lower)
        self.assertIn("foreign key (memory_id, owner_id) references public.memories (id, owner_id)", lower)
        self.assertNotIn("bypassrls", re.sub(r"--.*", "", lower))


if __name__ == "__main__":
    unittest.main()
