begin;

create schema if not exists taka_migration;
revoke all on schema taka_migration from public, anon, authenticated;

-- Also allow a new production installation to serve an empty history page before import.
create table if not exists taka_migration.snapshots (
  snapshot_id text primary key check (snapshot_id ~ '^[0-9a-f]{64}$'),
  archive_rows integer not null check (archive_rows > 0),
  opening_products integer not null check (opening_products >= 0),
  loaded_at timestamptz not null default now()
);
create table if not exists taka_migration.source_rows (
  snapshot_id text not null references taka_migration.snapshots(snapshot_id),
  sheet_name text not null check (length(sheet_name) between 1 and 100),
  row_number integer not null check (row_number >= 2),
  cells jsonb not null check (jsonb_typeof(cells) = 'object'
    and not (cells ?| array['登录密码','员工密码','密码','口令','password','login password','passcode'])),
  primary key (snapshot_id, sheet_name, row_number)
);
create table if not exists taka_migration.archive_readers (
  user_id uuid primary key references public.taka_pos_staff(user_id) on delete cascade
);
alter table taka_migration.snapshots enable row level security;
alter table taka_migration.source_rows enable row level security;
alter table taka_migration.archive_readers enable row level security;
revoke all on all tables in schema taka_migration from public, anon, authenticated;

create or replace function taka_migration.require_archive_reader()
returns void
language plpgsql stable
set search_path = ''
as $$
begin
  if not exists (
    select 1 from public.taka_pos_staff staff
    join taka_migration.archive_readers reader on reader.user_id = staff.user_id
    where staff.user_id = (select auth.uid()) and staff.enabled and staff.is_admin
      and array['titanium','silk','titanium_new','ceramic']::text[] <@ staff.systems
  ) then
    raise exception using errcode = '42501', message = 'TAKA_ARCHIVE_ACCESS_DENIED';
  end if;
end;
$$;

create or replace function public.taka_pos_legacy_sheets()
returns jsonb
language plpgsql stable security definer
set search_path = ''
as $$
declare
  result jsonb;
begin
  perform taka_migration.require_archive_reader();
  select coalesce(jsonb_agg(to_jsonb(s) order by s.sheet_name), '[]'::jsonb)
  into result from (
    select sheet_name, count(*) as row_count
    from taka_migration.source_rows
    group by sheet_name
  ) s;
  return result;
end;
$$;

create or replace function public.taka_pos_legacy_sheet_rows(p_sheet text, p_search text default '', p_offset integer default 0)
returns jsonb
language plpgsql stable security definer
set search_path = ''
as $$
declare
  result jsonb;
  term text := lower(btrim(p_search));
begin
  perform taka_migration.require_archive_reader();
  if p_sheet is null or length(p_sheet) not between 1 and 100 or term is null or length(term) > 120
    or p_offset is null or p_offset < 0 then
    raise exception using errcode = '22023', message = 'TAKA_ADMIN_INVALID_FILTER';
  end if;
  with matching as (
    select row_number, cells
    from taka_migration.source_rows
    where sheet_name = p_sheet and (term = '' or position(term in lower(cells::text)) > 0)
  ), page as (
    select row_number, cells from matching order by row_number limit 50 offset p_offset
  )
  select jsonb_build_object(
    'count', (select count(*) from matching),
    'rows', (select coalesce(jsonb_agg(to_jsonb(page) order by row_number), '[]'::jsonb) from page)
  ) into result;
  return result;
end;
$$;

revoke all on function taka_migration.require_archive_reader() from public, anon, authenticated;
revoke all on function public.taka_pos_legacy_sheets(), public.taka_pos_legacy_sheet_rows(text,text,integer)
  from public, anon, authenticated;
grant execute on function public.taka_pos_legacy_sheets(), public.taka_pos_legacy_sheet_rows(text,text,integer)
  to authenticated;
notify pgrst, 'reload schema';

commit;
