create table public.qc_articles (
  id uuid primary key default gen_random_uuid(),
  article_number text not null check (
    article_number = btrim(article_number) and char_length(article_number) between 1 and 100
  ),
  created_by uuid default auth.uid() references auth.users(id) on delete set null,
  created_at timestamptz not null default now()
);

create unique index qc_articles_article_number_key on public.qc_articles (lower(article_number));

create table public.qc_batches (
  id uuid primary key default gen_random_uuid(),
  device_id uuid not null references public.devices(id) on delete restrict,
  article_id uuid not null references public.qc_articles(id) on delete restrict,
  client_batch_id uuid not null,
  batch_number text not null check (
    char_length(batch_number) between 1 and 100 and batch_number !~ '[^A-Za-z0-9]'
  ),
  stored_at timestamptz not null default now(),
  constraint qc_batches_device_client_batch_key unique (device_id, client_batch_id)
);

create index qc_batches_article_idx on public.qc_batches (article_id);

create table public.qc_measurements (
  id uuid primary key default gen_random_uuid(),
  batch_id uuid not null references public.qc_batches(id) on delete cascade,
  reading_number integer not null check (reading_number > 0),
  width_mm numeric(12, 2) not null check (width_mm > 0 and width_mm < 10000000000),
  measured_at timestamptz not null check (isfinite(measured_at)),
  source text not null check (source in ('automatic', 'manual')),
  unique (batch_id, reading_number)
);

create index qc_measurements_time_idx on public.qc_measurements (measured_at desc, id desc);

alter table public.qc_articles enable row level security;
alter table public.qc_batches enable row level security;
alter table public.qc_measurements enable row level security;

revoke all on public.qc_articles, public.qc_batches, public.qc_measurements from anon, authenticated;
grant select, insert on public.qc_articles to authenticated;
grant select on public.qc_batches, public.qc_measurements to authenticated;
grant select on public.qc_articles to service_role;
grant select, insert on public.qc_batches, public.qc_measurements to service_role;

create policy "web users can read QC articles"
on public.qc_articles for select to authenticated using (true);

create policy "web users can add QC articles"
on public.qc_articles for insert to authenticated with check (created_by = (select auth.uid()));

create policy "web users can read QC batches"
on public.qc_batches for select to authenticated using (true);

create policy "web users can read QC measurements"
on public.qc_measurements for select to authenticated using (true);

create function public.store_qc_batch(
  p_device_id uuid,
  p_client_batch_id uuid,
  p_article_id uuid,
  p_batch_number text,
  p_measurements jsonb
)
returns table (batch_id uuid, rows_stored integer, replayed boolean)
language plpgsql
set search_path = ''
as $$
declare
  saved_batch public.qc_batches%rowtype;
  reading_count integer;
  matching_count integer;
begin
  if jsonb_typeof(p_measurements) is distinct from 'array' then
    raise exception using errcode = '22023', message = 'QC measurements must be an array.';
  end if;

  reading_count := jsonb_array_length(p_measurements);
  if reading_count = 0 then
    raise exception using errcode = '22023', message = 'A QC batch must contain a measurement.';
  end if;

  insert into public.qc_batches (device_id, article_id, client_batch_id, batch_number)
  values (p_device_id, p_article_id, p_client_batch_id, p_batch_number)
  on conflict on constraint qc_batches_device_client_batch_key do nothing
  returning * into saved_batch;

  if found then
    insert into public.qc_measurements (batch_id, reading_number, width_mm, measured_at, source)
    select saved_batch.id, incoming.position, (incoming.reading ->> 'width_mm')::numeric,
      (incoming.reading ->> 'measured_at_utc')::timestamptz, incoming.reading ->> 'source'
    from jsonb_array_elements(p_measurements) with ordinality as incoming(reading, position);

    return query select saved_batch.id, reading_count, false;
    return;
  end if;

  select existing.* into strict saved_batch
  from public.qc_batches as existing
  where existing.device_id = p_device_id and existing.client_batch_id = p_client_batch_id;

  select count(*), count(*) filter (where
    stored.width_mm = (incoming.reading ->> 'width_mm')::numeric
    and stored.measured_at = (incoming.reading ->> 'measured_at_utc')::timestamptz
    and stored.source = incoming.reading ->> 'source'
  ) into rows_stored, matching_count
  from public.qc_measurements as stored
  left join jsonb_array_elements(p_measurements) with ordinality as incoming(reading, position)
    on stored.reading_number = incoming.position
  where stored.batch_id = saved_batch.id;

  if saved_batch.article_id is distinct from p_article_id
    or saved_batch.batch_number is distinct from p_batch_number
    or rows_stored <> reading_count or matching_count <> reading_count then
    raise exception using errcode = '23505', message = 'The QC batch ID already belongs to different data.';
  end if;

  return query select saved_batch.id, reading_count, true;
end;
$$;

revoke all on function public.store_qc_batch(uuid, uuid, uuid, text, jsonb) from public, anon, authenticated;
grant execute on function public.store_qc_batch(uuid, uuid, uuid, text, jsonb) to service_role;
