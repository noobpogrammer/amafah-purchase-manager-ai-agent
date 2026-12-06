create role anon; create role authenticated; create role service_role;
create table public.rfqs(id uuid primary key, client_id uuid, status text, due_by timestamptz);
create table public.rfq_suppliers(rfq_id uuid, supplier_id uuid, current_accepted_quote_id uuid);
create table public.quotes(id uuid primary key default gen_random_uuid(),rfq_id uuid,supplier_id uuid,created_at timestamptz default now(),price numeric,variant_label text,source_message_id uuid);
create table public.message_log(id uuid primary key default gen_random_uuid(), client_id uuid,supplier_id uuid, direction text,body text, created_at timestamptz default now(),status text,event_key text unique);
create table public.pending_commercial_drafts(id uuid primary key,client_id uuid,supplier_id uuid,status text,question_claimed_at timestamptz,clarification_approval_id uuid);
create table public.commercial_action_intents(id uuid primary key,approved_message text,consumed_at timestamptz,action_type text,guard_snapshot jsonb default '{}');
create table public.flagged_for_review(id uuid primary key default gen_random_uuid(),client_id uuid,supplier_id uuid,rfq_id uuid,category text,reason text,raw_message text,status text,metadata jsonb);
create function public.apply_supplier_clarification_lines(uuid,uuid,uuid,text,jsonb,uuid,jsonb,integer[])
returns jsonb language sql as $$ select '{"status":"recorded"}'::jsonb $$;
create function public.record_quote_variants(uuid,uuid,uuid,text,uuid,text,jsonb)
returns setof public.quotes language sql as $$
 insert into public.quotes(rfq_id,supplier_id,source_message_id,price)
 values($1,$2,$5,($7#>>'{0,price}')::numeric) returning * $$;
create function public.claim_rfq_clarification(uuid,uuid,text) returns uuid language sql as $$
 update public.commercial_action_intents set consumed_at=now() where approved_message=$3 and consumed_at is null
 and action_type='clarify_rfq' returning id $$;
create function public.claim_commercial_message_approval(uuid,uuid,text) returns table(approval_id uuid,rfq_id uuid) language sql as $$
 update public.commercial_action_intents set consumed_at=now() where approved_message=$3 and consumed_at is null
 and action_type='acknowledge' returning id,null::uuid $$;
