begin;

create table if not exists public.taka_pos_production (
  ready boolean primary key check (ready)
);
alter table public.taka_pos_production enable row level security;
revoke all on public.taka_pos_production from public, anon, authenticated;

do $$
begin
  if not exists (select 1 from public.taka_pos_production)
    and (exists (select 1 from public.taka_pos_products)
      or exists (select 1 from public.taka_pos_orders)
      or exists (select 1 from public.taka_pos_shifts)
      or exists (select 1 from public.taka_pos_staff)) then
    raise exception 'TAKA_PRODUCTION_REQUIRES_NEW_DATABASE';
  end if;
end;
$$;

create or replace function public.taka_pos_production_ready()
returns boolean
language sql stable security definer
set search_path = ''
as $$
  select exists (select 1 from public.taka_pos_production where ready);
$$;

create table if not exists public.taka_pos_inventory_batches (
  system text not null,
  reference text not null,
  mode text not null check (mode in ('opening', 'receive', 'count', 'transfer')),
  changed_by uuid not null references public.taka_pos_staff(user_id),
  business_date date not null check (isfinite(business_date)),
  note text not null,
  request_rows jsonb not null,
  row_count integer not null check (row_count between 1 and 300),
  created_at timestamptz not null default now(),
  primary key (system, reference)
);
alter table public.taka_pos_inventory_batches enable row level security;
revoke all on public.taka_pos_inventory_batches from public, anon, authenticated;

create or replace function public.taka_pos_admin_inventory_batch(
  p_system text, p_reference text, p_mode text, p_business_date date, p_note text, p_rows jsonb
)
returns integer
language plpgsql security definer
set search_path = ''
as $$
declare
  acting_user public.taka_pos_staff;
  previous public.taka_pos_inventory_batches;
  item record;
  place text;
  old_quantity integer;
  new_quantity integer;
  delta integer;
  balance integer;
  changes integer;
  item_count integer;
  locations text[] := array['cabinet','display','storage','damaged'];
begin
  acting_user := public.taka_pos_require_admin(p_system);
  if p_reference is null or p_reference !~ '^[A-Z0-9][A-Z0-9._/-]{0,59}$'
    or p_mode is null or p_mode not in ('opening', 'receive', 'count', 'transfer')
    or p_business_date is null or not isfinite(p_business_date)
    or p_note is null or length(p_note) > 500
    or jsonb_typeof(p_rows) is distinct from 'array' then
    raise exception using errcode = '22023', message = 'TAKA_INVALID_INVENTORY_BATCH';
  end if;
  item_count := jsonb_array_length(p_rows);
  if item_count not between 1 and 300 or exists (
    select 1 from jsonb_to_recordset(p_rows) as x(sku text, expected jsonb, "values" jsonb, note text)
    where sku is null or sku <> btrim(sku) or length(sku) not between 1 and 60
      or note is null or length(note) > 500
      or jsonb_typeof(x."values") is distinct from 'object'
      or (p_mode = 'opening' and expected is not null)
      or (p_mode <> 'opening' and jsonb_typeof(expected) is distinct from 'object')
  ) or (select count(distinct value->>'sku') from jsonb_array_elements(p_rows)) <> item_count then
    raise exception using errcode = '22023', message = 'TAKA_INVALID_INVENTORY_BATCH';
  end if;

  -- Serialize a delivery reference per category and lock products in checkout's SKU order.
  perform pg_advisory_xact_lock(hashtextextended('inventory/' || p_system || '/' || p_reference, 0));
  select * into previous from public.taka_pos_inventory_batches
    where system = p_system and reference = p_reference;
  if found then
    if previous.mode <> p_mode or previous.request_rows <> p_rows
      or previous.business_date <> p_business_date or previous.note <> p_note then
      raise exception using errcode = '23505', message = 'TAKA_INVENTORY_REFERENCE_USED';
    end if;
    return previous.row_count;
  end if;

  for item in
    select * from jsonb_to_recordset(p_rows) as x(sku text, expected jsonb, "values" jsonb)
    order by sku collate "C"
  loop
    if p_mode <> 'opening' then
      if (item."values" - locations) <> (item.expected - locations) then
        raise exception using errcode = '22023', message = 'TAKA_INVALID_INVENTORY_BATCH';
      end if;
      balance := 0;
      changes := 0;
      foreach place in array locations loop
        old_quantity := (item.expected->>place)::integer;
        new_quantity := (item."values"->>place)::integer;
        if old_quantity is null or new_quantity is null or new_quantity not between 0 and 1000000 then
          raise exception using errcode = '22023', message = 'TAKA_INVALID_INVENTORY_BATCH';
        end if;
        delta := new_quantity - old_quantity;
        if (p_mode = 'receive' and delta < 0) or (p_mode = 'transfer' and place = 'damaged' and delta <> 0) then
          raise exception using errcode = '22023', message = 'TAKA_INVALID_INVENTORY_BATCH';
        end if;
        balance := balance + delta;
        if delta <> 0 then
          changes := changes + 1;
        end if;
      end loop;
      if (p_mode = 'transfer' and (balance <> 0 or changes <> 2))
        or (p_mode = 'receive' and balance <= 0) then
        raise exception using errcode = '22023', message = 'TAKA_INVALID_INVENTORY_BATCH';
      end if;
    end if;
    perform public.taka_pos_admin_save_product(p_system, item.sku, item.expected, item."values");
  end loop;

  insert into public.taka_pos_inventory_batches (
    system, reference, mode, changed_by, business_date, note, request_rows, row_count
  ) values (p_system, p_reference, p_mode, acting_user.user_id, p_business_date, p_note, p_rows, item_count);
  return item_count;
end;
$$;

create or replace function public.taka_pos_admin_inventory_history(p_system text, p_offset integer default 0)
returns jsonb
language plpgsql stable security definer
set search_path = ''
as $$
declare
  results jsonb;
begin
  perform public.taka_pos_require_admin(p_system);
  if p_offset is null or p_offset < 0 then
    raise exception using errcode = '22023', message = 'TAKA_ADMIN_INVALID_FILTER';
  end if;
  select coalesce(jsonb_agg(to_jsonb(batch) order by batch.created_at desc, batch.reference desc), '[]'::jsonb)
  into results from (
    select b.reference, b.mode, b.business_date, b.note, b.row_count,
      b.created_at, staff.display_name
    from public.taka_pos_inventory_batches b
    join public.taka_pos_staff staff on staff.user_id = b.changed_by
    where b.system = p_system
    order by b.created_at desc, b.reference desc
    limit 50 offset p_offset
  ) batch;
  return jsonb_build_object('count', (select count(*) from public.taka_pos_inventory_batches where system = p_system),
    'rows', results);
end;
$$;

create or replace function public.taka_pos_admin_inventory_batch_details(p_system text, p_reference text)
returns jsonb
language plpgsql stable security definer
set search_path = ''
as $$
declare
  details jsonb;
begin
  perform public.taka_pos_require_admin(p_system);
  select request_rows into details from public.taka_pos_inventory_batches
    where system = p_system and reference = p_reference;
  return coalesce(details, '[]'::jsonb);
end;
$$;

create or replace function public.taka_pos_admin_margin(p_system text, p_start date, p_end date)
returns jsonb
language plpgsql stable security definer
set search_path = ''
as $$
declare
  results jsonb;
begin
  perform public.taka_pos_require_admin(p_system);
  if p_start is null or p_end is null or not isfinite(p_start) or not isfinite(p_end)
      or p_end < p_start or p_end - p_start > 366 then
    raise exception using errcode = '22023', message = 'TAKA_ADMIN_INVALID_FILTER';
  end if;
  select coalesce(jsonb_agg(to_jsonb(day) order by day.sale_date), '[]'::jsonb) into results
  from (
    select sale_date, count(*) as orders, sum(total_cents) as revenue_cents,
      count(*) filter (where cost_cents is null) as missing_cost,
      coalesce(sum(total_cents) filter (where cost_cents is not null), 0) as costed_revenue_cents,
      coalesce(sum(cost_cents), 0) as cost_cents
    from public.taka_pos_orders
    where system = p_system and sale_date between p_start and p_end
    group by sale_date
  ) day;
  return results;
end;
$$;

revoke all on function public.taka_pos_production_ready(),
  public.taka_pos_admin_inventory_batch(text, text, text, date, text, jsonb),
  public.taka_pos_admin_inventory_history(text, integer),
  public.taka_pos_admin_inventory_batch_details(text, text),
  public.taka_pos_admin_margin(text, date, date) from public, anon, authenticated;
grant execute on function public.taka_pos_production_ready() to anon, authenticated;
grant execute on function public.taka_pos_admin_inventory_batch(text, text, text, date, text, jsonb),
  public.taka_pos_admin_inventory_history(text, integer),
  public.taka_pos_admin_inventory_batch_details(text, text),
  public.taka_pos_admin_margin(text, date, date) to authenticated;

insert into public.taka_pos_production(ready) values (true) on conflict do nothing;
notify pgrst, 'reload schema';
commit;
