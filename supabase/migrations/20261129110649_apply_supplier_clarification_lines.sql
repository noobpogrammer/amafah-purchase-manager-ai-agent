-- Record only the lines answered in this turn. Both reads and writes use the
-- same message lock as the original batch recorder.
create function public.apply_supplier_clarification_lines(
  p_client_id uuid, p_supplier_id uuid, p_source_message_id uuid, p_raw_message text,
  p_items jsonb, p_answer_id uuid, p_pending jsonb, p_indices integer[]
) returns jsonb
language plpgsql security definer set search_path = ''
as $$
declare
  draft public.pending_commercial_drafts%rowtype;
  original_body text;
  remaining jsonb;
  recorded jsonb;
  answers jsonb;
  line jsonb;
  saved jsonb;
  pos integer;
begin
  perform pg_catalog.pg_advisory_xact_lock(pg_catalog.hashtext(p_source_message_id::text));
  select orig.body into original_body from public.message_log orig
    join public.message_log answer on answer.id = p_answer_id
      and answer.client_id = orig.client_id and answer.supplier_id = orig.supplier_id
      and answer.direction = 'inbound' and answer.id <> orig.id and answer.created_at >= orig.created_at
    where orig.id = p_source_message_id and orig.direction = 'inbound'
      and orig.client_id = p_client_id and orig.supplier_id = p_supplier_id;
  if not found or trim(replace(original_body, E'\r\n', E'\n')) is distinct from
                  trim(replace(p_raw_message, E'\r\n', E'\n')) then
    raise exception 'Original supplier message and a subsequent answer required';
  end if;
  select * into strict draft from public.pending_commercial_drafts
    where client_id = p_client_id and supplier_id = p_supplier_id
      and source_message_id = p_source_message_id::text for update;
  answers := coalesce(draft.extracted_facts->'clarification_answers', '[]'::jsonb);
  if draft.status <> 'awaiting_rfq_resolution' or answers ? p_answer_id::text then
    return jsonb_build_object('status', 'already_handled');
  end if;
  if draft.extracted_facts->'unresolved_items' is distinct from p_pending then
    return jsonb_build_object('status', 'draft_changed');
  end if;
  if jsonb_typeof(p_pending) is distinct from 'array' or jsonb_typeof(p_items) is distinct from 'array'
     or cardinality(p_indices) is distinct from jsonb_array_length(p_items)
     or cardinality(p_indices) <> (select count(distinct i) from unnest(p_indices) i) then
    raise exception 'Each recorded item requires its own saved source line';
  end if;
  for pos in 1..cardinality(p_indices) loop
    line := p_items->(pos-1);
    saved := p_pending->p_indices[pos];
    if p_indices[pos] < 0 or saved is null
       or (line->>'price')::numeric is distinct from (saved->>'price')::numeric or exists (
      select 1 from unnest(array['quantity','delivery_time','variant_label','quality_notes']) field
      where (line->>field) is distinct from (saved->>field)
    ) or coalesce((line->>'is_available')::boolean,true) <> coalesce((saved->>'is_available')::boolean,true) then
      raise exception 'Clarification must preserve the original commercial terms';
    end if;
  end loop;
  select coalesce(jsonb_agg(value order by ord), '[]'::jsonb) into remaining
    from jsonb_array_elements(p_pending) with ordinality as pending(value,ord)
    where not ((ord-1) = any(p_indices));
  recorded := public.record_supplier_quote_lines(p_client_id,p_supplier_id,p_source_message_id,
                                                 original_body,p_items,false);
  -- The question for the old set of unclear lines is obsolete. Let the normal
  -- single-use approval flow issue a question about the remaining set.
  update public.commercial_action_intents set consumed_at = now()
    where id = draft.clarification_approval_id and consumed_at is null;
  update public.pending_commercial_drafts set
    extracted_facts = extracted_facts || jsonb_build_object(
      'unresolved_items', remaining, 'clarification_answers', answers || to_jsonb(p_answer_id),
      'recorded_items', coalesce(extracted_facts->'recorded_items','[]'::jsonb) || (recorded->'quotes')),
    status = case when remaining = '[]' then 'resolved' else 'awaiting_rfq_resolution' end,
    answer_source_message_id = p_answer_id, updated_at = now(),
    clarification_approval_id = null, question_claimed_at = null,
    resolved_at = case when remaining = '[]' then now() end
    where id = draft.id;
  return recorded || jsonb_build_object('unresolved_items', remaining);
end $$;
revoke all on function public.apply_supplier_clarification_lines(uuid,uuid,uuid,text,jsonb,uuid,jsonb,integer[])
  from public, anon, authenticated;
grant execute on function public.apply_supplier_clarification_lines(uuid,uuid,uuid,text,jsonb,uuid,jsonb,integer[])
  to service_role;
