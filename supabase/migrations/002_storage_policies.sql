-- BolPotli private Supabase Storage buckets & owner-scoped RLS policies
-- NEVER set public = true for personal recordings.

insert into storage.buckets (id, name, public, file_size_limit, allowed_mime_types)
values
  ('bolpotli-originals', 'bolpotli-originals', false, 6291456, array['audio/webm','audio/mp4','audio/x-m4a','audio/mpeg','audio/wav','audio/x-wav','audio/ogg','audio/aac']),
  ('bolpotli-followups', 'bolpotli-followups', false, 6291456, array['audio/webm','audio/mp4','audio/x-m4a','audio/mpeg','audio/wav','audio/x-wav','audio/ogg','audio/aac']),
  ('bolpotli-imports',   'bolpotli-imports',   false, 6291456, array['audio/webm','audio/mp4','audio/x-m4a','audio/mpeg','audio/wav','audio/x-wav','audio/ogg','audio/aac'])
on conflict (id) do update set
  public = false,
  file_size_limit = excluded.file_size_limit,
  allowed_mime_types = excluded.allowed_mime_types;

-- Owner-scoped path convention: <owner_id>/<random_object_id>.<ext>
drop policy if exists "bolpotli_owner_select" on storage.objects;
create policy "bolpotli_owner_select"
  on storage.objects for select
  to authenticated
  using (
    bucket_id in ('bolpotli-originals','bolpotli-followups','bolpotli-imports')
    and (storage.foldername(name))[1] = auth.uid()::text
  );

drop policy if exists "bolpotli_owner_insert" on storage.objects;
create policy "bolpotli_owner_insert"
  on storage.objects for insert
  to authenticated
  with check (
    bucket_id in ('bolpotli-originals','bolpotli-followups','bolpotli-imports')
    and (storage.foldername(name))[1] = auth.uid()::text
  );

drop policy if exists "bolpotli_owner_delete" on storage.objects;
create policy "bolpotli_owner_delete"
  on storage.objects for delete
  to authenticated
  using (
    bucket_id in ('bolpotli-originals','bolpotli-followups','bolpotli-imports')
    and (storage.foldername(name))[1] = auth.uid()::text
  );
