# Deploying BolPotli on Render

This repository ships a ready-to-use `render.yaml` Blueprint. It supports **two** safe deployment modes:

1. **Public Guest / Demo Mode (recommended first deploy, no Supabase needed):**
   - `BOLPOTLI_STORAGE_MODE=guest`
   - Visitors can try fictional sample recordings and save their own recordings inside **their browser's IndexedDB** (zero server uploads).
   - Paid AI endpoints are blocked for guests (`403 guest_ai_restricted`).
2. **Authenticated Private Cloud Mode (requires Supabase + PostgreSQL):**
   - `BOLPOTLI_STORAGE_MODE=cloud`
   - Uses `psycopg 3` + `psycopg_pool` against `DATABASE_URL` (`bolpotli/pg_db.py`) and private Supabase Storage buckets.
   - Fails closed if `DATABASE_URL`, `SUPABASE_URL`, `SUPABASE_ANON_KEY`, or `SUPABASE_SERVICE_ROLE_KEY` is missing.

---

## Startup Command & Health Check

- **Build command:** `pip install -r requirements-cloud.txt`
- **Start command:** `python server.py`
- **Health check path:** `/healthz` (returns `200 {"status": "ok", "version": "0.8.0", "storage_mode": "..."}`)

---

## Environment Variables

| Variable | Required in `guest` | Required in `cloud` | Notes |
|---|---|---|---|
| `PORT` | Auto-set by Render | Auto-set by Render | Listening port |
| `BOLPOTLI_BIND_HOST` | `0.0.0.0` | `0.0.0.0` | Public interface inside container |
| `BOLPOTLI_NON_INTERACTIVE` | `1` | `1` | Prevents stdin key prompt |
| `BOLPOTLI_STORAGE_MODE` | `guest` | `cloud` | `local` / `guest` / `cloud` |
| `BOLPOTLI_ALLOWED_ORIGIN` | Optional | **Yes** | Exact HTTPS origin (e.g. `https://bolpotli.onrender.com`) |
| `DATABASE_URL` | No | **Yes** | Restricted `bolpotli_app` PostgreSQL role DSN (do not commit) |
| `BOLPOTLI_WORKER_DATABASE_URL` | No | **Yes** | Restricted `bolpotli_deletion_worker` PostgreSQL role DSN |
| `SUPABASE_URL` | No | **Yes** | Supabase project URL |
| `SUPABASE_ANON_KEY` | No | **Yes** | Public anon key |
| `SUPABASE_SERVICE_ROLE_KEY` | No | **Yes** | **Server-only**; never expose in browser |
| `SARVAM_API_KEY` | Optional (blocked for guests) | Optional | **Server-only** |
| `BOLPOTLI_DAILY_BUDGET_INR` | `50.0` | `50.0` | Global daily estimate cap |
| `BOLPOTLI_USER_DAILY_BUDGET_INR` | `10.0` | `10.0` | Per-user daily estimate cap |
| `BOLPOTLI_MAX_STORAGE_MB_PER_USER` | `100` | `100` | Per-user audio upload quota |

---

## PostgreSQL & Supabase Setup

1. Create a Supabase project.
2. Under **Authentication → Providers**, enable **Google** and/or **Email**.
3. Under **Authentication → URL Configuration**, add:
   - `https://<your-render-service>.onrender.com/`
4. Run SQL migrations in order:
   - `supabase/migrations/001_bolpotli_schema.sql`
   - `supabase/migrations/002_storage_policies.sql`
   - `supabase/migrations/003_cloud_schema_completion.sql`
5. Verify all 3 buckets (`bolpotli-originals`, `bolpotli-followups`, `bolpotli-imports`) have `public = false`.

---

## Troubleshooting

- **`Cloud mode fail-closed` on startup:** Check that all 4 cloud variables (`DATABASE_URL`, `SUPABASE_URL`, `SUPABASE_ANON_KEY`, `SUPABASE_SERVICE_ROLE_KEY`) are configured.
- **`psycopg 3 and psycopg_pool are required`:** Ensure Render build command is `pip install -r requirements-cloud.txt`.
- **403 CSRF error on POST:** Verify `BOLPOTLI_ALLOWED_ORIGIN` matches the exact `https://` origin visitors open (no trailing slash).
- **Local recordings disappeared in guest mode:** Clearing browser site data deletes IndexedDB permanently. Export recordings regularly from **Settings → Storage & Privacy → Export archive**.
