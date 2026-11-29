"""Offer-specific buyer permissions for quantity and delivery deviations."""
import db
from buyer_quote_reviews import snapshot
from commercial_policy import deadline_days, deviation_reviews


def pending(rfq, offer, approvals):
    required = deviation_reviews(rfq, offer)
    agreed = {row["dimension"] for row in approvals
              if row["quote_id"] == offer["id"] and row["offer_snapshot"] == snapshot(offer)}
    return [dimension for dimension in required if dimension not in agreed]


def approvals_for(client_id, rfq_id):
    return (db.supabase.table("rfq_offer_term_approvals")
            .select("quote_id,dimension,offer_snapshot")
            .eq("client_id", client_id).eq("rfq_id", rfq_id).execute()).data or []


def apply_permissions(rfq, offer, approvals):
    """Only use these effective limits when checking this exact offer for purchase."""
    result = dict(rfq)
    approved = {row["dimension"] for row in approvals
                if row["quote_id"] == offer["id"] and row["offer_snapshot"] == snapshot(offer)}
    if "quantity" in approved:
        result.update(quantity_flexible=True, quantity_min=offer["quantity"], quantity_max=offer["quantity"])
    if "delivery" in approved:
        result.update(delivery_flexible=True, max_delivery_days=deadline_days(offer))
    return result


def legacy_quantity_approved(client_id, supplier_id, rfq_id, offer):
    return db.supabase.rpc("legacy_quantity_approval_matches", {
        "p_client_id": client_id, "p_rfq_id": rfq_id, "p_supplier_id": supplier_id,
        "p_quote_id": offer["id"], "p_offer": snapshot(offer),
    }).execute().data is True
