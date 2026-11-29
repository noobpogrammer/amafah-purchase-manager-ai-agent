begin;
do $$
declare
  buyer uuid := gen_random_uuid(); vendor uuid := gen_random_uuid(); lights uuid := gen_random_uuid();
  fans uuid := gen_random_uuid(); source uuid := gen_random_uuid(); facts jsonb; first_save jsonb; replay jsonb;
begin
  insert into public.clients(id,name,whatsapp_instance) values(buyer,'Restart test',buyer::text);
  insert into public.suppliers(id,client_id,name,phone_number,is_active) values(vendor,buyer,'Supplier',vendor::text,true);
  insert into public.rfqs(id,client_id,product_name,quantity,status,due_by) values
    (lights,buyer,'Floodlights',10,'active',now()+interval '3 hours'),(fans,buyer,'Fans',5,'active',now()+interval '3 hours');
  insert into public.rfq_suppliers(rfq_id,supplier_id,status) values(lights,vendor,'sent'),(fans,vendor,'sent');
  insert into public.message_log(id,client_id,supplier_id,direction,body) values(source,buyer,vendor,'inbound','Floodlights 26. Other line 105 for two.');
  facts := jsonb_build_object('resolved_items',jsonb_build_array(jsonb_build_object('candidate_rfq_id',lights,'price',26,'confidence',1)),
                              'unresolved_items','[{"price":105,"quantity":2}]'::jsonb);
  first_save := public.save_supplier_reply_draft(buyer,vendor,source,array[lights,fans],facts);
  if first_save#>>'{recording,inserted}' is distinct from '1' or first_save#>'{recording,quotes}' is distinct from first_save#>'{draft,extracted_facts,recorded_items}'
    then raise exception 'Draft and first quote receipt must commit together'; end if;
  replay := public.save_supplier_reply_draft(buyer,vendor,source,array[lights,fans],facts);
  if replay#>'{draft,extracted_facts}' is distinct from first_save#>'{draft,extracted_facts}'
    or (select count(*) from public.quotes where source_message_id=source)<>1 then raise exception 'Replay did not recover the original draft and quote'; end if;
end $$;
rollback;
