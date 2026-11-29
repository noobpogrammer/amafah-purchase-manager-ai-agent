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
