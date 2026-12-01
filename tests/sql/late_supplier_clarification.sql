begin;
do $$
declare
  tenant uuid := gen_random_uuid(); vendor uuid := gen_random_uuid();
  fan uuid := gen_random_uuid(); lamp uuid := gen_random_uuid(); draft uuid := gen_random_uuid();
  answer uuid := gen_random_uuid(); review uuid;
begin
  insert into public.clients(id,name,whatsapp_instance) values(tenant,'Late clarification test',tenant::text);
  insert into public.suppliers(id,client_id,name,phone_number,is_active) values(vendor,tenant,'Supplier',vendor::text,true);
  insert into public.rfqs(id,client_id,product_name,status) values(fan,tenant,'Fan','active'),(lamp,tenant,'Lamp','active');
  insert into public.pending_commercial_drafts(id,client_id,supplier_id,raw_message,candidate_rfq_ids,extracted_facts)
    values(draft,tenant,vendor,'AED 105 for two',array[fan,lamp],'{"unresolved_items":[{"price":105,"quantity":2}]}');
  update public.rfqs set status='closed' where id=fan;
  if not exists(select 1 from public.pending_commercial_drafts where id=draft and status='awaiting_rfq_resolution')
    then raise exception 'Closed the question while a candidate remained open'; end if;
  update public.rfqs set status='closed' where id=lamp;
  if not exists(select 1 from public.pending_commercial_drafts where id=draft and status='abandoned'
    and extracted_facts->>'closure_reason'='No clarification received')
    then raise exception 'The unanswered line was not closed'; end if;
  insert into public.message_log(id,client_id,supplier_id,direction,body) values(answer,tenant,vendor,'inbound','AED 105 was for the fans');
  review := public.queue_late_supplier_clarification(tenant,vendor,draft,answer);
  if review is null or review is distinct from public.queue_late_supplier_clarification(tenant,vendor,draft,answer)
    then raise exception 'Late reply was not saved exactly once'; end if;
  if exists(select 1 from public.quotes where supplier_id=vendor) then raise exception 'Late reply created a quote'; end if;
end $$;
rollback;
