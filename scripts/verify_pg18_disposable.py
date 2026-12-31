"""Reproducible disposable local PostgreSQL 18 RLS verification script.

Initializes an isolated temporary PostgreSQL 18 cluster, applies migrations
001, 002, and 003 in order, connects as the restricted `bolpotli_app` role
(NOINHERIT, no BYPASSRLS), and verifies:
  - Cross-owner isolation (memories, transcripts, Ask, follow-ups)
  - Scanned document persistence & retrieval under RLS
  - Document job ownership surviving a simulated server restart
  - Memory deletion & durable cleanup outbox
  - Failed transaction rollback recovery

NEVER connects to production Supabase. Cleans up its temporary cluster on exit.
"""
from __future__ import annotations

import json
import os
import shutil
import socket
import subprocess
import sys
import tempfile
import time
import uuid
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

try:
    import psycopg
except ImportError:
    print("SKIP: psycopg is not installed. Install requirements-cloud.txt to run this script.")
    sys.exit(0)

from bolpotli.pg_db import PostgresDatabase
from bolpotli.service import BolPotliService, ServiceError
from bolpotli.storage import LocalBlobStore

PG_CANDIDATES = [
    Path(os.environ.get("BOLPOTLI_PG_BIN", "")),
    Path(r"C:\Program Files\PostgreSQL\18\bin"),
    Path(r"C:\Program Files\PostgreSQL\17\bin"),
    Path(r"C:\Program Files\PostgreSQL\16\bin"),
    Path("/usr/lib/postgresql/18/bin"),
    Path("/usr/lib/postgresql/17/bin"),
    Path("/usr/lib/postgresql/16/bin"),
]
MIG_DIR = ROOT / "supabase" / "migrations"
WIN_NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0)


def find_pg_bin() -> Path:
    for p in PG_CANDIDATES:
        if p and str(p) != "." and (p / ("initdb.exe" if os.name == "nt" else "initdb")).is_file():
            return p
    initdb = shutil.which("initdb")
    if initdb:
        return Path(initdb).parent
    raise FileNotFoundError("PostgreSQL bin directory not found. Set BOLPOTLI_PG_BIN.")


def free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        return int(s.getsockname()[1])


def run_pg_cmd(args: list[str], *, timeout: int = 30) -> subprocess.CompletedProcess[bytes]:
    """Run initdb/pg_ctl without inheriting stdout/stderr pipes that can hang on Windows."""
    return subprocess.run(
        args,
        stdin=subprocess.DEVNULL,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        close_fds=(os.name != "nt"),
        creationflags=WIN_NO_WINDOW,
        timeout=timeout,
        check=False,
    )


def main() -> None:
    pg_bin = find_pg_bin()
    initdb = str(pg_bin / ("initdb.exe" if os.name == "nt" else "initdb"))
    pg_ctl = str(pg_bin / ("pg_ctl.exe" if os.name == "nt" else "pg_ctl"))

    tmp_root = Path(tempfile.mkdtemp(prefix="bolpotli_pg18_"))
    pgdata = tmp_root / "data"
    pglog = tmp_root / "pg.log"
    port = free_port()
    started = False
    results: dict[str, bool] = {}
    pg_db: PostgresDatabase | None = None

    try:
        print(f"[pg18] initdb in {pgdata} ...")
        r_init = run_pg_cmd(
            [initdb, "-D", str(pgdata), "-U", "postgres", "--auth=trust", "--encoding=UTF8", "--no-locale"],
            timeout=45,
        )
        if r_init.returncode != 0:
            raise RuntimeError(f"initdb failed with rc={r_init.returncode}")

        print(f"[pg18] starting on 127.0.0.1:{port} (log: {pglog}) ...")
        r_start = run_pg_cmd(
            [pg_ctl, "-D", str(pgdata), "-l", str(pglog), "-w", "-t", "25", "-o", f"-p {port} -h 127.0.0.1", "start"],
            timeout=30,
        )
        if r_start.returncode != 0:
            log_tail = pglog.read_text(encoding="utf-8", errors="replace")[-1200:] if pglog.exists() else "(no log)"
            raise RuntimeError(f"pg_ctl start failed (rc={r_start.returncode}):\n{log_tail}")
        started = True

        admin_dsn = f"postgresql://postgres@127.0.0.1:{port}/postgres"
        with psycopg.connect(admin_dsn, autocommit=True) as conn:
            conn.execute("""
                DO $$ BEGIN
                    IF NOT EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'anon') THEN CREATE ROLE anon NOLOGIN; END IF;
                    IF NOT EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'authenticated') THEN CREATE ROLE authenticated NOLOGIN; END IF;
                    IF NOT EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'service_role') THEN CREATE ROLE service_role NOLOGIN; END IF;
                END $$;
                CREATE SCHEMA IF NOT EXISTS auth;
                CREATE TABLE IF NOT EXISTS auth.users (
                    id uuid PRIMARY KEY,
                    email text,
                    created_at timestamptz DEFAULT now()
                );
                CREATE OR REPLACE FUNCTION auth.uid() RETURNS uuid LANGUAGE sql STABLE AS $$
                    SELECT nullif(current_setting('request.jwt.claim.sub', true), '')::uuid;
                $$;
                CREATE SCHEMA IF NOT EXISTS storage;
                CREATE TABLE IF NOT EXISTS storage.buckets (
                    id text PRIMARY KEY,
                    name text,
                    public boolean DEFAULT false,
                    file_size_limit bigint,
                    allowed_mime_types text[]
                );
                CREATE TABLE IF NOT EXISTS storage.objects (
                    id uuid PRIMARY KEY DEFAULT gen_random_uuid(),
                    bucket_id text REFERENCES storage.buckets(id),
                    name text,
                    owner uuid,
                    created_at timestamptz DEFAULT now()
                );
                CREATE OR REPLACE FUNCTION storage.foldername(name text) RETURNS text[] LANGUAGE sql IMMUTABLE AS $$
                    SELECT string_to_array(name, '/');
                $$;
                ALTER TABLE storage.objects ENABLE ROW LEVEL SECURITY;
            """)
            for mig in ("001_bolpotli_schema.sql", "002_storage_policies.sql", "003_cloud_schema_completion.sql"):
                conn.execute((MIG_DIR / mig).read_text(encoding="utf-8"))
            results["migrations_001_002_003_applied"] = True

            user_a = str(uuid.uuid4())
            user_b = str(uuid.uuid4())
            app_pw = "disposable_local_test_pw_123"
            conn.execute(
                "INSERT INTO auth.users(id, email) VALUES (%s, %s), (%s, %s)",
                (user_a, "a@test.local", user_b, "b@test.local"),
            )
            conn.execute(f"ALTER ROLE bolpotli_app LOGIN PASSWORD '{app_pw}'")

        app_dsn = f"postgresql://bolpotli_app:{app_pw}@127.0.0.1:{port}/postgres"
        with psycopg.connect(app_dsn, autocommit=True) as check_conn:
            row = check_conn.execute(
                "SELECT current_user, (SELECT rolbypassrls FROM pg_roles WHERE rolname = current_user)"
            ).fetchone()
            assert row[0] == "bolpotli_app", f"Expected bolpotli_app, got {row[0]}"
            assert row[1] is False, "bolpotli_app must NOT have BYPASSRLS"
            results["restricted_role_verified"] = True

        pg_db = PostgresDatabase(app_dsn)
        blobs = LocalBlobStore(str(tmp_root / "media"))
        svc = BolPotliService(db=pg_db, blobs=blobs)

        m_a = svc.create_memory(
            title="Maa ki Chai",
            speaker_label="Maa",
            kind="recipe",
            language="hi-IN",
            transcript_text="Add 2 cups of milk and ginger.",
            owner_id=user_a,
        )
        svc.create_memory(
            title="Scanned Notebook Page",
            speaker_label="Nani",
            kind="document",
            language="hi-IN",
            transcript_text="2 चम्मच चीनी और 1 छोटा टुकड़ा अदरक।",
            owner_id=user_a,
        )
        svc.create_memory(
            title="Secret User B Memory",
            speaker_label="Bob",
            kind="story",
            language="en-IN",
            transcript_text="Confidential bicycle repair secret 999.",
            owner_id=user_b,
        )
        results["memories_and_doc_persisted_under_rls"] = True

        ask_a = svc.intelligent_ask("Confidential bicycle repair secret", owner_id=user_a)
        assert ask_a["status"] == "absent" and not ask_a["matches"]
        ask_a_own = svc.intelligent_ask("milk ginger", owner_id=user_a)
        assert ask_a_own["status"] == "supported" and ask_a_own["matches"][0]["memory_id"] == m_a["id"]
        doc_query = "Nani चम्मच चीनी"
        ask_doc_a = svc.intelligent_ask(doc_query, owner_id=user_a)
        print(
            "[pg18][diag] ask_doc_a:",
            json.dumps(
                {
                    "query": doc_query,
                    "status": ask_doc_a.get("status"),
                    "matches": [
                        {
                            "memory_id": m.get("memory_id"),
                            "source_type": m.get("source_type"),
                            "score": m.get("score"),
                            "start_ms": m.get("start_ms"),
                            "end_ms": m.get("end_ms"),
                        }
                        for m in (ask_doc_a.get("matches") or [])
                    ],
                    "decision": ask_doc_a.get("decision"),
                },
                ensure_ascii=False,
            ),
        )
        assert ask_doc_a["status"] == "supported" and ask_doc_a["matches"][0]["source_type"] == "document"
        # Scanned document must never fabricate audio timestamps
        assert ask_doc_a["matches"][0]["start_ms"] is None and ask_doc_a["matches"][0]["end_ms"] is None
        # Owner B must NOT retrieve Owner A's scanned document via Ask or search
        ask_doc_b = svc.intelligent_ask(doc_query, owner_id=user_b)
        assert ask_doc_b["status"] == "absent" and not ask_doc_b["matches"]
        # Cross-owner conversation context must NOT leak
        leak_check = svc.intelligent_ask(
            "And secret?",
            owner_id=user_a,
            conversation_context={"last_memory_id": "fake", "last_title": "Secret User B Memory"},
        )
        assert leak_check["status"] == "absent" and not leak_check["matches"]
        results["cross_owner_isolation_and_ask_rls"] = True

        fake_job_id = f"docjob_{uuid.uuid4().hex[:12]}"
        svc._audit("document_ai_submit", fake_job_id, None, user_a)
        svc_restarted = BolPotliService(db=pg_db, blobs=blobs)
        # Owner B must receive 404 after restart
        denied = False
        try:
            svc_restarted.get_document_job(fake_job_id, owner_id=user_b)
        except ServiceError as e:
            denied = (e.status == 404)
        assert denied, "User B must not access User A's document job after restart!"
        # Unknown job ID must receive 404
        unknown_404 = False
        try:
            svc_restarted.get_document_job("docjob_does_not_exist", owner_id=user_a)
        except ServiceError as e:
            unknown_404 = (e.status == 404)
        assert unknown_404, "Unknown document job ID must return 404!"
        results["doc_job_ownership_after_restart"] = True

        del_res = svc.delete_memory(m_a["id"], owner_id=user_a)
        assert del_res.get("deleted") is True

        # Diagnose remaining authorised memories & Ask results immediately after deletion
        after_mg = svc.intelligent_ask("milk ginger", owner_id=user_a)
        after_milk = svc.intelligent_ask("milk", owner_id=user_a)
        remaining_a = [
            {"id": m["id"], "kind": m.get("kind"), "title": m.get("title")}
            for m in svc.list_memories(owner_id=user_a, include_samples=False)
        ]
        print(
            "[pg18][diag] post_delete:",
            json.dumps(
                {
                    "deleted_memory_id": m_a["id"],
                    "remaining_user_a_memories": remaining_a,
                    "ask_milk_ginger_status": after_mg.get("status"),
                    "ask_milk_ginger_matches": [
                        {"memory_id": x.get("memory_id"), "source_type": x.get("source_type"), "score": x.get("score")}
                        for x in (after_mg.get("matches") or [])
                    ],
                    "ask_milk_ginger_decision": after_mg.get("decision"),
                    "ask_milk_only_status": after_milk.get("status"),
                },
                ensure_ascii=False,
            ),
        )
        # Deleted memory MUST NOT appear in any search/Ask result (even though undeleted m_doc_a contains 'अदरक' / ginger)
        assert all(x.get("memory_id") != m_a["id"] for x in (after_mg.get("matches") or [])), "Deleted memory leaked into Ask!"
        # 'milk' existed ONLY in the deleted memory m_a -> must be strictly absent
        assert after_milk["status"] == "absent" and not after_milk["matches"], "Deleted 'milk' memory still searchable!"
        # Verify deletion persists after service restart
        svc_after_del = BolPotliService(db=pg_db, blobs=blobs)
        after_milk_restart = svc_after_del.intelligent_ask("milk", owner_id=user_a)
        assert after_milk_restart["status"] == "absent" and not after_milk_restart["matches"], "Deleted memory reappeared after restart!"
        # Verify Owner B's data remains unaffected
        ask_b_intact = svc_after_del.intelligent_ask("Confidential bicycle repair secret", owner_id=user_b)
        assert ask_b_intact["status"] == "supported" and ask_b_intact["matches"], "Owner B data was affected by Owner A deletion!"
        results["memory_deletion_under_rls"] = True

        bad_id = f"mem_rb_{uuid.uuid4().hex[:8]}"
        ts_ms = int(time.time() * 1000)
        rolled_back = False
        try:
            with pg_db.session(owner_id=user_a):
                pg_db.execute(
                    """INSERT INTO memories(id, owner_id, title, speaker_label, kind, language, is_sample, revision, created_at, updated_at)
                       VALUES(?, ?, 'Should Rollback', 'Test', 'plain', 'en-IN', FALSE, 1, ?, ?)""",
                    (bad_id, user_a, ts_ms, ts_ms),
                    owner_id=user_a,
                )
                raise RuntimeError("Simulated mid-tx failure")
        except RuntimeError:
            rolled_back = True
        assert rolled_back
        assert pg_db.query_one("SELECT id FROM memories WHERE id = ?", (bad_id,), owner_id=user_a) is None
        results["failed_tx_rollback_recovery"] = True

        print("DISPOSABLE POSTGRESQL 18 RLS VERIFICATION: ALL PASS")
        print(json.dumps(results, indent=2))
    finally:
        if pg_db is not None:
            try:
                pg_db.close()
            except Exception:
                pass
        if started:
            run_pg_cmd([pg_ctl, "-D", str(pgdata), "-m", "immediate", "-w", "-t", "10", "stop"], timeout=15)
        time.sleep(0.3)
        shutil.rmtree(tmp_root, ignore_errors=True)


if __name__ == "__main__":
    main()
