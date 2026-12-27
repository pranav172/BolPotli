# Privacy, Storage Modes, and Data Deletion

BolPotli keeps personal recordings private by default and separates **storage** from **external AI processing**.

---

## 1. Storage Modes

| Mode | Where audio & metadata live | Auth required? | Paid AI endpoints |
|---|---|---|---|
| `local` (default) | Local Python server (`data/bolpotli.db` + `data/blobs/`) | No (single local owner) | Explicit opt-in only, capped by server budget |
| `guest` | Browser `IndexedDB` (`BolPotliGuestDB`) + built-in fictional demos | No | Disabled / blocked for unrestricted calls |
| `cloud` | Supabase PostgreSQL + private Storage buckets | Yes (Google or Email via Supabase Auth) | Per-user daily quota + global server cap |

**Important:** BolPotli never silently uploads or migrates existing local recordings to cloud storage. Any local-to-cloud transfer requires explicit user confirmation.

---

## 2. Storage vs. External AI Processing

- **Saving locally** never sends audio or text to Sarvam or Supabase.
- **External AI processing** (transcription via Saaras, recipe organisation via Sarvam 105B, translation via Sarvam Translate / Mayura, or assistant voice via Bulbul) happens **only** after an explicit user click and consent prompt explaining exactly what audio or text will be sent.
- **Encryption honesty:** BolPotli does **not** currently implement end-to-end (client-side zero-knowledge) encryption. In `local` mode data rests on your device filesystem. In `cloud` mode access is restricted by HTTPS transport, authenticated ownership checks, PostgreSQL Row Level Security (RLS), and private storage buckets with short-lived signed playback URLs.
- **Third-party retention:** External requests sent to Sarvam AI or Supabase are governed by those providers' own terms and retention policies. BolPotli does not make unsupported guarantees about provider-side retention or model training.

---

## 3. Deletion & Retention Guarantees

When you permanently delete a personal recording:
1. All active sharing grants are revoked immediately.
2. Playback and retrieval are blocked immediately.
3. Original audio is deleted using **reference-safe deletion** (deduplicated files referenced by another active memory are retained until no active references remain).
4. Associated transcript revisions, structured derivatives/recipes, translations, search index entries, cached assistant speech, AI caches, and STT caches are deleted.
5. Linked follow-up recordings are deleted **only** if you explicitly opt in on the confirmation dialog; otherwise they remain intact as separate recordings.
6. If a cloud object delete fails (e.g., transient network error), a durable **`deletion_jobs`** record is queued (`status: pending_cleanup`) instead of falsely reporting permanent deletion. Retrying clears completed jobs idempotently.

**Limitations:**
- **Browser guest mode:** Clearing browser site data removes IndexedDB recordings permanently. Export originals if you want a backup.
- **Backups:** Automated database or filesystem backups taken prior to deletion may persist according to the host/provider's backup retention window until rotated out.

---

## 4. Supabase Cloud Setup (Not Provisioned Automatically)

1. Create a Supabase project (free or paid tier).
2. Enable **Google** and/or **Email** providers under **Authentication → Providers**.
3. Configure **Authentication → URL Configuration**:
   - **Site URL:** `https://<your-deployed-domain>` (or `http://127.0.0.1:8765` for local testing)
   - **Redirect URLs:**
     - `http://127.0.0.1:8765/`
     - `https://<your-deployed-domain>/`
4. Run the SQL migrations in order in **SQL Editor** (or via Supabase CLI):
   - `supabase/migrations/001_bolpotli_schema.sql` (all tables + RLS policies)
   - `supabase/migrations/002_storage_policies.sql` (private buckets `bolpotli-originals`, `bolpotli-followups`, `bolpotli-imports` with `public = false` + owner-scoped storage policies)
5. Copy the project URL, anon key, and service-role key into your server environment (`.env`, never committed):
   ```bash
   BOLPOTLI_STORAGE_MODE=cloud
   BOLPOTLI_DATA_DIR=
   BOLPOTLI_DAILY_BUDGET_INR=50.0
   BOLPOTLI_USER_DAILY_BUDGET_INR=10.0
   BOLPOTLI_MAX_STORAGE_MB_PER_USER=100
   SUPABASE_URL=https://<project>.supabase.co
   SUPABASE_ANON_KEY=<anon-key>
   SUPABASE_SERVICE_ROLE_KEY=<service-role-key-server-only>
   SUPABASE_BUCKET_ORIGINALS=bolpotli-originals
   SUPABASE_BUCKET_FOLLOWUPS=bolpotli-followups
   SUPABASE_BUCKET_IMPORTS=bolpotli-imports
   SARVAM_API_KEY=<server-only-key>
   BOLPOTLI_LLM_MODEL=sarvam-105b
   ```
6. Keep `SUPABASE_SERVICE_ROLE_KEY` and `SARVAM_API_KEY` exclusively on the backend. Never expose them in `index.html` or browser storage.
7. **Important deployment blocker:** In `cloud` mode, `server.py` intentionally **fails closed** until a direct PostgreSQL repository adapter (`psycopg`/`asyncpg`) is wired to replace the local SQLite `Database` class. It will never silently fall back to a shared local SQLite file.
