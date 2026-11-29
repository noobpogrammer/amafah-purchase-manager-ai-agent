alter table public.rfqs
  add column require_quantity_deviation_approval boolean not null default true,
  add column require_delivery_deviation_approval boolean not null default true;

-- Keep the original signature for old clients. Both settings are committed with the RFQ.
create function public.create_rfq_with_constraints_rpc(
  p_client_id uuid, p_product_name text, p_category text, p_specs text, p_quantity int,
  p_last_quote numeric, p_acceptable_price_min numeric, p_acceptable_price_max numeric,
  p_deadline_hours int, p_required_delivery_days int, p_constraints jsonb,
  p_quantity_approval boolean, p_delivery_approval boolean
) returns jsonb language plpgsql security invoker set search_path='' as $$
declare created jsonb;
begin
  created := public.create_rfq_with_constraints_rpc(p_client_id,p_product_name,p_category,p_specs,p_quantity,
    p_last_quote,p_acceptable_price_min,p_acceptable_price_max,p_deadline_hours,p_required_delivery_days,p_constraints);
  update public.rfqs r set require_quantity_deviation_approval=p_quantity_approval,
    require_delivery_deviation_approval=p_delivery_approval
    where r.client_id=p_client_id and r.id=(created->>'id')::uuid returning to_jsonb(r.*) into strict created;
  return created;
end $$;

create table public.rfq_offer_term_approvals (
  id uuid primary key default gen_random_uuid(),
  client_id uuid not null references public.clients(id), rfq_id uuid not null references public.rfqs(id),
  supplier_id uuid not null references public.suppliers(id), quote_id uuid not null references public.quotes(id),
  dimension text not null check(dimension in ('quantity','delivery')),
  offer_snapshot jsonb not null, approved_by uuid not null references public.profiles(id),
  approved_at timestamptz not null default now(), unique(quote_id,dimension)
);
alter table public.rfq_offer_term_approvals enable row level security;
revoke all on public.rfq_offer_term_approvals from public, anon, authenticated;
grant select,insert,update on public.rfq_offer_term_approvals to service_role;
create index on public.rfq_offer_term_approvals(client_id,rfq_id);

-- Parse written small numbers through the same structured parser as digits.
alter function public.parse_supplier_delivery_term(text) rename to parse_numeric_supplier_delivery_term;
create function public.parse_supplier_delivery_term(p_text text) returns jsonb
language plpgsql immutable set search_path='' as $$
declare normalized text := lower(trim(p_text)); word text; n int := 0; term jsonb;
begin
  foreach word in array array['zero','one','two','three','four','five','six','seven','eight','nine','ten'] loop
    normalized := regexp_replace(normalized,'\m'||word||'\M',n::text,'g');
    n := n+1;
  end loop;
  term := public.parse_numeric_supplier_delivery_term(normalized);
  return jsonb_set(term,'{text}',to_jsonb(trim(p_text)));
end $$;
create function public.required_rfq_term_approvals(p_client_id uuid,p_rfq_id uuid,p_offer jsonb)
returns text[] language plpgsql stable set search_path='' as $$
declare r public.rfqs%rowtype; limits jsonb; required text[] := '{}';
  qty integer := (p_offer->>'quantity')::integer; days integer := (p_offer->>'resolved_delivery_days')::integer;
begin
  select * into strict r from public.rfqs where id=p_rfq_id and client_id=p_client_id;
  if qty is not null and (r.quantity is null or qty <> r.quantity) then
    select constraints into limits from public.rfq_negotiation_constraints
      where rfq_id=r.id and client_id=p_client_id and dimension='quantity' and status='authorized';
    if not found and (to_jsonb(r)->>'quantity_flexible')::boolean then
      limits := jsonb_build_object('min',to_jsonb(r)->'quantity_min','max',to_jsonb(r)->'quantity_max');
    end if;
    if (r.quantity is not null and (r.require_quantity_deviation_approval or coalesce(limits->>'min',limits->>'max') is null)) or
       qty < coalesce((limits->>'min')::integer,r.quantity) or qty > coalesce((limits->>'max')::integer,r.quantity) then
      required := array_append(required,'quantity');
    end if;
  end if;
  if p_offer#>>'{delivery_term,relation}'='after' and p_offer#>>'{delivery_term,unit}'='calendar_days' then
    days := days+1;
  end if;
  if days is not null and (r.required_delivery_days is null or days > r.required_delivery_days) then
    select constraints into limits from public.rfq_negotiation_constraints
      where rfq_id=r.id and client_id=p_client_id and dimension='delivery' and status='authorized';
    if not found and (to_jsonb(r)->>'delivery_flexible')::boolean then
      limits := jsonb_build_object('max_days',to_jsonb(r)->'max_delivery_days');
    end if;
    if (r.required_delivery_days is not null and (r.require_delivery_deviation_approval or limits->>'max_days' is null)) or days>(limits->>'max_days')::integer then
      required := array_append(required,'delivery');
    end if;
  end if;
  return required;
end $$;

create function public.offer_term_approved(p_client_id uuid,p_supplier_id uuid,p_rfq_id uuid,p_quote_id uuid,p_offer jsonb,p_dimension text)
returns boolean language sql stable set search_path='' as $$
  select exists(select 1 from public.rfq_offer_term_approvals a where a.client_id=p_client_id
    and a.rfq_id=p_rfq_id and a.supplier_id=p_supplier_id and a.quote_id=p_quote_id and a.dimension=p_dimension
    and not exists(select 1 from jsonb_each(a.offer_snapshot) field
      where field.value is distinct from coalesce(p_offer->field.key,'null'::jsonb)))
$$;

create function public.legacy_quantity_approval_matches(p_client_id uuid,p_supplier_id uuid,p_rfq_id uuid,p_quote_id uuid,p_offer jsonb)
returns boolean language sql stable set search_path='' as $$
  select public.buyer_partial_quantity_authorized(p_client_id,p_supplier_id,p_rfq_id,p_quote_id,(p_offer->>'quantity')::int)
    and exists(select 1 from public.buyer_final_offer_reviews b where b.client_id=p_client_id
      and b.quote_id=p_quote_id and b.rfq_id=p_rfq_id and b.supplier_id=p_supplier_id
      and b.offer_snapshot ? 'term_sources'
      and not exists(select 1 from jsonb_each(b.offer_snapshot) field
        where field.value is distinct from coalesce(p_offer->field.key,'null'::jsonb)))
$$;

create function public.approve_rfq_offer_term(p_client_id uuid,p_rfq_id uuid,p_supplier_id uuid,p_quote_id uuid,
  p_user_id uuid,p_dimension text,p_offer jsonb) returns boolean
language plpgsql security invoker set search_path='' as $$
declare required text[]; job uuid := gen_random_uuid();
begin
  perform 1 from public.rfqs where id=p_rfq_id and client_id=p_client_id and status='active'
    and (due_by is null or due_by>now() or exists (select 1 from public.negotiation_sessions n
      where n.client_id=p_client_id and n.rfq_id=p_rfq_id and n.supplier_id=p_supplier_id
        and n.status in ('active','awaiting_human_review','awaiting_authorization'))) for update;
  if not found or not exists(select 1 from public.profiles where id=p_user_id and client_id=p_client_id and role='admin') then return false; end if;
  if not exists(select 1 from public.quotes q join public.suppliers s on s.id=q.supplier_id
    where q.id=p_quote_id and q.rfq_id=p_rfq_id and q.supplier_id=p_supplier_id and q.is_available and not coalesce(q.is_current_accepted,false)
      and exists(select 1 from public.rfq_suppliers link where link.rfq_id=q.rfq_id and link.supplier_id=q.supplier_id)
      and not exists(select 1 from public.buyer_final_offer_reviews b where b.quote_id=q.id and b.status in ('authorized','completed') and b.decision='decline')
      and s.client_id=p_client_id and s.is_active and s.deleted_at is null
      and q.price=(p_offer->>'price')::numeric and p_offer->>'id'=q.id::text
      and not exists(select 1 from public.quotes newer where newer.rfq_id=q.rfq_id and newer.supplier_id=q.supplier_id
        and (newer.created_at,newer.id)>(q.created_at,q.id) and (coalesce(trim(newer.variant_label),'')=''
          or lower(trim(newer.variant_label))=lower(trim(p_offer->>'variant_label'))))) then return false; end if;
  required := public.required_rfq_term_approvals(p_client_id,p_rfq_id,p_offer);
  if not (p_dimension=any(required)) then return false; end if;
  if public.offer_term_approved(p_client_id,p_supplier_id,p_rfq_id,p_quote_id,p_offer,p_dimension) then return true; end if;
  insert into public.rfq_offer_term_approvals(client_id,rfq_id,supplier_id,quote_id,dimension,offer_snapshot,approved_by)
    values(p_client_id,p_rfq_id,p_supplier_id,p_quote_id,p_dimension,p_offer,p_user_id)
    on conflict(quote_id,dimension) do update set offer_snapshot=excluded.offer_snapshot,
      approved_by=excluded.approved_by,approved_at=now();
  if not exists(select 1 from unnest(required) dim where not public.offer_term_approved(p_client_id,p_supplier_id,p_rfq_id,p_quote_id,p_offer,dim)
      and not (dim='quantity' and public.legacy_quantity_approval_matches(p_client_id,p_supplier_id,p_rfq_id,p_quote_id,p_offer))) then
    insert into public.flagged_for_review(client_id,rfq_id,supplier_id,category,status,reason,metadata)
      values(p_client_id,p_rfq_id,p_supplier_id,'requires_business_knowledge','processing','Buyer reviewed supplier terms',
        jsonb_build_object('operator_instruction',jsonb_build_object('id',job,'state','queued','instruction',
          'Recheck current quote '||p_quote_id::text||'. Buyer approved its specified quantity or delivery deviation only. Continue under existing purchase and negotiation rules.')));
  end if;
  return true;
end $$;

-- At purchase and send, use the existing delivery-evidence check followed by
-- both switches. An exact delivery approval can extend the ordinary calendar-day cap.
alter function public.valid_offer_delivery_acceptance(uuid,uuid,uuid,uuid,jsonb,jsonb) rename to valid_offer_delivery_baseline;
create function public.valid_offer_delivery_acceptance(p_client_id uuid,p_supplier_id uuid,p_rfq_id uuid,p_quote_id uuid,p_offer jsonb,p_proposal jsonb)
returns boolean language plpgsql stable security invoker set search_path='' as $$
declare dim text; term jsonb;
begin
  foreach dim in array public.required_rfq_term_approvals(p_client_id,p_rfq_id,p_offer) loop
    if not public.offer_term_approved(p_client_id,p_supplier_id,p_rfq_id,p_quote_id,p_offer,dim) and not
      (dim='quantity' and public.legacy_quantity_approval_matches(p_client_id,p_supplier_id,p_rfq_id,p_quote_id,p_offer)) then return false; end if;
  end loop;
  if public.valid_offer_delivery_baseline(p_client_id,p_supplier_id,p_rfq_id,p_quote_id,p_offer,p_proposal) then return true; end if;
  term := public.parse_supplier_delivery_term(p_offer#>>'{term_sources,delivery_time,value}');
  if term->>'relation'='after' and term->>'unit'='calendar_days' and exists(
    select 1 from public.rfqs where id=p_rfq_id and client_id=p_client_id and required_delivery_days is not null
  ) then
    return coalesce(p_offer->'delivery_term'=term and p_proposal->'delivery_term'=term
      and (term->>'days')::int=(p_offer->>'resolved_delivery_days')::int
      and (term->>'days')::int=(p_proposal->>'delivery_days')::int,false);
  end if;
  return coalesce(public.offer_term_approved(p_client_id,p_supplier_id,p_rfq_id,p_quote_id,p_offer,'delivery')
    and term->>'unit'='calendar_days' and term->>'relation' in ('exact','within')
    and (term->>'days')::int=(p_offer->>'resolved_delivery_days')::int
    and (term->>'days')::int=(p_proposal->>'delivery_days')::int
    and (not(p_proposal ? 'delivery_term') or p_proposal->'delivery_term'=term)
    and (not(p_offer ? 'delivery_term') or p_offer->'delivery_term'=term),false);
end $$;

-- Keep the established price, offer identity, send and counter checks in place.
do $migration$
declare definition text; updated text; oldtext text; newtext text;
begin
  select pg_get_functiondef('public.accept_resolved_quote(uuid,uuid,uuid,uuid,uuid,jsonb,text)'::regprocedure) into definition;
  for oldtext,newtext in select * from (values
    ('and qty<>r.quantity and not public.buyer_partial_quantity_authorized',
     'and qty<>r.quantity and not public.offer_term_approved(p_client_id,p_supplier_id,p_rfq_id,p_quote_id,p_offer,''quantity'') and not public.buyer_partial_quantity_authorized'),
    ('and days>r.required_delivery_days then',
     'and days>r.required_delivery_days and not public.offer_term_approved(p_client_id,p_supplier_id,p_rfq_id,p_quote_id,p_offer,''delivery'') then')
  ) replacements loop
    updated := replace(definition,oldtext,newtext);
    if updated=definition then raise exception 'Missing purchase check: %',oldtext; end if;
    definition := updated;
  end loop;
  execute definition;
  select pg_get_functiondef('public.claim_commercial_message_approval(uuid,uuid,text)'::regprocedure) into definition;
  for oldtext,newtext in select * from (values
    ('r.quantity is null or (c.proposal->>''quantity'')::integer=r.quantity',
     '(c.action_type in (''accept'',''confirm'',''award'',''accept_quote'') and public.offer_term_approved(c.client_id,c.supplier_id,c.rfq_id,c.quote_id,c.guard_snapshot->''current_offer'',''quantity'')) or r.quantity is null or (c.proposal->>''quantity'')::integer=r.quantity'),
    ('r.required_delivery_days is null or (c.proposal->>''delivery_days'')::integer<=r.required_delivery_days',
     '(c.action_type in (''accept'',''confirm'',''award'',''accept_quote'') and public.offer_term_approved(c.client_id,c.supplier_id,c.rfq_id,c.quote_id,c.guard_snapshot->''current_offer'',''delivery'')) or r.required_delivery_days is null or (c.proposal->>''delivery_days'')::integer<=r.required_delivery_days')
  ) replacements loop
    updated := replace(definition,oldtext,newtext);
    if updated=definition then raise exception 'Missing send check: %',oldtext; end if;
    definition := updated;
  end loop;
  execute definition;
end $migration$;
do $permissions$
declare proc regprocedure;
begin
  foreach proc in array array[
    'public.create_rfq_with_constraints_rpc(uuid,text,text,text,int,numeric,numeric,numeric,int,int,jsonb,boolean,boolean)'::regprocedure,
    'public.parse_supplier_delivery_term(text)'::regprocedure,
    'public.required_rfq_term_approvals(uuid,uuid,jsonb)'::regprocedure,
    'public.offer_term_approved(uuid,uuid,uuid,uuid,jsonb,text)'::regprocedure,
    'public.legacy_quantity_approval_matches(uuid,uuid,uuid,uuid,jsonb)'::regprocedure,
    'public.approve_rfq_offer_term(uuid,uuid,uuid,uuid,uuid,text,jsonb)'::regprocedure,
    'public.valid_offer_delivery_acceptance(uuid,uuid,uuid,uuid,jsonb,jsonb)'::regprocedure] loop
    execute format('revoke all on function %s from public,anon,authenticated',proc);
    execute format('grant execute on function %s to service_role',proc);
  end loop;
end $permissions$;
