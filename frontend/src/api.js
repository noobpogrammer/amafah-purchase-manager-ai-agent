import { supabase, API_URL, authorizedFetch, apiFetch, getCurrentClientId } from './supabaseClient';
export { authorizedFetch, apiFetch };

export function formatRfqDropdownLabel(rfq) {
  if (!rfq) return '';
  const parts = [];

  // Product Name
  const productName = (rfq.product_name || 'Untitled RFQ').trim();
  parts.push(productName);

  // Specs & Quantity segment: e.g. "60W, qty 30" or "60W" or "qty 30"
  const specDetails = [];
  if (rfq.specs && rfq.specs.trim()) {
    specDetails.push(rfq.specs.trim());
  }
  if (rfq.quantity !== null && rfq.quantity !== undefined && rfq.quantity !== '') {
    specDetails.push(`qty ${rfq.quantity}`);
  }
  if (specDetails.length > 0) {
    parts.push(specDetails.join(', '));
  }

  // Date/Time segment: formatted as short date+time (e.g. Sep 2, 5:34 AM)
  if (rfq.created_at) {
    try {
      const d = new Date(rfq.created_at);
      if (!isNaN(d.getTime())) {
        const dateStr = d.toLocaleDateString('en-US', { month: 'short', day: 'numeric' });
        const timeStr = d.toLocaleTimeString('en-US', { hour: 'numeric', minute: '2-digit', hour12: true });
        parts.push(`${dateStr}, ${timeStr}`);
      }
    } catch (e) {
      // ignore
    }
  }

  let label = parts.join(' — ');

  // Category segment: e.g. " (Building Materials)"
  if (rfq.category && rfq.category.trim()) {
    label += ` (${rfq.category.trim()})`;
  }

  return label;
}

export async function fetchDashboardMetrics() {
  const clientId = await getCurrentClientId();
  if (!clientId) throw new Error('Missing client_id (not authenticated)');

  const [rfqsRes, suppliersRes, quotesRes, flagsRes, recentMessagesRes] = await Promise.all([
    supabase.from('rfqs').select('id, status, created_at', { count: 'exact' }).eq('client_id', clientId),
    supabase.from('suppliers').select('id', { count: 'exact' }).eq('client_id', clientId).eq('is_active', true),
    supabase.from('quotes').select('id', { count: 'exact' }),
    supabase.from('flagged_for_review').select('id', { count: 'exact' }).eq('client_id', clientId).eq('status', 'pending'),
    supabase.from('message_log').select('*, suppliers(name)').eq('client_id', clientId).order('created_at', { ascending: false }).limit(6),
  ]);

  const activeRfqs = (rfqsRes.data || []).filter(r => r.status === 'active').length;

  return {
    totalRfqs: rfqsRes.data?.length ?? rfqsRes.count ?? 0,
    activeRfqs,
    totalSuppliers: suppliersRes.data?.length ?? suppliersRes.count ?? 0,
    totalQuotes: quotesRes.data?.length ?? quotesRes.count ?? 0,
    pendingFlags: flagsRes.data?.length ?? flagsRes.count ?? 0,
    recentMessages: recentMessagesRes.data || [],
  };
}

export async function fetchSuppliers() {
  const clientId = await getCurrentClientId();
  if (!clientId) throw new Error('Missing client_id (not authenticated)');

  const { data, error } = await supabase
    .from('suppliers')
    .select('*')
    .eq('client_id', clientId)
    .is('deleted_at', null)
    .order('created_at', { ascending: false });
  if (error) throw error;
  return data;
}

export async function createSupplier(payload) {
  const response = await authorizedFetch('/admin/suppliers', {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify(payload),
  });
  if (!response.ok) {
    const errData = await response.json().catch(() => ({}));
    throw new Error(errData.detail || 'Failed to create supplier');
  }
  const result = await response.json();
  return result.supplier;
}

export async function deleteSupplier(id) {
  const response = await authorizedFetch(`/admin/suppliers/${encodeURIComponent(id)}`, {
    method: 'DELETE',
  });
  if (!response.ok) {
    const errData = await response.json().catch(() => ({}));
    throw new Error(errData.detail || 'Failed to delete supplier');
  }
  return await response.json();
}

export async function updateSupplier(id, payload) {
  const response = await authorizedFetch(`/admin/suppliers/${encodeURIComponent(id)}`, {
    method: 'PUT',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify(payload),
  });
  if (!response.ok) {
    const errData = await response.json().catch(() => ({}));
    throw new Error(errData.detail || 'Failed to update supplier');
  }
  const result = await response.json();
  return result.supplier;
}

export async function createRFQ(payload) {
  const response = await authorizedFetch('/rfq/create', {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify({
      product_name: payload.product_name,
      category: payload.category,
      categories: payload.categories || (payload.category ? [payload.category] : []),
      targeting_mode: payload.targeting_mode || 'category',
      supplier_ids: payload.supplier_ids || [],
      specs: payload.specs,
      quantity: payload.quantity ? parseInt(payload.quantity) : null,
      last_quote: payload.last_quote !== undefined && payload.last_quote !== null && payload.last_quote !== '' ? Number(payload.last_quote) : null,
      acceptable_price_min: payload.acceptable_price_min !== undefined && payload.acceptable_price_min !== null && payload.acceptable_price_min !== '' ? Number(payload.acceptable_price_min) : null,
      acceptable_price_max: payload.acceptable_price_max !== undefined && payload.acceptable_price_max !== null && payload.acceptable_price_max !== '' ? Number(payload.acceptable_price_max) : null,
      deadline_hours: payload.deadline_hours ? parseInt(payload.deadline_hours) : 24,
      required_delivery_days: payload.required_delivery_days !== undefined && payload.required_delivery_days !== null && payload.required_delivery_days !== '' ? parseInt(payload.required_delivery_days) : null,
      require_quantity_deviation_approval: payload.require_quantity_deviation_approval ?? true,
      require_delivery_deviation_approval: payload.require_delivery_deviation_approval ?? true,
      flexibility: payload.flexibility || null,
    }),
  });
  if (!response.ok) {
    const errData = await response.json().catch(() => ({}));
    throw new Error(errData.detail || 'Failed to create RFQ');
  }
  return await response.json();
}

export async function bulkCreateRFQs(formData) {
  const response = await authorizedFetch('/rfq/bulk-create', {
    method: 'POST',
    body: formData,
  });

  if (!response.ok) {
    const errData = await response.json().catch(() => ({}));
    throw new Error(errData.detail || 'Failed to upload RFQs');
  }

  return await response.json();
}

export async function fetchRFQs() {
  const clientId = await getCurrentClientId();
  if (!clientId) throw new Error('Missing client_id (not authenticated)');

  const { data, error } = await supabase
    .from('rfqs')
    .select('*, rfq_suppliers(id, status, commercial_state, pending_revision_quote_id, current_accepted_quote_id, supplier_id, suppliers(name)), quotes(id)')
    .eq('client_id', clientId)
    .order('created_at', { ascending: false });
  if (error) throw error;
  return data;
}

export async function fetchRFQDetail(rfqId) {
  const [rfqRes, suppliersRes, quotesRes, rankingRes, constraintsRes, deliveryRes] = await Promise.all([
    supabase.from('rfqs').select('*').eq('id', rfqId).single(),
    supabase.from('rfq_suppliers').select('*, suppliers(*)').eq('rfq_id', rfqId),
    supabase.from('quotes').select('*, suppliers(name)').eq('rfq_id', rfqId).order('created_at', { ascending: false }).order('id', { ascending: false }),
    supabase.from('rfq_rankings').select('*').eq('rfq_id', rfqId).order('created_at', { ascending: false }).limit(1),
    supabase.from('rfq_negotiation_constraints').select('*').eq('rfq_id', rfqId),
    supabase
      .from('message_log')
      .select('id, supplier_id, status, sent_at, error_message, created_at')
      .eq('related_rfq_id', rfqId)
      .eq('direction', 'outbound')
      .order('created_at', { ascending: true }),
  ]);

  if (rfqRes.error) throw rfqRes.error;
  if (suppliersRes.error) throw suppliersRes.error;
  if (deliveryRes.error) throw deliveryRes.error;

  // The first outbound message for a supplier/RFQ is the initial RFQ invitation.
  // Its persistent delivery lifecycle is authoritative for whether WhatsApp
  // actually accepted the RFQ message.
  const initialDeliveryBySupplier = {};
  (deliveryRes.data || []).forEach((msg) => {
    if (msg.supplier_id && !initialDeliveryBySupplier[msg.supplier_id]) {
      initialDeliveryBySupplier[msg.supplier_id] = msg;
    }
  });

  // Include delivery recorded for multi-RFQ WhatsApp bundles. Only the first
  // RFQ has related_rfq_id in legacy message_log; the bundle item table owns
  // delivery correlation for every other RFQ included in that same message.
  const { data: bundleItemData, error: bundleError } = await supabase
    .from('supplier_message_bundle_items')
    .select('rfq_id, supplier_id, kind, status, bundle_id, supplier_message_bundles(status, sent_at)')
    .eq('rfq_id', rfqId)
    .eq('kind', 'initial_rfq')
    .order('created_at', { ascending: true });
  if (bundleError) throw bundleError;
  const initialBundleBySupplier = {};
  (bundleItemData || []).forEach((item) => {
    const linked = item.supplier_message_bundles;
    if (item.supplier_id && item.status === 'sent' && linked?.status === 'sent' && linked?.sent_at
        && !initialBundleBySupplier[item.supplier_id]) {
      initialBundleBySupplier[item.supplier_id] = linked;
    }
  });

  const suppliers = (suppliersRes.data || []).map((item) => {
    const delivery = initialDeliveryBySupplier[item.supplier_id] || null;
    const bundleDelivery = initialBundleBySupplier[item.supplier_id] || null;
    return {
      ...item,
      delivery_status: bundleDelivery?.status || delivery?.status || null,
      delivery_sent_at: bundleDelivery?.sent_at || delivery?.sent_at || null,
      delivery_error: delivery?.error_message || null,
      delivery_message_log_id: delivery?.id || null,
    };
  });

  // Keep immutable quote history, but expose only one current effective offer
  // per supplier + variant to comparison/ranking UI. A terse revision that only
  // changes price inherits previously persisted delivery/quality terms.
  const quoteHistory = quotesRes.data || [];
  const resolvedResponse = await authorizedFetch(`/rfq/${encodeURIComponent(rfqId)}/current-offers`);
  if (!resolvedResponse.ok) throw new Error('Could not load the current supplier offers.');
  const { offers, price_policy: pricePolicy, buyer_reviews: buyerReviews } = await resolvedResponse.json();
  const supplierLifecycle = new Map(suppliers.map(supplier => [supplier.supplier_id, supplier]));
  const effectiveQuotes = (offers || []).map(offer => {
    const lifecycle = supplierLifecycle.get(offer.supplier_id);
    const state = lifecycle?.commercial_state || 'unaccepted';
    return { ...offer, commercial_state: state,
      is_pending_revision: state === 'revision_pending' && lifecycle?.pending_revision_quote_id === offer.id,
      is_current_accepted: offer.is_current_accepted === true && state === 'accepted' && lifecycle?.current_accepted_quote_id === offer.id };
  });

  return {
    rfq: { ...rfqRes.data, negotiation_price_policy: pricePolicy },
    suppliers,
    quotes: effectiveQuotes,
    buyerReviews: buyerReviews || [],
    quoteHistory,
    ranking: rankingRes.data?.[0] || null,
    constraints: constraintsRes.data || [],
  };
}

export async function triggerAIRanking(rfqId) {
  const response = await authorizedFetch(`/rfq/${rfqId}/rank`, {
    method: 'POST',
  });
  if (!response.ok) {
    const errData = await response.json().catch(() => ({}));
    throw new Error(errData.detail || 'Failed to trigger AI ranking');
  }
  return await response.json();
}

export async function fetchMessages(supplierId = null, rfqId = null) {
  const clientId = await getCurrentClientId();
  if (!clientId) throw new Error('Missing client_id (not authenticated)');

  let query = supabase
    .from('message_log')
    .select('*, suppliers(name, phone_number), rfqs(product_name)')
    .eq('client_id', clientId)
    .order('created_at', { ascending: true });

  if (supplierId) query = query.eq('supplier_id', supplierId);
  if (rfqId) query = query.eq('related_rfq_id', rfqId);

  const { data, error } = await query;
  if (error) throw error;
  return data;
}

export async function fetchFlags() {
  const clientId = await getCurrentClientId();
  if (!clientId) throw new Error('Missing client_id (not authenticated)');

  const { data, error } = await supabase
    .from('flagged_for_review')
    .select('*, suppliers(name, phone_number), rfqs(product_name)')
    .eq('client_id', clientId)
    .order('created_at', { ascending: false });
  if (error) throw error;
  return data;
}

export async function resolveFlag(flagId) {
  const response = await authorizedFetch(`/flags/${flagId}/resolve`, {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
  });
  if (!response.ok) {
    const errData = await response.json().catch(() => ({}));
    throw new Error(errData.detail || `Failed to resolve flag: ${response.statusText}`);
  }
  return await response.json();
}

export async function respondToFlag(flagId, responseText, sendToSupplier = true) {
  const response = await authorizedFetch(`/flags/${flagId}/respond`, {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify({ response: responseText, send_to_supplier: sendToSupplier }),
  });
  if (!response.ok) {
    const errData = await response.json().catch(() => ({}));
    const error = new Error(errData.detail || 'Instruction request could not be accepted');
    error.status = response.status;
    throw error;
  }
  return await response.json();
}

export async function authorizeNegotiationTradeoff(flagId, { dimension, decision, constraints = {}, resume_negotiation = true }) {
  const response = await authorizedFetch(`/flags/${flagId}/negotiation-authorization`, {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify({ dimension, decision, constraints, resume_negotiation }),
  });
  if (!response.ok) {
    const errData = await response.json().catch(() => ({}));
    throw new Error(errData.detail || 'Failed to process negotiation authorization');
  }
  return await response.json();
}


export async function closeRFQ(rfqId, status = 'closed') {
  const response = await authorizedFetch(`/rfq/${rfqId}/close?status=${status}`, {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
  });
  if (!response.ok) {
    const errData = await response.json().catch(() => ({}));
    throw new Error(errData.detail || `Failed to close RFQ: ${response.statusText}`);
  }
  return await response.json();
}

export async function fetchRFQsAudit() {
  const response = await authorizedFetch('/rfqs/audit');
  if (!response.ok) {
    const errData = await response.json().catch(() => ({}));
    throw new Error(errData.detail || `Failed to fetch RFQ audit: ${response.statusText}`);
  }
  return await response.json();
}

export async function fetchCategories() {
  const clientId = await getCurrentClientId();
  if (!clientId) throw new Error('Missing client_id (not authenticated)');

  // Categories can enter the system in three ways:
  // 1) the managed categories table,
  // 2) supplier imports (supplier.category[]), and
  // 3) RFQs created/imported directly in the database.
  // Use the union so Manage Categories and RFQ creation always reflect reality.
  const [categoryRes, supplierRes, rfqRes] = await Promise.all([
    supabase
      .from('categories')
      .select('name')
      .eq('client_id', clientId),
    supabase
      .from('suppliers')
      .select('category')
      .eq('client_id', clientId)
      .is('deleted_at', null),
    supabase
      .from('rfqs')
      .select('category, categories')
      .eq('client_id', clientId),
  ]);

  if (categoryRes.error) throw categoryRes.error;
  if (supplierRes.error) throw supplierRes.error;
  if (rfqRes.error) throw rfqRes.error;

  const all = new Set();

  (categoryRes.data || []).forEach((row) => {
    const name = (row.name || '').trim();
    if (name) all.add(name);
  });

  (supplierRes.data || []).forEach((row) => {
    (Array.isArray(row.category) ? row.category : []).forEach((raw) => {
      const name = String(raw || '').trim();
      if (name) all.add(name);
    });
  });

  (rfqRes.data || []).forEach((row) => {
    const values = Array.isArray(row.categories) && row.categories.length
      ? row.categories
      : [row.category];
    values.forEach((raw) => {
      const name = String(raw || '').trim();
      if (name) all.add(name);
    });
  });

  return Array.from(all).sort((a, b) => a.localeCompare(b, undefined, { sensitivity: 'base' }));
}

export async function createCustomCategory(categoryName) {
  const cleanName = (categoryName || '').trim();
  if (!cleanName) throw new Error('Category name cannot be empty');

  // Insert into categories table in Supabase
  const clientId = await getCurrentClientId();
  if (!clientId) throw new Error('Missing client_id (not authenticated)');

  const { data, error } = await supabase
    .from('categories')
    .insert({
      client_id: clientId,
      name: cleanName,
    })
    .select();

  if (error && error.code !== '23505') {
    throw error;
  }

  return cleanName;
}

export async function deleteCategory(categoryName) {
  const clean = (categoryName || '').trim();
  if (!clean) throw new Error('Category name cannot be empty');

  const response = await authorizedFetch(`/admin/categories/${encodeURIComponent(clean)}`, {
    method: 'DELETE',
  });
  if (!response.ok) {
    const errData = await response.json().catch(() => ({}));
    throw new Error(errData.detail || 'Failed to delete category');
  }
  return await response.json();
}

export async function createInviteToken({ role = 'member', email = null }) {
  const response = await authorizedFetch('/admin/invite', {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify({ role, email }),
  });
  if (!response.ok) {
    const errData = await response.json().catch(() => ({}));
    throw new Error(errData.detail || 'Failed to generate invitation link');
  }
  return await response.json();
}

export async function validateInviteToken(token) {
  console.log('[api] Validating invite token:', token);

  // 1. Direct query via Supabase with anon RLS policy (fast & resilient against SPA routing)
  try {
    const { data, error } = await supabase
      .from('invite_tokens')
      .select('client_id, role, used_at, expires_at')
      .eq('token', token)
      .maybeSingle();

    if (!error && data) {
      if (data.used_at) {
        console.warn('[api] Token is already used:', data);
        throw new Error('This invitation link has already been used');
      }
      if (data.expires_at && new Date(data.expires_at) < new Date()) {
        console.warn('[api] Token has expired:', data);
        throw new Error('This invitation link has expired');
      }
      console.log('[api] Token validated successfully via Supabase:', data);
      return {
        status: 'valid',
        client_id: data.client_id,
        role: data.role || 'member',
      };
    }

    if (!error && !data) {
      console.warn('[api] No token matching in Supabase');
      throw new Error('Invitation link not found or invalid');
    }

    if (error) {
      console.warn('[api] Supabase query error:', error);
    }
  } catch (sbErr) {
    if (sbErr.message && (sbErr.message.includes('already been used') || sbErr.message.includes('expired') || sbErr.message.includes('not found'))) {
      throw sbErr;
    }
    console.warn('[api] Supabase direct query failed, falling back to backend endpoint:', sbErr);
  }

  // 2. Fallback to backend API endpoint
  try {
    const response = await apiFetch(`/invite/${encodeURIComponent(token)}`);
    const contentType = response.headers.get('content-type') || '';
    if (response.ok && contentType.includes('application/json')) {
      const data = await response.json();
      console.log('[api] Token validated successfully via backend:', data);
      return data;
    }
    if (!response.ok && contentType.includes('application/json')) {
      const errData = await response.json().catch(() => ({}));
      throw new Error(errData.detail || `Validation error (${response.status})`);
    }
  } catch (apiErr) {
    console.error('[api] Both Supabase and backend validation failed:', apiErr);
    throw apiErr;
  }

  throw new Error('Invitation link not found or invalid');
}

export async function claimInviteToken(token) {
  console.log('[api] Claiming invite token:', token);
  try {
    const { error } = await supabase
      .from('invite_tokens')
      .update({ used_at: new Date().toISOString() })
      .eq('token', token);
    if (!error) {
      console.log('[api] Token claimed successfully via Supabase');
      return { status: 'claimed' };
    }
  } catch (err) {
    console.warn('[api] Supabase claim failed, trying backend endpoint:', err);
  }

  try {
    const response = await apiFetch(`/invite/${encodeURIComponent(token)}/claim`, {
      method: 'POST',
    });
    if (response.ok) {
      return await response.json();
    }
  } catch (e) {
    console.warn('[api] Backend claim failed:', e);
  }

  return { status: 'claimed' };
}

export async function downloadDailyReport(dateStr) {
  const response = await authorizedFetch(`/reports/daily?date=${encodeURIComponent(dateStr)}`);
  const contentType = response.headers.get('content-type') || '';
  if (contentType.includes('application/json')) {
    const data = await response.json();
    if (!response.ok) {
      throw new Error(data.detail || data.message || 'Failed to generate report');
    }
    return { type: 'json', data };
  }
  if (!response.ok) {
    const text = await response.text();
    throw new Error(text || `Failed to generate report (${response.status})`);
  }
  const blob = await response.blob();
  return { type: 'blob', blob, filename: `Daily_Procurement_Report_${dateStr}.docx` };
}

export async function fetchRFQActivity(rfqId) {
  const response = await authorizedFetch(`/rfq/${encodeURIComponent(rfqId)}/activity`);
  if (!response.ok) {
    const errData = await response.json().catch(() => ({}));
    throw new Error(errData.detail || `Failed to fetch activity (${response.status})`);
  }
  return await response.json();
}

export async function fetchDeliveryIssues(page = 1, limit = 50) {
  const response = await authorizedFetch(`/admin/delivery-issues?page=${page}&limit=${limit}`);
  if (!response.ok) {
    const errData = await response.json().catch(() => ({}));
    throw new Error(errData.detail || `Failed to fetch delivery issues (${response.status})`);
  }
  return await response.json();
}




export async function resolveFinalQuoteDecision(flagId, decision) {
  const response = await authorizedFetch(`/flags/${flagId}/final-quote-decision`, {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify({ decision }),
  });
  if (!response.ok) {
    const errData = await response.json().catch(() => ({}));
    throw new Error(errData.detail || 'Failed to resolve final quote decision');
  }
  return await response.json();
}

export async function verifyPriceComparison(flagId) {
  const response = await authorizedFetch(`/flags/${encodeURIComponent(flagId)}/verify-price`, {method:'POST'});
  if (!response.ok) throw new Error((await response.json()).detail || 'Could not verify price comparison');
  return response.json();
}


export async function decideBuyerFinalOffer(rfqId, reviewId, decision, counterPrice = null) {
  const response = await authorizedFetch(`/rfq/${encodeURIComponent(rfqId)}/buyer-reviews/${encodeURIComponent(reviewId)}/decision`, {
    method: 'POST', headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify({ decision, counter_price: counterPrice }),
  });
  const result = await response.json().catch(() => ({}));
  if (!response.ok) throw new Error(result.detail || 'Could not save buyer decision');
  return result;
}

export async function approveOfferDeviation(rfqId, quoteId, dimension, snapshot, action = "approve", instruction) {
  const response = await authorizedFetch(`/rfq/${encodeURIComponent(rfqId)}/offers/${encodeURIComponent(quoteId)}/approve-deviation`, {
    method: 'POST', headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify({ dimension, offer_snapshot: snapshot, action, instruction }),
  });
  const result = await response.json();
  if (!response.ok) throw new Error(result.detail || 'Could not approve these terms.');
  return result;
}
