-- Capture the original message, draft and first verified quote IDs together.
create function public.save_supplier_reply_draft(
  p_client_id uuid,p_supplier_id uuid,p_source_id uuid,p_candidates uuid[],p_facts jsonb
) returns jsonb language plpgsql security invoker set search_path='' as $$
declare result jsonb; draft public.pending_commercial_drafts%rowtype;
  recording jsonb; lines jsonb;
begin
  perform pg_catalog.pg_advisory_xact_lock(pg_catalog.hashtextextended(p_client_id::text||p_supplier_id::text,0));
  perform pg_catalog.pg_advisory_xact_lock(pg_catalog.hashtext(p_source_id::text));
  result := public.prepare_rfq_clarification(p_client_id,p_supplier_id,p_source_id,p_candidates,p_facts,false,null);
  if result->>'outcome'='ALREADY_HANDLED' then return result; end if;
  select * into strict draft from public.pending_commercial_drafts
    where id=(result#>>'{draft,id}')::uuid and client_id=p_client_id and supplier_id=p_supplier_id for update;
  if draft.extracted_facts ? 'initial_recording' then
    recording := draft.extracted_facts->'initial_recording';
  else
    lines := draft.extracted_facts->'resolved_items';
    if jsonb_array_length(lines)>0 then
      recording := public.record_supplier_quote_lines(p_client_id,p_supplier_id,p_source_id,draft.raw_message,lines,false);
    end if;
    update public.pending_commercial_drafts
      set extracted_facts=extracted_facts||jsonb_build_object('initial_recording',recording,
            'recorded_items',coalesce(extracted_facts->'recorded_items','[]'::jsonb)||coalesce(recording->'quotes','[]'::jsonb))
      where id=draft.id returning * into draft;
  end if;
  return jsonb_build_object('draft',to_jsonb(draft),'recording',recording);
end $$;
revoke all on function public.save_supplier_reply_draft(uuid,uuid,uuid,uuid[],jsonb) from public,anon,authenticated;
grant execute on function public.save_supplier_reply_draft(uuid,uuid,uuid,uuid[],jsonb) to service_role;
