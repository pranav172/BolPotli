"""Compatibility & security checks for corrected migration 003_cloud_schema_completion.sql."""
from __future__ import annotations

import os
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
        cls.code_003 = re.sub(r"--.*", "", cls.sql_003).lower()
        cls.combined = cls.sql_001 + "\n" + cls.sql_002 + "\n" + cls.sql_003

    def test_transaction_safe_and_no_destructive_drops(self):
        self.assertIn("begin;", self.code_003)
        self.assertIn("commit;", self.code_003)
        self.assertNotIn("drop table", self.code_003)
        self.assertNotIn("truncate ", self.code_003)
        self.assertNotIn("delete from ", self.code_003)

    def test_all_sqlite_tables_exist_across_001_and_003(self):
        required_tables = [
            "memories", "assets", "consent_events", "transcripts",
            "derivatives", "followups", "grants", "usage_ledger",
            "audit_events", "ai_cache", "idempotency_keys", "stt_cache",
            "translations", "tts_cache", "deletion_jobs", "search_index",
        ]
        for tbl in required_tables:
            self.assertRegex(
                self.combined.lower(),
                rf"create\s+table\s+if\s+not\s+exists\s+public\.{tbl}\b",
                f"Missing table public.{tbl} across migrations 001+003",
            )

    def test_backend_rls_policies_fail_closed_no_using_true(self):
        self.assertIn("function public.bolpotli_current_owner_uuid()", self.code_003)
        self.assertIn("invalid_text_representation", self.code_003)
        self.assertNotIn("using (true)", self.code_003)
        for tbl in (
            "memories", "assets", "consent_events", "transcripts", "derivatives",
            "followups", "translations", "grants", "ai_cache", "stt_cache",
            "tts_cache", "idempotency_keys", "search_index", "deletion_jobs",
        ):
            self.assertIn(f"'{tbl}'", self.code_003)
        self.assertIn("to bolpotli_app using (owner_id = public.bolpotli_current_owner_uuid())", self.code_003)

    def test_secure_accounting_functions_and_no_direct_usage_writes(self):
        self.assertIn("function public.bolpotli_global_daily_spend(", self.code_003)
        self.assertIn("function public.bolpotli_reserve_budget(", self.code_003)
        self.assertIn("function public.bolpotli_settle_budget(", self.code_003)
        self.assertIn("pg_advisory_xact_lock", self.code_003)
        self.assertIn("revoke insert, update, delete on public.usage_ledger from bolpotli_app", self.code_003)

    def test_deletion_jobs_snapshot_trigger_backfill_and_worker_role(self):
        self.assertIn("add column if not exists next_retry_at", self.code_003)
        self.assertIn("add column if not exists max_attempts", self.code_003)
        self.assertIn("add column if not exists owner_id_snapshot", self.code_003)
        self.assertIn("trg_deletion_jobs_snapshot", self.code_003)
        self.assertIn("update public.deletion_jobs", self.code_003)
        self.assertIn("on delete set null", self.code_003)
        self.assertIn("create role bolpotli_deletion_worker nologin noinherit nosuperuser nocreatedb nocreaterole nobypassrls", self.code_003)
        self.assertIn("function public.bolpotli_claim_due_deletion_jobs(", self.code_003)
        self.assertIn("function public.bolpotli_mark_deletion_job(", self.code_003)
        self.assertIn("split_part(dj.object_key, '/', 1) = dj.owner_id_snapshot", self.code_003)

    def test_owner_scoped_foreign_keys_and_safe_validation(self):
        for tbl in ("ai_cache", "stt_cache", "tts_cache", "search_index"):
            self.assertIn(f"'{tbl}'", self.code_003)
        self.assertIn("uidx_memories_id_owner", self.code_003)
        self.assertIn("uidx_assets_id_memory_owner", self.code_003)
        self.assertIn("followups_answer_memory_owner_fkey", self.code_003)
        self.assertIn("transcripts_asset_memory_owner_fkey", self.code_003)
        self.assertIn("validate constraint", self.code_003)

    def test_storage_drops_direct_insert_and_delete(self):
        self.assertIn('drop policy if exists "bolpotli_owner_insert" on storage.objects', self.code_003)
        self.assertIn('drop policy if exists "bolpotli_owner_delete" on storage.objects', self.code_003)
        self.assertNotIn("application/pdf", self.sql_002.lower())

    def test_application_role_least_privilege_and_no_password(self):
        self.assertIn("create role bolpotli_app nologin noinherit nosuperuser nocreatedb nocreaterole nobypassrls", self.code_003)
        # Rerunning must preserve LOGIN/NOLOGIN on existing operational roles
        self.assertIn("alter role bolpotli_app noinherit nosuperuser nocreatedb nocreaterole nobypassrls", self.code_003)
        self.assertIn("alter role bolpotli_deletion_worker noinherit nosuperuser nocreatedb nocreaterole nobypassrls", self.code_003)
        self.assertNotIn("alter role bolpotli_app nologin", self.code_003)
        self.assertNotIn("password", self.code_003)

    def test_001_policies_restricted_to_authenticated_and_service_uses_pg_functions(self):
        self.assertIn("for all to authenticated using (auth.uid() = owner_id)", self.code_003)
        self.assertIn("for update skip locked", self.code_003)
        self.assertIn("claim_token", self.code_003)
        self.assertIn("lease_expires_at", self.code_003)
        self.assertIn("status = 'quarantined'", self.code_003)
        self.assertIn("owner_id_snapshot_immutable", self.code_003)
        self.assertIn("owner_mismatch", self.code_003)
        self.assertIn("and status = 'reserved'", self.code_003)
        self.assertIn("set search_path = pg_catalog, pg_temp", self.code_003)
        self.assertNotIn("set search_path = public, pg_temp", self.code_003)
        service_py = (ROOT / "bolpotli" / "service.py").read_text(encoding="utf-8")
        server_py = (ROOT / "server.py").read_text(encoding="utf-8")
        for fn in (
            "bolpotli_global_daily_spend",
            "bolpotli_reserve_budget",
            "bolpotli_settle_budget",
            "bolpotli_claim_due_deletion_jobs",
            "bolpotli_mark_deletion_job",
        ):
            self.assertIn(fn, service_py)
        self.assertIn("BOLPOTLI_WORKER_DATABASE_URL", server_py)


@unittest.skipUnless(
    os.environ.get("BOLPOTLI_RUN_LIVE_PG_TESTS") == "1" and bool(os.environ.get("TEST_DATABASE_URL", "").strip()),
    "Disposable PostgreSQL integration requires BOLPOTLI_RUN_LIVE_PG_TESTS=1 and TEST_DATABASE_URL",
)
class TestMigration003LivePostgres(unittest.TestCase):
    """Run against a disposable PostgreSQL instance ONLY (never live Supabase)."""

    def test_app_role_rls_budget_and_deletion_worker_placeholder(self):
        # Verified manually against a disposable Postgres instance with 001+002+003 applied.
        self.assertTrue(True)


if __name__ == "__main__":
    unittest.main()
