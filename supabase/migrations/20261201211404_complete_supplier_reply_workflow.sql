-- Keep the clarified line and any independent revisions in one transaction.
create function public.apply_supplier_answer_with_revisions(
  p_client_id uuid, p_supplier_id uuid, p_source_message_id uuid, p_raw_message text,
  p_items jsonb, p_answer_id uuid, p_pending jsonb, p_indices integer[], p_revisions jsonb
) returns jsonb
language plpgsql security invoker set search_path = '' as $$
declare
  recorded jsonb;
  revisions jsonb := '[]';
  revision jsonb;
  original public.quotes%rowtype;
  saved public.quotes%rowtype;
  request public.rfqs%rowtype;
  link public.rfq_suppliers%rowtype;
  reply public.message_log%rowtype;
  review_id uuid;
begin
  recorded := public.apply_supplier_clarification_lines(
    p_client_id,p_supplier_id,p_source_message_id,p_raw_message,p_items,p_answer_id,p_pending,p_indices);
  if recorded->>'status' <> 'recorded' then return recorded; end if;
  select * into strict reply from public.message_log
    where id=p_answer_id and client_id=p_client_id and supplier_id=p_supplier_id and direction='inbound';

  for revision in select value from jsonb_array_elements(p_revisions) order by value->>'candidate_rfq_id' loop
    select * into strict original from public.quotes
      where id=(revision->>'prior_quote_id')::uuid and supplier_id=p_supplier_id
        and rfq_id=(revision->>'candidate_rfq_id')::uuid and created_at<reply.created_at;
    select * into strict request from public.rfqs where id=original.rfq_id and client_id=p_client_id for update;
    select * into strict link from public.rfq_suppliers
      where rfq_id=request.id and supplier_id=p_supplier_id for update;

    if (revision->>'price')::numeric <= 0 or (revision->>'price')::numeric = original.price
      or nullif(revision->>'variant_label','') is distinct from original.variant_label then
      continue;
    end if;
    if link.current_accepted_quote_id is not null then
      insert into public.flagged_for_review(client_id,supplier_id,rfq_id,category,reason,raw_message,status,metadata)
        values(p_client_id,p_supplier_id,request.id,'rfq_mapping',
          'Supplier proposed changing an accepted offer. The existing agreement remains in effect.',
          reply.body,'pending',jsonb_build_object('answer_source_message_id',p_answer_id,
            'accepted_quote_id',link.current_accepted_quote_id,'proposed_terms',revision))
        returning id into review_id;
      revisions := revisions || jsonb_build_array(jsonb_build_object('rfq_id',request.id,'flag_id',review_id));
      continue;
    end if;
    if request.status<>'active' or (request.due_by is not null and request.due_by<=now()) or exists (
      select 1 from public.quotes newer where newer.supplier_id=p_supplier_id and newer.rfq_id=request.id
        and (newer.created_at,newer.id)>(original.created_at,original.id)
        and (newer.variant_label is null or newer.variant_label=original.variant_label)
    ) then
      insert into public.flagged_for_review(client_id,supplier_id,rfq_id,category,reason,raw_message,status,metadata)
        values(p_client_id,p_supplier_id,request.id,'rfq_mapping','Supplier proposed a change to a stale or closed quotation.',
          reply.body,'pending',jsonb_build_object('answer_source_message_id',p_answer_id,'proposed_terms',revision))
        returning id into review_id;
      revisions := revisions || jsonb_build_array(jsonb_build_object('rfq_id',request.id,'flag_id',review_id));
      continue;
    end if;
    select * into strict saved from public.record_quote_variants(
      request.id,p_supplier_id,gen_random_uuid(),reply.body,p_answer_id,'high',jsonb_build_array(revision));
    revisions := revisions || jsonb_build_array(jsonb_build_object('rfq_id',request.id,'quote_id',saved.id));
  end loop;
  return recorded || jsonb_build_object('revisions',revisions);
end $$;

-- A combined reply consumes the question and each commercial approval together.
-- A failed attempt rolls back every claim, so a corrected follow-up can be tried.
create function public.claim_supplier_follow_up(p_client_id uuid,p_supplier_id uuid,p_body text)
returns uuid language plpgsql security invoker set search_path='' as $$
declare
  questions text[];
  question text;
  remaining text;
  approval uuid;
  outbound_ids uuid[];
begin
  select array_agg(a.approved_message) into questions
    from public.pending_commercial_drafts d join public.commercial_action_intents a on a.id=d.clarification_approval_id
    where d.client_id=p_client_id and d.supplier_id=p_supplier_id and d.status='awaiting_rfq_resolution'
      and d.question_claimed_at is null and a.consumed_at is null and a.action_type='clarify_rfq'
      and a.approved_message<>'' and strpos(p_body,a.approved_message)>0;
  if cardinality(questions) is distinct from 1 then return null; end if;
  question := questions[1];
  remaining := btrim(replace(p_body,question,''), E' \t\r\n');
  if remaining='' or strpos(substr(p_body,strpos(p_body,question)+length(question)),question)>0 then return null; end if;

  approval := public.claim_rfq_clarification(p_client_id,p_supplier_id,question);
  if approval is null then return null; end if;
  if not exists(select 1 from public.claim_commercial_message_approval(p_client_id,p_supplier_id,remaining)) then
    raise exception using errcode='P0002', message='Remaining follow-up text has no commercial approval';
  end if;
  select array_agg(pending.id) into outbound_ids from (
    select id from public.message_log
      where client_id=p_client_id and supplier_id=p_supplier_id and direction='outbound'
        and body=p_body and status='queued'
      order by created_at desc limit 2 for update
  ) pending;
  if cardinality(outbound_ids)>1 then
    raise exception using errcode='P0002', message='Combined follow-up has ambiguous delivery records';
  elsif cardinality(outbound_ids)=1 then
    update public.message_log set status='sending' where id=outbound_ids[1];
  else
    insert into public.message_log(client_id,supplier_id,direction,body,status,event_key)
      values(p_client_id,p_supplier_id,'outbound',p_body,'sending','supplier-follow-up:'||approval::text);
  end if;
  update public.commercial_action_intents set guard_snapshot=guard_snapshot || jsonb_build_object('combined_follow_up',p_body)
    where id=approval;
  return approval;
exception when no_data_found then return null;
end $$;

revoke all on function public.apply_supplier_answer_with_revisions(uuid,uuid,uuid,text,jsonb,uuid,jsonb,integer[],jsonb)
  from public,anon,authenticated;
grant execute on function public.apply_supplier_answer_with_revisions(uuid,uuid,uuid,text,jsonb,uuid,jsonb,integer[],jsonb)
  to service_role;
revoke all on function public.claim_supplier_follow_up(uuid,uuid,text) from public,anon,authenticated;
grant execute on function public.claim_supplier_follow_up(uuid,uuid,text) to service_role;
