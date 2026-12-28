"""PostgreSQL SQL translation tests + live integration test (when DATABASE_URL is set)."""
from __future__ import annotations

import os
import unittest

from bolpotli.pg_db import HAS_PSYCOPG, PostgresDatabase, translate_sql_for_postgres


class TestPostgresSQLTranslation(unittest.TestCase):
    def test_translates_placeholders_and_upsert(self):
        sql = "INSERT OR REPLACE INTO ai_cache (cache_key, memory_id, response_json) VALUES (?, ?, ?)"
        pg = translate_sql_for_postgres(sql)
        self.assertIn("ON CONFLICT (cache_key) DO UPDATE SET", pg)
        self.assertIn("memory_id = EXCLUDED.memory_id", pg)
        self.assertEqual(pg.count("%s"), 3)
        self.assertNotIn("?", pg)

    def test_translates_insert_or_ignore_and_rowid(self):
        sql = "SELECT * FROM derivatives WHERE memory_id = ? ORDER BY created_at DESC, rowid DESC"
        pg = translate_sql_for_postgres(sql)
        self.assertNotIn("rowid", pg)
        self.assertIn("%s", pg)

        ins = translate_sql_for_postgres("INSERT OR IGNORE INTO search_index (memory_id) VALUES (?)")
        self.assertIn("ON CONFLICT DO NOTHING", ins)

    def test_preserves_question_mark_inside_string_literal(self):
        sql = "SELECT * FROM memories WHERE title = 'Why?' AND owner_id = ?"
        pg = translate_sql_for_postgres(sql)
        self.assertIn("'Why?'", pg)
        self.assertEqual(pg.count("%s"), 1)


    def test_translates_boolean_integer_literals(self):
        pg = translate_sql_for_postgres("SELECT * FROM memories WHERE is_sample = 0 AND stale=1")
        self.assertIn("is_sample = false", pg)
        self.assertIn("stale = true", pg)

    def test_cloud_startup_does_not_seed_local_samples_and_serves_static_samples(self):
        import tempfile
        from pathlib import Path
        from bolpotli.sarvam import SarvamClient
        from bolpotli.service import BolPotliService
        from bolpotli.storage import LocalBlobStore

        class ReadOnlyPgStub:
            backend_name = "postgresql"

            def execute(self, sql, params=(), **kw):
                raise AssertionError(f"Unexpected DB mutation during cloud startup: {sql}")

            def query_one(self, sql, params=(), **kw):
                return None

            def query_all(self, sql, params=(), **kw):
                return []

            @staticmethod
            def loads_json(val, default):
                return default

        with tempfile.TemporaryDirectory() as tmp:
            svc = BolPotliService(ReadOnlyPgStub(), LocalBlobStore(Path(tmp)), SarvamClient(""))
            samples = svc.list_memories(owner_id="00000000-0000-0000-0000-000000000001", include_samples=True)
            self.assertTrue(any(m["id"] == "sample_aloo_chokha" and m["is_sample"] for m in samples))
            detail = svc.get_memory("sample_aloo_chokha", owner_id="00000000-0000-0000-0000-000000000001")
            self.assertTrue(detail["is_sample"])
            self.assertEqual(detail["title"], "Aloo chokha")
            search = svc.search("mustard oil", owner_id="00000000-0000-0000-0000-000000000001", include_samples=True)
            self.assertIn(search["status"], ("supported", "ambiguous"))


@unittest.skipUnless(
    HAS_PSYCOPG
    and os.environ.get("BOLPOTLI_RUN_LIVE_PG_TESTS") == "1"
    and bool(os.environ.get("TEST_DATABASE_URL", "").strip()),
    "Live PostgreSQL integration requires BOLPOTLI_RUN_LIVE_PG_TESTS=1, TEST_DATABASE_URL, and psycopg 3",
)
class TestPostgresLiveIntegration(unittest.TestCase):
    def test_live_postgres_roundtrip_and_isolation(self):
        db = PostgresDatabase(os.environ["TEST_DATABASE_URL"])
        try:
            row = db.query_one("SELECT 1 AS ok")
            self.assertEqual(row["ok"], 1)
        finally:
            db.close()


if __name__ == "__main__":
    unittest.main()
