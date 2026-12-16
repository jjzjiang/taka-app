begin;

-- Allow retries on a new database, and keep the existing trial schema isolated.
do $$
begin
  if to_regclass('public.taka_pos_products') is not null
    and to_regclass('public.taka_pos_production') is null then
    if exists (select 1 from public.taka_pos_products)
      or exists (select 1 from public.taka_pos_staff) then
      raise exception 'TAKA_PRODUCTION_REQUIRES_NEW_DATABASE';
    end if;
  end if;
end;
$$;

create table if not exists public.taka_pos_staff (
  user_id uuid primary key references auth.users(id) on delete restrict,
  display_name text not null check (length(btrim(display_name)) between 1 and 100),
  systems text[] not null check (
    cardinality(systems) > 0 and
    systems <@ array['titanium','silk','titanium_new','ceramic']::text[]
  ),
  enabled boolean not null default true
);

create table if not exists public.taka_pos_products (
  sku text primary key check (length(sku) between 1 and 60),
  system text not null check (system in ('titanium','silk','titanium_new','ceramic')),
  name text not null,
  color text not null,
  list_price_cents integer not null check (list_price_cents between 0 and 9999900),
  unit_cost_cents integer check (unit_cost_cents between 0 and 9999900),
  unit_cost_cny_cents integer check (unit_cost_cny_cents between 0 and 99999000),
  expected_received integer check (expected_received between 0 and 4000000),
  swatch text not null default '#8092a7' check (swatch ~ '^#[0-9a-fA-F]{6}$'),
  cabinet integer not null default 0 check (cabinet between 0 and 1000000),
  display integer not null default 0 check (display between 0 and 1000000),
  storage integer not null default 0 check (storage between 0 and 1000000),
  damaged integer not null default 0 check (damaged between 0 and 1000000),
  sold integer not null default 0 check (sold >= 0),
  sort_order integer not null default 0,
  active boolean not null default true
);

create table if not exists public.taka_pos_orders (
  staff_id uuid not null references public.taka_pos_staff(user_id) on delete restrict,
  request_id uuid not null,
  system text not null check (system in ('titanium','silk','titanium_new','ceramic')),
  sale_date date not null check (isfinite(sale_date)),
  requested_lines jsonb not null,
  lines jsonb not null,
  total_cents bigint not null check (total_cents >= 0),
  cost_cents bigint check (cost_cents >= 0),
  created_at timestamptz not null default now(),
  primary key (staff_id, request_id)
);
create index if not exists taka_pos_orders_staff_date
  on public.taka_pos_orders(staff_id, sale_date desc, created_at desc);

create table if not exists public.taka_pos_shifts (
  staff_id uuid not null references public.taka_pos_staff(user_id) on delete restrict,
  work_date date not null check (isfinite(work_date)),
  shift_start time without time zone not null,
  shift_end time without time zone not null,
  system text not null check (system in ('titanium','silk','titanium_new','ceramic','shared')),
  minutes integer not null check (minutes between 1 and 1439),
  created_at timestamptz not null default now(),
  primary key (staff_id, work_date, shift_start, shift_end, system)
);

alter table public.taka_pos_staff enable row level security;
alter table public.taka_pos_products enable row level security;
alter table public.taka_pos_orders enable row level security;
alter table public.taka_pos_shifts enable row level security;

revoke all on public.taka_pos_staff, public.taka_pos_products,
  public.taka_pos_orders, public.taka_pos_shifts from public, anon, authenticated;

create or replace function public.taka_pos_current_staff()
returns table(display_name text, systems text[])
language sql stable security definer
set search_path = ''
as $$
  select staff.display_name, staff.systems
  from public.taka_pos_staff as staff
  where staff.user_id = (select auth.uid()) and staff.enabled;
$$;

create or replace function public.taka_pos_has_system(p_system text)
returns boolean
language sql stable security definer
set search_path = ''
as $$
  select exists (
    select 1 from public.taka_pos_staff as staff
    where staff.user_id = (select auth.uid()) and staff.enabled
    and (
      p_system = any(staff.systems) or
      (p_system = 'shared' and cardinality(staff.systems) > 1)
    )
  );
$$;

drop policy if exists taka_pos_product_read on public.taka_pos_products;
create policy taka_pos_product_read on public.taka_pos_products
  for select to authenticated using (active and public.taka_pos_has_system(system));

drop policy if exists taka_pos_order_read on public.taka_pos_orders;
create policy taka_pos_order_read on public.taka_pos_orders
  for select to authenticated
  using (staff_id = (select auth.uid()) and public.taka_pos_has_system(system));

drop policy if exists taka_pos_shift_read on public.taka_pos_shifts;
create policy taka_pos_shift_read on public.taka_pos_shifts
  for select to authenticated
  using (staff_id = (select auth.uid()) and public.taka_pos_has_system(system));

grant select (sku, system, name, color, list_price_cents, swatch, cabinet, display, storage, sort_order)
  on public.taka_pos_products to authenticated;
grant select (request_id, system, sale_date, lines, total_cents, created_at)
  on public.taka_pos_orders to authenticated;
grant select (work_date, shift_start, shift_end, system, minutes, created_at)
  on public.taka_pos_shifts to authenticated;

create or replace function public.taka_pos_checkout(
  p_request_id uuid, p_system text, p_sale_date date, p_lines jsonb
)
returns table(request_id uuid, total_cents bigint)
language plpgsql security definer
set search_path = ''
as $$
declare
  caller uuid := auth.uid();
  previous_order public.taka_pos_orders%rowtype;
  product public.taka_pos_products%rowtype;
  item record;
  remaining integer;
  take_cabinet integer;
  take_display integer;
  receipt_lines jsonb;
  amount bigint;
  cost bigint;
begin
  if caller is null or p_system is null or p_system = 'shared'
    or not public.taka_pos_has_system(p_system) then
    raise exception using errcode = '42501', message = 'TAKA_ACCESS_DENIED';
  end if;

  if p_request_id is null or p_sale_date is null or not isfinite(p_sale_date)
    or jsonb_typeof(p_lines) is distinct from 'array' then
    raise exception using errcode = '22023', message = 'TAKA_INVALID_ORDER';
  end if;
  if jsonb_array_length(p_lines) not between 1 and 100 or exists (
    select 1 from jsonb_to_recordset(p_lines) as line(sku text, quantity integer, unit_cents integer)
    where sku is null or length(sku) not between 1 and 60
      or quantity is null or quantity not between 1 and 10000
      or unit_cents is null or unit_cents not between 0 and 9999900
  ) then
    raise exception using errcode = '22023', message = 'TAKA_INVALID_ORDER';
  end if;

  -- Lock each request per cashier before checking retries. Product locks below are ordered by SKU.
  perform pg_advisory_xact_lock(hashtextextended(caller::text || '/' || p_request_id::text, 0));
  select existing.* into previous_order from public.taka_pos_orders as existing
    where existing.staff_id = caller and existing.request_id = p_request_id;
  if found then
    if previous_order.system <> p_system or previous_order.sale_date <> p_sale_date
      or previous_order.requested_lines <> p_lines then
      raise exception using errcode = '22023', message = 'TAKA_REQUEST_MISMATCH';
    end if;
    return query select previous_order.request_id, previous_order.total_cents;
    return;
  end if;

  for item in
    select line.sku, sum(line.quantity)::integer as quantity
    from jsonb_to_recordset(p_lines) as line(sku text, quantity integer)
    group by line.sku order by line.sku collate "C"
  loop
    select p.* into product
    from public.taka_pos_products as p
    where p.sku = item.sku and p.system = p_system and p.active
    for update;
    if not found or product.cabinet + product.display + product.storage < item.quantity then
      raise exception using errcode = 'P0001', message = 'TAKA_INSUFFICIENT_STOCK';
    end if;

    take_cabinet := least(product.cabinet, item.quantity);
    remaining := item.quantity - take_cabinet;
    take_display := least(product.display, remaining);
    remaining := remaining - take_display;
    update public.taka_pos_products as p
      set cabinet = p.cabinet - take_cabinet, display = p.display - take_display,
          storage = p.storage - remaining, sold = p.sold + item.quantity
      where p.sku = item.sku;
  end loop;

  select jsonb_agg(jsonb_build_object(
           'sku', p.sku, 'name', p.name, 'color', p.color,
           'quantity', (line.value->>'quantity')::integer,
           'unit_cents', (line.value->>'unit_cents')::integer
         ) order by line.position),
         sum((line.value->>'quantity')::bigint * (line.value->>'unit_cents')::bigint),
         case when count(p.unit_cost_cents) = count(*)
              then sum((line.value->>'quantity')::bigint * p.unit_cost_cents) end
  into receipt_lines, amount, cost
  from jsonb_array_elements(p_lines) with ordinality as line(value, position)
  join public.taka_pos_products as p on p.sku = line.value->>'sku';

  insert into public.taka_pos_orders (
    staff_id, request_id, system, sale_date, requested_lines, lines, total_cents, cost_cents
  ) values (caller, p_request_id, p_system, p_sale_date, p_lines, receipt_lines, amount, cost);
  return query select p_request_id, amount;
end;
$$;

create or replace function public.taka_pos_record_shift(
  p_work_date date, p_shift_start time, p_shift_end time, p_system text
)
returns table(minutes integer)
language plpgsql security definer
set search_path = ''
as $$
declare
  caller uuid := auth.uid();
  duration integer;
begin
  if caller is null or not public.taka_pos_has_system(p_system) then
    raise exception using errcode = '42501', message = 'TAKA_ACCESS_DENIED';
  end if;
  if p_work_date is null or not isfinite(p_work_date)
    or p_shift_start is null or p_shift_end is null or p_shift_start = p_shift_end
    or p_shift_start >= '24:00'::time or p_shift_end >= '24:00'::time
    or extract(second from p_shift_start) <> 0 or extract(second from p_shift_end) <> 0 then
    raise exception using errcode = '22023', message = 'TAKA_INVALID_SHIFT';
  end if;
  duration := ((extract(epoch from (p_shift_end - p_shift_start)) / 60)::integer + 1440) % 1440;
  insert into public.taka_pos_shifts(staff_id, work_date, shift_start, shift_end, system, minutes)
  values (caller, p_work_date, p_shift_start, p_shift_end, p_system, duration)
  on conflict do nothing;
  return query select duration;
end;
$$;

revoke all on function public.taka_pos_current_staff(), public.taka_pos_has_system(text),
  public.taka_pos_checkout(uuid, text, date, jsonb),
  public.taka_pos_record_shift(date, time, time, text) from public, anon, authenticated;
grant execute on function public.taka_pos_current_staff(), public.taka_pos_has_system(text),
  public.taka_pos_checkout(uuid, text, date, jsonb),
  public.taka_pos_record_shift(date, time, time, text) to authenticated;

notify pgrst, 'reload schema';
commit;
