"""
Authenticated OpenClaw bridge for the procurement backend.

OpenClaw owns supplier conversation flow. This router exposes a small,
deterministic tool surface over the existing procurement logic and Supabase
state. It intentionally does not expose arbitrary SQL or direct WhatsApp send.
"""

from __future__ import annotations

import hmac
import json
import rfq_deviations
import buyer_quote_reviews
import logging
import math
import os
import re
from uuid import UUID
from typing import Optional, List, Dict, Any, Literal

from fastapi import APIRouter, Header, HTTPException
from pydantic import BaseModel, Field

import db
import negotiation_engine
from commercial_policy import price_policy, price_anomaly, validate_terms, apply_constraints, delivery_wording_review
import requests
from supplier_message_planner import validate_multi_rfq_quotes, AmbiguousSupplierQuote


logger = logging.getLogger(__name__)

# OpenClaw analysis: structured extraction and advisory rankings.
# These helpers request analysis only; commercial authority is enforced below.
def _request_openclaw_analysis(operation: str, data: dict, schema: dict) -> dict:
    base = os.getenv("OPENCLAW_BASE_URL", "").rstrip("/")
    key = os.getenv("OPENCLAW_TOOL_API_KEY", "").strip()
    if not base or not key:
        raise RuntimeError("OpenClaw analysis is not configured")
    response = requests.post(
        f"{base}/internal/procurement/analyze",
        headers={"X-OpenClaw-Key": key},
        json={"operation": operation, "data": data, "schema": schema},
        timeout=120,
    )
    response.raise_for_status()
    payload = response.json()
    if payload.get("ok") is not True or not isinstance(payload.get("result"), dict):
        raise ValueError("Invalid OpenClaw analysis response")
    return payload["result"]

class CommercialPriceInfo(BaseModel):
    amount: Optional[float] = None
    currency: Optional[str] = "AED"
    per_unit: Optional[bool] = None

class CommercialDeliveryInfo(BaseModel):
    days: Optional[int] = None
    unit: Optional[str] = "calendar_days"

class CommercialQuantityInfo(BaseModel):
    value: Optional[int] = None
    minimum_order_quantity: Optional[int] = None

class CommercialSpecificationInfo(BaseModel):
    alternative: Optional[str] = None

class CommercialPaymentTermsInfo(BaseModel):
    text: Optional[str] = None

class CommercialTradeoffInfo(BaseModel):
    present: bool = False
    dimension: Optional[str] = None  # "price", "delivery", "quantity", "specification", "payment", "other"
    condition_text: Optional[str] = None

class CommercialParseResult(BaseModel):
    intent: str = "other"  # "quote_update", "conditional_offer", "clarification", "rejection", "final_offer", "availability_update", "other"
    routing_intent: Literal["NEW_QUOTE", "REVISION", "NEGOTIATION_REPLY", "UNKNOWN"] = "UNKNOWN"
    price: Optional[CommercialPriceInfo] = None
    delivery: Optional[CommercialDeliveryInfo] = None
    quantity: Optional[CommercialQuantityInfo] = None
    specification: Optional[CommercialSpecificationInfo] = None
    payment_terms: Optional[CommercialPaymentTermsInfo] = None
    tradeoff: Optional[CommercialTradeoffInfo] = None
    supplier_final: bool = False
    explicit_product_reference: Optional[str] = None
    confidence: float = 1.0

def _fallback_parse_commercial_message(message_text: str, candidate_rfqs: Optional[list] = None) -> CommercialParseResult:
    text = (message_text or "").strip()
    if not text:
        return CommercialParseResult(intent="other", confidence=0.0)

    res = CommercialParseResult(intent="other", confidence=0.9)

    # 1. Price extraction
    price_val = None
    per_unit = bool(re.search(r"\b(?:per\s*(?:pc|piece|unit|item|nos?)|each|/\s*(?:pc|piece|unit))\b", text, re.I))

    p_match = re.search(r"(?:aed|dhs?|dirhams?)\s*(\d+(?:\.\d+)?)", text, re.I)
    if not p_match:
        p_match = re.search(r"(\d+(?:\.\d+)?)\s*(?:aed|dhs?|dirhams?)", text, re.I)
    if not p_match:
        p_match = re.search(r"\b(?:i\s+can\s+do|can\s+do|offer|price\s*is|rate\s*is|final\s*is|final)\s*(\d+(?:\.\d+)?)\b", text, re.I)
    if not p_match:
        p_match = re.search(r"^\s*(\d+(?:\.\d+)?)\s*(?:if\b|,|\.|$)", text, re.I)

    if p_match:
        try:
            pv = float(p_match.group(1))
            if pv > 0 and not math.isnan(pv) and not math.isinf(pv):
                price_val = pv
                res.price = CommercialPriceInfo(amount=pv, currency="AED", per_unit=per_unit)
                res.intent = "quote_update"
        except Exception:
            pass

    # 2. Delivery extraction
    deliv_days = None
    deliv_unit = "calendar_days"
    d_match = re.search(r"(\d+)[-\s]*(?:working|business)[-\s]*days?", text, re.I)
    if d_match:
        deliv_days = int(d_match.group(1))
        deliv_unit = "working_days"
    else:
        d_match = re.search(r"(?:ready\s+in|lead\s*time\s*(?:around|is|of)?|delivery\s+(?:in|is|of)?|\b)(\d+)[-\s]*days?", text, re.I)
        if d_match:
            deliv_days = int(d_match.group(1))
        else:
            w_match = re.search(r"(?:lead\s*time\s*(?:around|is|of)?|ready\s+in|in)?\s*(?:one|1)\s*week", text, re.I)
            if w_match:
                deliv_days = 7
            else:
                w_match2 = re.search(r"(\d+)\s*weeks?", text, re.I)
                if w_match2:
                    deliv_days = int(w_match2.group(1)) * 7

    if deliv_days is not None and 0 < deliv_days <= 365:
        res.delivery = CommercialDeliveryInfo(days=deliv_days, unit=deliv_unit)

    # 3. Quantity extraction
    qty_val = None
    moq_val = None
    moq_match = re.search(r"\b(?:moq|minimum\s+order\s+quantity)\s*(?:is|of|:)?\s*(\d+)\b", text, re.I)
    if moq_match:
        moq_val = int(moq_match.group(1))

    qty_match = re.search(r"\b(?:take|order|buy)\s*(\d+)\s*(?:pcs|pieces|units|nos)?\b", text, re.I)
    if qty_match:
        qty_val = int(qty_match.group(1))
    elif not moq_val:
        qty_match2 = re.search(r"\b(\d+)\s*(?:pcs|pieces|units|nos)\b", text, re.I)
        if qty_match2 and (not p_match or qty_match2.group(1) != p_match.group(1)):
            qty_val = int(qty_match2.group(1))

    if qty_val or moq_val:
        res.quantity = CommercialQuantityInfo(value=qty_val, minimum_order_quantity=moq_val)

    # 4. Specification extraction
    spec_match = re.search(r"\b(?:alternative\s+brand|substitute\s+brand|brand)\s*(?::\s*|\s+)([A-Za-z0-9\s]+?)(?:\s+at|\s+for|\s+with|$|\.|\,)", text, re.I)
    if not spec_match:
        spec_match = re.search(r"\b(?:alternative|substitute)\s*(?::\s*|\s+)([A-Za-z0-9\s]+?)(?:\s+at|\s+for|\s+with|$|\.|\,)", text, re.I)
    if spec_match:
        spec_alt = spec_match.group(1).strip()
        res.specification = CommercialSpecificationInfo(alternative=spec_alt)
    elif re.search(r"\b(?:another\s+model\s+instead|different\s+model)\b", text, re.I):
        res.specification = CommercialSpecificationInfo(alternative="another model")

    # 5. Payment terms extraction
    pay_match = re.search(r"\b(\d+%\s*advance(?:\s+against\s+\w+)?)\b", text, re.I)
    if pay_match:
        res.payment_terms = CommercialPaymentTermsInfo(text=pay_match.group(1))
    elif re.search(r"\b(advance\s*payment|cash\s*on\s*delivery|cod|lc|bank\s*transfer)\b", text, re.I):
        m_p = re.search(r"\b(advance\s*payment|cash\s*on\s*delivery|cod|lc|bank\s*transfer)\b", text, re.I)
        res.payment_terms = CommercialPaymentTermsInfo(text=m_p.group(1))

    # 6. Tradeoff detection
    # Delivery conditional check
    cond_deliv = re.search(r"\b(?:if\s+(?:you\s+(?:can\s+)?)?(?:accept|allow|take|do)\s+(\d+)\s*(?:days?|working\s*days?)|if\s+delivery\s+is\s+(\d+)\s*(?:days?|working\s*days?)|can\s+reduce.*if\s+(?:delivery\s+is\s+)?(\d+)\s*days?|(\d+)\s*days?\s*delivery|(\d+)-day\s*delivery)\b", text, re.I)
    if cond_deliv or (re.search(r"\bif\b", text, re.I) and deliv_days is not None and price_val is not None):
        res.tradeoff = CommercialTradeoffInfo(
            present=True,
            dimension="delivery",
            condition_text=f"{deliv_days}-day delivery" if deliv_days else "delivery condition"
        )
        res.intent = "conditional_offer"
    elif qty_val or moq_val or re.search(r"\b(?:if\s+you\s+(?:can\s+)?(?:take|order|buy)|moq)\b", text, re.I):
        if re.search(r"\b(?:if|moq)\b", text, re.I):
            res.tradeoff = CommercialTradeoffInfo(
                present=True,
                dimension="quantity",
                condition_text=f"{qty_val or moq_val} units" if (qty_val or moq_val) else "quantity condition"
            )
            res.intent = "conditional_offer"
    elif res.specification and res.specification.alternative:
        res.tradeoff = CommercialTradeoffInfo(
            present=True,
            dimension="specification",
            condition_text=res.specification.alternative
        )
        res.intent = "conditional_offer"
    elif res.payment_terms and res.payment_terms.text:
        res.tradeoff = CommercialTradeoffInfo(
            present=True,
            dimension="payment",
            condition_text=res.payment_terms.text
        )
        res.intent = "conditional_offer"

    # 7. Supplier final detection
    if re.search(r"\b(?:final\s*price|best\s*and\s*final|cannot\s*go\s*lower|rock\s*bottom|final\s*offer|my\s*last\s*price|take\s*it\s*or\s*leave\s*it|final\s*\d+)\b", text, re.I):
        res.supplier_final = True
        if res.intent == "quote_update":
            res.intent = "final_offer"

    # 8. Routing-only intent classification.
    # This never chooses an RFQ. It only helps deterministic routing narrow the
    # database-backed candidate set in main.py.
    revision_signal = re.search(
        r"\b(?:revised|revision|updated\s+(?:quote|price|rate)|new\s+(?:quote|price|rate)|"
        r"our\s+new\s+rate|changed\s+(?:price|rate)|lower(?:ed)?\s+(?:it\s+)?to)\b",
        text,
        re.I,
    )
    negotiation_signal = re.search(
        r"\b(?:i\s+can\s+do|we\s+can\s+do|can\s+do|best\s+(?:i|we)\s+can\s+do|"
        r"best\s+price|best\s+and\s+final|final(?:\s+(?:price|offer))?|\d+(?:\.\d+)?\s+final|"
        r"cannot\s+go\s+lower|can't\s+go\s+lower|can(?:not|'t)\s+accept|deal|meet\s+you\s+at)\b",
        text,
        re.I,
    )

    if revision_signal:
        res.routing_intent = "REVISION"
    elif negotiation_signal:
        res.routing_intent = "NEGOTIATION_REPLY"
    elif price_val is not None or deliv_days is not None or res.intent in {"quote_update", "conditional_offer"}:
        res.routing_intent = "NEW_QUOTE"
    else:
        res.routing_intent = "UNKNOWN"

    # 9. Explicit product reference check
    if candidate_rfqs:
        for entry in candidate_rfqs:
            r_obj = entry.get("rfqs", entry) if isinstance(entry, dict) else entry
            p_name = r_obj.get("product_name") if isinstance(r_obj, dict) else None
            if p_name and p_name.lower() in text.lower():
                res.explicit_product_reference = p_name
                break

    return res

class MultiRFQQuoteItem(BaseModel):
    prior_quote_id: Optional[str] = None
    revision_excerpt: Optional[str] = None
    clarification_question_id: Optional[str] = None
    candidate_rfq_id: Optional[str] = None
    product_reference: Optional[str] = None
    quantity: Optional[int] = None
    price: Optional[float] = None
    variant_label: Optional[str] = None
    delivery_time: Optional[str] = None
    quality_notes: Optional[str] = None
    supplier_final: bool = False
    is_available: bool = True
    confidence: float = 0.0

class MultiRFQQuoteParseResult(BaseModel):
    items: List[MultiRFQQuoteItem] = Field(default_factory=list)

def parse_commercial_message(message_text: str, candidate_rfqs: Optional[list] = None) -> Dict[str, Any]:
    if not message_text or not message_text.strip():
        return CommercialParseResult(intent="other", confidence=0.0).model_dump()
    try:
        result = CommercialParseResult.model_validate(_request_openclaw_analysis("commercial_parse", {
            "message": message_text, "candidate_rfqs": candidate_rfqs or [],
        }, CommercialParseResult.model_json_schema()))
        if result.price and result.price.amount is not None:
            if not math.isfinite(result.price.amount) or result.price.amount <= 0:
                result.price = None
                result.confidence = 0.5
        if result.delivery and result.delivery.days is not None:
            if result.delivery.days <= 0 or result.delivery.days > 365:
                result.delivery = None
        if result.quantity and result.quantity.value is not None and result.quantity.value <= 0:
            result.quantity.value = None
        deterministic = _fallback_parse_commercial_message(message_text, candidate_rfqs)
        if deterministic.routing_intent in {"REVISION", "NEGOTIATION_REPLY"}:
            result.routing_intent = deterministic.routing_intent
        return result.model_dump()
    except (requests.RequestException, ValueError, RuntimeError):
        # Preserve the existing deterministic fallback; it cannot grant buyer authority.
        logger.warning("OpenClaw commercial parsing unavailable; using deterministic extraction")
        return _fallback_parse_commercial_message(message_text, candidate_rfqs).model_dump()

def parse_multi_rfq_quotes(
    message_text: str,
    candidate_rfqs: Optional[list] = None,
    invitation_evidence: Optional[list] = None,
    clarification_evidence: Optional[dict] = None,
    *,
    conversation_history: Optional[list] = None,
    earlier_offers: Optional[list] = None,
) -> Dict[str, Any]:
    candidates = []
    for entry in candidate_rfqs or []:
        rfq = entry.get("rfqs", entry) if isinstance(entry, dict) else None
        if not isinstance(rfq, dict) or not rfq.get("id"):
            continue
        candidates.append({"rfq_id": str(rfq["id"]), "product_name": rfq.get("product_name"),
            "specs": rfq.get("specs"), "quantity": rfq.get("quantity"),
            "item_number": rfq.get("item_number"), "reference": rfq.get("reference") or str(rfq["id"])[:8]})
    if not message_text or not message_text.strip() or not candidates or (len(candidates) < 2 and not clarification_evidence):
        return {"items": []}
    try:
        parsed = MultiRFQQuoteParseResult.model_validate(_request_openclaw_analysis("multi_rfq_quote_parser", {
            "message": message_text, "candidate_rfqs": candidates, "invitation_evidence": invitation_evidence or [], "clarification_evidence": clarification_evidence,
            "conversation_history": conversation_history or [],
            "earlier_offers": earlier_offers or [],
        }, MultiRFQQuoteParseResult.model_json_schema()))
        allowed_ids = {c["rfq_id"] for c in candidates}
        clean = []
        for item in parsed.items:
            row = item.model_dump()
            if str(row.get("candidate_rfq_id") or "") not in allowed_ids:
                row["candidate_rfq_id"] = None
            price = row.get("price")
            if price is not None and (not math.isfinite(price) or price <= 0):
                row["price"] = None
            clean.append(row)
        return {"items": clean}
    except (requests.RequestException, ValueError, RuntimeError):
        logger.warning("OpenClaw multi-item parsing unavailable; no quotes mapped")
        return {"items": []}

class RankedQuote(BaseModel):
    quote_id: str
    rank: int = Field(ge=1)
    summary: str = ""

class QuoteRanking(BaseModel):
    best_quote_id: str
    reasoning: str
    ranking: list[RankedQuote]

def rank_quotes(rfq_details: str, quotes_summary: str) -> dict:
    # main.generate_ranking additionally validates every returned ID against actual quotes.
    result = _request_openclaw_analysis("quote_ranking", {"rfq_details": rfq_details, "quotes_summary": quotes_summary},
        QuoteRanking.model_json_schema())
    return QuoteRanking.model_validate(result).model_dump()

# Authenticated tools called by OpenClaw.
router = APIRouter(prefix="/openclaw", tags=["openclaw"])


def _require_openclaw_key(x_openclaw_key: Optional[str] = Header(default=None)) -> None:
    expected = os.getenv("OPENCLAW_TOOL_API_KEY", "")
    if not expected:
        raise HTTPException(
            status_code=503,
            detail="OPENCLAW_TOOL_API_KEY is not configured on the backend.",
        )
    if not x_openclaw_key or not hmac.compare_digest(x_openclaw_key, expected):
        raise HTTPException(status_code=401, detail="Invalid OpenClaw tool key.")


def _get_supplier_for_client(client_id: str, supplier_id: Optional[str], phone_number: Optional[str]) -> dict:
    supplier = None
    if supplier_id:
        res = (
            db.supabase.table("suppliers")
            .select("*")
            .eq("id", supplier_id)
            .eq("client_id", client_id)
            .eq("is_active", True)
            .is_("deleted_at", "null")
            .limit(1)
            .execute()
        )
        supplier = res.data[0] if res.data else None
    elif phone_number:
        try:
            supplier = db.get_supplier_by_phone(client_id, phone_number)
        except db.AmbiguousSupplierPhoneError as exc:
            raise HTTPException(status_code=409, detail={
                "code": "AMBIGUOUS_SUPPLIER_PHONE",
                "message": str(exc),
            }) from exc

    if not supplier:
        raise HTTPException(status_code=404, detail="Active supplier not found for this client.")
    if supplier.get("is_active") is False or supplier.get("deleted_at") is not None:
        raise HTTPException(status_code=409, detail="Supplier is inactive or deleted; automated actions are disabled.")
    return supplier


def _get_rfq_and_verify_link(client_id: str, supplier_id: str, rfq_id: str) -> dict:
    rfq = db.get_rfq_by_id(rfq_id, client_id=client_id)
    if not rfq:
        raise HTTPException(status_code=404, detail="RFQ not found for this client.")

    link = (
        db.supabase.table("rfq_suppliers")
        .select("id,status,negotiation_attempts")
        .eq("rfq_id", rfq_id)
        .eq("supplier_id", supplier_id)
        .limit(1)
        .execute()
    )
    if not link.data:
        raise HTTPException(status_code=403, detail="Supplier is not linked to this RFQ.")
    return rfq


def _supplier_bundle_scope(client_id: str, supplier_id: str, reply_to_message_id: Optional[str] = None) -> dict:
    """Supplier identity + persisted invitation lineage; no latest-only authority."""
    bundles = (db.supabase.table("supplier_message_bundles")
        .select("id,external_message_id,created_at")
        .eq("client_id", client_id).eq("supplier_id", supplier_id)
        .eq("kind", "initial_rfq").eq("status", "sent")
        .order("created_at", desc=True).limit(30).execute().data or [])
    records = []
    for bundle in bundles:
        items = (db.supabase.table("supplier_message_bundle_items")
            .select("rfq_id").eq("bundle_id", bundle["id"])
            .eq("client_id", client_id).eq("supplier_id", supplier_id).execute().data or [])
        records.append({"bundle_id": bundle["id"], "external_message_id": bundle.get("external_message_id"),
                        "rfq_ids": sorted({row["rfq_id"] for row in items})})
    matching = [r for r in records if reply_to_message_id and
                r["external_message_id"] == reply_to_message_id]
    if matching:
        return {"mode": "stanza", "rfq_ids": matching[0]["rfq_ids"],
                "bundle_id": matching[0]["bundle_id"], "bundles": matching}
    return {"mode": "session", "rfq_ids": sorted({i for r in records for i in r["rfq_ids"]}),
            "bundle_id": None, "bundles": records}


def _require_current_bundle_rfq(client_id: str, supplier_id: str, rfq_id: str,
                                reply_to_message_id: Optional[str] = None) -> dict:
    scope = _supplier_bundle_scope(client_id, supplier_id, reply_to_message_id)
    if scope["mode"] == "stanza" and rfq_id not in scope["rfq_ids"]:
        raise HTTPException(status_code=409, detail="RFQ not in the quoted WhatsApp invitation bundle.")
    if scope["mode"] == "session" and scope["rfq_ids"] and rfq_id not in scope["rfq_ids"]:
        raise HTTPException(status_code=409, detail="RFQ not in the supplier's recorded invitation history.")
    if scope["mode"] == "session" and scope["rfq_ids"]:
        selected = db.get_rfq_by_id(rfq_id, client_id=client_id)
        active = db.get_open_rfqs_for_supplier(supplier_id)
        duplicates = [r.get("rfqs") or {} for r in active if
                      (r.get("rfqs") or {}).get("client_id") == client_id and
                      (r.get("rfqs") or {}).get("id") in scope["rfq_ids"] and
                      (r.get("rfqs") or {}).get("product_name", "").strip().lower() ==
                      (selected or {}).get("product_name", "").strip().lower()]
        if len(duplicates) > 1:
            raise HTTPException(status_code=409, detail="Identical active RFQs across invitations; ask supplier to reply to the intended invitation.")
    return scope


def _historical_price_benchmarks(client_id: str, rfq: dict) -> list[dict]:
    """Advisory-only cross-supplier comparisons, excluding current RFQ."""
    import re as _re
    def norm(value):
        return " ".join(_re.findall(r"[a-z0-9]+", str(value or "").lower()))
    target_name = norm(rfq.get("product_name"))
    target_specs = norm(rfq.get("specs"))
    if not target_name:
        return []
    prior = (db.supabase.table("rfqs")
        .select("id,product_name,specs,quantity,required_delivery_days,acceptable_price_min,acceptable_price_max,created_at")
        .eq("client_id", client_id).neq("id", rfq["id"])
        .order("created_at", desc=True).limit(150).execute())
    matches = []
    for old in prior.data or []:
        if norm(old.get("product_name")) != target_name:
            continue
        if target_specs and norm(old.get("specs")) != target_specs:
            continue
        if rfq.get("quantity") and old.get("quantity") and int(rfq["quantity"]) != int(old["quantity"]):
            continue
        current_days, old_days = rfq.get("required_delivery_days"), old.get("required_delivery_days")
        if current_days is not None and old_days is not None and int(current_days) != int(old_days):
            continue
        qs = (db.supabase.table("quotes")
              .select("price,supplier_id,created_at,is_accepted")
              .eq("rfq_id", old["id"]).eq("is_available", True)
              .order("created_at", desc=True).limit(5).execute())
        for q in qs.data or []:
            if q.get("price") is not None:
                matches.append({"source_rfq_id": old["id"],
                                "supplier_id": q.get("supplier_id"),
                                "historical_quote_aed": q["price"],
                                "accepted": q.get("is_accepted"),
                                "quoted_at": q.get("created_at"),
                                "benchmark_only": True})
        if len(matches) >= 12:
            break
    return matches[:12]


class SupplierContextRequest(BaseModel):
    client_id: str
    supplier_id: Optional[str] = None
    phone_number: Optional[str] = None
    history_limit: int = Field(default=0, ge=0, le=50)


class QuoteVariant(BaseModel):
    variant_label: Optional[str] = None
    price: Optional[float] = None
    delivery_time: Optional[str] = None
    quality_notes: Optional[str] = None
    quantity: Optional[int] = None
    is_available: bool = True


class RecordQuoteRequest(BaseModel):
    client_id: str
    supplier_id: str
    rfq_id: str
    variants: list[QuoteVariant]
    raw_message: Optional[str] = None
    source_message_id: Optional[str] = None
    confidence: str = "high"
    reply_to_message_id: Optional[str] = None


class MarkUnavailableRequest(BaseModel):
    client_id: str
    supplier_id: str
    rfq_id: str
    raw_message: Optional[str] = None
    source_message_id: Optional[str] = None
    reason: Optional[str] = None


class NegotiationDecisionRequest(BaseModel):
    client_id: str
    supplier_id: str
    rfq_id: str
    supplier_quote: float = Field(gt=0)
    raw_message: Optional[str] = None
    extracted_delivery: Optional[str] = None
    extracted_quantity: Optional[int] = None
    extracted_variant: Optional[str] = None


class HumanAttentionRequest(BaseModel):
    client_id: str
    supplier_id: str
    rfq_id: Optional[str] = None
    reason: str
    category: str = "other"
    raw_message: str = ""
    metadata: dict = Field(default_factory=dict)


class LogMessageRequest(BaseModel):
    client_id: str
    supplier_id: str
    direction: str
    body: str
    related_rfq_id: Optional[str] = None
    rfq_ids: list[str] = Field(default_factory=list)
    status: Optional[str] = None
    event_key: Optional[str] = None
    external_message_id: Optional[str] = None


class AcceptNegotiatedQuoteRequest(BaseModel):
    client_id: str
    supplier_id: str
    rfq_id: str
    price: Optional[float] = Field(default=None, gt=0)
    quantity: Optional[int] = Field(default=None, gt=0)
    quote_id: Optional[str] = None
    accepted_by: str = "openclaw"
    approval_id: Optional[str] = None


class ClaimCommercialApprovalRequest(BaseModel):
    client_id: str
    phone_number: str
    message: str

class PrepareOutboundDeliveryRequest(BaseModel):
    client_id: str
    supplier_id: Optional[str] = None
    phone_number: Optional[str] = None
    body: str


class MessageDeliveryRequest(BaseModel):
    client_id: str
    supplier_id: Optional[str] = None
    phone_number: Optional[str] = None
    body: str
    success: bool
    external_message_id: Optional[str] = None
    message_log_id: Optional[str] = None
    related_rfq_id: Optional[str] = None
    error: Optional[str] = None

class ActivationGateRequest(BaseModel):
    client_id: str
    reply_to_message_id: Optional[str] = None
    supplier_id: Optional[str] = None
    phone_number: Optional[str] = None
    message: str = ""


class CommercialActionReviewRequest(BaseModel):
    source_message_id: Optional[str] = None
    raw_message: Optional[str] = None
    proposed_message: Optional[str] = None
    message_facts: dict = Field(default_factory=dict)
    language: Optional[str] = None
    supplier_final: bool = False
    client_id: str
    supplier_id: str
    rfq_id: Optional[str] = None
    quote_id: Optional[str] = None
    action_type: str
    attempt_number: int = Field(default=1, ge=1, le=2)
    proposal: dict = Field(default_factory=dict)
    assessment: dict = Field(default_factory=dict)
    session_key: Optional[str] = None
    reply_to_message_id: Optional[str] = None


class NegotiationContextRequest(BaseModel):
    client_id: str
    supplier_id: str
    rfq_id: str

class RfqContextResolveRequest(BaseModel):
    include_history: bool = False
    client_id: str
    supplier_id: str
    message: str
    source_message_id: Optional[str] = None
    reply_to_message_id: Optional[str] = None
    reply_to_body: Optional[str] = None
    extracted_facts: dict = Field(default_factory=dict)


class RfqMappingValidateRequest(BaseModel):
    client_id: str
    supplier_id: str
    proposed_rfq_id: str
    message: str
    attempt_number: int = Field(default=1, ge=1, le=3)
    reply_to_message_id: Optional[str] = None
    source_message_id: Optional[str] = None


class PendingCommercialDraftRequest(BaseModel):
    client_id: str
    supplier_id: str
    raw_message: str
    candidate_rfq_ids: list[str] = Field(default_factory=list)
    extracted_facts: dict = Field(default_factory=dict)
    source_message_id: Optional[str] = None
    reply_to_message_id: Optional[str] = None
    reply_to_body: Optional[str] = None
    message_kind: Optional[str] = None


class ResolveCommercialDraftRequest(BaseModel):
    answer_source_message_id: str
    raw_answer: Optional[str] = None
    client_id: str
    supplier_id: str
    draft_id: str
    rfq_id: Optional[str] = None
    matched_quote_id: Optional[str] = None
    no_linked_rfq: bool = False


def _late_whatsapp_reply(client_id, supplier_id, reply_id):
    """Use the provider's quoted-message ID to recover an expired question."""
    replies = {}
    for field in ("external_message_id", "external_alt_message_id"):
        matches = (db.supabase.table("message_log").select("id,body,created_at")
                   .eq("client_id", client_id).eq("supplier_id", supplier_id)
                   .eq("direction", "outbound").eq(field, reply_id).limit(2).execute()).data or []
        replies.update({row["id"]: row for row in matches})
    if len(replies) != 1:
        return None
    reply = next(iter(replies.values()))
    body = re.sub(r"^\[(?:Procurment|Procurement) Agent\]\s*", "", reply["body"]).strip()
    approvals = (db.supabase.table("commercial_action_intents").select("id,approved_message,guard_snapshot")
                 .eq("client_id", client_id).eq("supplier_id", supplier_id).eq("action_type", "clarify_rfq")
                 .lte("created_at", reply["created_at"]).order("created_at", desc=True).limit(100).execute()).data or []
    matched = [row["id"] for row in approvals if body in {
        row["approved_message"], (row.get("guard_snapshot") or {}).get("combined_follow_up"),
    }]
    if not matched:
        return None
    drafts = (db.supabase.table("pending_commercial_drafts").select("id,source_message_id,raw_message")
              .eq("client_id", client_id).eq("supplier_id", supplier_id).eq("status", "abandoned")
              .eq("extracted_facts->>closure_reason", "No clarification received")
              .in_("clarification_approval_id", matched).limit(2).execute()).data or []
    return drafts[0] if len(drafts) == 1 and len(matched) == 1 else None


@router.post("/activation-gate")
def activation_gate(
    req: ActivationGateRequest,
    x_openclaw_key: Optional[str] = Header(default=None),
):
    """Return authoritative procurement state for a supplier before the agent is allowed to engage."""
    _require_openclaw_key(x_openclaw_key)
    supplier = _get_supplier_for_client(req.client_id, req.supplier_id, req.phone_number)

    open_links = db.get_open_rfqs_for_supplier(supplier["id"])
    active_session = db.get_active_negotiation_session_for_supplier(req.client_id, supplier["id"])
    pending_clarification = db.get_pending_clarification_for_supplier(supplier["id"])
    pending_flags_res = (
        db.supabase.table("flagged_for_review")
        .select("id,rfq_id,category,reason,status,created_at")
        .eq("client_id", req.client_id)
        .eq("supplier_id", supplier["id"])
        .eq("status", "pending")
        .order("created_at", desc=True)
        .limit(5)
        .execute()
    )
    pending_flags = pending_flags_res.data or []

    waiting_drafts = (db.supabase.table("pending_commercial_drafts").select("id")
        .eq("client_id", req.client_id).eq("supplier_id", supplier["id"])
        .eq("status", "awaiting_rfq_resolution").limit(1).execute().data or [])
    has_procurement_state = bool(
        open_links
        or active_session
        or pending_clarification
        or pending_flags
        or waiting_drafts
    )

    # Explicit greetings/personal-only messages stay silent. Other replies with
    # buying state reach the main model in its existing OpenClaw conversation;
    # missing keywords alone must not discard "agreed", "24", or mixed-language replies.
    message = (req.message or "").strip()
    normalized = " ".join(message.casefold().split())
    greetings = re.compile(
        r"^(?:hi+|hey+|hello+|good (?:morning|afternoon|evening|night)|"
        r"assalam[ -]?ualaikum|salam|salaam|aoa|namaste|kem cho|kem chho|"
        r"su chale|what's up|whats up)[!.? ]*$",
        re.IGNORECASE,
    )
    personal = re.compile(
        r"(?:how (?:is|are) (?:your |the )?(?:family|wife|husband|kids|parents)|"
        r"what are you doing|what're you doing|"
        r"tame(?:in)? su kari rahya|tame su karo cho|"
        r"su kari rahya|kya kar rahe|ghar (?:par|pe)|"
        r"how is your health|how was your weekend)",
        re.IGNORECASE,
    )
    # Commercial intent alone does not grant RFQ-specific authority:
    # the supplier must also have matching live procurement state.
    commercial = re.compile(
        r"(?:\b(?:rfq|quotation|quote|quoted|price|pricing|rate|"
        r"discount|counteroffer|invoice|purchase order|delivery|dispatch|"
        r"shipment|stock|available|availability|quantity|qty|"
        r"per unit|per piece|aed|final offer)\b|"
        r"(?:دَر|قیمت|کوٹیشن|ڈلیوری|سپلائی)|"
        r"(?:ભાવ|કિંમત|કોટેશન|ડિલિવરી))",
        re.IGNORECASE,
    )
    product_names = [
        str((link.get("rfqs") or {}).get("product_name") or "").casefold().strip()
        for link in open_links
    ]
    product_mentioned = any(
        name and len(name) >= 4 and name in normalized for name in product_names
    )
    is_greeting = bool(greetings.fullmatch(normalized))
    is_personal = bool(personal.search(normalized))
    is_commercial = bool(commercial.search(normalized) or product_mentioned)

    paused = db.is_client_automation_paused(req.client_id)
    late_draft = (_late_whatsapp_reply(req.client_id, supplier["id"], req.reply_to_message_id)
                  if req.reply_to_message_id and not paused else None)
    if paused:
        decision, reason = "IGNORE", "client_automation_paused"
    elif not normalized:
        decision, reason = "IGNORE", "empty_message"
    elif late_draft:
        decision, reason = "ENGAGE", "quoted_reply_to_expired_clarification"
    elif is_greeting:
        decision, reason = "IGNORE", "greeting_wait_for_second_message"
    elif is_personal and not is_commercial:
        decision, reason = "IGNORE", "personal_conversation"
    elif is_commercial and (open_links or active_session or pending_clarification):
        # Human-review flags alone never authorize procurement replies. A repeated
        # out-of-context inquiry must stay silent after its review row is created.
        decision, reason = "ENGAGE", "explicit_procurement_intent_with_context"
    elif open_links or active_session or pending_clarification or waiting_drafts:
        decision, reason = "ENGAGE", "interpret_in_existing_procurement_context"
    elif is_commercial:
        decision, reason = "HUMAN_REVIEW", "procurement_intent_without_active_context"
    else:
        decision, reason = "IGNORE", "no_clear_procurement_intent"

    if decision == "HUMAN_REVIEW":
        # Persist once per pending exact supplier request; no AI reply is authorized.
        # Failure is surfaced instead of silently claiming that a review was created.
        existing = (
            db.supabase.table("flagged_for_review")
            .select("id")
            .eq("client_id", req.client_id)
            .eq("supplier_id", supplier["id"])
            .eq("category", "procurement_without_rfq")
            .eq("raw_message", message)
            .eq("status", "pending")
            .limit(1)
            .execute()
        )
        if not (existing.data or []):
            db.supabase.table("flagged_for_review").insert({
                "client_id": req.client_id,
                "supplier_id": supplier["id"],
                "rfq_id": None,
                "category": "procurement_without_rfq",
                "reason": "Procurement inquiry without authorized matching RFQ; human review required",
                "raw_message": message,
                "status": "pending",
                "metadata": {"source": "openclaw_activation_gate", "engagement_reason": reason},
            }).execute()

    return {
        "supplier": {
            "id": supplier.get("id"),
            "name": supplier.get("name"),
            "phone_number": supplier.get("phone_number"),
        },
        "has_procurement_state": bool(has_procurement_state or late_draft),
        "engagement_decision": decision,
        "engagement_reason": reason,
        "late_clarification_context": late_draft,
        "allow_autonomous_reply": decision == "ENGAGE",
        "automation_paused": paused,
        "active_rfq_count": len(open_links),
        "active_negotiation": bool(active_session),
        "pending_clarification": bool(pending_clarification),
        "pending_human_attention": bool(pending_flags),
        "active_rfqs": [
            {
                "rfq_id": (row.get("rfqs") or {}).get("id"),
                "product_name": (row.get("rfqs") or {}).get("product_name"),
                "specs": (row.get("rfqs") or {}).get("specs"),
                "quantity": (row.get("rfqs") or {}).get("quantity"),
                "last_quote": (row.get("rfqs") or {}).get("last_quote"),
                "acceptable_price_max": (row.get("rfqs") or {}).get("acceptable_price_max"),
                "required_delivery_days": (row.get("rfqs") or {}).get("required_delivery_days"),
                "require_quantity_deviation_approval": (row.get("rfqs") or {}).get("require_quantity_deviation_approval", True),
                "require_delivery_deviation_approval": (row.get("rfqs") or {}).get("require_delivery_deviation_approval", True),
                "quantity_flexible": (row.get("rfqs") or {}).get("quantity_flexible"),
                "quantity_max": (row.get("rfqs") or {}).get("quantity_max"),
                "delivery_flexible": (row.get("rfqs") or {}).get("delivery_flexible"),
                "max_delivery_days": (row.get("rfqs") or {}).get("max_delivery_days"),
                "supplier_status": row.get("status"),
                "due_by": (row.get("rfqs") or {}).get("due_by"),
            }
            for row in open_links
        ],
        "active_negotiation_context": active_session,
        "pending_clarification_context": pending_clarification,
        "pending_flags": pending_flags,
        "message": req.message,
    }


@router.post("/validate-rfq-mapping")
def validate_rfq_mapping(
    req: RfqMappingValidateRequest,
    x_openclaw_key: Optional[str] = Header(default=None),
):
    """Validate a proposed RFQ against fresh supplier-scoped candidates.

    This confirms authorized identity and strong message references. It cannot
    prove semantic equivalence of free-form product descriptions.
    """
    _require_openclaw_key(x_openclaw_key)
    _get_supplier_for_client(req.client_id, req.supplier_id, None)
    links = db.get_open_rfqs_for_supplier(req.supplier_id)
    active = [
        row.get("rfqs") or {} for row in links
        if (row.get("rfqs") or {}).get("client_id") == req.client_id
    ]
    active_ids = {row["id"] for row in active if row.get("id")}
    options = [
        {"rfq_id": row["id"], "product_name": row.get("product_name"),
         "specs": row.get("specs"), "quantity": row.get("quantity")}
        for row in active if row.get("id")
    ]
    latest = _supplier_bundle_scope(req.client_id, req.supplier_id, req.reply_to_message_id)
    latest_ids = set(latest["rfq_ids"]) & active_ids
    if latest_ids and req.proposed_rfq_id not in latest_ids:
        return {"status": "CLARIFY", "error_code": "RFQ_OUTSIDE_INVITATION_CONTEXT",
                "candidates": [x for x in options if x["rfq_id"] in latest_ids],
                "bundle_id": latest["bundle_id"]}
    if req.proposed_rfq_id not in active_ids:
        return {"status": "RETRY" if req.attempt_number < 3 else "CLARIFY",
                "error_code": "RFQ_NOT_ACTIVE_FOR_SUPPLIER",
                "candidates": options, "attempt_number": req.attempt_number}

    if req.reply_to_message_id:
        bundles = (
            db.supabase.table("supplier_message_bundles")
            .select("id").eq("client_id", req.client_id)
            .eq("supplier_id", req.supplier_id)
            .eq("external_message_id", req.reply_to_message_id)
            .eq("status", "sent").limit(1).execute()
        )
        if bundles.data:
            items = (
                db.supabase.table("supplier_message_bundle_items")
                .select("rfq_id").eq("bundle_id", bundles.data[0]["id"])
                .eq("client_id", req.client_id).eq("supplier_id", req.supplier_id)
                .execute()
            )
            allowed_ids = {x["rfq_id"] for x in (items.data or []) if x.get("rfq_id") in active_ids}
            if allowed_ids and req.proposed_rfq_id not in allowed_ids:
                return {"status": "RETRY" if req.attempt_number < 3 else "CLARIFY",
                        "error_code": "REPLY_REFERENCES_DIFFERENT_RFQ",
                        "candidates": [x for x in options if x["rfq_id"] in allowed_ids],
                        "attempt_number": req.attempt_number}
            if len(allowed_ids) == 1:
                return {"status": "VERIFIED", "rfq_id": req.proposed_rfq_id,
                        "evidence": "single_item_whatsapp_bundle"}

    if len(active_ids) == 1:
        return {"status": "VERIFIED", "rfq_id": req.proposed_rfq_id,
                "evidence": "only_active_supplier_rfq"}

    return {"status": "CANDIDATE_VALID", "rfq_id": req.proposed_rfq_id,
            "evidence": "supplier_and_active_status_only",
            "requires_semantic_disambiguation": True,
            "candidates": options}


def _current_offer(rfq_id, supplier_id, quote_id=None):
    offers = [q for q in db.get_quotes_for_rfq(rfq_id) if q.get("supplier_id") == supplier_id]
    if quote_id:
        return next((q for q in offers if str(q["id"]) == str(quote_id)), None)
    return offers[0] if len(offers) == 1 else None


def _flag_price_anomaly(client_id, supplier_id, rfq, offer):
    if not price_anomaly(rfq, offer):
        return False
    verified = (db.supabase.table("flagged_for_review").select("metadata")
                .eq("client_id", client_id).eq("supplier_id", supplier_id).eq("rfq_id", rfq["id"])
                .eq("category", "price_anomaly").eq("status", "resolved").execute()).data or []
    if any((item.get("metadata") or {}).get("price_verified") is True
           and str((item.get("metadata") or {}).get("quote_id")) == str(offer.get("id"))
           and (item.get("metadata") or {}).get("price") == offer.get("price") for item in verified):
        return False
    existing = (db.supabase.table("flagged_for_review").select("id")
                .eq("client_id", client_id).eq("supplier_id", supplier_id)
                .eq("rfq_id", rfq["id"]).eq("category", "price_anomaly")
                .eq("status", "pending").limit(1).execute())
    if not existing.data:
        db.flag_for_human_review(client_id, supplier_id, rfq["id"],
            reason="Quote is at least 3 times the last unit price. Verify product, unit/pack size, currency and historical price.",
            category="price_anomaly", raw_message=offer.get("raw_message") or "",
            metadata={"quote_id": offer.get("id"), "last_quote": rfq.get("last_quote"), "price": offer.get("price")})
    return True


@router.post("/negotiation-context")
def negotiation_context(
    req: NegotiationContextRequest,
    x_openclaw_key: Optional[str] = Header(default=None),
):
    """Return hard commercial facts; OpenClaw chooses the negotiation strategy and counter."""
    _require_openclaw_key(x_openclaw_key)
    _get_supplier_for_client(req.client_id, req.supplier_id, None)
    rfq = _get_rfq_and_verify_link(req.client_id, req.supplier_id, req.rfq_id)
    bundle = _supplier_bundle_scope(req.client_id, req.supplier_id)

    quotes_res = (
        db.supabase.table("quotes")
        .select("id,price,quantity,delivery_time,is_available,is_accepted,created_at,raw_message")
        .eq("rfq_id", req.rfq_id)
        .eq("supplier_id", req.supplier_id)
        .order("created_at")
        .execute()
    )
    active_session = db.get_active_negotiation_session(req.client_id, req.rfq_id, req.supplier_id)
    constraints = db.get_rfq_negotiation_constraints(req.client_id, req.rfq_id)

    return {
        "rfq": {
            "id": rfq.get("id"),
            "product_name": rfq.get("product_name"),
            "specs": rfq.get("specs"),
            "quantity": rfq.get("quantity"),
            "last_quote": rfq.get("last_quote"),
            "acceptable_price_min": rfq.get("acceptable_price_min"),
            "acceptable_price_max": rfq.get("acceptable_price_max"),
            "required_delivery_days": rfq.get("required_delivery_days"),
            "require_quantity_deviation_approval": rfq.get("require_quantity_deviation_approval", True),
            "require_delivery_deviation_approval": rfq.get("require_delivery_deviation_approval", True),
            "quantity_flexible": rfq.get("quantity_flexible"),
            "quantity_max": rfq.get("quantity_max"),
            "delivery_flexible": rfq.get("delivery_flexible"),
            "max_delivery_days": rfq.get("max_delivery_days"),
            "status": rfq.get("status"),
            "due_by": rfq.get("due_by"),
        },
        "quotes": quotes_res.data or [],
        "supplier_invitation_scope": {"mode": bundle["mode"], "rfq_ids": bundle["rfq_ids"]},
        "price_policy": price_policy(rfq),
        "current_offers": [q for q in db.get_quotes_for_rfq(req.rfq_id) if q.get("supplier_id") == req.supplier_id],
        "historical_price_benchmarks": _historical_price_benchmarks(req.client_id, rfq),
        "historical_benchmarks_are_advisory_only": True,
        "acceptance_requires_current_price_authority": True,
        "active_negotiation_session": active_session,
        "constraints": constraints,
        "max_attempts": 10,
        "guidance": {
            "openclaw_chooses_counter": True,
            "backend_enforces_only_hard_authority": True,
            "do_not_reveal_internal_limits": True,
        },
    }


class SystemOutboundAuthorizationRequest(BaseModel):
    client_id: str
    phone_number: str
    message: str


@router.post("/authorize-system-outbound")
def authorize_system_outbound(
    req: SystemOutboundAuthorizationRequest,
    x_openclaw_key: Optional[str] = Header(default=None),
):
    """Authorize exact, in-flight buyer-issued RFQ invitations.

    This is deliberately independent of agent session keys and message keywords.
    An agent cannot authorize arbitrary replies by naming an RFQ: the outbound
    text must match an already claimed bundle persisted by the backend.
    """
    _require_openclaw_key(x_openclaw_key)
    if not req.message or len(req.message) > 10000:
        return {"authorized": False, "reason": "invalid_message"}
    if db.is_client_automation_paused(req.client_id):
        return {"authorized": False, "reason": "automation_paused"}
    supplier = _get_supplier_for_client(req.client_id, None, req.phone_number)
    clarification_args = {
        "p_client_id": req.client_id, "p_supplier_id": supplier["id"], "p_body": req.message.strip(),
    }
    clarification = db.supabase.rpc("claim_rfq_clarification", clarification_args).execute()
    if clarification.data:
        return {"authorized": True, "purpose": "rfq_clarification"}
    if db.supabase.rpc("claim_supplier_follow_up", clarification_args).execute().data:
        return {"authorized": True, "purpose": "supplier_follow_up"}
    phone = re.sub(r"\D", "", req.phone_number or "")
    if not phone:
        return {"authorized": False, "reason": "invalid_recipient"}
    matches = (
        db.supabase.table("supplier_message_bundles")
        .select("id,supplier_id,client_id,kind")
        .eq("client_id", req.client_id)
        .in_("kind", ["initial_rfq", "reminder"])
        .eq("status", "processing")
        .eq("message", req.message)
        .limit(5)
        .execute()
    )
    for bundle in matches.data or []:
        supplier = db.get_supplier_by_id(bundle["supplier_id"], client_id=req.client_id)
        if not supplier:
            continue
        if re.sub(r"\D", "", supplier.get("phone_number") or "") != phone:
            continue
        items = (
            db.supabase.table("supplier_message_bundle_items")
            .select("rfq_id")
            .eq("bundle_id", bundle["id"])
            .eq("status", "processing")
            .limit(8)
            .execute()
        )
        if not items.data:
            continue
        valid = True
        for item in items.data:
            rfq_rows = (
                db.supabase.table("rfqs")
                .select("status,due_by")
                .eq("id", item["rfq_id"])
                .eq("client_id", req.client_id)
                .limit(1)
                .execute()
            )
            rfq = rfq_rows.data[0] if rfq_rows.data else None
            if bundle.get("kind") == "reminder":
                live_link = (db.supabase.table("rfq_suppliers").select("status")
                    .eq("rfq_id", item["rfq_id"]).eq("supplier_id", bundle["supplier_id"]).limit(1).execute().data or [])
                if not live_link or live_link[0].get("status") != "sent":
                    valid = False
                    break
            if bundle.get("kind") == "reminder" and (db.supplier_has_accepted_quote(item["rfq_id"], bundle["supplier_id"]) or db.get_active_negotiation_session(req.client_id, item["rfq_id"], bundle["supplier_id"])):
                valid = False
                break
            if not rfq or not db.is_rfq_open(rfq):
                valid = False
                break
        if valid:
            return {"authorized": True, "purpose": bundle.get("kind", "initial_rfq"), "bundle_id": bundle["id"]}
    return {"authorized": False, "reason": "no_exact_inflight_authorization"}


@router.post("/review-commercial-action")
def review_commercial_action(
    req: CommercialActionReviewRequest,
    x_openclaw_key: Optional[str] = Header(default=None),
):
    """Minimal hard guard for Phase 2 LLM-led commercial decisions.

    The backend does not choose negotiation strategy. It only enforces authority,
    persisted state, tenant/RFQ linkage, stale/finalized state, and explicit bounds.
    """
    _require_openclaw_key(x_openclaw_key)
    supplier = _get_supplier_for_client(req.client_id, req.supplier_id, None)

    action = (req.action_type or "").strip().lower()
    proposal = req.proposal or {}
    if not isinstance(proposal, dict):
        raise HTTPException(status_code=422, detail="proposal must be a JSON object")
    # Tool-shape mistakes are recoverable; never interpret supplied prose as authority.
    informational = {"acknowledge", "acknowledgement", "ask", "clarify", "request_info", "request_price", "clarify_rfq"}
    if action in informational and proposal:
        return {"outcome": "RETRY", "feedback": "Informational actions require an empty proposal {}. Remove message/terms fields and retry; use action_type=clarify_rfq without rfq_id when the product is unclear.",
                "approved_message": None, "approval_id": None, "retryable": True}
    if not req.proposed_message or not req.proposed_message.strip() or len(req.proposed_message)>4000:
        return {"outcome":"RETRY", "feedback":"Supply proposed_message in the supplier's language, plus message_facts. The backend approves facts; it does not compose your reply.", "approved_message":None}
    if action in {"ask", "clarify"} and not req.rfq_id:
        return {
            "outcome": "RETRY",
            "feedback": (
                "For an unresolved product, use clarify_rfq with the original saved inbound "
                "source_message_id and raw_message. Omit rfq_id and quote_id and leave proposal "
                "and message_facts empty. For a known product, provide its rfq_id."
            ),
            "approved_message": None,
            "approval_id": None,
            "retryable": True,
        }
    if action == "clarify_rfq":
        if req.rfq_id or req.quote_id or req.message_facts:
            return {"outcome": "RETRY", "feedback": "RFQ clarification must omit rfq_id and quote_id; do not guess a product to ask which product is meant.", "approved_message": None, "approval_id": None}
        if db.is_client_automation_paused(req.client_id):
            raise HTTPException(status_code=409, detail="Automation is paused")
        candidates = sorted({str(x["rfqs"]["id"]) for x in db.get_open_rfqs_for_supplier(req.supplier_id)
                             if (x.get("rfqs") or {}).get("client_id") == req.client_id})
        if not candidates:
            return {"outcome": "REJECT", "feedback": "No linked open RFQs to clarify.", "approved_message": None}
        source = _resolve_quote_source(req.client_id, req.supplier_id, req.source_message_id, req.raw_message)
        if not source:
            return {"outcome": "RETRY", "feedback": "Log the inbound message and supply source_message_id and raw_message. Clarification must be linked to its saved message.", "approved_message": None}
        drafts = (
            db.supabase.table("pending_commercial_drafts")
            .select("raw_message,extracted_facts,question_claimed_at")
            .eq("client_id", req.client_id).eq("supplier_id", req.supplier_id)
            .eq("status", "awaiting_rfq_resolution").eq("source_message_id", source)
            .limit(2).execute()
        ).data or []
        draft = drafts[0] if len(drafts) == 1 else {}
        facts = draft.get("extracted_facts") or {}
        if (
            facts.get("resolved_items")
            and facts.get("unresolved_items")
            and "initial_recording" not in facts
            and not draft.get("question_claimed_at")
        ):
            # A pre-Step-1 draft can hold verified lines without quote rows.
            # Reuse the normal intake path and its idempotent recording RPC.
            process_multi_item_message(MultiItemSupplierQuoteRequest(
                client_id=req.client_id,
                supplier_id=req.supplier_id,
                message=draft["raw_message"],
                source_message_id=source,
            ), x_openclaw_key)
        result = db.supabase.rpc("prepare_rfq_clarification", {
            "p_client_id": req.client_id, "p_supplier_id": req.supplier_id, "p_source_id": source,
            "p_candidates": candidates, "p_facts": req.assessment.get("extracted_facts", {}), "p_issue_question": True, "p_message": req.proposed_message.strip(),
        }).execute().data
        return result
    # Counters request terms; unlike acceptance they need not settle every term.
    # Omit unknown dimensions rather than inventing delivery or supplier quantity.
    if action in {"counter", "counteroffer", "negotiate"}:
        if "price" not in proposal or not set(proposal) <= {"price", "quantity", "delivery_days"}:
            raise HTTPException(status_code=422, detail="Counter requires price; quantity and delivery_days are optional. Omit unknown terms.")
        if type(proposal["price"]) not in (int, float) or not math.isfinite(proposal["price"]) or proposal["price"] <= 0:
            raise HTTPException(status_code=422, detail="Counter price must be a finite positive number")
        for field, minimum in (("quantity", 1), ("delivery_days", 0)):
            if field in proposal and (type(proposal[field]) is not int or proposal[field] < minimum):
                raise HTTPException(status_code=422, detail=f"Counter {field} must be an integer when stated; omit it when unknown, not null.")
    rfq = None
    active_session = None
    effective_offer = None
    negotiation_mode = None
    if req.rfq_id:
        rfq = _get_rfq_and_verify_link(req.client_id, req.supplier_id, req.rfq_id)
        rfq = apply_constraints(rfq, db.get_rfq_negotiation_constraints(req.client_id, req.rfq_id))
        policy = price_policy(rfq)
        rfq["acceptable_price_max"] = policy["acceptable_max"]
        effective_offer = _current_offer(req.rfq_id, req.supplier_id, req.quote_id)
        quantity_permission = (rfq_deviations.legacy_quantity_approved if action in {"accept","confirm","award","accept_quote"}
                               else buyer_quote_reviews.partial_quantity_authorized)
        if effective_offer and effective_offer.get("quantity") != rfq.get("quantity") and quantity_permission(req.client_id, req.supplier_id, req.rfq_id, effective_offer):
            rfq = {**rfq, "quantity_flexible": True, "quantity_min": effective_offer["quantity"], "quantity_max": effective_offer["quantity"]}
        active_session = db.get_active_negotiation_session(
            req.client_id,
            req.rfq_id,
            req.supplier_id,
        )
        historical_ack = action in {"acknowledge", "acknowledgement"} and bool(effective_offer and effective_offer.get("is_current_accepted"))
        if not historical_ack:
            _require_current_bundle_rfq(req.client_id, req.supplier_id, req.rfq_id, req.reply_to_message_id)
        if historical_ack:
            outcome, feedback, adjusted = "APPROVE", "Acknowledgement of an existing accepted deal only.", None
        elif rfq.get("status") != "active":
            outcome = "REJECT"
            feedback = f"RFQ is {rfq.get('status')}; no new commercial action is allowed."
            adjusted = None
        elif not db.is_rfq_open(rfq) and not active_session:
            outcome = "REJECT"
            feedback = "The RFQ deadline has passed and there is no existing in-flight negotiation to continue."
            adjusted = None
        else:
            outcome = "APPROVE"
            feedback = "Commercial action is within current authority."
            adjusted = None
    else:
        outcome = "APPROVE"
        feedback = "No RFQ-scoped hard-boundary violation detected."
        adjusted = None

    if outcome == "APPROVE" and action in {"counter", "counteroffer", "negotiate", "accept", "confirm", "award", "accept_quote"}:
        if not effective_offer:
            outcome, feedback = "RETRY", "Select the exact current offer quote_id; do not guess between variants or use a superseded quote."
        elif _flag_price_anomaly(req.client_id, req.supplier_id, rfq, effective_offer):
            outcome, feedback = "ESCALATE", "Unusual price difference: verify units, product and last price before further negotiation."

    if outcome == "APPROVE" and action in {"accept", "confirm", "award", "accept_quote"} and rfq and rfq.get("acceptable_price_max") is None:
        outcome, feedback = "ESCALATE", "Current RFQ has no authorized maximum; historical benchmarks cannot approve acceptance."
    if outcome == "APPROVE" and rfq and effective_offer and action in {"accept", "confirm", "award", "accept_quote"}:
        required = rfq_deviations.deviation_reviews(rfq, effective_offer)
        if required:
            approvals = rfq_deviations.approvals_for(req.client_id, req.rfq_id)
            missing = rfq_deviations.pending(rfq, effective_offer, approvals)
            if "quantity" in missing and rfq_deviations.legacy_quantity_approved(
                req.client_id, req.supplier_id, req.rfq_id, effective_offer
            ):
                missing.remove("quantity")
            if missing:
                return {"outcome": "BUYER_REVIEW", "approved_message": None, "approval_id": None,
                        "quote_id": effective_offer["id"], "required_approvals": missing,
                        "feedback": "Buyer approval required in Recorded Quotes for " + " and ".join(missing) + "."}
            rfq = rfq_deviations.apply_permissions(rfq, effective_offer, approvals)
    if outcome == "APPROVE" and effective_offer and action in {"counter", "counteroffer", "negotiate", "accept", "confirm", "award", "accept_quote"}:
        decisions = buyer_quote_reviews.list_reviews(req.client_id, req.rfq_id)
        if any(row.get("quote_id") == effective_offer["id"] and row.get("decision") == "decline" and row.get("status") in {"authorized", "completed"} for row in decisions):
            outcome, feedback = "REJECT", "The buyer declined this exact offer. Do not accept or counter it."
    if outcome == "APPROVE" and rfq and effective_offer and action in {"accept", "confirm", "award", "accept_quote"} and delivery_wording_review(rfq, effective_offer):
        rfq['delivery_term_approved'] = buyer_quote_reviews.authorized_accept(req.client_id, req.supplier_id, effective_offer)
        if not rfq['delivery_term_approved']:
            review = buyer_quote_reviews.queue(req.client_id, req.supplier_id, req.rfq_id, effective_offer)
            return {"outcome":"BUYER_REVIEW", "approval_id":None, "approved_message":None, "buyer_review_id":review['id'],
                    "feedback":"The supplier delivery term needs the buyer's explicit decision in Recorded Quotes. Preserve it exactly; do not promise an earlier or latest arrival date."}
    buyer_approved_final = False
    if outcome == "APPROVE" and action in {"accept", "confirm", "award", "accept_quote"} and rfq and effective_offer:
        target = price_policy(rfq).get("preferred_target")
        final = req.supplier_final or bool(req.assessment.get("supplier_final")) or _fallback_parse_commercial_message(effective_offer.get("raw_message") or "").supplier_final or buyer_quote_reviews.has_review(req.client_id, req.supplier_id, effective_offer["id"])
        if target is not None and float(effective_offer.get("price") or 0)>target and final and not effective_offer.get("is_current_accepted"):
            buyer_approved_final = buyer_quote_reviews.authorized_accept(req.client_id, req.supplier_id, effective_offer)
            if not buyer_approved_final:
                review = buyer_quote_reviews.queue(req.client_id, req.supplier_id, req.rfq_id, effective_offer)
                return {"outcome":"BUYER_REVIEW", "approved_message":None, "approval_id":None,
                        "buyer_review_id":review["id"], "feedback":"Final offer exceeds target. Wait for the buyer's decision in RFQ Recorded Quotes. Do not accept, send a confirmation, or create an Agent Attention flag. The buyer may accept the exact offer or request another negotiation."}
    if outcome == "APPROVE" and action in {"accept", "confirm", "award", "accept_quote"} and rfq and effective_offer:
        target = price_policy(rfq).get("preferred_target")
        if target is not None and target < float(effective_offer.get("price") or 0) <= float(rfq.get("acceptable_price_max") or 0) and not effective_offer.get("is_current_accepted") and not buyer_approved_final:
            sent_counters = (db.supabase.table("commercial_action_intents").select("id,consumed_at")
                .eq("client_id",req.client_id).eq("supplier_id",req.supplier_id).eq("rfq_id",req.rfq_id)
                .eq("outcome","APPROVE").in_("action_type",["counter","counteroffer","negotiate"]).execute().data or [])
            if not any(c.get("consumed_at") for c in sent_counters):
                outcome, feedback = "RETRY", "Opening offer exceeds the preferred target. Make one counter toward the target before accepting, even if the supplier initially says final. The maximum is a ceiling, not the goal."
    # Acceptance must always reference a persisted quote.
    if outcome == "APPROVE" and action in {"accept", "confirm", "award", "accept_quote"}:
        if not req.quote_id:
            outcome = "RETRY"
            feedback = "Acceptance requires the exact persisted quote_id. Persist/select the quote first, then retry."
        else:
            qres = (
                db.supabase.table("quotes")
                .select("*")
                .eq("id", req.quote_id)
                .eq("supplier_id", req.supplier_id)
                .limit(1)
                .execute()
            )
            quote = qres.data[0] if qres.data else None
            if not quote or (req.rfq_id and quote.get("rfq_id") != req.rfq_id):
                outcome = "RETRY"
                feedback = "The proposed acceptance does not reference a persisted quote for this supplier/RFQ."
            elif rfq and rfq.get("acceptable_price_max") is not None and quote.get("price") is not None:
                if float(quote["price"]) > float(rfq["acceptable_price_max"]):
                    outcome = "ESCALATE"
                    feedback = "The persisted quote exceeds the explicit buyer maximum; human authorization is required before acceptance."

    # Counter proposals: OpenClaw chooses the amount. Clamp only explicit hard authority.
    if outcome == "APPROVE" and action in {"counter", "counteroffer", "negotiate"} and rfq:
        proposed_price = proposal.get("price")
        if proposed_price is None:
            outcome = "RETRY"
            feedback = "A counter action requires proposal.price."
        else:
            try:
                proposed_price = float(proposed_price)
            except (TypeError, ValueError):
                outcome = "RETRY"
                feedback = "proposal.price must be numeric."
            else:
                if proposed_price <= 0:
                    outcome = "RETRY"
                    feedback = "Counter price must be greater than zero."
                else:
                    hard_max = rfq.get("acceptable_price_max")
                    if hard_max is not None and proposed_price > float(hard_max):
                        outcome = "ADJUST"
                        adjusted = {**proposal, "price": float(hard_max)}
                        feedback = (
                            f"The negotiation direction may continue, but AED {proposed_price:g} exceeds "
                            f"the explicit buyer maximum. The highest authorized price is AED {float(hard_max):g}. "
                            "Reconsider the strategy using that boundary."
                        )

                    latest_quote = effective_offer
                    if outcome == "APPROVE" and not latest_quote:
                        outcome = "RETRY"
                        feedback = (
                            "No persisted supplier quote exists for this RFQ. "
                            "Persist the supplier's current offer first, then propose the counter again."
                        )
                    elif outcome == "APPROVE" and latest_quote.get("price") is not None:
                        if proposed_price > float(latest_quote["price"]):
                            outcome = "RETRY"
                            feedback = (
                                "The proposed buyer counter is above the supplier's latest persisted price. "
                                "Do not negotiate upward against the buyer. Choose another strategy or price."
                            )

    if outcome == "APPROVE" and action in {"counter", "counteroffer", "negotiate"} and effective_offer:
        if positive_target := price_policy(rfq).get("preferred_target"):
            if float(effective_offer["price"]) <= positive_target:
                used = (db.supabase.table("commercial_action_intents").select("id,consumed_at")
                        .eq("client_id", req.client_id).eq("supplier_id", req.supplier_id)
                        .eq("rfq_id", req.rfq_id).eq("outcome", "APPROVE")
                        .contains("guard_snapshot", {"negotiation_mode": "extra_savings"}).limit(1).execute())
                if any(row.get("consumed_at") for row in (used.data or [])):
                    outcome, feedback = "REJECT", "The one extra-saving request was already used. Evaluate closing the current offer; do not keep lowering the goal."
                else:
                    negotiation_mode = "extra_savings"

    if outcome == "APPROVE" and action in {"counter", "counteroffer", "negotiate"}:
        previous_actions = (db.supabase.table("commercial_action_intents").select("id,consumed_at")
            .eq("client_id", req.client_id).eq("supplier_id", req.supplier_id).eq("rfq_id", req.rfq_id)
            .eq("outcome", "APPROVE").in_("action_type", ["counter", "counteroffer", "negotiate"]).execute()).data or []
        if sum(bool(row.get("consumed_at")) for row in previous_actions) >= negotiation_engine.MAX_NEGOTIATION_ATTEMPTS:
            outcome, feedback = "ESCALATE", "Negotiation round limit reached. Request human review rather than looping."

    # Quantity changes require explicit flexibility/authorization.
    if outcome == "APPROVE" and rfq and proposal.get("quantity") is not None:
        try:
            q = int(proposal["quantity"])
            requested_q = int(rfq.get("quantity")) if rfq.get("quantity") is not None else None
        except (TypeError, ValueError):
            outcome = "RETRY"
            feedback = "proposal.quantity must be an integer."
        else:
            if requested_q is not None and q != requested_q:
                allowed = bool(rfq.get("quantity_flexible"))
                qmax = rfq.get("quantity_max")
                if not allowed or (qmax is not None and q > int(qmax)) or (rfq.get("quantity_min") is not None and q < int(rfq["quantity_min"])):
                    outcome = "ESCALATE"
                    feedback = "The proposed quantity differs from the RFQ and is outside explicit autonomous authority."

    # Delivery extensions require explicit flexibility/authorization.
    if outcome == "APPROVE" and rfq and proposal.get("delivery_days") is not None:
        try:
            days = int(proposal["delivery_days"])
            required = int(rfq.get("required_delivery_days")) if rfq.get("required_delivery_days") is not None else None
        except (TypeError, ValueError):
            outcome = "RETRY"
            feedback = "proposal.delivery_days must be an integer."
        else:
            if required is not None and days > required:
                allowed = bool(rfq.get("delivery_flexible"))
                max_days = rfq.get("max_delivery_days")
                if not allowed or (max_days is not None and days > int(max_days)):
                    outcome = "ESCALATE"
                    feedback = "The proposed delivery extension is outside explicit autonomous authority."

    # Commercial evaluator checks typed action data only, never LLM prose.
    # Hard boundaries above remain authoritative.
    approved_text = None
    if outcome == "APPROVE" and action in {"accept", "confirm", "award", "accept_quote"}:
        if not rfq or not req.quote_id or (not {"price", "quantity", "delivery_days"} <= set(proposal) or not set(proposal) <= {"price", "quantity", "delivery_days", "delivery_term"}):
            outcome, feedback = "RETRY", "Acceptance needs an RFQ, persisted quote_id, and exact price/quantity/delivery_days."
        elif (type(proposal["price"]) not in (int, float)
              or type(proposal["quantity"]) is not int
              or type(proposal["delivery_days"]) is not int):
            outcome, feedback = "RETRY", "Acceptance JSON types are invalid."
        else:
            qres = (db.supabase.table("quotes").select("*")
                    .eq("id", req.quote_id).eq("rfq_id", req.rfq_id)
                    .eq("supplier_id", req.supplier_id).limit(1).execute())
            q = effective_offer
            if not q or not q.get("is_available") or q.get("price") is None:
                outcome, feedback = "REJECT", "Supplier quote is missing, superseded or unavailable."
            elif float(proposal["price"]) != float(q["price"]):
                outcome, feedback = "REJECT", "Acceptance price differs from the current offer."
            elif validate_terms(rfq, q, proposal):
                outcome, feedback = "RETRY", validate_terms(rfq, q, proposal)
            else:
                approved_text = req.proposed_message
    if outcome == "APPROVE":
        if action in {"accept", "confirm", "award", "accept_quote"}:
            pass  # Acceptance checked against the exact persisted quote above.
        elif action in {"counter", "counteroffer", "negotiate"}:
            if not rfq:
                outcome, feedback = "RETRY", "A counter requires the selected RFQ."
            else:
                approved_text = req.proposed_message
        elif action in {"ask", "clarify", "request_info", "request_price", "acknowledge", "acknowledgement"} and rfq and not proposal:
            approved_text = req.proposed_message
        else:
            outcome, feedback = "REJECT", "Unsupported structured action or missing RFQ; no message authorized."

    if outcome == "APPROVE":
        facts = req.message_facts
        expected = {"rfq_id": req.rfq_id, "product_name": (rfq or {}).get("product_name")}
        if action in {"counter", "counteroffer", "negotiate", "accept", "confirm", "award", "accept_quote"}:
            expected.update(proposal)
        elif action in {"acknowledge", "acknowledgement"} and effective_offer:
            expected.update({"price":effective_offer.get("price"), "quantity":effective_offer.get("quantity"), "delivery_days":effective_offer.get("resolved_delivery_days")})
        if facts != expected:
            outcome, feedback = "RETRY", "message_facts must match the selected product and checked terms exactly. Use: " + json.dumps(expected,ensure_ascii=False)
            approved_text = None
        else:
            approved_text = req.proposed_message.strip()

    # Two model correction attempts maximum. After that, fail safe to human review.
    if outcome in {"ADJUST", "RETRY"} and req.attempt_number >= 2:
        outcome = "ESCALATE"
        feedback = (
            "Two proposal attempts have not produced an authorized commercial action. "
            "Do not keep looping; use a brief context-appropriate holding response only if needed and request human attention."
        )
        adjusted = None

    approval_id = None
    try:
        audit_result = db.supabase.table("commercial_action_intents").insert({
            "client_id": req.client_id,
            "supplier_id": req.supplier_id,
            "rfq_id": req.rfq_id,
            "quote_id": req.quote_id,
            "session_key": req.session_key,
            "action_type": action or "unknown",
            "attempt_number": req.attempt_number,
            "proposal": proposal,
            "guard_snapshot": {
                "message_facts": req.message_facts,
                "language": req.language,
                "ai_authored": True,
                "supplier_final": req.supplier_final,
                "assessment": req.assessment,
                "current_offer": effective_offer,
                "negotiation_mode": negotiation_mode,
                "price_policy": price_policy(rfq) if rfq else None,
                "rfq_status": rfq.get("status") if rfq else None,
                "acceptable_price_max": rfq.get("acceptable_price_max") if rfq else None,
            },
            "outcome": outcome,
            "feedback": feedback,
            "adjusted_action": adjusted,
            "approved_message": approved_text if outcome == "APPROVE" else None,
        }).execute()
        if outcome == "APPROVE":
            approval_id = (audit_result.data or [None])[0]["id"]
    except Exception as exc:
        if outcome == "APPROVE":
            raise HTTPException(status_code=503, detail="Could not persist commercial send approval") from exc

    return {
        "outcome": outcome,
        "feedback": feedback,
        "approval_id": approval_id if action in {"accept", "confirm", "award", "accept_quote"} and outcome == "APPROVE" else None,
        "adjusted_action": adjusted,
        "attempt_number": req.attempt_number,
        "hard_guard_only": True,
        "approved_message": approved_text if outcome == "APPROVE" else None,
        "approved_terms": {
            "action_type": action,
            "price": proposal.get("price"),
            "quantity": proposal.get("quantity"),
            "delivery_days": proposal.get("delivery_days"),
        } if outcome == "APPROVE" else None,
        "supplier_id": supplier.get("id"),
        "rfq_id": req.rfq_id,
    }


@router.post("/claim-commercial-outbound")
def claim_commercial_outbound(req: ClaimCommercialApprovalRequest, x_openclaw_key: Optional[str] = Header(default=None)):
    """Atomically consume one exact, live backend authorization before WhatsApp sends."""
    _require_openclaw_key(x_openclaw_key)
    supplier = _get_supplier_for_client(req.client_id, None, req.phone_number)
    res = db.supabase.rpc("claim_commercial_message_approval", {
        "p_client_id": req.client_id,
        "p_supplier_id": supplier["id"],
        "p_body": req.message.strip(),
    }).execute()
    claimed = res.data or []
    if not claimed:
        return {"authorized": False}
    return {"authorized": True, "approval_id": claimed[0]["approval_id"],
            "rfq_id": claimed[0]["rfq_id"]}


@router.post("/resolve-rfq-context")
def resolve_rfq_context(
    req: RfqContextResolveRequest,
    x_openclaw_key: Optional[str] = Header(default=None),
):
    """Resolve one supplier message against multiple open RFQs using strong context first.

    This endpoint deliberately does not force a guess. It returns RESOLVED only
    for strong evidence; otherwise it returns a reduced candidate set with
    evidence for OpenClaw to reason over.
    """
    _require_openclaw_key(x_openclaw_key)
    _get_supplier_for_client(req.client_id, req.supplier_id, None)

    logger.info("rfq_route_input supplier=%s source_present=%s stanza_present=%s",
                req.supplier_id, bool(req.source_message_id), bool(req.reply_to_message_id))
    open_links = db.get_open_rfqs_for_supplier(req.supplier_id)
    candidates = []
    candidate_ids = set()

    for link in open_links:
        rfq = link.get("rfqs") or {}
        if rfq.get("client_id") != req.client_id or not rfq.get("id"):
            continue
        candidate_ids.add(rfq["id"])

        quote_res = (
            db.supabase.table("quotes")
            .select("id,price,quantity,delivery_time,is_available,is_accepted,is_current_accepted,created_at")
            .eq("rfq_id", rfq["id"])
            .eq("supplier_id", req.supplier_id)
            .order("created_at", desc=True)
            .limit(3)
            .execute()
        )
        quote_rows = quote_res.data or []
        latest_quote = quote_rows[0] if quote_rows else None

        session = db.get_active_negotiation_session(req.client_id, rfq["id"], req.supplier_id)

        recent_messages = (
            db.supabase.table("message_log")
            .select("id,direction,body,created_at,external_message_id")
            .eq("client_id", req.client_id)
            .eq("supplier_id", req.supplier_id)
            .eq("related_rfq_id", rfq["id"])
            .order("created_at", desc=True)
            .limit(5)
            .execute().data or []
        ) if req.include_history else []

        candidates.append({
            "rfq_id": rfq["id"],
            "product_name": rfq.get("product_name"),
            "specs": rfq.get("specs"),
            "quantity": rfq.get("quantity"),
            "category": rfq.get("category"),
            "due_by": rfq.get("due_by"),
            "supplier_status": link.get("status"),
            "negotiation_attempts": link.get("negotiation_attempts") or 0,
            "deal_state": "accepted" if any(q.get("is_current_accepted") for q in quote_rows) else "awaiting_or_negotiating_quote",
            "has_quote_history": bool(quote_rows),
            "latest_quote": latest_quote,
            "active_negotiation": bool(session),
            "recent_rfq_messages": recent_messages,
        })

    if not candidates:
        return {
            "status": "NO_MATCH",
            "resolved_rfq_id": None,
            "candidates": [],
            "reason": "Supplier has no open delivered RFQ candidates.",
        }

    # Bundled outbound messages have one WhatsApp stanza for many RFQs.
    # Never resolve a reply to the first associated RFQ just because message_log
    # has one related_rfq_id for backwards compatibility.
    if req.reply_to_message_id:
        bundle_lookup = (
            db.supabase.table("supplier_message_bundles")
            .select("id")
            .eq("client_id", req.client_id)
            .eq("supplier_id", req.supplier_id)
            .eq("external_message_id", req.reply_to_message_id)
            .eq("status", "sent")
            .limit(1)
            .execute()
        )
        if bundle_lookup.data:
            bundle_id = bundle_lookup.data[0]["id"]
            bundle_items = (
                db.supabase.table("supplier_message_bundle_items")
                .select("rfq_id")
                .eq("bundle_id", bundle_id)
                .eq("client_id", req.client_id)
                .eq("supplier_id", req.supplier_id)
                .execute()
            )
            matched_ids = {row["rfq_id"] for row in (bundle_items.data or []) if row.get("rfq_id") in candidate_ids}
            if len(matched_ids) == 1:
                only_id = next(iter(matched_ids))
                return {
                    "status": "RESOLVED", "resolved_rfq_id": only_id,
                    "confidence": "very_high",
                    "reason": "Native WhatsApp reply matched a one-item bundle.",
                    "candidates": [x for x in candidates if x["rfq_id"] == only_id],
                }
            return {
                "status": "AMBIGUOUS", "resolved_rfq_id": None,
                "confidence": "low",
                "reason": "Reply references a multi-RFQ supplier bundle; resolve each quoted item explicitly.",
                "candidates": [x for x in candidates if x["rfq_id"] in matched_ids],
                "bundle_id": bundle_id,
            }

    latest = _supplier_bundle_scope(req.client_id, req.supplier_id, req.reply_to_message_id)
    logger.info("rfq_route_scope supplier=%s mode=%s bundle=%s candidate_count=%d",
                req.supplier_id, latest["mode"], latest["bundle_id"], len(latest["rfq_ids"]))
    latest_ids = set(latest["rfq_ids"]) & candidate_ids
    if latest_ids:
        candidates = [x for x in candidates if x["rfq_id"] in latest_ids]
        candidate_ids = latest_ids
    # An explicit full or unique short RFQ identifier wins over name matching.
    message_text = str(req.message or "").lower()
    explicit = [c for c in candidates if
                c["rfq_id"].lower() in message_text or
                c["rfq_id"][:8].lower() in message_text]
    if len(explicit) == 1:
        return {"status": "RESOLVED", "resolved_rfq_id": explicit[0]["rfq_id"],
                "confidence": "very_high", "reason": "Explicit RFQ reference in supplier message",
                "candidates": explicit}
    # 1) Native reply / stanza context is strongest when we have the external id.
    if req.reply_to_message_id:
        msg_res = (
            db.supabase.table("message_log")
            .select("id,related_rfq_id,body,external_message_id,external_alt_message_id")
            .eq("client_id", req.client_id)
            .eq("supplier_id", req.supplier_id)
            .or_(
                f"external_message_id.eq.{req.reply_to_message_id},"
                f"external_alt_message_id.eq.{req.reply_to_message_id}"
            )
            .order("created_at", desc=True)
            .limit(1)
            .execute()
        )
        if msg_res.data:
            linked = msg_res.data[0].get("related_rfq_id")
            if linked in candidate_ids:
                return {
                    "status": "RESOLVED",
                    "resolved_rfq_id": linked,
                    "confidence": "very_high",
                    "reason": "Native WhatsApp reply context matched a logged RFQ message.",
                    "candidates": [x for x in candidates if x["rfq_id"] == linked],
                }

    # Never select an RFQ from product-name token matching or from old chat
    # memory. Supplier language, aliases, and scripts are interpreted by the
    # model, while the backend validates a proposed candidate separately.
    # Preserve ALL candidates: cutting to 3 silently hides valid concurrent
    # RFQs, especially when the supplier has many open requests.
    if len(candidates) == 1:
        return {
            "status": "RESOLVED",
            "resolved_rfq_id": candidates[0]["rfq_id"],
            "confidence": "high",
            "reason": "Only one authorized open RFQ exists for this supplier.",
            "candidates": candidates,
        }

    return {
        "status": "AMBIGUOUS",
        "resolved_rfq_id": None,
        "confidence": "low",
        "reason": "Multiple open RFQs: use semantic interpretation with fresh candidates and server validation.",
        "candidates": candidates,
        "clarification_guidance": (
            "Infer from the current message and quoted WhatsApp reference. "
            "Submit each proposed active RFQ for backend validation; retry on a "
            "recoverable mapping rejection and clarify only if evidence is insufficient."
        ),
    }


@router.post("/pending-commercial-draft")
def save_pending_commercial_draft(
    req: PendingCommercialDraftRequest,
    x_openclaw_key: Optional[str] = Header(default=None),
):
    """Persist extracted commercial facts before asking an RFQ clarification."""
    _require_openclaw_key(x_openclaw_key)
    _get_supplier_for_client(req.client_id, req.supplier_id, None)

    source = _resolve_quote_source(req.client_id, req.supplier_id, req.source_message_id, req.raw_message)
    if not source:
        raise HTTPException(status_code=422, detail="Saved inbound source_message_id is required")
    return db.supabase.rpc("prepare_rfq_clarification", {
        "p_client_id": req.client_id, "p_supplier_id": req.supplier_id, "p_source_id": source,
        "p_candidates": req.candidate_rfq_ids, "p_facts": req.extracted_facts, "p_issue_question": False, "p_message": None,
    }).execute().data


@router.post("/resolve-commercial-draft")
def resolve_commercial_draft(
    req: ResolveCommercialDraftRequest,
    x_openclaw_key: Optional[str] = Header(default=None),
):
    """Resolve an existing commercial draft to one RFQ without losing extracted facts."""
    _require_openclaw_key(x_openclaw_key)
    _get_supplier_for_client(req.client_id, req.supplier_id, None)
    if not req.rfq_id and not req.no_linked_rfq:
        return {"resolved": False, "outcome": "RETRY", "instruction":
                "Missing RFQ selection is not evidence of an unknown product. For a multi-item answer, "
                "call procurement_process_multi_item_message with the ORIGINAL source_message_id and raw message, plus clarification_source_message_id=answer_source_message_id. It will verify and read the saved answer, remap all original lines, and record them together. Preserve every line; "
                "do not abandon the draft or create a no-linked-RFQ flag."}
    current_offer = None
    if req.matched_quote_id:
        if not req.rfq_id:
            raise HTTPException(status_code=422, detail="A matched quote requires its RFQ")
        _get_rfq_and_verify_link(req.client_id, req.supplier_id, req.rfq_id)
        current_offer = _current_offer(req.rfq_id, req.supplier_id, req.matched_quote_id)
        if not current_offer:
            raise HTTPException(status_code=409, detail="Quote does not match the supplier/RFQ or is no longer current")

    answer = _resolve_quote_source(req.client_id, req.supplier_id, req.answer_source_message_id, req.raw_answer)
    result = db.supabase.rpc("resolve_rfq_clarification", {
        "p_client_id": req.client_id, "p_supplier_id": req.supplier_id,
        "p_draft_id": req.draft_id, "p_rfq_id": req.rfq_id, "p_answer_id": answer,
    }).execute().data or {}
    if result.get("needs_buyer_help"):
        return {**result, "outcome":"BUYER_HELP", "instruction":"No active RFQ is linked to this supplier/product. Your team has been asked to check. Do not create an RFQ, revise a quote, or accept an offer."}
    if not result.get("resolved"):
        raise HTTPException(status_code=409, detail=result.get("reason", "Draft changed; reload context"))
    draft = result["draft"]
    if current_offer is None:
        current_offer = _current_offer(req.rfq_id, req.supplier_id, None)
    return {**result, "rfq_id": req.rfq_id, "extracted_facts": draft.get("extracted_facts", {}),
            "raw_message": draft.get("raw_message"),
            "current_offer": current_offer,
            "instruction": "Use preserved facts and the linked answer. The named RFQ may be outside the original suggestions but must belong to this supplier. Inspect current offers for that RFQ. Save changed terms as a new quote revision, preserving history; do not overwrite or move another product quote. An accepted offer revision still requires the normal revision workflow. No new acceptance is authorized by clarification."}


class MultiItemSupplierQuoteRequest(BaseModel):
    client_id: str
    supplier_id: str
    message: str
    source_message_id: Optional[str] = None
    reply_to_message_id: Optional[str] = None
    clarification_source_message_id: Optional[str] = None


def _invitation_evidence(client_id, supplier_id, source_message_id=None, reply_to_message_id=None):
    """Saved invitation numbering is evidence even without a native WhatsApp reply.

    Keep every applicable ordering, not simply the newest invitation. The parser
    must clarify conflicting orderings; the candidate array never defines numbering.
    """
    query = (db.supabase.table("supplier_message_bundles")
             .select("id,external_message_id,created_at,supplier_message_bundle_items(rfq_id,item_position)")
             .eq("client_id", client_id).eq("supplier_id", supplier_id).eq("status", "sent"))
    if reply_to_message_id:
        query = query.eq("external_message_id", reply_to_message_id)
    if source_message_id:
        source = (db.supabase.table("message_log").select("created_at").eq("id", source_message_id)
                  .eq("client_id", client_id).eq("supplier_id", supplier_id).eq("direction", "inbound").limit(1).execute()).data or []
        if not source:
            raise HTTPException(status_code=422, detail="Saved inbound source is required for invitation evidence")
        query = query.lte("created_at", source[0]["created_at"])
    rows = query.order("created_at", desc=True).limit(50).execute().data or []
    # A truncated unquoted history must not accidentally manufacture a unique match.
    if len(rows) == 50 and not reply_to_message_id:
        return []
    return [{"bundle_id": row["id"], "native_reply": bool(reply_to_message_id),
             "items": sorted(row.get("supplier_message_bundle_items") or [], key=lambda item: item["item_position"])}
            for row in rows]


def _saved_clarification_evidence(req):
    if not req.clarification_source_message_id:
        return None
    if not req.source_message_id or req.source_message_id == req.clarification_source_message_id:
        raise HTTPException(status_code=422, detail="Clarification needs a distinct original source and subsequent answer")
    rows = (db.supabase.table("message_log").select("id,body,created_at")
            .eq("client_id", req.client_id).eq("supplier_id", req.supplier_id).eq("direction", "inbound")
            .in_("id", [req.source_message_id, req.clarification_source_message_id]).execute()).data or []
    original = next((row for row in rows if row["id"] == req.source_message_id), None)
    answer = next((row for row in rows if row["id"] == req.clarification_source_message_id), None)
    if not original or not answer or answer["created_at"] < original["created_at"]:
        raise HTTPException(status_code=422, detail="Both messages must belong to this supplier; clarification must follow the original")
    if req.message.replace("\r\n", "\n").strip() != original["body"].replace("\r\n", "\n").strip():
        raise HTTPException(status_code=422, detail="Reprocess the unchanged saved original message")
    return {"source_message_id": answer["id"], "message": answer["body"], "created_at": answer["created_at"]}


def _quote_conversation_history(req: MultiItemSupplierQuoteRequest, rfq_ids: list[str]) -> tuple[list[dict], list[dict]]:
    message_id = req.clarification_source_message_id or req.source_message_id
    if not message_id:
        return [], []
    source = (
        db.supabase.table("message_log").select("created_at")
        .eq("id", message_id).eq("client_id", req.client_id)
        .eq("supplier_id", req.supplier_id).eq("direction", "inbound")
        .limit(1).execute()
    ).data
    if not source:
        return [], []
    history = db.get_supplier_conversation_history(
        req.client_id, req.supplier_id, before=source[0]["created_at"],
    )
    # Keep complete messages. Stop at a large message rather than dropping
    # its qualifiers and accidentally changing what a supplier said.
    remaining_chars = 6000
    recent = []
    for message in reversed(history):
        if message["id"] == req.source_message_id:
            continue
        if message["direction"] != "inbound" and message.get("status") != "sent":
            continue
        body = message.get("body") or ""
        if len(body) > remaining_chars:
            break
        remaining_chars -= len(body)
        recent.append({key: message.get(key) for key in ("id", "direction", "body")})
    cutoff = source[0]["created_at"]
    earlier = _prior_quote_evidence(req, rfq_ids, cutoff, recent)
    return list(reversed(recent)), earlier


def _prior_quote_evidence(req, rfq_ids, cutoff, recent):
    """Summarize saved terms and recover source wording outside the recent chat."""
    if not rfq_ids:
        return []
    quotes = (
        db.supabase.table("quotes")
        .select("id,rfq_id,source_message_id,price,quantity,delivery_time,is_available,variant_label")
        .eq("supplier_id", req.supplier_id).in_("rfq_id", rfq_ids)
        .lt("created_at", cutoff).order("created_at", desc=True).limit(30).execute()
    ).data or []
    recent_ids = {row["id"] for row in recent}
    source_ids = sorted({row["source_message_id"] for row in quotes
                         if row.get("source_message_id") and row["source_message_id"] not in recent_ids})
    originals = []
    if source_ids:
        originals = (
            db.supabase.table("message_log").select("id,body")
            .eq("client_id", req.client_id).eq("supplier_id", req.supplier_id).eq("direction", "inbound")
            .lt("created_at", cutoff).in_("id", source_ids).execute()
        ).data or []
    bodies = {row["id"]: row["body"] for row in originals if row.get("body")}
    budget = 6000
    for quote in quotes:
        body = bodies.pop(quote.get("source_message_id"), None)
        if body and len(body) <= budget:
            quote["source_message"] = body
            budget -= len(body)
    return quotes


def _sent_clarification_question(req, draft, answer):
    approval = draft.get("clarification_approval_id")
    claimed = draft.get("question_claimed_at")
    if not approval or not claimed or not answer.get("created_at") or claimed > answer["created_at"]:
        return None
    intents = (db.supabase.table("commercial_action_intents").select("approved_message,created_at,guard_snapshot")
               .eq("id", approval).eq("client_id", req.client_id).eq("supplier_id", req.supplier_id)
               .eq("action_type", "clarify_rfq").eq("outcome", "APPROVE").limit(1).execute()).data
    if not intents:
        return None
    intent = intents[0]
    def conversation():
        return (db.supabase.table("message_log").select("id,body,status,direction,created_at")
                .eq("client_id", req.client_id).eq("supplier_id", req.supplier_id)
                .gte("created_at", intent["created_at"]).lt("created_at", answer["created_at"]))

    if req.reply_to_message_id:
        rows = {}
        for field in ("external_message_id", "external_alt_message_id"):
            matches = (conversation().eq("direction", "outbound")
                       .eq(field, req.reply_to_message_id).limit(2).execute()).data or []
            rows.update({row["id"]: row for row in matches})
        if len(rows) != 1:
            return None
        message = next(iter(rows.values()))
    else:
        # Without a native reply, even an unconfirmed intervening message
        # makes the intended question uncertain.
        messages = conversation().order("created_at", desc=True).limit(2).execute().data or []
        if not messages or (len(messages) == 2 and messages[0]["created_at"] == messages[1]["created_at"]):
            return None
        message = messages[0]
        if message.get("direction") != "outbound" or message.get("status") != "sent":
            return None

    def unprefixed(body):
        return (body or "").strip().removeprefix("[Procurement Agent]").strip()

    question = intent["approved_message"]
    combined = (intent.get("guard_snapshot") or {}).get("combined_follow_up")
    delivered = unprefixed(message["body"])
    if combined and delivered == unprefixed(combined) and re.search(r"[?؟]", delivered.replace(question, "", 1)):
        return None
    if delivered in {unprefixed(question), unprefixed(combined)} - {""}:
        return {"id": message["id"], "body": question}
    return None


def _clarification_products(wording, links, invitations):
    """Identify distinctive names/specs or unambiguous numbers in the saved invitation."""
    def words(value):
        return {word for word in re.findall(r"[^\W_]+", value.casefold()) if any(c.isalpha() for c in word)}

    evidence = words(wording)
    names = {}
    for row in links:
        rfq = row["rfqs"]
        names[str(rfq["id"])] = words(f"{rfq.get('product_name') or ''} {rfq.get('specs') or ''}")
    matches = set()
    for rfq_id, tokens in names.items():
        others = set().union(*(terms for other, terms in names.items() if other != rfq_id))
        if evidence & (tokens - others):
            matches.add(rfq_id)
    for number in re.findall(r"\b(?:item|line)\s*(?:no\.?\s*)?[#:]?\s*(\d+)\b", wording, re.I):
        positions = [{str(item["rfq_id"]) for item in invite["items"] if item["item_position"] == int(number)}
                     for invite in invitations]
        if positions and len(positions[0]) == 1 and all(ids == positions[0] for ids in positions):
            matches.update(positions[0])
    return matches


def _stated_aed_prices(text):
    amount = r"(\d+(?:,\d{3})*(?:\.\d+)?)"
    currency = r"(?:AED|dirhams?)"
    prices = re.findall(r"\b" + currency + r"\s*" + amount + r"(?!\d|[.,]\d)", text, re.I)
    prices += re.findall(r"(?<![\d.,])" + amount + r"\s*(?:" + currency + r"\b|/-)", text, re.I)
    return {float(price.replace(",", "")) for price in prices}


def _question_line(question, pending):
    """A yes to one line cannot settle another line about the same product."""
    prices = _stated_aed_prices(question)
    eligible = set(range(len(pending)))
    if prices:
        eligible &= {i for i, line in enumerate(pending) if line.get("price") in prices}
    named = set()
    for i, line in enumerate(pending):
        ref = (line.get("product_reference") or "").strip()
        if ref and re.search(r"(?<!\w)" + re.escape(ref) + r"(?!\w)", question, re.I):
            named.add(i)
    if named:
        eligible &= named
    return next(iter(eligible)) if len(eligible) == 1 else None


def _match_clarified_lines(items, pending):
    """Keep the original terms. A parser can return one answer or repeat the whole draft."""
    def terms(line):
        return (line.get("price"), line.get("quantity"), line.get("delivery_time"),
                line.get("variant_label"), line.get("is_available", True))

    matches = {}
    for item in items:
        candidates = [i for i, saved in enumerate(pending) if terms(saved) == terms(item)]
        if len(candidates) > 1:
            candidates = [i for i in candidates if pending[i].get("product_reference")
                          and pending[i]["product_reference"] == item.get("product_reference")]
        if len(candidates) == 1:
            index = candidates[0]
            matches.setdefault(index, []).append(item)
    # Two interpretations of the same source line need another clarification.
    return [{**rows[0], "pending_index": index,
             "supplier_final": pending[index].get("supplier_final", False),
             "quality_notes": pending[index].get("quality_notes")}
            for index, rows in matches.items() if len(rows) == 1]


@router.post("/parse-multi-item-quotes")
def parse_multi_item_quotes(req: MultiItemSupplierQuoteRequest, x_openclaw_key: Optional[str] = Header(default=None)):
    """Safely map several prices to authorized RFQs; no automatic persistence."""
    _require_openclaw_key(x_openclaw_key)
    _get_supplier_for_client(req.client_id, req.supplier_id, None)
    links = [x for x in db.get_open_rfqs_for_supplier(req.supplier_id) if (x.get("rfqs") or {}).get("client_id") == req.client_id]
    clarification = _saved_clarification_evidence(req)
    pending_lines = []
    if req.source_message_id:
        rows = (
            db.supabase.table("pending_commercial_drafts")
            .select("id,status,candidate_rfq_ids,extracted_facts,answer_source_message_id,question_claimed_at,clarification_approval_id")
            .eq("client_id", req.client_id).eq("supplier_id", req.supplier_id)
            .eq("source_message_id", req.source_message_id).limit(1).execute()
        ).data or []
        if rows:
            draft = rows[0]
            facts = draft.get("extracted_facts") or {}
            pending_lines = facts.get("unresolved_items") or []
            if clarification and draft["status"] == "abandoned" and facts.get("closure_reason") == "No clarification received":
                return {"status": "LATE_CLARIFICATION", "draft_id": draft["id"]}
            replay = not clarification or req.clarification_source_message_id in facts.get("clarification_answers", [])
            if draft["status"] != "awaiting_rfq_resolution" or (replay and draft.get("question_claimed_at")):
                return {"status": "ALREADY_HANDLED", "recorded_items": facts.get("recorded_items", [])}
            if pending_lines and replay:
                return {"status": "CLARIFICATION_REQUIRED", "items": [],
                        "resolved_items": facts.get("resolved_items", []), "unresolved_items": pending_lines,
                        "bundle_id": facts.get("bundle_id"),
                        "candidate_rfqs": [{"rfq_id": rfq_id} for rfq_id in draft["candidate_rfq_ids"]]}
            if pending_lines:
                allowed = {str(rfq_id) for rfq_id in draft["candidate_rfq_ids"]}
                links = [row for row in links if str(row["rfqs"]["id"]) in allowed]
                clarification = {**clarification, "unresolved_items": pending_lines,
                                 "sent_question": _sent_clarification_question(req, draft, clarification)}
    invitation_reply_id = None if clarification else req.reply_to_message_id
    evidence = _invitation_evidence(req.client_id, req.supplier_id, req.source_message_id, invitation_reply_id)
    bundle_id = evidence[0]["bundle_id"] if invitation_reply_id and len(evidence) == 1 else None
    if bundle_id:
        scoped_ids = {str(item["rfq_id"]) for item in evidence[0]["items"]}
        links = [row for row in links if str(row["rfqs"]["id"]) in scoped_ids]
    if not links or (len(links) < 2 and not pending_lines):
        return {"status": "SINGLE_RFQ", "items": [], "bundle_id": bundle_id}
    analysis_links = links
    if pending_lines:
        active_ids = {str(link["rfqs"]["id"]) for link in links}
        other_ids = [rfq_id for rfq_id in draft["candidate_rfq_ids"] if str(rfq_id) not in active_ids]
        if other_ids:
            accepted_links = (
                db.supabase.table("rfq_suppliers")
                .select("current_accepted_quote_id,rfqs(id,client_id,product_name,specs)")
                .eq("supplier_id", req.supplier_id).in_("rfq_id", other_ids)
                .not_.is_("current_accepted_quote_id", "null").execute()
            ).data or []
            analysis_links = links + [link for link in accepted_links
                                      if (link.get("rfqs") or {}).get("client_id") == req.client_id]
    recent, earlier_offers = _quote_conversation_history(
        req, [str(link["rfqs"]["id"]) for link in analysis_links],
    )
    items = parse_multi_rfq_quotes(
        req.message, analysis_links, evidence, clarification,
        conversation_history=recent, earlier_offers=earlier_offers,
    ).get("items") or []
    if not items and not pending_lines:
        return {"status": "NO_ITEMS", "items": [], "bundle_id": bundle_id}
    revisions = []
    if pending_lines:
        direct = _clarification_products(clarification["message"], analysis_links, evidence)
        question = clarification.get("sent_question")
        questioned = _clarification_products(question["body"], analysis_links, evidence) if question else set()
        question_line = _question_line(question["body"], pending_lines) if question else None
        supported = []
        previous = {row["id"]: row for row in earlier_offers}
        for item in items:
            prior = previous.get(item.get("prior_quote_id"))
            excerpt = (item.get("revision_excerpt") or "").strip()
            candidate = item.get("candidate_rfq_id")
            if not prior or not excerpt or excerpt not in clarification["message"]:
                continue
            if prior["rfq_id"] != candidate or _clarification_products(excerpt, analysis_links, evidence) != {candidate}:
                continue
            try:
                validate_multi_rfq_quotes([item], [candidate])
            except (AmbiguousSupplierQuote, ValueError, TypeError):
                continue
            if (_stated_aed_prices(excerpt) == {item.get("price")}
                    and item["price"] != prior["price"] and item.get("variant_label") == prior["variant_label"]):
                revisions.append(item)
        for item in _match_clarified_lines([row for row in items if not row.get("prior_quote_id")], pending_lines):
            candidate = item.get("candidate_rfq_id")
            question_id = item.get("clarification_question_id")
            if question_id:
                if (question and question_id == question["id"] and questioned == {candidate}
                        and item["pending_index"] == question_line):
                    supported.append(item)
            elif candidate in direct:
                supported.append(item)
        items = supported
    allowed_ids = [str(x["rfqs"]["id"]) for x in links]
    safe_items = []
    unresolved_items = []
    for raw in items:
        try:
            valid = validate_multi_rfq_quotes([raw], allowed_ids)
            item = valid[0]
            safe_items.append({
                **raw, "candidate_rfq_id": item.rfq_id,
                "price": float(item.price) if item.price is not None else None,
                "is_available": item.is_available,
            })
        except (AmbiguousSupplierQuote, ValueError, TypeError) as exc:
            unresolved_items.append({
                "product_reference": raw.get("product_reference"),
                "price": raw.get("price"),
                "quantity": raw.get("quantity"),
                "delivery_time": raw.get("delivery_time"),
                "is_available": raw.get("is_available", True),
                "variant_label": raw.get("variant_label"),
                "quality_notes": raw.get("quality_notes"),
                "supplier_final": raw.get("supplier_final", False),
                "reason": str(exc),
            })
    if pending_lines:
        answered = {item["pending_index"] for item in safe_items}
        remaining = [line for index, line in enumerate(pending_lines) if index not in answered]
        if not answered:
            return {"status": "CLARIFICATION_INCOMPLETE", "items": [], "unresolved_items": remaining,
                    "draft_id": draft.get("id"), "bundle_id": bundle_id}
        revised_ids = [item["candidate_rfq_id"] for item in revisions]
        revisions = [item for item in revisions if revised_ids.count(item["candidate_rfq_id"]) == 1
                     and item["candidate_rfq_id"] not in {line["candidate_rfq_id"] for line in safe_items}]
        return {"status": "CLARIFICATION_MAPPED", "items": safe_items, "revisions": revisions, "draft_id": draft.get("id"),
                "pending_items": pending_lines, "unresolved_items": remaining, "bundle_id": bundle_id}
    if unresolved_items:
        return {
            "status": "CLARIFICATION_REQUIRED",
            "items": [],
            "resolved_items": safe_items,
            "unresolved_items": unresolved_items,
            "bundle_id": bundle_id,
            "candidate_rfqs": [
                {"rfq_id": row["rfqs"]["id"], "product_name": row["rfqs"].get("product_name"),
                 "item_number": row["rfqs"].get("item_number"),
                 "last_paid_price_hint": row["rfqs"].get("last_quote")}
                for row in links
            ],
            "instruction": (
                "Save the source message and all extracted facts in a pending commercial draft. "
                "Ask one precise clarification for the unresolved line(s). A last_paid_price_hint can help phrase a question, never establish the match. Never repeat pricing "
                "facts already captured. The process tool records verified lines without closing the draft."
            ),
        }
    distinct_ids = {item["candidate_rfq_id"] for item in safe_items}
    status = "MAPPED" if len(distinct_ids) >= 2 else "SINGLE_RFQ"
    return {
        "status": status,
        "items": safe_items,
        "bundle_id": bundle_id,
        "source_message_id": req.source_message_id,
        "instruction": "Persist the entire mapped list atomically with record-multi-item-quotes before making commercial commitments.",
    }



def _save_partial_supplier_reply(req: PendingCommercialDraftRequest):
    if db.is_client_automation_paused(req.client_id):
        raise HTTPException(status_code=409, detail="Tenant is in human-only pause mode.")
    source = _resolve_quote_source(req.client_id, req.supplier_id, req.source_message_id, req.raw_message)
    if not source:
        raise HTTPException(status_code=422, detail="A saved inbound source is required.")
    return db.supabase.rpc("save_supplier_reply_draft", {
        "p_client_id": req.client_id, "p_supplier_id": req.supplier_id, "p_source_id": source,
        "p_candidates": req.candidate_rfq_ids, "p_facts": req.extracted_facts,
    }).execute().data


@router.post("/process-multi-item-message")
def process_multi_item_message(
    req: MultiItemSupplierQuoteRequest,
    x_openclaw_key: Optional[str] = Header(default=None),
):
    """Save verified quote lines and keep unresolved lines open for clarification."""
    parsed = parse_multi_item_quotes(req, x_openclaw_key)
    if parsed.get("status") == "LATE_CLARIFICATION":
        flag_id = db.supabase.rpc("queue_late_supplier_clarification", {
            "p_client_id": req.client_id, "p_supplier_id": req.supplier_id,
            "p_draft_id": parsed["draft_id"], "p_answer_id": req.clarification_source_message_id,
        }).execute().data
        return {"status": "BUYER_REVIEW" if flag_id else "ALREADY_HANDLED", "flag_id": flag_id}
    if parsed.get("status") == "ALREADY_HANDLED":
        for rfq_id in {row["rfq_id"] for row in parsed.get("recorded_items", [])}:
            buyer_quote_reviews.ensure_quantity_reviews(req.client_id, rfq_id, req.supplier_id)
        return {"status": "ALREADY_HANDLED"}
    if parsed.get("status") == "CLARIFICATION_REQUIRED":
        if not req.source_message_id:
            raise HTTPException(status_code=422, detail="Persist inbound message first and supply its internal message_log UUID.")
        candidate_ids = [str(c["rfq_id"]) for c in parsed.get("candidate_rfqs") or []]
        resolved_items = parsed.get("resolved_items") or []
        saved = _save_partial_supplier_reply(
            PendingCommercialDraftRequest(
                client_id=req.client_id,
                supplier_id=req.supplier_id,
                raw_message=req.message,
                candidate_rfq_ids=candidate_ids,
                extracted_facts={
                    "resolved_items": resolved_items,
                    "unresolved_items": parsed.get("unresolved_items") or [],
                    "bundle_id": parsed.get("bundle_id"),
                },
                source_message_id=req.source_message_id,
                reply_to_message_id=req.reply_to_message_id,
                message_kind="multi_rfq_price_list",
            ),
        )
        draft = saved.get("draft") or {}
        if saved.get("outcome") == "ALREADY_HANDLED":
            return {"status": "ALREADY_HANDLED", "draft_id": draft.get("id")}
        facts = draft.get("extracted_facts") or {}
        parsed["unresolved_items"] = facts.get("unresolved_items", parsed["unresolved_items"])
        recording = saved.get("recording")
        for line in (facts.get("recorded_items") or []):
            buyer_quote_reviews.ensure_quantity_reviews(req.client_id, line["rfq_id"], req.supplier_id)
        if draft.get("question_claimed_at"):
            return {"status": "ALREADY_HANDLED", "draft_id": draft["id"]}
        resolved_items = facts.get("resolved_items", resolved_items)
        return {
            **parsed, "resolved_items": resolved_items, "draft_id": draft.get("id"), "recording": recording,
            "instruction": (
                "Verified lines with a recording result are already saved. "
                "Continue each saved offer independently and ask only about unresolved lines."
            ),
        }
    if parsed.get("status") not in {"MAPPED", "CLARIFICATION_MAPPED"}:
        return parsed
    if not req.source_message_id:
        raise HTTPException(status_code=422, detail="Persist inbound message first and supply its internal message_log UUID.")
    quote_request = RecordMultiItemQuotesRequest(
        client_id=req.client_id,
        supplier_id=req.supplier_id,
        source_message_id=req.source_message_id,
        raw_message=req.message,
        items=parsed["items"],
    )
    if parsed["status"] == "CLARIFICATION_MAPPED":
        recorded = _record_supplier_quote_lines(
            quote_request, x_openclaw_key, complete=not parsed["unresolved_items"],
            answer_id=req.clarification_source_message_id, pending_items=parsed["pending_items"],
            **({"revisions": parsed["revisions"]} if parsed.get("revisions") else {}),
        )
        if recorded.get("status") == "already_handled":
            return {"status": "ALREADY_HANDLED"}
        if recorded.get("status") == "draft_changed":
            raise HTTPException(status_code=409, detail="Another answer updated this draft. Reprocess this message.")
        if recorded.get("unresolved_items"):
            return {"status": "CLARIFICATION_REQUIRED", "draft_id": parsed["draft_id"], "items": [],
                    "resolved_items": parsed["items"], "unresolved_items": recorded["unresolved_items"],
                    "bundle_id": parsed.get("bundle_id"), "recording": recorded,
                    "instruction": "Continue the saved offers. Ask only about the remaining lines."}
        return {"status": "MULTI_RFQ_RECORDED", "bundle_id": parsed.get("bundle_id"), "recording": recorded}
    recorded = record_multi_item_quotes(quote_request, x_openclaw_key)
    if req.clarification_source_message_id:
        db.supabase.table("pending_commercial_drafts").update({"answer_source_message_id": req.clarification_source_message_id}).eq("client_id", req.client_id).eq("supplier_id", req.supplier_id).eq("source_message_id", req.source_message_id).eq("status", "resolved").execute()
    return {"status": "MULTI_RFQ_RECORDED", "bundle_id": parsed.get("bundle_id"), "recording": recorded}


@router.post("/supplier-context", dependencies=[])
def supplier_context(
    req: SupplierContextRequest,
    x_openclaw_key: Optional[str] = Header(default=None),
):
    _require_openclaw_key(x_openclaw_key)
    supplier = _get_supplier_for_client(req.client_id, req.supplier_id, req.phone_number)

    open_links = db.get_open_rfqs_for_supplier(supplier["id"])
    open_rfqs = []
    for link in open_links:
        rfq = link.get("rfqs") or {}
        if rfq.get("client_id") != req.client_id:
            continue
        accepted = db.supplier_has_accepted_quote(rfq["id"], supplier["id"])
        open_rfqs.append(
            {
                "rfq_id": rfq.get("id"),
                "product_name": rfq.get("product_name"),
                "specs": rfq.get("specs"),
                "quantity": rfq.get("quantity"),
                "category": rfq.get("category"),
                "last_quote": rfq.get("last_quote"),
                "acceptable_price_min": rfq.get("acceptable_price_min"),
                "acceptable_price_max": rfq.get("acceptable_price_max"),
                "required_delivery_days": rfq.get("required_delivery_days"),
                "due_by": rfq.get("due_by"),
                "require_quantity_deviation_approval": rfq.get("require_quantity_deviation_approval", True),
                "require_delivery_deviation_approval": rfq.get("require_delivery_deviation_approval", True),
                "deal_state": "accepted" if accepted else "awaiting_or_negotiating_quote",
                "supplier_status": link.get("status"),
                "negotiation_attempts": link.get("negotiation_attempts") or 0,
            }
        )

    history = db.get_supplier_conversation_history(
        req.client_id,
        supplier["id"],
        limit=req.history_limit,
    ) if req.history_limit else []
    active_session = db.get_active_negotiation_session_for_supplier(
        req.client_id,
        supplier["id"],
    )

    return {
        "supplier": {
            "id": supplier.get("id"),
            "name": supplier.get("name"),
            "phone_number": supplier.get("phone_number"),
            "categories": supplier.get("categories"),
            "notes": supplier.get("notes"),
        },
        "automation_paused": db.is_client_automation_paused(req.client_id),
        "active_rfqs": open_rfqs,
        "pending_rfq_clarifications": (db.supabase.table("pending_commercial_drafts").select("*")
            .eq("client_id", req.client_id).eq("supplier_id", supplier["id"])
            .eq("status", "awaiting_rfq_resolution").order("created_at").limit(30).execute().data or []),
        "conversation_history": history,
        "history_source": "database_recovery" if req.history_limit else "openclaw_session",
        "active_negotiation_session": active_session,
    }



class RecordMultiItemQuotesRequest(BaseModel):
    client_id: str
    supplier_id: str
    source_message_id: str
    raw_message: str
    items: list[dict] = Field(min_length=1)


@router.post("/record-multi-item-quotes")
def record_multi_item_quotes(req: RecordMultiItemQuotesRequest, x_openclaw_key: Optional[str] = Header(default=None)):
    """Persist verified RFQ-specific variants; reject ambiguous batches before writes.

    Caller must first parse and validate all items. Retried message/RFQ pairs
    return existing rows; no supplier WhatsApp message is sent by this endpoint.
    """
    return _record_supplier_quote_lines(req, x_openclaw_key, complete=True)


def _record_supplier_quote_lines(
    req: RecordMultiItemQuotesRequest, x_openclaw_key: Optional[str], *,
    complete: bool, answer_id: Optional[str] = None, pending_items: Optional[list] = None,
    revisions: Optional[list] = None,
):
    _require_openclaw_key(x_openclaw_key)
    if db.is_client_automation_paused(req.client_id):
        raise HTTPException(status_code=409, detail="Tenant is in human-only pause mode.")
    _get_supplier_for_client(req.client_id, req.supplier_id, None)
    links = [
        x for x in db.get_open_rfqs_for_supplier(req.supplier_id)
        if (x.get("rfqs") or {}).get("client_id") == req.client_id
    ]
    allowed_ids = [str(x["rfqs"]["id"]) for x in links]
    try:
        mapped = validate_multi_rfq_quotes(req.items, allowed_ids)
    except AmbiguousSupplierQuote as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    grouped = {}
    for original, item in zip(req.items, mapped):
        grouped.setdefault(item.rfq_id, []).append({
            "variant_label": item.variant_label,
            "price": float(item.price) if item.price is not None else None,
            "delivery_time": item.delivery_time,
            "quantity": item.quantity,
            "quality_notes": original.get("quality_notes"),
            "is_available": item.is_available,
        })
    if complete and not answer_id and len(grouped) < 2:
        raise HTTPException(status_code=422, detail="At least two distinct mapped RFQs are required.")
    # Ensure the source is a real inbound database message belonging to this tenant/supplier.
    source = (
        db.supabase.table("message_log").select("id")
        .eq("id", req.source_message_id)
        .eq("client_id", req.client_id)
        .eq("supplier_id", req.supplier_id)
        .eq("direction", "inbound").limit(1).execute()
    )
    if not source.data:
        raise HTTPException(status_code=422, detail="Source message must be a persisted inbound message.")
    # One transaction validates and writes ALL lines, with advisory locking
    # on the persisted inbound source ID to make concurrent retries safe.
    # Each item is authoritative only after the validation above passes.
    payload = {
        "p_client_id": req.client_id,
        "p_supplier_id": req.supplier_id,
        "p_source_message_id": req.source_message_id,
        "p_raw_message": req.raw_message,
        "p_items": [
            {
                "candidate_rfq_id": item.rfq_id,
                "confidence": float(raw["confidence"]),
                "price": float(item.price) if item.price is not None else None,
                "is_available": item.is_available,
                "quantity": item.quantity,
                "variant_label": item.variant_label,
                "delivery_time": item.delivery_time,
                "quality_notes": raw.get("quality_notes"),
            }
            for raw, item in zip(req.items, mapped)
        ],
    }
    try:
        if pending_items is not None:
            answer_payload = {**payload, "p_answer_id": answer_id, "p_pending": pending_items,
                              "p_indices": [line["pending_index"] for line in req.items]}
            if revisions:
                answer_payload["p_revisions"] = revisions
            rpc = "apply_supplier_answer_with_revisions" if revisions else "apply_supplier_clarification_lines"
            saved = db.supabase.rpc(rpc, answer_payload).execute()
        elif complete and not answer_id:
            saved = db.supabase.rpc("record_multi_rfqs_atomic", payload).execute()
        else:
            saved = db.supabase.rpc("record_supplier_quote_lines", {
                **payload, "p_complete": complete, "p_answer_id": answer_id,
            }).execute()
    except Exception as exc:
        raise HTTPException(status_code=409, detail="Atomic multi-RFQ quote recording failed.") from exc
    if not saved.data:
        raise HTTPException(status_code=409, detail="No quote records persisted.")
    if saved.data.get("status") in {"already_handled", "draft_changed"}:
        return saved.data
    # Recoverable/idempotent: quote persistence is complete before any decision is queued.
    for rfq_id in grouped:
        buyer_quote_reviews.ensure_quantity_reviews(req.client_id, rfq_id, req.supplier_id)
    return saved.data



def _resolve_quote_source(client_id: str, supplier_id: str, source_id: Optional[str],
                          raw_message: Optional[str]) -> Optional[str]:
    """Translate a channel message ID into a scoped inbound message_log UUID.

    Native WhatsApp IDs are text, not UUIDs. Preserve both identifiers rather
    than passing the native ID to quote RPC UUID parameters or dropping it.
    """
    if not source_id:
        return None
    source_id = source_id.strip()
    try:
        internal_id = str(UUID(source_id))
    except ValueError:
        internal_id = None
    query = (db.supabase.table("message_log").select("id,body")
             .eq("client_id", client_id).eq("supplier_id", supplier_id)
             .eq("direction", "inbound"))
    result = query.eq("id" if internal_id else "external_message_id", internal_id or source_id).limit(2).execute()
    matches = result.data or []
    if len(matches) > 1:
        raise HTTPException(status_code=409, detail="Source message ID has multiple inbound records.")
    if matches:
        if raw_message and matches[0].get("body", "").strip() != raw_message.strip():
            raise HTTPException(status_code=409, detail="Source message content does not match the saved inbound message.")
        return str(UUID(matches[0]["id"]))
    if internal_id:
        raise HTTPException(status_code=422, detail="Source UUID must identify this supplier's saved inbound message.")
    if not raw_message or not raw_message.strip():
        raise HTTPException(status_code=422, detail="raw_message is required to persist a native channel message ID.")
    message_id = db.log_message(
        client_id=client_id, supplier_id=supplier_id, direction="inbound", body=raw_message,
        event_key=f"openclaw:inbound:{client_id}:{supplier_id}:{source_id}",
        external_message_id=source_id,
    )
    if not message_id:
        raise HTTPException(status_code=503, detail="Could not persist the inbound source message; quotation was not saved.")
    return str(UUID(message_id))


@router.post("/record-quote")
def record_quote(req: RecordQuoteRequest, x_openclaw_key: Optional[str] = Header(default=None)):
    _require_openclaw_key(x_openclaw_key)
    _get_supplier_for_client(req.client_id, req.supplier_id, None)
    linked = _get_rfq_and_verify_link(req.client_id, req.supplier_id, req.rfq_id)
    _require_current_bundle_rfq(req.client_id, req.supplier_id, req.rfq_id, req.reply_to_message_id)
    if linked.get("status") != "active":
        raise HTTPException(status_code=409, detail="Closed RFQ cannot receive a new supplier quotation.")

    variants = [variant.model_dump() for variant in req.variants]
    allow_post_deadline = db.can_record_post_deadline_quote(
        req.client_id,
        req.rfq_id,
        req.supplier_id,
    )
    rows = db.record_quotes_batch(
        rfq_id=req.rfq_id,
        supplier_id=req.supplier_id,
        variants=variants,
        raw_message=req.raw_message,
        source_message_id=_resolve_quote_source(req.client_id, req.supplier_id, req.source_message_id, req.raw_message),
        confidence=req.confidence,
        allow_post_deadline=allow_post_deadline,
    )
    if not rows:
        raise HTTPException(status_code=409, detail="Quote was not recorded.")
    flagged = any(_flag_price_anomaly(req.client_id, req.supplier_id, linked, row) for row in rows)
    buyer_quote_reviews.ensure_quantity_reviews(req.client_id, req.rfq_id, req.supplier_id)
    return {"recorded": True, "quotes": rows, "price_anomaly": flagged, "workflow": {
        "next_action": "evaluate_negotiation",
        "guidance": "Saving is not the end of handling. Compare each saved offer with current RFQ terms. "
                    "For a negotiable offer above authority, seek a better offer; being above budget alone "
                    "does not require human review. Preserve conditions and review proposed commercial actions. "
                    "A final offer outside authority, missing buying authority or unresolved conditions may require human review.",
    }}


@router.post("/mark-unavailable")
def mark_unavailable(req: MarkUnavailableRequest, x_openclaw_key: Optional[str] = Header(default=None)):
    _require_openclaw_key(x_openclaw_key)
    _get_supplier_for_client(req.client_id, req.supplier_id, None)
    _get_rfq_and_verify_link(req.client_id, req.supplier_id, req.rfq_id)

    row = db.record_quote(
        rfq_id=req.rfq_id,
        supplier_id=req.supplier_id,
        price=None,
        quality_notes=req.reason or "Supplier reported unavailable / no stock.",
        raw_message=req.raw_message,
        confidence="high",
        is_available=False,
        source_message_id=_resolve_quote_source(req.client_id, req.supplier_id, req.source_message_id, req.raw_message),
    )
    if not row:
        raise HTTPException(status_code=409, detail="Unavailable state was not recorded.")
    return {"recorded": True, "quote": row}


@router.post("/negotiation-decision")
def negotiation_decision(
    req: NegotiationDecisionRequest,
    x_openclaw_key: Optional[str] = Header(default=None),
):
    _require_openclaw_key(x_openclaw_key)
    _get_supplier_for_client(req.client_id, req.supplier_id, None)
    rfq = _get_rfq_and_verify_link(req.client_id, req.supplier_id, req.rfq_id)

    active_session = db.get_active_negotiation_session(
        req.client_id,
        req.rfq_id,
        req.supplier_id,
    )

    # Existing negotiations may finish after due_by. A brand-new negotiation
    # may not begin after the RFQ deadline.
    if not db.is_rfq_open(rfq) and not active_session:
        raise HTTPException(
            status_code=409,
            detail="RFQ deadline passed and no in-flight negotiation exists for this supplier.",
        )

    quote_rows = (
        db.supabase.table("quotes")
        .select("price,created_at")
        .eq("rfq_id", req.rfq_id)
        .eq("supplier_id", req.supplier_id)
        .eq("is_available", True)
        .order("created_at")
        .execute()
    )
    previous_quotes = [
        row for row in (quote_rows.data or [])
        if row.get("price") is not None and float(row["price"]) > 0
    ]

    constraints = db.get_rfq_negotiation_constraints(req.client_id, req.rfq_id)

    preflight = negotiation_engine.build_negotiation_preflight(
        rfq=rfq,
        supplier_quote=req.supplier_quote,
        previous_quotes=previous_quotes,
        active_session=active_session,
        raw_message_text=req.raw_message,
        rfq_constraints=constraints,
        extracted_delivery=req.extracted_delivery,
        extracted_quantity=req.extracted_quantity,
        extracted_variant=req.extracted_variant,
    )

    requires_human = bool(
        preflight.get("supplier_final_detected")
        or (
            preflight.get("tradeoff_evaluation", {}).get("has_tradeoff")
            and not preflight.get("tradeoff_evaluation", {}).get("is_authorized")
        )
        or preflight.get("selected_strategy") == "ESCALATE"
    )

    attempt_count = int(active_session.get("attempt_count") or 0) if active_session else 0
    latest_counter = active_session.get("latest_agent_counter") if active_session else None
    previous_counter = active_session.get("previous_agent_counter") if active_session else None

    if preflight.get("should_counter"):
        attempt_count += 1
        previous_counter = latest_counter
        latest_counter = preflight.get("recommended_anchor")
        db.supabase.table("rfq_suppliers").update(
            {"negotiation_attempts": attempt_count}
        ).eq("rfq_id", req.rfq_id).eq("supplier_id", req.supplier_id).execute()

    session_status = "awaiting_human_review" if requires_human else "active"
    session = db.create_or_update_negotiation_session(
        req.client_id,
        req.rfq_id,
        req.supplier_id,
        status=session_status,
        preferred_target=preflight.get("preferred_target"),
        acceptable_max=preflight.get("acceptable_max"),
        tolerated_final_ceiling=preflight.get("tolerated_final_ceiling"),
        initial_supplier_offer=preflight.get("initial_supplier_offer"),
        previous_supplier_offer=preflight.get("previous_supplier_offer"),
        latest_supplier_offer=preflight.get("latest_supplier_offer"),
        previous_agent_counter=previous_counter,
        latest_agent_counter=latest_counter,
        attempt_count=attempt_count,
        supplier_total_concession=preflight.get("supplier_total_concession") or 0,
        supplier_last_concession=preflight.get("supplier_last_concession") or 0,
        supplier_final_detected=bool(preflight.get("supplier_final_detected")),
        selected_strategy=preflight.get("selected_strategy"),
        strategy_phase=preflight.get("reason_code"),
    )
    if not session:
        raise HTTPException(status_code=500, detail="Negotiation decision could not be persisted.")

    return {
        "action": "counter" if preflight.get("should_counter") else "stop",
        "requires_human": requires_human,
        "counter_price": preflight.get("recommended_anchor") if preflight.get("should_counter") else None,
        "strategy": preflight.get("selected_strategy"),
        "reason_code": preflight.get("reason_code"),
        "allowed_counter_min": preflight.get("allowed_counter_min"),
        "allowed_counter_max": preflight.get("allowed_counter_max"),
        "supplier_final_detected": preflight.get("supplier_final_detected"),
        "tradeoff_evaluation": preflight.get("tradeoff_evaluation"),
        "attempts_used": attempt_count,
        "attempts_remaining": max(0, 10 - attempt_count),
        "preferred_target": preflight.get("preferred_target"),
        "acceptable_max": preflight.get("acceptable_max"),
        "negotiation_session_id": session.get("id"),
        "persisted": True,
    }


@router.post("/human-attention")
def human_attention(
    req: HumanAttentionRequest,
    x_openclaw_key: Optional[str] = Header(default=None),
):
    _require_openclaw_key(x_openclaw_key)
    _get_supplier_for_client(req.client_id, req.supplier_id, None)
    if req.rfq_id:
        _get_rfq_and_verify_link(req.client_id, req.supplier_id, req.rfq_id)

    rows = db.flag_for_human_review(
        client_id=req.client_id,
        supplier_id=req.supplier_id,
        rfq_id=req.rfq_id,
        reason=req.reason,
        category=req.category,
        raw_message=req.raw_message,
        metadata=req.metadata,
    )
    return {"created": bool(rows), "flags": rows or []}


@router.post("/log-message")
def log_message(req: LogMessageRequest, x_openclaw_key: Optional[str] = Header(default=None)):
    _require_openclaw_key(x_openclaw_key)
    _get_supplier_for_client(req.client_id, req.supplier_id, None)

    direction = req.direction.strip().lower()
    if direction not in {"inbound", "outbound"}:
        raise HTTPException(status_code=422, detail="direction must be inbound or outbound")

    if req.related_rfq_id:
        linked = _get_rfq_and_verify_link(req.client_id, req.supplier_id, req.related_rfq_id)
        if linked.get("status") != "active":
            raise HTTPException(status_code=409, detail="Stale or closed RFQ. Resolve current active RFQ before logging.")

    row_id = db.log_message(
        client_id=req.client_id,
        supplier_id=req.supplier_id,
        direction=direction,
        body=req.body,
        related_rfq_id=req.related_rfq_id,
        status=req.status,
        event_key=req.event_key,
    )
    if row_id and direction == "outbound" and req.rfq_ids:
        try:
            db.supabase.rpc("link_outbound_commercial_rfqs", {
                "p_message_id": row_id,
                "p_client_id": req.client_id,
                "p_supplier_id": req.supplier_id,
                "p_rfq_ids": req.rfq_ids,
            }).execute()
        except Exception as exc:
            # Never present an unlinked commercial message as successfully logged.
            raise HTTPException(status_code=409, detail="Outbound RFQ associations could not be verified or saved") from exc
    if row_id and direction == "outbound" and req.external_message_id:
        db.mark_message_sent(row_id, external_message_id=req.external_message_id)
    return {"logged": bool(row_id), "message_id": row_id}



class SupplierRevisionRequest(BaseModel):
    client_id: str
    supplier_id: str
    rfq_id: str
    new_quote_id: str


@router.post("/mark-quote-revision")
def mark_quote_revision(req: SupplierRevisionRequest, x_openclaw_key: Optional[str] = Header(default=None)):
    """Option B: historical accepted deal remains recorded but becomes invalid."""
    _require_openclaw_key(x_openclaw_key)
    if db.is_client_automation_paused(req.client_id):
        raise HTTPException(status_code=409, detail="Client is paused; human action required.")
    _get_supplier_for_client(req.client_id, req.supplier_id, None)
    _get_rfq_and_verify_link(req.client_id, req.supplier_id, req.rfq_id)
    result = db.mark_supplier_quote_revision(req.client_id, req.rfq_id, req.supplier_id, req.new_quote_id)
    if not result:
        raise HTTPException(status_code=409, detail="Could not mark revision pending; check accepted and revised quotes.")
    return result


@router.post("/accept-negotiated-quote")
def accept_negotiated_quote(
    req: AcceptNegotiatedQuoteRequest,
    x_openclaw_key: Optional[str] = Header(default=None),
):
    _require_openclaw_key(x_openclaw_key)
    _get_supplier_for_client(req.client_id, req.supplier_id, None)
    rfq = _get_rfq_and_verify_link(req.client_id, req.supplier_id, req.rfq_id)
    # A separate acceptance endpoint must enforce the same buyer limits as
    # counteroffers; reviewing a counter cannot authorize accepting a deal.
    if not req.approval_id:
        raise HTTPException(status_code=409, detail="Acceptance requires approved commercial review ID.")
    if not req.quote_id:
        raise HTTPException(status_code=422, detail="Acceptance requires an exact persisted quote_id.")
    rfq = apply_constraints(rfq, db.get_rfq_negotiation_constraints(req.client_id, req.rfq_id))
    offer = _current_offer(req.rfq_id, req.supplier_id, req.quote_id)
    if not offer:
        raise HTTPException(status_code=409, detail="Select the current offer; this quote is superseded or ambiguous.")
    policy = price_policy(rfq)
    if policy["acceptable_max"] is None or float(offer["price"]) > policy["acceptable_max"]:
        raise HTTPException(status_code=409, detail="Offer is outside buyer price authority.")
    if req.price is not None and float(req.price) != float(offer["price"]):
        raise HTTPException(status_code=409, detail="Acceptance price differs from current offer.")
    if req.quantity is not None and req.quantity != offer.get("quantity"):
        raise HTTPException(status_code=409, detail="Acceptance quantity differs from current offer.")
    result = db.supabase.rpc("accept_resolved_quote", {
        "p_approval_id": req.approval_id, "p_client_id": req.client_id,
        "p_supplier_id": req.supplier_id, "p_rfq_id": req.rfq_id,
        "p_quote_id": req.quote_id, "p_offer": offer,
        "p_accepted_by": req.accepted_by,
    }).execute()
    if not result.data:
        raise HTTPException(status_code=409, detail="Approval or offer changed, expired, or is outside authority. Review again.")
    return {"accepted": True, "quote": offer, "progress": {"deal": "accepted", "negotiation": "completed", "confirmation": "pending"}}


@router.post("/prepare-outbound-delivery")
def prepare_outbound_delivery(req: PrepareOutboundDeliveryRequest, x_openclaw_key: Optional[str] = Header(default=None)):
    """Bind a pending outgoing WhatsApp turn to an existing row before transport.

    No database rows are created and no commercial authorization decisions occur.
    """
    _require_openclaw_key(x_openclaw_key)
    supplier = _get_supplier_for_client(req.client_id, req.supplier_id, req.phone_number)
    sent_body = req.body or ""
    canonical_body = re.sub(r"^\[(?:Procurment|Procurement) Agent\]\s*", "", sent_body, count=1)
    matches = []
    for body in dict.fromkeys([canonical_body, sent_body]):
        rows = (
            db.supabase.table("message_log").select("id,status,body,created_at")
            .eq("client_id", req.client_id).eq("supplier_id", supplier["id"])
            .eq("direction", "outbound").eq("body", body)
            .in_("status", ["queued", "sending"])
            .order("created_at", desc=True).limit(2).execute()
        ).data or []
        matches.extend(rows)
    unique = {r["id"]: r for r in matches}
    if len(unique) != 1:
        return {"bound": False, "reason": "no_unique_pending_outbound_record"}
    return {"bound": True, "message_log_id": next(iter(unique))}


@router.post("/message-delivery")
def message_delivery(
    req: MessageDeliveryRequest,
    x_openclaw_key: Optional[str] = Header(default=None),
):
    _require_openclaw_key(x_openclaw_key)
    supplier = _get_supplier_for_client(req.client_id, req.supplier_id, req.phone_number)

    # OpenClaw's WhatsApp reply tag is added at the transport layer, after
    # procurement_log_message saved the undecorated text. Normalize ONLY the
    # known tag; never fuzzy-match unrelated commercial messages.
    sent_body = req.body or ""
    canonical_body = re.sub(r"^\[Procurment Agent\]\s*", "", sent_body, count=1)
    canonical_body = re.sub(r"^\[Procurement Agent\]\s*", "", canonical_body, count=1)

    if req.message_log_id:
        found = (
            db.supabase.table("message_log").select("*")
            .eq("id", req.message_log_id)
            .eq("client_id", req.client_id)
            .eq("supplier_id", supplier["id"])
            .eq("direction", "outbound")
            .limit(1).execute()
        )
        row = (found.data or [None])[0]
        if row and row.get("body") not in {canonical_body, sent_body}:
            raise HTTPException(status_code=409, detail="Bound outbound row text differs from delivered message")
    else:
        # Legacy source without a bound row: exact body fallback only.
        row = db.find_latest_message_by_body(
            client_id=req.client_id,
            supplier_id=supplier["id"],
            direction="outbound",
            body=canonical_body,
            related_rfq_id=req.related_rfq_id,
        )
    if not row:
        # Delivery callbacks reconcile an existing message, never invent a
        # standalone sent record (which could conceal a broken outbound log).
        raise HTTPException(status_code=404, detail="No matching outbound message to reconcile")
    row_id = row["id"]
    if req.success:
        if not req.external_message_id:
            raise HTTPException(status_code=422, detail="Successful delivery must include platform message ID")
        if row.get("status") == "sent":
            if row.get("external_message_id") == req.external_message_id:
                return {"updated": True, "message_log_id": row_id, "already_recorded": True}
            raise HTTPException(status_code=409, detail="Message already marked sent with a different platform ID")
        updated = db.mark_message_sent(row_id, external_message_id=req.external_message_id)
    else:
        if row.get("status") == "sent":
            return {"updated": False, "message_log_id": row_id, "reason": "already_sent"}
        updated = db.mark_message_failed(row_id, req.error or "OpenClaw delivery failed")
    if not updated:
        raise HTTPException(status_code=503, detail="Could not persist delivery status")
    return {"updated": True, "message_log_id": row_id}
