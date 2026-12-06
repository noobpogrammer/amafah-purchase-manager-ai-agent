begin;
do $$
declare
  tenant uuid:=gen_random_uuid(); vendor uuid:=gen_random_uuid(); request uuid:=gen_random_uuid();
  old_quote uuid:=gen_random_uuid(); answer uuid:=gen_random_uuid(); next_answer uuid:=gen_random_uuid();
  change jsonb; saved jsonb; revised_quote uuid;
begin
  insert into public.rfqs(id,client_id,status) values(request,tenant,'active');
  insert into public.rfq_suppliers(rfq_id,supplier_id) values(request,vendor);
  insert into public.quotes(id,rfq_id,supplier_id,price,created_at)
    values(old_quote,request,vendor,26,now()-interval '1 minute');
  insert into public.message_log(id,client_id,supplier_id,body,direction)
    values(answer,tenant,vendor,'Floodlights now AED 25.50','inbound');
  change:=jsonb_build_object('candidate_rfq_id',request,'prior_quote_id',old_quote,'price',25.50);
  saved:=public.apply_supplier_answer_with_revisions(tenant,vendor,null,'', '[]', answer,'[]','{}',jsonb_build_array(change));
  revised_quote:=(saved#>>'{revisions,0,quote_id}')::uuid;
  if not exists(select 1 from public.quotes where id=revised_quote and price=25.50 and source_message_id=answer) then
    raise exception 'Open revised quote was not saved with the new source';
  end if;
  update public.rfq_suppliers set current_accepted_quote_id=revised_quote where rfq_id=request;
  insert into public.message_log(id,client_id,supplier_id,body,direction,created_at)
    values(next_answer,tenant,vendor,'Floodlights now AED 25', 'inbound',clock_timestamp()+interval '1 second');
  change:=jsonb_build_object('candidate_rfq_id',request,'prior_quote_id',revised_quote,'price',25);
  saved:=public.apply_supplier_answer_with_revisions(tenant,vendor,null,'','[]',next_answer,'[]','{}',jsonb_build_array(change));
  if saved#>>'{revisions,0,flag_id}' is null then raise exception 'Accepted revision did not alert buyer'; end if;
  if (select current_accepted_quote_id from public.rfq_suppliers where rfq_id=request) is distinct from revised_quote
     or (select count(*) from public.quotes where rfq_id=request) <> 2 then
    raise exception 'Supplier revision altered an already accepted agreement';
  end if;
end $$;
rollback;
