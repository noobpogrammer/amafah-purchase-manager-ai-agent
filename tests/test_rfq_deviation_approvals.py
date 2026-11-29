import pytest
from commercial_policy import deviation_reviews

@pytest.mark.parametrize("quantity_switch,delivery_switch,quantity,days,expected", [
    (True, True, 10, 2, []), (True, True, 10, 1, []),
    (True, True, 8, 4, ["quantity", "delivery"]),
    (False, True, 9, 3, ["delivery"]), (True, False, 9, 3, ["quantity"]),
    (False, False, 8, 4, []), (False, False, 7, 5, ["quantity", "delivery"]),
])
def test_independent_rfq_permissions(quantity_switch, delivery_switch, quantity, days, expected):
    rfq = {"quantity": 10, "quantity_flexible": True, "quantity_min": 8, "quantity_max": 10,
           "required_delivery_days": 2, "delivery_flexible": True, "max_delivery_days": 4,
           "require_quantity_deviation_approval": quantity_switch, "require_delivery_deviation_approval": delivery_switch}
    assert deviation_reviews(rfq, {"quantity": quantity, "resolved_delivery_days": days}) == expected

def test_existing_requests_default_to_buyer_review():
    rfq = {"quantity": 10, "quantity_flexible": True, "quantity_min": 8, "quantity_max": 10,
           "required_delivery_days": 2, "delivery_flexible": True, "max_delivery_days": 4}
    assert deviation_reviews(rfq, {"quantity": 8, "resolved_delivery_days": 3}) == ["quantity", "delivery"]


def test_after_four_days_meets_day_five_and_open_ended_wording_needs_clarification():
    from commercial_policy import resolve_offers, validate_terms

    def current(text):
        return resolve_offers([{"id": "q", "quantity": 10, "delivery_time": text}])[0]

    rfq = {"quantity": 10, "required_delivery_days": 5}
    offer = current("after four days")
    assert deviation_reviews(rfq, offer) == []
    proposal = {"quantity": 10, "delivery_days": 4, "delivery_term": offer["delivery_term"]}
    assert validate_terms(rfq, offer, proposal) is None
    assert deviation_reviews({**rfq, "required_delivery_days": 4}, offer) == ["delivery"]
    assert current("sometime after four days")["resolved_delivery_days"] is None


def test_maximum_without_a_requested_day_still_allows_buyer_review():
    rfq = {"delivery_flexible": True, "max_delivery_days": 4, "require_delivery_deviation_approval": False}
    assert deviation_reviews(rfq, {"resolved_delivery_days": 4}) == []
    assert deviation_reviews(rfq, {"resolved_delivery_days": 5}) == ["delivery"]


@pytest.mark.parametrize("action", ["instruct", "decline"])
def test_buyer_can_respond_to_a_shortfall_without_authorizing_a_purchase(action):
    import asyncio
    from unittest.mock import AsyncMock, patch
    import main
    import buyer_quote_reviews

    offer = {"id": "q", "supplier_id": "s", "quantity": 8, "price": 24, "delivery_time": "3 days"}
    payload = main.DeviationApproval(action=action, instruction="Ask when the other two will be ready.",
                                     offer_snapshot=buyer_quote_reviews.snapshot(offer))
    buyer = {"id": "u", "client_id": "c", "role": "admin"}
    with (patch.object(main.db, "get_rfq_by_id", return_value={"status": "active", "quantity": 10}),
          patch.object(main.db, "get_quotes_for_rfq", return_value=[offer]),
          patch.object(main.db, "get_rfq_negotiation_constraints", return_value=[]),
          patch.object(main.db, "supabase") as database,
          patch.object(buyer_quote_reviews, "queue", return_value={"id": "review"}),
          patch.object(main, "decide_final_offer", new_callable=AsyncMock, return_value={"queued": True}) as decide):
        assert asyncio.run(main.approve_deviation("r", "q", payload, buyer)) == {"queued": True}
        database.rpc.assert_not_called()
        if action == "instruct":
            saved = database.table.return_value.upsert.call_args.args[0]
            assert payload.instruction in saved["metadata"]["operator_instruction"]["instruction"]
            assert saved["metadata"]["offer_snapshot"] == payload.offer_snapshot
        else:
            assert decide.await_args.args[2].decision == "decline"
