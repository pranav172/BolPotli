-- BolPotli PostgreSQL schema for Supabase authenticated private cloud mode
-- Apply via Supabase CLI or SQL Editor when provisioning a project.
-- Does NOT modify any local SQLite data.

create table if not exists public.memories (
  id text primary key,
  owner_id uuid not null references auth.users(id) on delete cascade,
  title text not null default 'Untitled memory',
  speaker_label text not null default 'Unnamed speaker',
  kind text not null default 'plain',
  language text not null default '',
  original_language text not null default '',
  selected_language text not null default '',
  detected_language text not null default '',
  translation_target_language text not null default '',
  is_sample boolean not null default false,
  date_precision text not null default 'undated',
  approx_date text,
  revision integer not null default 1,
  notes text not null default '',
  created_at bigint not null,
  updated_at bigint not null,
  deleted_at bigint
);

create index if not exists idx_memories_owner_updated
  on public.memories (owner_id, updated_at desc);

create table if not exists public.assets (
  id text primary key,
  memory_id text not null references public.memories(id) on delete cascade,
  owner_id uuid not null references auth.users(id) on delete cascade,
  role text not null default 'original',
  bucket text not null default 'bolpotli-originals',
  object_key text not null,
  mime_type text not null,
  byte_size bigint not null,
  duration_ms integer,
  checksum text not null,
  state text not null default 'verified',
  created_at bigint not null
);

create table if not exists public.consent_events (
  id text primary key,
  memory_id text not null references public.memories(id) on delete cascade,
  owner_id uuid not null references auth.users(id) on delete cascade,
  operation text not null,
  granted boolean not null,
  created_at bigint not null,
  revoked_at bigint
);

create table if not exists public.transcripts (
  id text primary key,
  memory_id text not null references public.memories(id) on delete cascade,
  owner_id uuid not null references auth.users(id) on delete cascade,
  asset_id text,
  revision integer not null,
  source text not null default 'manual',
  language text not null default '',
  original_language text not null default '',
  selected_language text not null default '',
  detected_language text not null default '',
  text text not null,
  words_json jsonb not null default '[]'::jsonb,
  phrases_json jsonb not null default '[]'::jsonb,
  created_at bigint not null
);

create table if not exists public.derivatives (
  id text primary key,
  memory_id text not null references public.memories(id) on delete cascade,
  owner_id uuid not null references auth.users(id) on delete cascade,
  kind text not null,
  model text not null,
  source_revision integer not null,
  payload_json jsonb not null default '{}'::jsonb,
  stale boolean not null default false,
  approved boolean not null default false,
  created_at bigint not null
);

create table if not exists public.followups (
  id text primary key,
  memory_id text not null references public.memories(id) on delete cascade,
  owner_id uuid not null references auth.users(id) on delete cascade,
  field_name text not null default '',
  question_text text not null,
  language text not null default 'en-IN',
  status text not null default 'open',
  answer_memory_id text,
  answer_text text,
  created_at bigint not null,
  updated_at bigint not null
);

create table if not exists public.translations (
  id text primary key,
  memory_id text not null references public.memories(id) on delete cascade,
  owner_id uuid not null references auth.users(id) on delete cascade,
  transcript_revision integer not null,
  source_language text not null default 'auto',
  target_language text not null,
  model text not null,
  source_text_hash text not null,
  translation_version integer not null default 1,
  translated_text text not null,
  segments_json jsonb not null default '[]'::jsonb,
  stale boolean not null default false,
  created_at bigint not null
);

create table if not exists public.grants (
  id text primary key,
  memory_id text not null references public.memories(id) on delete cascade,
  owner_id uuid not null references auth.users(id) on delete cascade,
  recipient_label text not null default 'Invited listener',
  role text not null default 'listener',
  token_hash text not null unique,
  expires_at bigint,
  revoked_at bigint,
  created_at bigint not null
);

create table if not exists public.tts_cache (
  cache_key text primary key,
  owner_id uuid not null references auth.users(id) on delete cascade,
  memory_id text references public.memories(id) on delete cascade,
  language_code text not null,
  model text not null,
  speaker text not null,
  text_hash text not null,
  audio_base64 text not null,
  mime_type text not null default 'audio/wav',
  created_at bigint not null
);

create table if not exists public.search_index (
  memory_id text primary key references public.memories(id) on delete cascade,
  owner_id uuid not null references auth.users(id) on delete cascade,
  normalized_text text not null default '',
  updated_at bigint not null
);

create table if not exists public.deletion_jobs (
  id text primary key,
  owner_id uuid not null references auth.users(id) on delete cascade,
  memory_id text,
  bucket text not null default 'bolpotli-originals',
  object_key text not null,
  status text not null default 'pending',
  attempts integer not null default 0,
  last_error text not null default '',
  created_at bigint not null,
  updated_at bigint not null
);

create table if not exists public.usage_ledger (
  id text primary key,
  owner_id uuid references auth.users(id) on delete set null,
  memory_id text,
  operation text not null,
  product text not null,
  status text not null,
  latency_ms integer not null default 0,
  estimated_inr double precision not null default 0.0,
  created_at bigint not null
);

-- Enable Row Level Security (RLS) on every user-owned table
alter table public.memories enable row level security;
alter table public.assets enable row level security;
alter table public.consent_events enable row level security;
alter table public.transcripts enable row level security;
alter table public.derivatives enable row level security;
alter table public.followups enable row level security;
alter table public.translations enable row level security;
alter table public.grants enable row level security;
alter table public.tts_cache enable row level security;
alter table public.search_index enable row level security;
alter table public.deletion_jobs enable row level security;
alter table public.usage_ledger enable row level security;

-- Owner-only policies (auth.uid() must match owner_id)
do $$
declare
  tbl text;
begin
  foreach tbl in array array[
    'memories','assets','consent_events','transcripts','derivatives',
    'followups','translations','grants','tts_cache','search_index','deletion_jobs'
  ] loop
    execute format('drop policy if exists %I_owner_all on public.%I', tbl, tbl);
    execute format(
      'create policy %I_owner_all on public.%I for all using (auth.uid() = owner_id) with check (auth.uid() = owner_id)',
      tbl, tbl
    );
  end loop;
end $$;

drop policy if exists usage_ledger_owner_read on public.usage_ledger;
create policy usage_ledger_owner_read
  on public.usage_ledger for select
  using (auth.uid() = owner_id);
