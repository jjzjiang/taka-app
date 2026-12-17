begin;

create schema if not exists taka_accounts;
revoke all on schema taka_accounts from public, anon, authenticated;

create table if not exists taka_accounts.logins (
  username text primary key check (username ~ '^[a-z0-9][a-z0-9_-]{1,31}$'),
  user_id uuid not null unique references public.taka_pos_staff(user_id) on delete cascade
);
alter table taka_accounts.logins enable row level security;
revoke all on taka_accounts.logins from public, anon, authenticated;

create or replace function public.taka_pos_login_names()
returns table(username text)
language sql stable security definer
set search_path = ''
as $$
  select l.username from taka_accounts.logins l
  join public.taka_pos_staff s using (user_id)
  where s.enabled
  order by l.username;
$$;

create or replace function public.taka_pos_admin_login_names(p_system text)
returns table(user_id uuid, username text)
language plpgsql stable security definer
set search_path = ''
as $$
declare
  actor public.taka_pos_staff;
begin
  actor := public.taka_pos_require_admin(p_system);
  return query
    select l.user_id, l.username from taka_accounts.logins l
    join public.taka_pos_staff s on s.user_id = l.user_id
    where s.systems <@ actor.systems
    order by l.username;
end;
$$;

create or replace function taka_accounts.register_staff_login()
returns trigger
language plpgsql security definer
set search_path = ''
as $$
declare
  input jsonb := new.raw_app_meta_data->'taka_staff_create';
  actor public.taka_pos_staff;
  login_name text;
  label text;
  scopes text[];
begin
  if input is null then
    return new;
  end if;
  if jsonb_typeof(input) is distinct from 'object'
    or jsonb_typeof(input->'systems') is distinct from 'array'
    or jsonb_typeof(input->'username') is distinct from 'string'
    or jsonb_typeof(input->'display_name') is distinct from 'string' then
    raise exception using errcode = '22023', message = 'TAKA_STAFF_ACCOUNT_INVALID';
  end if;
  login_name := input->>'username';
  label := btrim(input->>'display_name');
  select array_agg(s order by s)
  into scopes from jsonb_array_elements_text(input->'systems') s;
  if login_name !~ '^[a-z0-9][a-z0-9_-]{1,31}$'
    or new.email is distinct from login_name || '@taka-retail-pos.streamlit.app'
    or length(label) not between 1 and 100
    or coalesce(cardinality(scopes), 0) not between 1 and 4
    or array_position(scopes, null) is not null
    or cardinality(scopes) <> (select count(distinct s) from unnest(scopes) s) then
    raise exception using errcode = '22023', message = 'TAKA_STAFF_ACCOUNT_INVALID';
  end if;

  select * into actor from public.taka_pos_staff
    where user_id = (input->>'created_by')::uuid and is_admin and enabled
    for share;
  if not found or not (scopes <@ actor.systems) then
    raise exception using errcode = '42501', message = 'TAKA_ADMIN_ACCESS_DENIED';
  end if;

  insert into public.taka_pos_staff(user_id, display_name, systems, enabled, is_admin)
    values (new.id, label, scopes, true, false);
  insert into taka_accounts.logins(username, user_id) values (login_name, new.id);
  return new;
end;
$$;

-- Only the Auth service can set app_metadata. User-editable metadata does not provision a staff profile.
create or replace trigger taka_register_staff_login
after insert on auth.users
for each row execute function taka_accounts.register_staff_login();

revoke all on function taka_accounts.register_staff_login() from public, anon, authenticated;
revoke all on function public.taka_pos_login_names(), public.taka_pos_admin_login_names(text) from public, anon, authenticated;
grant execute on function public.taka_pos_login_names() to anon, authenticated;
grant execute on function public.taka_pos_admin_login_names(text) to authenticated;
notify pgrst, 'reload schema';

commit;
