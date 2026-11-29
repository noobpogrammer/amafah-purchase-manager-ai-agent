begin;
do $$
declare
  tenant uuid := gen_random_uuid(); vendor uuid := gen_random_uuid(); buyer uuid := gen_random_uuid();
  quote uuid := gen_random_uuid(); request uuid; approval uuid := gen_random_uuid();
  created jsonb; offer jsonb; proposal jsonb; required text[];
  bounds jsonb := '[{"dimension":"quantity","status":"authorized","constraints":{"min":8,"max":10}},
                    {"dimension":"delivery","status":"authorized","constraints":{"max_days":4}}]';
begin
  insert into public.clients(id,name,whatsapp_instance) values(tenant,'Deviation test',tenant::text);
  insert into public.suppliers(id,client_id,name,phone_number,is_active) values(vendor,tenant,'Supplier',vendor::text,true);
  insert into auth.users(id,email) values(buyer,buyer::text||'@example.test');
  insert into public.profiles(id,client_id,role) values(buyer,tenant,'admin') on conflict(id) do update set client_id=tenant,role='admin';
  created := public.create_rfq_with_constraints_rpc(tenant,'Test RFQ','Hardware','A',10,25,24,27,3,2,bounds,false,true);
  request := (created->>'id')::uuid;
  required := public.required_rfq_term_approvals(tenant,request,'{"quantity":8,"resolved_delivery_days":4}');
  if required is distinct from array['delivery'] then raise exception 'Settings did not survive RFQ creation: %',required; end if;
  update public.rfqs set require_quantity_deviation_approval=true,require_delivery_deviation_approval=false where id=request;
  if public.required_rfq_term_approvals(tenant,request,'{"quantity":8,"resolved_delivery_days":4}') is distinct from array['quantity'] then raise exception 'Dimensions coupled'; end if;
  update public.rfqs set require_quantity_deviation_approval=false where id=request;
  if public.required_rfq_term_approvals(tenant,request,'{"quantity":8,"resolved_delivery_days":4}') is distinct from '{}'::text[] then raise exception 'Safe range requires review with switches off'; end if;
  if public.parse_supplier_delivery_term('after four days') is distinct from
    '{"days":4,"relation":"after","unit":"calendar_days","text":"after four days"}'::jsonb then raise exception 'Written delivery duration lost'; end if;
  if public.required_rfq_term_approvals(tenant,request,'{"quantity":10,"resolved_delivery_days":4,"delivery_term":{"relation":"after","unit":"calendar_days"}}')
     is distinct from array['delivery'] then raise exception 'After four days did not exceed the four-day limit'; end if;
  insert into public.rfq_suppliers(rfq_id,supplier_id,status) values(request,vendor,'responded');
  insert into public.quotes(id,rfq_id,supplier_id,price,quantity,delivery_time,is_available) values(quote,request,vendor,24,7,'5 days',true);
  offer := jsonb_build_object('id',quote,'price',24,'quantity',7,'delivery_time','5 days','resolved_delivery_days',5,
    'term_sources',jsonb_build_object('price',jsonb_build_object('quote_id',quote,'value',24),
      'quantity',jsonb_build_object('quote_id',quote,'value',7),'delivery_time',jsonb_build_object('quote_id',quote,'value','5 days')));
  proposal := '{"price":24,"quantity":7,"delivery_days":5}';
  insert into public.commercial_action_intents(id,client_id,supplier_id,rfq_id,quote_id,action_type,proposal,guard_snapshot,outcome,approved_message)
    values(approval,tenant,vendor,request,quote,'accept',proposal,jsonb_build_object('current_offer',offer),'APPROVE','Test confirmation');
  if public.accept_resolved_quote(approval,tenant,vendor,request,quote,offer,'test') is not null then raise exception 'Outside-range purchase allowed'; end if;
  if not public.approve_rfq_offer_term(tenant,request,vendor,quote,buyer,'quantity',offer) then raise exception 'Quantity approval failed'; end if;
  if public.accept_resolved_quote(approval,tenant,vendor,request,quote,offer,'test') is not null then raise exception 'Quantity approval authorized delivery'; end if;
  if not public.approve_rfq_offer_term(tenant,request,vendor,quote,buyer,'delivery',offer) then raise exception 'Delivery approval failed'; end if;
  perform public.approve_rfq_offer_term(tenant,request,vendor,quote,buyer,'delivery',offer);
  if (select count(*) from public.flagged_for_review where rfq_id=request)<>1 then raise exception 'Expected one continuation'; end if;
  if public.offer_term_approved(tenant,vendor,request,quote,offer||'{"price":25}','delivery') then raise exception 'Approval reused for changed offer'; end if;
  update public.rfqs set acceptable_price_max=22 where id=request;
  if public.accept_resolved_quote(approval,tenant,vendor,request,quote,offer,'test') is not null then raise exception 'Terms bypassed price ceiling'; end if;
  update public.rfqs set acceptable_price_max=27 where id=request;
  if public.accept_resolved_quote(approval,tenant,vendor,request,quote,offer,'test') is null then raise exception 'Fully authorized purchase blocked'; end if;
end $$;
rollback;
