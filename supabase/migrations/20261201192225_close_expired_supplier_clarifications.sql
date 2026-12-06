-- Close a draft only when none of the requests it could refer to remain open.
create function public.close_expired_supplier_clarifications() returns trigger
language plpgsql security definer set search_path = '' as $$
begin
  update public.pending_commercial_drafts d
    set status='abandoned', updated_at=now(),
        extracted_facts=d.extracted_facts || '{"closure_reason":"No clarification received"}'::jsonb
    where d.client_id=new.client_id and new.id=any(d.candidate_rfq_ids)
      and d.status='awaiting_rfq_resolution'
      and d.extracted_facts ? 'unresolved_items'
      and not exists (
        select 1 from public.rfqs r
        where r.client_id=d.client_id and r.id=any(d.candidate_rfq_ids) and r.status='active'
      );
  return new;
end $$;

create trigger close_expired_supplier_clarifications
after update of status on public.rfqs
for each row when (new.status='closed' and old.status is distinct from new.status)
execute function public.close_expired_supplier_clarifications();

create function public.queue_late_supplier_clarification(
  p_client_id uuid, p_supplier_id uuid, p_draft_id uuid, p_answer_id uuid
) returns uuid
language plpgsql security invoker set search_path = '' as $$
declare
  draft public.pending_commercial_drafts%rowtype;
  reply public.message_log%rowtype;
  flag_id uuid;
begin
  select * into draft from public.pending_commercial_drafts
    where id=p_draft_id and client_id=p_client_id and supplier_id=p_supplier_id
      and status='abandoned' and extracted_facts->>'closure_reason'='No clarification received'
    for update;
  if not found then return null; end if;

  select * into reply from public.message_log
    where id=p_answer_id and client_id=p_client_id and supplier_id=p_supplier_id and direction='inbound'
      and created_at>=draft.updated_at;
  if not found then return null; end if;

  select id into flag_id from public.flagged_for_review
    where client_id=p_client_id and supplier_id=p_supplier_id
      and metadata @> jsonb_build_object('late_clarification_draft_id',p_draft_id,'answer_source_message_id',p_answer_id);
  if found then return flag_id; end if;

  insert into public.flagged_for_review (client_id,supplier_id,category,reason,status,raw_message,metadata)
    values (p_client_id,p_supplier_id,'rfq_mapping','Supplier answered after the quotation window ended. Review the late reply before taking action.',
            'pending',reply.body,jsonb_build_object('late_clarification_draft_id',p_draft_id,
              'answer_source_message_id',p_answer_id,'candidate_rfq_ids',draft.candidate_rfq_ids))
    returning id into flag_id;
  return flag_id;
end $$;

revoke all on function public.close_expired_supplier_clarifications() from public,anon,authenticated;
revoke all on function public.queue_late_supplier_clarification(uuid,uuid,uuid,uuid) from public,anon,authenticated;
grant execute on function public.queue_late_supplier_clarification(uuid,uuid,uuid,uuid) to service_role;
