begin;
do $$
declare
  tenant uuid:=gen_random_uuid(); supplier uuid:=gen_random_uuid();
  question uuid:=gen_random_uuid(); acknowledgement uuid:=gen_random_uuid();
  body text:=E'Floodlight quote recorded.\nWas AED 105 for the fans?';
begin
  insert into commercial_action_intents(id,approved_message,action_type)
    values(question,'Was AED 105 for the fans?','clarify_rfq'),(acknowledgement,'Floodlight quote recorded.','acknowledge');
  insert into pending_commercial_drafts(id,client_id,supplier_id,status,clarification_approval_id)
    values(gen_random_uuid(),tenant,supplier,'awaiting_rfq_resolution',question);
  if public.claim_supplier_follow_up(tenant,supplier,body || ' Unapproved text.') is not null then
    raise exception 'Unapproved text was authorized';
  end if;
  if exists(select 1 from commercial_action_intents where consumed_at is not null) then
    raise exception 'Rejected send consumed an approval';
  end if;
  if public.claim_supplier_follow_up(tenant,supplier,body) is distinct from question then
    raise exception 'Combined reply was not authorized';
  end if;
  if (select count(*) from message_log where event_key='supplier-follow-up:'||question::text)<>1 then
    raise exception 'Combined reply did not create exactly one record';
  end if;
  if public.claim_supplier_follow_up(tenant,supplier,body) is not null then
    raise exception 'Combined reply authorized again';
  end if;
end $$;
rollback;
