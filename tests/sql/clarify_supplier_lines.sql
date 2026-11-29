begin;
do $$
declare
  buyer uuid := gen_random_uuid(); supplier uuid := gen_random_uuid();
  fan uuid := gen_random_uuid(); light uuid := gen_random_uuid();
  source uuid := gen_random_uuid(); first_answer uuid := gen_random_uuid(); second_answer uuid := gen_random_uuid();
  body text := 'First 105 for two. Second 26 after four days.';
  unclear jsonb := '[{"product_reference":"first","price":105,"quantity":2},{"product_reference":"second","price":26,"delivery_time":"after four days"}]';
  fan_quote jsonb; light_quote jsonb; result jsonb; left_open jsonb;
begin
  insert into public.clients(id,name,whatsapp_instance) values (buyer,'Clarification test',buyer::text);
  insert into public.suppliers(id,client_id,name,phone_number,is_active) values (supplier,buyer,'Supplier',supplier::text,true);
  insert into public.rfqs(id,client_id,product_name,quantity,status,due_by) values
    (fan,buyer,'Fan',5,'active',now()+interval '3 hours'),(light,buyer,'Light',10,'active',now()+interval '3 hours');
  insert into public.rfq_suppliers(rfq_id,supplier_id,status) values (fan,supplier,'sent'),(light,supplier,'sent');
  insert into public.message_log(id,client_id,supplier_id,direction,body) values
    (source,buyer,supplier,'inbound',body),(first_answer,buyer,supplier,'inbound','First was the fans'),
    (second_answer,buyer,supplier,'inbound','Second was the lights');
  insert into public.pending_commercial_drafts(client_id,supplier_id,source_message_id,raw_message,candidate_rfq_ids,extracted_facts,status)
    values (buyer,supplier,source::text,body,array[fan,light],jsonb_build_object('unresolved_items',unclear),'awaiting_rfq_resolution');
  fan_quote := jsonb_build_array(unclear->0 || jsonb_build_object('candidate_rfq_id',fan,'confidence',1));
  light_quote := jsonb_build_array(unclear->1 || jsonb_build_object('candidate_rfq_id',light,'confidence',1));
  result := public.apply_supplier_clarification_lines(buyer,supplier,source,body,fan_quote,first_answer,unclear,array[0]);
  left_open := jsonb_build_array(unclear->1);
  if result->'unresolved_items' is distinct from left_open or result->>'inserted' is distinct from '1' then
    raise exception 'First answer did not save the fan and leave the exact light offer open';
  end if;
  result := public.apply_supplier_clarification_lines(buyer,supplier,source,body,fan_quote,first_answer,unclear,array[0]);
  if result->>'status' is distinct from 'already_handled' then raise exception 'Answer replay advanced the draft'; end if;
  result := public.apply_supplier_clarification_lines(buyer,supplier,source,body,light_quote,second_answer,unclear,array[1]);
  if result->>'status' is distinct from 'draft_changed' then raise exception 'Stale draft accepted'; end if;
  result := public.apply_supplier_clarification_lines(buyer,supplier,source,body,light_quote,second_answer,left_open,array[0]);
  if result->'unresolved_items' is distinct from '[]'::jsonb or result->>'inserted' is distinct from '1' then
    raise exception 'Second answer did not finish the draft';
  end if;
  if (select count(*) from public.quotes where source_message_id=source) <> 2 or not exists
    (select 1 from public.pending_commercial_drafts where source_message_id=source::text and status='resolved'
      and jsonb_array_length(extracted_facts->'recorded_items')=2 and answer_source_message_id=second_answer) then
    raise exception 'Finished draft lost or duplicated an offer';
  end if;
end $$;
rollback;
