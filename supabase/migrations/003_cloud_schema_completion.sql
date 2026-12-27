-- BolPotli Migration 003: Additive cloud schema completion & least-privilege hardening
-- Prerequisites: 001_bolpotli_schema.sql and 002_storage_policies.sql already applied.
-- Strictly additive: NO DROP TABLE, NO TRUNCATE, NO data deletion.
-- Do NOT modify or rerun migrations 001 or 002.

-- ---------------------------------------------------------------------------
-- 1. Missing internal tables (ai_cache, stt_cache, idempotency_keys, audit_events)
-- ---------------------------------------------------------------------------

create table if not exists public.ai_cache (
  cache_key text primary key,
  owner_id uuid references auth.users(id) on delete cascade,
  memory_id text references public.memories(id) on delete cascade,
  operation text not null,
  model text not null,
  response_json jsonb not null default '{}'::jsonb,
  created_at bigint not null
);

create index if not exists idx_ai_cache_memory
  on public.ai_cache (memory_id);
create index if not exists idx_ai_cache_owner
  on public.ai_cache (owner_id, created_at desc);

create table if not exists public.stt_cache (
  cache_key text primary key,
  owner_id uuid references auth.users(id) on delete cascade,
  memory_id text references public.memories(id) on delete cascade,
  audio_sha256 text not null,
  model text not null,
  language text not null default '',
  mode text not null default 'transcribe',
  timestamp_granularity text not null default 'word',
  response_json jsonb not null default '{}'::jsonb,
  created_at bigint not null
);

create index if not exists idx_stt_cache_memory
  on public.stt_cache (memory_id);
create index if not exists idx_stt_cache_owner_sha
  on public.stt_cache (owner_id, audio_sha256);

create table if not exists public.idempotency_keys (
  idem_key text primary key,
  owner_id uuid references auth.users(id) on delete cascade,
  endpoint text not null,
  response_json jsonb not null default '{}'::jsonb,
  status_code integer not null default 200,
  created_at bigint not null
);

create index if not exists idx_idempotency_keys_owner
  on public.idempotency_keys (owner_id, created_at desc);

create table if not exists public.audit_events (
  id text primary key,
  actor_id text not null default 'local',
  memory_id text,
  action text not null,
  result text not null,
  created_at bigint not null
);

create index if not exists idx_audit_events_actor
  on public.audit_events (actor_id, created_at desc);
create index if not exists idx_audit_events_memory
  on public.audit_events (memory_id, created_at desc);

-- ---------------------------------------------------------------------------
-- 2. Missing columns on deletion_jobs + survive account deletion until cleanup finishes
-- ---------------------------------------------------------------------------

alter table public.deletion_jobs
  add column if not exists next_retry_at bigint not null default 0;

alter table public.deletion_jobs
  add column if not exists max_attempts integer not null default 8;

alter table public.deletion_jobs
  add column if not exists owner_id_snapshot text not null default '';

-- Preserve pending cloud object deletion jobs when an auth.users record is deleted.
-- Previously 001 defined owner_id uuid not null references auth.users(id) on delete cascade,
-- which would drop pending cleanup jobs before objects were removed from private storage.
alter table public.deletion_jobs
  alter column owner_id drop not null;

do $$
declare
  fk_name text;
begin
  select c.conname into fk_name
  from pg_constraint c
  join pg_class t on t.oid = c.conrelid
  join pg_namespace n on n.oid = t.relnamespace
  where n.nspname = 'public'
    and t.relname = 'deletion_jobs'
    and c.contype = 'f'
    and pg_get_constraintdef(c.oid) ilike '%auth.users%';
  if fk_name is not null then
    execute format('alter table public.deletion_jobs drop constraint %I', fk_name);
  end if;
end $$;

alter table public.deletion_jobs
  add constraint deletion_jobs_owner_id_fkey
  foreign key (owner_id) references auth.users(id) on delete set null;

create index if not exists idx_deletion_jobs_due
  on public.deletion_jobs (status, next_retry_at);

-- ---------------------------------------------------------------------------
-- 3. Uniqueness & owner-scoped consistency indexes for ON CONFLICT & child FKs
-- ---------------------------------------------------------------------------

create unique index if not exists uidx_memories_id_owner
  on public.memories (id, owner_id);

create index if not exists idx_assets_object_key
  on public.assets (object_key);

create index if not exists idx_usage_ledger_owner_created
  on public.usage_ledger (owner_id, created_at desc);

create index if not exists idx_consent_events_memory_owner
  on public.consent_events (memory_id, owner_id, created_at desc);

-- Ensure child records cannot reference a different owner's memory when inserted
-- via backend or client (composite FK using NOT VALID so existing rows are never blocked).
do $$
declare
  tbl text;
  cname text;
begin
  foreach tbl in array array[
    'assets', 'consent_events', 'transcripts', 'derivatives',
    'followups', 'translations', 'grants'
  ] loop
    cname := format('%s_memory_owner_fkey', tbl);
    if not exists (
      select 1 from pg_constraint where conname = cname
    ) then
      execute format(
        'alter table public.%I add constraint %I foreign key (memory_id, owner_id) references public.memories (id, owner_id) on delete cascade not valid',
        tbl, cname
      );
    end if;
  end loop;
end $$;

-- ---------------------------------------------------------------------------
-- 4. Enable RLS & harden policies: clients CANNOT tamper with internal tables
-- ---------------------------------------------------------------------------

alter table public.ai_cache enable row level security;
alter table public.stt_cache enable row level security;
alter table public.idempotency_keys enable row level security;
alter table public.audit_events enable row level security;

-- Replace permissive "for all" client policies on internal/backend-managed tables
-- with read-only (or no client access) policies so clients cannot forge caches,
-- idempotency records, budget usage, or deletion jobs.

drop policy if exists deletion_jobs_owner_all on public.deletion_jobs;
drop policy if exists deletion_jobs_owner_read on public.deletion_jobs;
create policy deletion_jobs_owner_read
  on public.deletion_jobs for select
  to authenticated
  using (auth.uid() = owner_id);

drop policy if exists tts_cache_owner_all on public.tts_cache;
drop policy if exists tts_cache_owner_read on public.tts_cache;
create policy tts_cache_owner_read
  on public.tts_cache for select
  to authenticated
  using (auth.uid() = owner_id);

drop policy if exists search_index_owner_all on public.search_index;
drop policy if exists search_index_owner_read on public.search_index;
create policy search_index_owner_read
  on public.search_index for select
  to authenticated
  using (auth.uid() = owner_id);

drop policy if exists ai_cache_owner_read on public.ai_cache;
create policy ai_cache_owner_read
  on public.ai_cache for select
  to authenticated
  using (auth.uid() = owner_id);

drop policy if exists stt_cache_owner_read on public.stt_cache;
create policy stt_cache_owner_read
  on public.stt_cache for select
  to authenticated
  using (auth.uid() = owner_id);

drop policy if exists idempotency_keys_owner_read on public.idempotency_keys;
create policy idempotency_keys_owner_read
  on public.idempotency_keys for select
  to authenticated
  using (auth.uid() = owner_id);

drop policy if exists audit_events_owner_read on public.audit_events;
create policy audit_events_owner_read
  on public.audit_events for select
  to authenticated
  using (actor_id = auth.uid()::text);

-- Explicitly deny direct INSERT/UPDATE/DELETE from authenticated/anon roles on
-- backend-owned accounting and cache tables.
revoke insert, update, delete on public.usage_ledger from anon, authenticated;
revoke insert, update, delete on public.ai_cache from anon, authenticated;
revoke insert, update, delete on public.stt_cache from anon, authenticated;
revoke insert, update, delete on public.tts_cache from anon, authenticated;
revoke insert, update, delete on public.idempotency_keys from anon, authenticated;
revoke insert, update, delete on public.deletion_jobs from anon, authenticated;
revoke insert, update, delete on public.audit_events from anon, authenticated;
revoke insert, update, delete on public.search_index from anon, authenticated;

-- ---------------------------------------------------------------------------
-- 5. Storage quota enforcement: remove direct client INSERT into private buckets
-- ---------------------------------------------------------------------------
-- Uploads must pass through the BolPotli backend so BOLPOTLI_MAX_STORAGE_MB_PER_USER
-- and MIME/duration limits cannot be bypassed via direct Supabase Storage client calls.
-- bolpotli-imports stays audio-only until a JPEG/PNG/PDF document validation pipeline exists.

drop policy if exists "bolpotli_owner_insert" on storage.objects;

-- ---------------------------------------------------------------------------
-- 6. Restricted backend application role (least privilege, no superuser/BYPASSRLS)
-- ---------------------------------------------------------------------------
-- Created with NOLOGIN so no password is stored in SQL migrations.
-- An operator assigns LOGIN + a strong secret password outside Git when configuring DATABASE_URL.

do $$
begin
  if not exists (select 1 from pg_roles where rolname = 'bolpotli_app') then
    create role bolpotli_app nologin noinherit;
  end if;
end $$;

grant usage on schema public to bolpotli_app;
grant select, insert, update, delete on
  public.memories,
  public.assets,
  public.consent_events,
  public.transcripts,
  public.derivatives,
  public.followups,
  public.translations,
  public.grants,
  public.ai_cache,
  public.stt_cache,
  public.tts_cache,
  public.idempotency_keys,
  public.search_index,
  public.deletion_jobs
to bolpotli_app;

-- Append/update status only on accounting & audit tables (no bulk truncate/drop).
grant select, insert, update on public.usage_ledger to bolpotli_app;
grant select, insert on public.audit_events to bolpotli_app;
