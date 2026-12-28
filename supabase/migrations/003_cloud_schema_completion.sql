-- BolPotli Migration 003 (Corrected): Additive cloud schema completion & least-privilege hardening
-- Prerequisites: 001_bolpotli_schema.sql and 002_storage_policies.sql already applied.
-- Strictly additive & transaction-safe: NO DROP TABLE, NO TRUNCATE, NO data deletion.
-- Do NOT create migration 004; do NOT modify or rerun migrations 001 or 002.
-- Zero hardcoded passwords. Both roles are created NOLOGIN; operators assign passwords out-of-band.

BEGIN;

-- ---------------------------------------------------------------------------
-- 1. Restricted roles (least privilege, no superuser, no BYPASSRLS, NOLOGIN)
-- ---------------------------------------------------------------------------

do $$
begin
  if not exists (select 1 from pg_roles where rolname = 'bolpotli_app') then
    create role bolpotli_app nologin noinherit nosuperuser nocreatedb nocreaterole nobypassrls;
  else
    -- Preserve LOGIN/NOLOGIN state when rerunning so operational logins are never disabled.
    alter role bolpotli_app noinherit nosuperuser nocreatedb nocreaterole nobypassrls;
  end if;

  if not exists (select 1 from pg_roles where rolname = 'bolpotli_deletion_worker') then
    create role bolpotli_deletion_worker nologin noinherit nosuperuser nocreatedb nocreaterole nobypassrls;
  else
    -- Preserve LOGIN/NOLOGIN state when rerunning so operational logins are never disabled.
    alter role bolpotli_deletion_worker noinherit nosuperuser nocreatedb nocreaterole nobypassrls;
  end if;
end $$;

-- ---------------------------------------------------------------------------
-- 2. Trusted transaction-scoped owner identity helper (fails closed on NULL/invalid)
-- ---------------------------------------------------------------------------

create or replace function public.bolpotli_current_owner_uuid()
returns uuid
language plpgsql
stable
as $$
declare
  raw_id text;
begin
  raw_id := nullif(trim(coalesce(current_setting('app.owner_id', true), '')), '');
  if raw_id is null then
    return null;
  end if;
  return raw_id::uuid;
exception
  when invalid_text_representation then
    return null;
end;
$$;

revoke all on function public.bolpotli_current_owner_uuid() from public;
grant execute on function public.bolpotli_current_owner_uuid() to bolpotli_app;

-- ---------------------------------------------------------------------------
-- 3. Missing internal tables (ai_cache, stt_cache, idempotency_keys, audit_events)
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
-- 4. deletion_jobs columns, snapshot trigger, backfill & post-account-deletion survival
-- ---------------------------------------------------------------------------

alter table public.deletion_jobs
  add column if not exists next_retry_at bigint not null default 0;

alter table public.deletion_jobs
  add column if not exists max_attempts integer not null default 8;

alter table public.deletion_jobs
  add column if not exists owner_id_snapshot text not null default '';

alter table public.deletion_jobs
  add column if not exists claim_token text;

alter table public.deletion_jobs
  add column if not exists lease_expires_at bigint not null default 0;

-- Backfill snapshot for any existing rows before altering FK
update public.deletion_jobs
set owner_id_snapshot = owner_id::text
where (owner_id_snapshot is null or owner_id_snapshot = '')
  and owner_id is not null;

-- Keep owner_id_snapshot immutable once set and derived from verified owner on INSERT
create or replace function public.bolpotli_snapshot_deletion_job_owner()
returns trigger
language plpgsql
as $$
begin
  if tg_op = 'INSERT' then
    if new.owner_id is not null then
      new.owner_id_snapshot := new.owner_id::text;
    elsif new.owner_id_snapshot is null or btrim(new.owner_id_snapshot) = '' then
      raise exception 'owner_id_snapshot_required';
    end if;
  elsif tg_op = 'UPDATE' then
    if old.owner_id_snapshot is not null and old.owner_id_snapshot <> '' and new.owner_id_snapshot is distinct from old.owner_id_snapshot then
      raise exception 'owner_id_snapshot_immutable';
    end if;
    if (new.owner_id_snapshot is null or btrim(new.owner_id_snapshot) = '') and new.owner_id is not null then
      new.owner_id_snapshot := new.owner_id::text;
    end if;
  end if;
  return new;
end;
$$;

drop trigger if exists trg_deletion_jobs_snapshot on public.deletion_jobs;
create trigger trg_deletion_jobs_snapshot
  before insert or update on public.deletion_jobs
  for each row
  execute function public.bolpotli_snapshot_deletion_job_owner();

-- Preserve pending cloud object deletion jobs when an auth.users record is deleted.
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
-- 5. Uniqueness & owner-scoped composite foreign keys (with safe validation)
-- ---------------------------------------------------------------------------

create unique index if not exists uidx_memories_id_owner
  on public.memories (id, owner_id);

create unique index if not exists uidx_assets_id_owner
  on public.assets (id, owner_id);

create unique index if not exists uidx_assets_id_memory_owner
  on public.assets (id, memory_id, owner_id);

create index if not exists idx_assets_object_key
  on public.assets (object_key);

create index if not exists idx_usage_ledger_owner_created
  on public.usage_ledger (owner_id, created_at desc);

create index if not exists idx_consent_events_memory_owner
  on public.consent_events (memory_id, owner_id, created_at desc);

-- Composite FKs linking child tables to (memory_id, owner_id)
do $$
declare
  tbl text;
  cname text;
begin
  foreach tbl in array array[
    'assets', 'consent_events', 'transcripts', 'derivatives',
    'followups', 'translations', 'grants',
    'ai_cache', 'stt_cache', 'tts_cache', 'search_index'
  ] loop
    cname := format('%s_memory_owner_fkey', tbl);
    if not exists (select 1 from pg_constraint where conname = cname) then
      execute format(
        'alter table public.%I add constraint %I foreign key (memory_id, owner_id) references public.memories (id, owner_id) on delete cascade not valid',
        tbl, cname
      );
    end if;
  end loop;
end $$;

-- Follow-up answer_memory_id must belong to the same owner
do $$
begin
  if not exists (select 1 from pg_constraint where conname = 'followups_answer_memory_owner_fkey') then
    alter table public.followups
      add constraint followups_answer_memory_owner_fkey
      foreign key (answer_memory_id, owner_id)
      references public.memories (id, owner_id)
      on delete set null (answer_memory_id)
      not valid;
  end if;
end $$;

-- Transcript asset_id must belong to the same memory and owner
do $$
begin
  if not exists (select 1 from pg_constraint where conname = 'transcripts_asset_memory_owner_fkey') then
    alter table public.transcripts
      add constraint transcripts_asset_memory_owner_fkey
      foreign key (asset_id, memory_id, owner_id)
      references public.assets (id, memory_id, owner_id)
      on delete set null (asset_id)
      not valid;
  end if;
end $$;

-- Validate newly created NOT VALID constraints safely if existing rows are consistent
do $$
declare
  r record;
begin
  for r in
    select t.relname as tbl, c.conname as cname
    from pg_constraint c
    join pg_class t on t.oid = c.conrelid
    join pg_namespace n on n.oid = t.relnamespace
    where n.nspname = 'public'
      and c.contype = 'f'
      and not c.convalidated
      and (c.conname like '%_memory_owner_fkey' or c.conname = 'followups_answer_memory_owner_fkey' or c.conname = 'transcripts_asset_memory_owner_fkey')
  loop
    begin
      execute format('alter table public.%I validate constraint %I', r.tbl, r.cname);
    exception
      when foreign_key_violation then
        raise notice 'Skipping validation of %.% due to pre-existing inconsistent rows; new writes are still enforced.', r.tbl, r.cname;
    end;
  end loop;
end $$;

-- ---------------------------------------------------------------------------
-- 6. RLS & explicit least-privilege policies (authenticated read-only + bolpotli_app scoped)
-- ---------------------------------------------------------------------------

alter table public.ai_cache enable row level security;
alter table public.stt_cache enable row level security;
alter table public.idempotency_keys enable row level security;
alter table public.audit_events enable row level security;

-- Restrict migration 001 policies explicitly TO authenticated so they never widen
-- backend permissions for bolpotli_app or bolpotli_deletion_worker (PostgreSQL defaults
-- policies without a TO clause to PUBLIC).
do $$
declare
  tbl text;
  pname text;
begin
  foreach tbl in array array[
    'memories', 'assets', 'consent_events', 'transcripts',
    'derivatives', 'followups', 'translations', 'grants'
  ] loop
    pname := format('%s_owner_all', tbl);
    execute format('drop policy if exists %I on public.%I', pname, tbl);
    execute format(
      'create policy %I on public.%I for all to authenticated using (auth.uid() = owner_id) with check (auth.uid() = owner_id)',
      pname, tbl
    );
  end loop;
end $$;

drop policy if exists usage_ledger_owner_read on public.usage_ledger;
create policy usage_ledger_owner_read
  on public.usage_ledger for select
  to authenticated
  using (auth.uid() = owner_id);

-- Lock down internal/backend-managed tables for direct client roles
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

-- Explicitly deny direct writes from anon/authenticated on backend-managed tables
revoke insert, update, delete on public.usage_ledger from anon, authenticated;
revoke insert, update, delete on public.ai_cache from anon, authenticated;
revoke insert, update, delete on public.stt_cache from anon, authenticated;
revoke insert, update, delete on public.tts_cache from anon, authenticated;
revoke insert, update, delete on public.idempotency_keys from anon, authenticated;
revoke insert, update, delete on public.deletion_jobs from anon, authenticated;
revoke insert, update, delete on public.audit_events from anon, authenticated;
revoke insert, update, delete on public.search_index from anon, authenticated;

-- Explicit owner-scoped backend RLS policies for bolpotli_app (fails closed if app.owner_id missing/invalid)
do $$
declare
  tbl text;
begin
  foreach tbl in array array[
    'memories', 'assets', 'consent_events', 'transcripts', 'derivatives',
    'followups', 'translations', 'grants', 'ai_cache', 'stt_cache',
    'tts_cache', 'idempotency_keys', 'search_index', 'deletion_jobs'
  ] loop
    execute format('drop policy if exists %I_backend_app_owner on public.%I', tbl, tbl);
    execute format(
      'create policy %I_backend_app_owner on public.%I for all to bolpotli_app using (owner_id = public.bolpotli_current_owner_uuid()) with check (owner_id = public.bolpotli_current_owner_uuid())',
      tbl, tbl
    );
  end loop;
end $$;

-- usage_ledger: bolpotli_app can read its own user's rows; writes go through SECURITY DEFINER functions below
drop policy if exists usage_ledger_backend_app_read on public.usage_ledger;
create policy usage_ledger_backend_app_read
  on public.usage_ledger for select
  to bolpotli_app
  using (owner_id = public.bolpotli_current_owner_uuid());

-- audit_events: bolpotli_app can append and read only the current owner's audit entries
drop policy if exists audit_events_backend_app_select on public.audit_events;
create policy audit_events_backend_app_select
  on public.audit_events for select
  to bolpotli_app
  using (actor_id = public.bolpotli_current_owner_uuid()::text);

drop policy if exists audit_events_backend_app_insert on public.audit_events;
create policy audit_events_backend_app_insert
  on public.audit_events for insert
  to bolpotli_app
  with check (actor_id = public.bolpotli_current_owner_uuid()::text);

-- ---------------------------------------------------------------------------
-- 7. Narrowly scoped SECURITY DEFINER accounting functions (global + per-user budgets)
-- ---------------------------------------------------------------------------

create or replace function public.bolpotli_global_daily_spend(p_day_start_ms bigint)
returns double precision
language sql
stable
security definer
set search_path = pg_catalog, pg_temp
as $$
  select coalesce(sum(estimated_inr), 0.0)::double precision
  from public.usage_ledger
  where created_at >= p_day_start_ms
    and status in ('ok', 'reserved', 'uncertain');
$$;

create or replace function public.bolpotli_reserve_budget(
  p_id text,
  p_owner_id uuid,
  p_memory_id text,
  p_operation text,
  p_product text,
  p_estimated_inr double precision,
  p_global_cap_inr double precision,
  p_user_cap_inr double precision,
  p_day_start_ms bigint,
  p_created_at_ms bigint
)
returns text
language plpgsql
security definer
set search_path = pg_catalog, pg_temp
as $$
declare
  v_ctx_owner uuid;
  v_global double precision;
  v_user double precision;
begin
  v_ctx_owner := public.bolpotli_current_owner_uuid();
  if v_ctx_owner is null then
    raise exception 'owner_context_required';
  end if;
  if p_owner_id is null or p_owner_id <> v_ctx_owner then
    raise exception 'owner_mismatch';
  end if;
  if p_estimated_inr is null or p_estimated_inr < 0 or p_estimated_inr in ('NaN'::double precision, 'Infinity'::double precision, '-Infinity'::double precision) then
    raise exception 'invalid_estimated_inr';
  end if;
  if p_global_cap_inr is null or p_global_cap_inr < 0 or p_user_cap_inr is null or p_user_cap_inr < 0 then
    raise exception 'invalid_budget_cap';
  end if;

  -- Serialize budget checks per UTC day inside PostgreSQL
  perform pg_catalog.pg_advisory_xact_lock(pg_catalog.hashtext('bolpotli_budget_' || p_day_start_ms::text));

  select coalesce(sum(estimated_inr), 0.0) into v_global
  from public.usage_ledger
  where created_at >= p_day_start_ms
    and status in ('ok', 'reserved', 'uncertain');

  if p_global_cap_inr > 0 and (v_global + p_estimated_inr) > p_global_cap_inr then
    raise exception 'budget_exceeded';
  end if;

  select coalesce(sum(estimated_inr), 0.0) into v_user
  from public.usage_ledger
  where owner_id = v_ctx_owner
    and created_at >= p_day_start_ms
    and status in ('ok', 'reserved', 'uncertain');

  if p_user_cap_inr > 0 and (v_user + p_estimated_inr) > p_user_cap_inr then
    raise exception 'user_quota_exceeded';
  end if;

  insert into public.usage_ledger (
    id, owner_id, memory_id, operation, product, status, latency_ms, estimated_inr, created_at
  ) values (
    p_id, v_ctx_owner, p_memory_id, p_operation, p_product, 'reserved', 0, p_estimated_inr, p_created_at_ms
  );
  return p_id;
end;
$$;

create or replace function public.bolpotli_settle_budget(
  p_id text,
  p_owner_id uuid,
  p_status text,
  p_latency_ms integer,
  p_final_inr double precision default null
)
returns boolean
language plpgsql
security definer
set search_path = pg_catalog, pg_temp
as $$
declare
  v_ctx_owner uuid;
  v_rows integer;
begin
  v_ctx_owner := public.bolpotli_current_owner_uuid();
  if v_ctx_owner is null then
    raise exception 'owner_context_required';
  end if;
  if p_owner_id is null or p_owner_id <> v_ctx_owner then
    raise exception 'owner_mismatch';
  end if;
  if p_status not in ('ok', 'uncertain', 'fallback_offline', 'fallback_after_http_200', 'error_unexpected')
     and p_status !~ '^error_[45][0-9]{2}$' then
    raise exception 'invalid_settlement_status';
  end if;
  if p_final_inr is not null and (p_final_inr < 0 or p_final_inr in ('NaN'::double precision, 'Infinity'::double precision, '-Infinity'::double precision)) then
    raise exception 'invalid_final_inr';
  end if;

  -- Prevent repeated settlement of finalized records (must still be 'reserved')
  if p_final_inr is null then
    update public.usage_ledger
    set status = p_status, latency_ms = greatest(0, p_latency_ms)
    where id = p_id and owner_id = v_ctx_owner and status = 'reserved';
  else
    update public.usage_ledger
    set status = p_status, latency_ms = greatest(0, p_latency_ms), estimated_inr = p_final_inr
    where id = p_id and owner_id = v_ctx_owner and status = 'reserved';
  end if;
  get diagnostics v_rows = row_count;
  return v_rows > 0;
end;
$$;

revoke all on function public.bolpotli_global_daily_spend(bigint) from public, anon, authenticated;
revoke all on function public.bolpotli_reserve_budget(text, uuid, text, text, text, double precision, double precision, double precision, bigint, bigint) from public, anon, authenticated;
revoke all on function public.bolpotli_settle_budget(text, uuid, text, integer, double precision) from public, anon, authenticated;
grant execute on function public.bolpotli_global_daily_spend(bigint) to bolpotli_app;
grant execute on function public.bolpotli_reserve_budget(text, uuid, text, text, text, double precision, double precision, double precision, bigint, bigint) to bolpotli_app;
grant execute on function public.bolpotli_settle_budget(text, uuid, text, integer, double precision) to bolpotli_app;

-- ---------------------------------------------------------------------------
-- 8. Atomic deletion worker functions (FOR UPDATE SKIP LOCKED + lease + quarantine)
-- ---------------------------------------------------------------------------

drop function if exists public.bolpotli_claim_due_deletion_jobs(bigint, integer);
create or replace function public.bolpotli_claim_due_deletion_jobs(
  p_now_ms bigint,
  p_limit integer default 25,
  p_lease_ms bigint default 60000
)
returns table (
  id text,
  owner_id_snapshot text,
  bucket text,
  object_key text,
  attempts integer,
  max_attempts integer,
  claim_token text,
  lease_expires_at bigint
)
language plpgsql
security definer
set search_path = pg_catalog, pg_temp
as $$
declare
  v_lease_ms bigint;
  v_lim integer;
begin
  v_lease_ms := greatest(5000::bigint, least(coalesce(p_lease_ms, 60000::bigint), 600000::bigint));
  v_lim := greatest(1, least(coalesce(p_limit, 25), 100));

  -- Quarantine invalid jobs (empty snapshot, disallowed bucket, or mismatched owner prefix)
  update public.deletion_jobs dj
  set status = 'quarantined',
      claim_token = null,
      lease_expires_at = 0,
      last_error = 'invalid_owner_snapshot_or_bucket',
      updated_at = p_now_ms
  where dj.status in ('pending', 'processing')
    and (
      dj.owner_id_snapshot is null
      or btrim(dj.owner_id_snapshot) = ''
      or dj.bucket not in ('bolpotli-originals', 'bolpotli-followups', 'bolpotli-imports')
      or split_part(dj.object_key, '/', 1) <> dj.owner_id_snapshot
    );

  -- Atomically claim due pending jobs OR recover expired processing leases
  return query
  with picked as (
    select dj.id
    from public.deletion_jobs dj
    where (
      (dj.status = 'pending' and dj.next_retry_at <= p_now_ms)
      or (dj.status = 'processing' and dj.lease_expires_at <= p_now_ms)
    )
      and dj.owner_id_snapshot is not null
      and btrim(dj.owner_id_snapshot) <> ''
      and dj.bucket in ('bolpotli-originals', 'bolpotli-followups', 'bolpotli-imports')
      and split_part(dj.object_key, '/', 1) = dj.owner_id_snapshot
    order by dj.created_at asc
    limit v_lim
    for update skip locked
  )
  update public.deletion_jobs target
  set status = 'processing',
      claim_token = pg_catalog.md5(target.id || ':' || p_now_ms::text || ':' || pg_catalog.random()::text),
      lease_expires_at = p_now_ms + v_lease_ms,
      updated_at = p_now_ms
  from picked
  where target.id = picked.id
  returning
    target.id,
    target.owner_id_snapshot,
    target.bucket,
    target.object_key,
    target.attempts,
    target.max_attempts,
    target.claim_token,
    target.lease_expires_at;
end;
$$;

drop function if exists public.bolpotli_mark_deletion_job(text, text, integer, bigint, text, bigint);
create or replace function public.bolpotli_mark_deletion_job(
  p_id text,
  p_claim_token text,
  p_status text,
  p_attempts integer,
  p_next_retry_at bigint,
  p_last_error text,
  p_updated_at bigint
)
returns boolean
language plpgsql
security definer
set search_path = pg_catalog, pg_temp
as $$
declare
  v_rows integer;
begin
  if p_claim_token is null or btrim(p_claim_token) = '' then
    raise exception 'claim_token_required';
  end if;
  if p_status not in ('pending', 'completed', 'failed_permanent', 'quarantined') then
    raise exception 'invalid_status';
  end if;
  -- Completion / update is restricted strictly to the matching active claim
  update public.deletion_jobs
  set status = p_status,
      attempts = p_attempts,
      next_retry_at = p_next_retry_at,
      claim_token = null,
      lease_expires_at = 0,
      last_error = left(coalesce(p_last_error, ''), 240),
      updated_at = p_updated_at
  where id = p_id
    and status = 'processing'
    and claim_token = p_claim_token;
  get diagnostics v_rows = row_count;
  return v_rows > 0;
end;
$$;

revoke all on function public.bolpotli_claim_due_deletion_jobs(bigint, integer, bigint) from public, anon, authenticated, bolpotli_app;
revoke all on function public.bolpotli_mark_deletion_job(text, text, text, integer, bigint, text, bigint) from public, anon, authenticated, bolpotli_app;
grant execute on function public.bolpotli_claim_due_deletion_jobs(bigint, integer, bigint) to bolpotli_deletion_worker;
grant execute on function public.bolpotli_mark_deletion_job(text, text, text, integer, bigint, text, bigint) to bolpotli_deletion_worker;

-- ---------------------------------------------------------------------------
-- 9. Storage policy hardening: backend-managed uploads AND deletes only
-- ---------------------------------------------------------------------------
-- Prevents direct client uploads bypassing storage quotas AND direct client deletes
-- leaving orphaned metadata rows in public.assets. Authenticated SELECT playback remains.

drop policy if exists "bolpotli_owner_insert" on storage.objects;
drop policy if exists "bolpotli_owner_delete" on storage.objects;

-- ---------------------------------------------------------------------------
-- 10. Least-privilege table grants (no direct writes on usage_ledger)
-- ---------------------------------------------------------------------------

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

-- usage_ledger writes go exclusively through bolpotli_reserve_budget / bolpotli_settle_budget
grant select on public.usage_ledger to bolpotli_app;
revoke insert, update, delete on public.usage_ledger from bolpotli_app;

grant select, insert on public.audit_events to bolpotli_app;

COMMIT;

-- ---------------------------------------------------------------------------
-- Operator note (run MANUALLY outside Git after applying this migration):
--   ALTER ROLE bolpotli_app WITH LOGIN PASSWORD '<generated-secret-password>';
--   ALTER ROLE bolpotli_deletion_worker WITH LOGIN PASSWORD '<separate-secret-password>';
-- Never commit actual passwords into migrations or .env templates.
-- ---------------------------------------------------------------------------
