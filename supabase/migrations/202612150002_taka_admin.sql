begin;

alter table public.taka_pos_staff
  add column if not exists is_admin boolean not null default false;

create index if not exists taka_pos_admin_order_date
  on public.taka_pos_orders(system, sale_date desc, created_at desc, request_id);
create index if not exists taka_pos_admin_shift_date
  on public.taka_pos_shifts(system, work_date desc, created_at desc);

create table if not exists public.taka_pos_inventory_edits (
  id uuid primary key default gen_random_uuid(),
  changed_by uuid not null references public.taka_pos_staff(user_id),
  sku text not null references public.taka_pos_products(sku),
  system text not null,
  old_values jsonb,
  new_values jsonb not null,
  created_at timestamptz not null default now()
);
alter table public.taka_pos_inventory_edits enable row level security;
revoke all on public.taka_pos_inventory_edits from public, anon, authenticated;

create or replace function public.taka_pos_admin_profile()
returns boolean
language sql stable security definer
set search_path = ''
as $$
  select exists (
    select 1 from public.taka_pos_staff
    where user_id = (select auth.uid()) and enabled and is_admin
  );
$$;

-- Internal guard. Only the functions below can invoke it through their owned role.
create or replace function public.taka_pos_require_admin(p_system text)
returns public.taka_pos_staff
language plpgsql stable security definer
set search_path = ''
as $$
declare
  admin public.taka_pos_staff%rowtype;
begin
  select * into admin from public.taka_pos_staff
    where user_id = auth.uid() and enabled and is_admin;
  if not found or p_system is null or not (p_system = any(admin.systems)) then
    raise exception using errcode = '42501', message = 'TAKA_ADMIN_ACCESS_DENIED';
  end if;
  return admin;
end;
$$;

create or replace function public.taka_pos_admin_inventory(p_system text)
returns setof public.taka_pos_products
language plpgsql stable security definer
set search_path = ''
as $$
begin
  perform public.taka_pos_require_admin(p_system);
  return query select p.* from public.taka_pos_products p
    where p.system = p_system order by p.sort_order, p.sku;
end;
$$;

create or replace function public.taka_pos_admin_sales(
  p_system text, p_start date, p_end date, p_offset integer default 0
)
returns jsonb
language plpgsql stable security definer
set search_path = ''
as $$
declare
  total_orders bigint;
  total_amount numeric;
  page jsonb;
begin
  perform public.taka_pos_require_admin(p_system);
  if p_start is null or p_end is null or p_end < p_start
    or not isfinite(p_start) or not isfinite(p_end) or p_end - p_start > 366
    or p_offset is null or p_offset < 0 then
    raise exception using errcode = '22023', message = 'TAKA_ADMIN_INVALID_FILTER';
  end if;
  select count(*), coalesce(sum(o.total_cents), 0) into total_orders, total_amount
  from public.taka_pos_orders o where o.system = p_system and o.sale_date between p_start and p_end;

  select coalesce(jsonb_agg(to_jsonb(s) order by s.sale_date desc, s.created_at desc, s.request_id), '[]'::jsonb)
  into page from (
    select o.request_id, o.sale_date, o.created_at, o.lines, o.total_cents, staff.display_name
    from public.taka_pos_orders o
    join public.taka_pos_staff staff on staff.user_id = o.staff_id
    where o.system = p_system and o.sale_date between p_start and p_end
    order by o.sale_date desc, o.created_at desc, o.request_id
    limit 50 offset p_offset
  ) s;
  return jsonb_build_object('count', total_orders, 'total_cents', total_amount, 'rows', page);
end;
$$;

create or replace function public.taka_pos_admin_attendance(
  p_system text, p_start date, p_end date, p_include_shared boolean default false, p_offset integer default 0
)
returns jsonb
language plpgsql stable security definer
set search_path = ''
as $$
declare
  admin public.taka_pos_staff%rowtype;
  total_shifts bigint;
  total_minutes bigint;
  page jsonb;
begin
  admin := public.taka_pos_require_admin(p_system);
  if p_start is null or p_end is null or p_end < p_start
    or not isfinite(p_start) or not isfinite(p_end) or p_end - p_start > 366
    or p_offset is null or p_offset < 0 then
    raise exception using errcode = '22023', message = 'TAKA_ADMIN_INVALID_FILTER';
  end if;

  select count(*), coalesce(sum(s.minutes), 0) into total_shifts, total_minutes
  from public.taka_pos_shifts s
  join public.taka_pos_staff staff on staff.user_id = s.staff_id
  where s.work_date between p_start and p_end
    and (s.system = p_system or (p_include_shared and s.system = 'shared'
      and p_system = any(staff.systems) and staff.systems <@ admin.systems));

  select coalesce(jsonb_agg(to_jsonb(s) order by s.work_date desc, s.created_at desc, s.staff_id, s.shift_start), '[]'::jsonb)
  into page from (
    select sh.staff_id, staff.display_name, sh.work_date, sh.shift_start,
      sh.shift_end, sh.system, sh.minutes, sh.created_at
    from public.taka_pos_shifts sh
    join public.taka_pos_staff staff on staff.user_id = sh.staff_id
    where sh.work_date between p_start and p_end
      and (sh.system = p_system or (p_include_shared and sh.system = 'shared'
        and p_system = any(staff.systems) and staff.systems <@ admin.systems))
    order by sh.work_date desc, sh.created_at desc, sh.staff_id, sh.shift_start
    limit 50 offset p_offset
  ) s;
  return jsonb_build_object('count', total_shifts, 'minutes', total_minutes, 'rows', page);
end;
$$;

create or replace function public.taka_pos_admin_save_product(
  p_system text, p_sku text, p_expected jsonb, p_values jsonb
)
returns void
language plpgsql security definer
set search_path = ''
as $$
declare
  admin public.taka_pos_staff%rowtype;
  old_row public.taka_pos_products%rowtype;
  saved_row public.taka_pos_products%rowtype;
  fields record;
begin
  admin := public.taka_pos_require_admin(p_system);
  if p_sku is null or length(btrim(p_sku)) not between 1 and 60
    or jsonb_typeof(p_values) is distinct from 'object' then
    raise exception using errcode = '22023', message = 'TAKA_ADMIN_INVALID_PRODUCT';
  end if;
  select * into fields from jsonb_to_record(p_values) as v(
    name text, color text, list_price_cents integer, unit_cost_cents integer, unit_cost_cny_cents integer, expected_received integer,
    cabinet integer, display integer, storage integer, damaged integer, active boolean
  );
  if fields.name is null or length(btrim(fields.name)) not between 1 and 300
    or fields.color is null or length(fields.color) > 100
    or fields.list_price_cents is null or fields.list_price_cents not between 0 and 9999900
    or fields.unit_cost_cents not between 0 and 9999900
    or fields.unit_cost_cny_cents not between 0 and 99999000
    or fields.expected_received not between 0 and 4000000
    or fields.damaged not between 0 and 1000000
    or fields.cabinet is null or fields.cabinet not between 0 and 1000000
    or fields.display is null or fields.display not between 0 and 1000000
    or fields.storage is null or fields.storage not between 0 and 1000000
    or fields.active is null then
    raise exception using errcode = '22023', message = 'TAKA_ADMIN_INVALID_PRODUCT';
  end if;

  select * into old_row from public.taka_pos_products
    where sku = p_sku and system = p_system for update;
  if found then
    if to_jsonb(old_row) is distinct from p_expected then
      raise exception using errcode = '40001', message = 'TAKA_ADMIN_STOCK_CHANGED';
    end if;
    update public.taka_pos_products set
      name = btrim(fields.name), color = btrim(fields.color), list_price_cents = fields.list_price_cents,
      unit_cost_cents = case when p_values ? 'unit_cost_cents' then fields.unit_cost_cents else old_row.unit_cost_cents end,
      unit_cost_cny_cents = case when p_values ? 'unit_cost_cny_cents' then fields.unit_cost_cny_cents else old_row.unit_cost_cny_cents end,
      expected_received = case when p_values ? 'expected_received' then fields.expected_received else old_row.expected_received end,
      cabinet = fields.cabinet, display = fields.display, storage = fields.storage,
      damaged = coalesce(fields.damaged, old_row.damaged), active = fields.active
      where sku = p_sku and system = p_system returning * into saved_row;
  elsif p_expected is null then
    insert into public.taka_pos_products (sku, system, name, color, list_price_cents, unit_cost_cents,
      unit_cost_cny_cents, expected_received, cabinet, display, storage, damaged, active)
      values (btrim(p_sku), p_system, btrim(fields.name), btrim(fields.color), fields.list_price_cents,
        fields.unit_cost_cents, fields.unit_cost_cny_cents, fields.expected_received, fields.cabinet, fields.display, fields.storage,
        coalesce(fields.damaged, 0), fields.active)
      on conflict (sku) do nothing returning * into saved_row;
    if not found then
      raise exception using errcode = '23505', message = 'TAKA_ADMIN_SKU_EXISTS';
    end if;
  else
    raise exception using errcode = '40001', message = 'TAKA_ADMIN_STOCK_CHANGED';
  end if;
  insert into public.taka_pos_inventory_edits (changed_by, sku, system, old_values, new_values)
    values (admin.user_id, saved_row.sku, p_system,
      case when old_row.sku is null then null else to_jsonb(old_row) end, to_jsonb(saved_row));
end;
$$;

create or replace function public.taka_pos_admin_staff(p_system text)
returns table(user_id uuid, display_name text, systems text[], enabled boolean, is_admin boolean)
language plpgsql stable security definer
set search_path = ''
as $$
declare
  admin public.taka_pos_staff%rowtype;
begin
  admin := public.taka_pos_require_admin(p_system);
  return query
    select s.user_id, s.display_name, s.systems, s.enabled, s.is_admin
    from public.taka_pos_staff s
    where s.systems <@ admin.systems
    order by s.display_name, s.user_id;
end;
$$;

create or replace function public.taka_pos_admin_save_staff(
  p_system text, p_user_id uuid, p_expected jsonb,
  p_display_name text, p_systems text[], p_enabled boolean
)
returns void
language plpgsql security definer
set search_path = ''
as $$
declare
  admin public.taka_pos_staff%rowtype;
  old_row public.taka_pos_staff%rowtype;
begin
  admin := public.taka_pos_require_admin(p_system);
  if p_user_id is null or p_display_name is null or length(btrim(p_display_name)) not between 1 and 100
    or p_systems is null or cardinality(p_systems) not between 1 and 4
    or array_position(p_systems, null) is not null
    or cardinality(p_systems) <> (select count(distinct x) from unnest(p_systems) x)
    or p_enabled is null then
    raise exception using errcode = '22023', message = 'TAKA_ADMIN_INVALID_STAFF';
  end if;
  if p_user_id = admin.user_id or not (p_systems <@ admin.systems) then
    raise exception using errcode = '42501', message = 'TAKA_ADMIN_ACCESS_DENIED';
  end if;

  select * into old_row from public.taka_pos_staff where user_id = p_user_id for update;
  if found then
    if old_row.is_admin or not (old_row.systems <@ admin.systems) then
      raise exception using errcode = '42501', message = 'TAKA_ADMIN_ACCESS_DENIED';
    end if;
    if to_jsonb(old_row) is distinct from p_expected then
      raise exception using errcode = '40001', message = 'TAKA_ADMIN_STAFF_CHANGED';
    end if;
    update public.taka_pos_staff set display_name = btrim(p_display_name),
      systems = p_systems, enabled = p_enabled where user_id = p_user_id;
  elsif p_expected is null then
    if not exists (select 1 from auth.users where id = p_user_id and email_confirmed_at is not null) then
      raise exception using errcode = '22023', message = 'TAKA_ADMIN_AUTH_USER_MISSING';
    end if;
    insert into public.taka_pos_staff (user_id, display_name, systems, enabled)
      values (p_user_id, btrim(p_display_name), p_systems, p_enabled)
      on conflict (user_id) do nothing;
    if not found then
      raise exception using errcode = '40001', message = 'TAKA_ADMIN_STAFF_CHANGED';
    end if;
  else
    raise exception using errcode = '40001', message = 'TAKA_ADMIN_STAFF_CHANGED';
  end if;
end;
$$;

revoke all on function public.taka_pos_require_admin(text) from public, anon, authenticated;
revoke all on function public.taka_pos_admin_profile(),
  public.taka_pos_admin_inventory(text),
  public.taka_pos_admin_sales(text,date,date,integer),
  public.taka_pos_admin_attendance(text,date,date,boolean,integer),
  public.taka_pos_admin_save_product(text,text,jsonb,jsonb),
  public.taka_pos_admin_staff(text),
  public.taka_pos_admin_save_staff(text,uuid,jsonb,text,text[],boolean)
from public, anon, authenticated;
grant execute on function public.taka_pos_admin_profile(),
  public.taka_pos_admin_inventory(text),
  public.taka_pos_admin_sales(text,date,date,integer),
  public.taka_pos_admin_attendance(text,date,date,boolean,integer),
  public.taka_pos_admin_save_product(text,text,jsonb,jsonb),
  public.taka_pos_admin_staff(text),
  public.taka_pos_admin_save_staff(text,uuid,jsonb,text,text[],boolean)
to authenticated;

notify pgrst, 'reload schema';
commit;
