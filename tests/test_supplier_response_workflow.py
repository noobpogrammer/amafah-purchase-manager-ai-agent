from types import SimpleNamespace
from unittest.mock import MagicMock, patch
import pytest
import openclaw_bridge as bridge
import buyer_quote_reviews as reviews
from supplier_message_planner import validate_multi_rfq_quotes, AmbiguousSupplierQuote


def test_mixed_reply_preserves_unavailability_and_partial_quantity():
    result = validate_multi_rfq_quotes([
        {'candidate_rfq_id':'panel','confidence':1,'is_available':False,'price':None},
        {'candidate_rfq_id':'flood','confidence':1,'price':26,'delivery_time':'after 4 days'},
        {'candidate_rfq_id':'fan','confidence':1,'price':105,'quantity':2},
    ], ['panel','flood','fan'])
    assert result[0].is_available is False and result[0].price is None
    assert result[1].quantity is None and result[1].delivery_time == 'after 4 days'
    assert result[2].quantity == 2 and result[2].delivery_time is None
    with pytest.raises(AmbiguousSupplierQuote):
        validate_multi_rfq_quotes([{'candidate_rfq_id':'other','confidence':1,'is_available':False}], ['panel'])


def test_invitation_numbering_reaches_analysis_without_native_reply():
    evidence=[{'bundle_id':'old','items':[{'rfq_id':'a','item_position':2},{'rfq_id':'b','item_position':1}]}]
    with patch.object(bridge,'_request_openclaw_analysis',return_value={'items':[]}) as analyze:
        bridge.parse_multi_rfq_quotes('Item 2: 26 AED', [{'id':'a'},{'id':'b'}], evidence)
    payload=analyze.call_args.args[1]
    assert payload['invitation_evidence'] == evidence
    assert all(row['item_number'] is None for row in payload['candidate_rfqs'])


def test_missing_single_selection_cannot_abandon_multi_item_draft():
    with patch.object(bridge,'_require_openclaw_key'), patch.object(bridge,'_get_supplier_for_client'), patch.object(bridge.db,'supabase') as database:
        result=bridge.resolve_commercial_draft(bridge.ResolveCommercialDraftRequest(client_id='c',supplier_id='s',draft_id='d',answer_source_message_id='answer'), 'test')
    assert result['outcome']=='RETRY'
    database.rpc.assert_not_called()


@pytest.mark.parametrize('quantity,flex,min_qty,max_qty,expected',[(2,False,None,None,True),(5,False,None,None,False),(2,True,1,5,False),(2,True,3,5,True),(None,False,None,None,False)])
def test_quantity_decision_respects_existing_buyer_flexibility(quantity,flex,min_qty,max_qty,expected):
    assert reviews.quantity_issue({'quantity':5,'quantity_flexible':flex,'quantity_min':min_qty,'quantity_max':max_qty},{'quantity':quantity}) is expected


def test_recorded_batch_creates_quantity_decisions_without_sending():
    database=MagicMock();database.table.return_value.select.return_value.eq.return_value.eq.return_value.eq.return_value.eq.return_value.limit.return_value.execute.return_value.data=[{'id':'source'}]
    database.rpc.return_value.execute.return_value.data={'inserted':2}
    links=[{'rfqs':{'id':r,'client_id':'c'}} for r in ('a','b')]
    with patch.object(bridge,'_require_openclaw_key'), patch.object(bridge,'_get_supplier_for_client'),patch.object(bridge.db,'is_client_automation_paused',return_value=False),patch.object(bridge.db,'get_open_rfqs_for_supplier',return_value=links),patch.object(bridge.db,'supabase',database),patch.object(reviews,'ensure_quantity_reviews') as ensure:
        result=bridge.record_multi_item_quotes(bridge.RecordMultiItemQuotesRequest(client_id='c',supplier_id='s',source_message_id='source',raw_message='Panel unavailable, fan AED105 for 2',items=[{'candidate_rfq_id':'a','is_available':False,'confidence':1},{'candidate_rfq_id':'b','price':105,'quantity':2,'confidence':1}]), 'test')
    assert result['inserted']==2 and ensure.call_count==2
    payload=database.rpc.call_args.args[1]['p_items']
    assert payload[0]['price'] is None and payload[0]['is_available'] is False


def test_batch_clarification_uses_saved_subsequent_supplier_answer():
    fake=MagicMock()
    fake.table.return_value.select.return_value.eq.return_value.eq.return_value.eq.return_value.in_.return_value.execute.return_value.data=[
        {'id':'original','body':'Item 1 unavailable; item 2 AED26','created_at':'2026-11-16T12:00:00Z'},
        {'id':'answer','body':'1 panel, 2 floodlight','created_at':'2026-11-16T12:01:00Z'}]
    req=bridge.MultiItemSupplierQuoteRequest(client_id='c',supplier_id='s',message='Item 1 unavailable; item 2 AED26',source_message_id='original',clarification_source_message_id='answer')
    with patch.object(bridge.db,'supabase',fake):
        evidence=bridge._saved_clarification_evidence(req)
        assert evidence['message']=='1 panel, 2 floodlight'
        req.message='Item 2 AED99'
        with pytest.raises(bridge.HTTPException):
            bridge._saved_clarification_evidence(req)


@pytest.mark.parametrize("reply", [
    "Yes, the same as before.",
    "I can supply the whole order at 25.50 each with the same delivery.",
    "Only two left. The price I mentioned still stands.",
])
def test_quote_analysis_sees_supplier_history_for_any_reply(reply):
    links = [{"rfqs": {"id": rfq, "client_id": "buyer"}} for rfq in ("fans", "lights")]
    history = [
        {"id": "oversized", "direction": "inbound", "body": "x" * 7000},
        {"id": "inbound", "direction": "inbound", "body": "AED 26 after four days"},
        {"id": "sent", "direction": "outbound", "status": "sent", "body": "Can you supply all ten?"},
        {"id": "uncertain", "direction": "outbound", "status": "unknown", "body": "Can you supply eight?"},
    ]
    req = bridge.MultiItemSupplierQuoteRequest(
        client_id="buyer", supplier_id="supplier", message=reply, source_message_id="source",
    )
    with (
        patch.object(bridge, "_require_openclaw_key"),
        patch.object(bridge, "_get_supplier_for_client"),
        patch.object(bridge.db, "get_open_rfqs_for_supplier", return_value=links),
        patch.object(bridge, "_invitation_evidence", return_value=[]),
        patch.object(bridge.db, "supabase") as database,
        patch.object(bridge.db, "get_supplier_conversation_history", return_value=history) as load_history,
        patch.object(bridge, "_prior_quote_evidence", return_value=[{
            "source_message_id": "older-offer", "source_message": "AED 105 if you collect both fans.",
        }]),
        patch.object(bridge, "_request_openclaw_analysis", return_value={"items": []}) as analyze,
    ):
        source = database.table.return_value.select.return_value
        for _ in range(3):
            source = source.eq.return_value
        source.limit.return_value.execute.return_value.data = []
        source = source.eq.return_value
        source.limit.return_value.execute.return_value.data = [{"created_at": "2026-11-16T12:00:00Z"}]
        bridge.parse_multi_item_quotes(req, "test")

    assert load_history.call_args.args == ("buyer", "supplier")
    assert load_history.call_args.kwargs["before"] == "2026-11-16T12:00:00Z"
    payload = analyze.call_args.args[1]
    assert payload["message"] == reply
    assert payload["earlier_offers"][0]["source_message"] == "AED 105 if you collect both fans."
    assert [message["id"] for message in payload["conversation_history"]] == ["inbound", "sent"]
    assert payload["conversation_history"][1]["body"] == "Can you supply all ten?"


@pytest.mark.parametrize("clarified_price, expected_status", [
    (105, "MULTI_RFQ_RECORDED"),
    (110, "CLARIFICATION_INCOMPLETE"),
])
def test_clarification_records_only_the_remaining_open_item(clarified_price, expected_status):
    pending = {"product_reference": "item 3", "price": 105, "quantity": 2}
    links = [{"rfqs": {"id": "fan", "client_id": "c", "product_name": "48-inch fan"}}]
    req = bridge.MultiItemSupplierQuoteRequest(
        client_id="c", supplier_id="s", message="Two other quotes and item 3 at 105 for 2",
        source_message_id="original", clarification_source_message_id="answer",
    )
    with (
        patch.object(bridge, "_require_openclaw_key"),
        patch.object(bridge, "_get_supplier_for_client"),
        patch.object(bridge.db, "get_open_rfqs_for_supplier", return_value=links),
        patch.object(bridge, "_saved_clarification_evidence", return_value={"message": "I meant the 48-inch fan"}),
        patch.object(bridge, "_invitation_evidence", return_value=[]),
        patch.object(bridge, "_quote_conversation_history", return_value=([], [])),
        patch.object(bridge.db, "supabase") as database,
        patch.object(bridge, "_request_openclaw_analysis", return_value={"items": [{
            "candidate_rfq_id": "fan", "price": clarified_price, "quantity": 2, "confidence": 1,
        }]}) as analyze,
        patch.object(bridge, "_record_supplier_quote_lines", return_value={"inserted": 1}) as record,
    ):
        draft = database.table.return_value.select.return_value
        for _ in range(3):
            draft = draft.eq.return_value
        draft.limit.return_value.execute.return_value.data = [{
            "status": "awaiting_rfq_resolution",
            "candidate_rfq_ids": ["panel", "flood", "fan"],
            "extracted_facts": {"unresolved_items": [pending]},
        }]
        result = bridge.process_multi_item_message(req, "test")

    assert result["status"] == expected_status
    assert analyze.call_args.args[1]["clarification_evidence"]["unresolved_items"] == [pending]
    if clarified_price == 105:
        assert [line["candidate_rfq_id"] for line in record.call_args.args[0].items] == ["fan"]
        assert record.call_args.kwargs == {"complete": True, "answer_id": "answer", "pending_items": [pending]}
    else:
        record.assert_not_called()


@pytest.mark.parametrize("include_unanswered", [True, False])
def test_one_clarification_records_the_answered_product_and_keeps_the_other_open(include_unanswered):
    fan = {"product_reference": "first", "price": 105, "quantity": 2}
    light = {"product_reference": "second", "price": 26, "delivery_time": "after four days"}
    request = bridge.MultiItemSupplierQuoteRequest(
        client_id="buyer", supplier_id="supplier", source_message_id="original",
        clarification_source_message_id="answer", message="First 105 for two. Second 26 after four days.",
    )
    extracted = [{**fan, "confidence": 1, "candidate_rfq_id": "fans"}]
    if include_unanswered:
        extracted.append({**light, "confidence": 0})
    links = [{"rfqs": {"id": product, "product_name": product, "client_id": "buyer"}} for product in ("fans", "lights")]
    with (
        patch.object(bridge, "_require_openclaw_key"),
        patch.object(bridge, "_get_supplier_for_client"),
        patch.object(bridge.db, "get_open_rfqs_for_supplier", return_value=links),
        patch.object(bridge.db, "is_client_automation_paused", return_value=False),
        patch.object(bridge, "_saved_clarification_evidence", return_value={"message": "First was the fans"}),
        patch.object(bridge, "_invitation_evidence", return_value=[]),
        patch.object(bridge, "_quote_conversation_history", return_value=([], [])),
        patch.object(bridge, "_request_openclaw_analysis", return_value={"items": extracted}),
        patch.object(bridge.db, "supabase") as database,
        patch.object(reviews, "ensure_quantity_reviews"),
    ):
        lookup = database.table.return_value.select.return_value
        for _ in range(3):
            lookup = lookup.eq.return_value
        lookup.limit.return_value.execute.return_value.data = [{
            "id": "draft", "status": "awaiting_rfq_resolution",
            "candidate_rfq_ids": ["fans", "lights"],
            "extracted_facts": {"unresolved_items": [fan, light]},
        }]
        database.rpc.return_value.execute.return_value.data = {
            "status": "recorded", "quotes": [{"rfq_id": "fans"}], "unresolved_items": [light],
        }
        result = bridge.process_multi_item_message(request, "test")
    assert result["status"] == "CLARIFICATION_REQUIRED"
    assert result["recording"]["quotes"] == [{"rfq_id": "fans"}]
    assert result["unresolved_items"] == [light]


def test_replayed_answer_recovers_the_next_unsent_question():
    req = bridge.MultiItemSupplierQuoteRequest(client_id="buyer", supplier_id="supplier",
        message="Two offers", source_message_id="original", clarification_source_message_id="answer")
    remaining = {"product_reference": "other item", "price": 26}
    draft = {"id": "d", "status": "awaiting_rfq_resolution", "candidate_rfq_ids": ["fan", "light"],
             "question_claimed_at": None, "extracted_facts": {
                 "unresolved_items": [remaining], "clarification_answers": ["answer"],
                 "recorded_items": [{"rfq_id": "fan", "quote_id": "q"}]}}
    with (patch.object(bridge, "_require_openclaw_key"), patch.object(bridge, "_get_supplier_for_client"),
          patch.object(bridge.db, "get_open_rfqs_for_supplier", return_value=[]),
          patch.object(bridge, "_saved_clarification_evidence", return_value={"message": "First was the fan"}),
          patch.object(bridge.db, "supabase") as database,
          patch.object(bridge, "_request_openclaw_analysis") as analyze,
          patch.object(bridge, "_save_partial_supplier_reply", return_value={"draft": draft}),
          patch.object(reviews, "ensure_quantity_reviews")):
        lookup = database.table.return_value.select.return_value
        for _ in range(3):
            lookup = lookup.eq.return_value
        lookup.limit.return_value.execute.return_value.data = [draft]
        result = bridge.process_multi_item_message(req, "test")
        assert result["status"] == "CLARIFICATION_REQUIRED" and result["unresolved_items"] == [remaining]
        draft["question_claimed_at"] = "2026-11-16T12:15:00Z"
        assert bridge.process_multi_item_message(req, "test")["status"] == "ALREADY_HANDLED"
        analyze.assert_not_called()


@pytest.mark.parametrize("status, question, intervening, reply_id, expected", [
    ("unknown", "Is AED 105 for the ceiling fan?", True, "native-question", "CLARIFICATION_MAPPED"),
    ("sent", "Is AED 105 for the ceiling fan?", False, "different-message", "CLARIFICATION_INCOMPLETE"),
    ("sent", "Is AED 26 for the ceiling fan?", False, None, "CLARIFICATION_INCOMPLETE"),
    ("sent", "Is AED 105 for the ceiling fan?", False, None, "CLARIFICATION_MAPPED"),
    ("unknown", "Is AED 105 for the ceiling fan?", False, None, "CLARIFICATION_INCOMPLETE"),
    ("sent", "Is AED 105 for the ceiling fan?", True, None, "CLARIFICATION_INCOMPLETE"),
    ("sent", "Is AED 105 for the ceiling fan or the floodlight?", False, None, "CLARIFICATION_INCOMPLETE"),
])
def test_yes_requires_the_actual_sent_question(status, question, intervening, reply_id, expected):
    request = bridge.MultiItemSupplierQuoteRequest(
        client_id="c", supplier_id="s", source_message_id="original",
        clarification_source_message_id="answer", message="105 for two", reply_to_message_id=reply_id,
    )
    links = [{"rfqs": {"id": key, "client_id": "c", "product_name": name}}
             for key, name in [("fan", "48-inch ceiling fan"), ("light", "60W floodlight")]]
    draft = {
        "id": "draft", "status": "awaiting_rfq_resolution", "clarification_approval_id": "approval",
        "question_claimed_at": "2", "candidate_rfq_ids": ["fan", "light"],
        "extracted_facts": {"unresolved_items": [{"price": 105, "quantity": 2}, {"price": 26}]},
    }
    messages = [{"id": "out", "direction": "outbound", "body": question, "status": status, "created_at": "2", "external_message_id": "native-question"}]
    if intervening:
        messages.insert(0, {"id": "later", "direction": "outbound", "body": "Can you deliver tomorrow?",
                            "status": "sent", "created_at": "3"})
    tables = {
        "pending_commercial_drafts": [draft],
        "commercial_action_intents": [{"approved_message": question, "created_at": "1"}],
        "message_log": messages,
    }

    class Query:
        def __init__(self, data):
            self.data = list(data)

        def eq(self, field, value):
            self.data = [row for row in self.data if row.get(field) == value or
                         (field not in row and field not in {"external_message_id", "external_alt_message_id"})]
            return self

        def __getattr__(self, name):
            return lambda *args, **kwargs: self

    proposed = {"candidate_rfq_id": "fan", "price": 105, "quantity": 2, "confidence": 1,
                "clarification_question_id": "out"}
    with (
        patch.object(bridge, "_require_openclaw_key"),
        patch.object(bridge, "_get_supplier_for_client"),
        patch.object(bridge.db, "get_open_rfqs_for_supplier", return_value=links),
        patch.object(bridge, "_saved_clarification_evidence", return_value={"message": "Yes", "created_at": "4"}),
        patch.object(bridge, "_invitation_evidence", return_value=[]),
        patch.object(bridge, "_quote_conversation_history", return_value=([], [])),
        patch.object(bridge.db, "supabase") as database,
        patch.object(bridge, "_request_openclaw_analysis", return_value={"items": [proposed]}) as analyze,
    ):
        database.table.side_effect = lambda name: Query(tables[name])
        result = bridge.parse_multi_item_quotes(request, "key")
    assert result["status"] == expected
    if expected == "CLARIFICATION_MAPPED":
        assert analyze.call_args.args[1]["clarification_evidence"]["sent_question"]["body"] == question


def test_late_answer_goes_to_buyer_without_recording_a_quote():
    request = bridge.MultiItemSupplierQuoteRequest(
        client_id="buyer", supplier_id="supplier", message="105 for two",
        source_message_id="original", clarification_source_message_id="answer",
    )
    with (
        patch.object(bridge, "parse_multi_item_quotes", return_value={
            "status": "LATE_CLARIFICATION", "draft_id": "draft",
        }),
        patch.object(bridge.db, "supabase") as database,
    ):
        database.rpc.return_value.execute.return_value.data = "review"
        result = bridge.process_multi_item_message(request, "test")
    assert result == {"status": "BUYER_REVIEW", "flag_id": "review"}
    database.rpc.assert_called_once_with("queue_late_supplier_clarification", {
        "p_client_id": "buyer", "p_supplier_id": "supplier",
        "p_draft_id": "draft", "p_answer_id": "answer",
    })


def test_one_reply_can_clarify_fans_and_revise_floodlights():
    fan = {"price": 105, "quantity": 2}
    links = [{"rfqs": {"id": rfq, "product_name": name, "client_id": "buyer"}}
             for rfq, name in [("fans", "ceiling fans"), ("lights", "floodlights")]]
    req = bridge.MultiItemSupplierQuoteRequest(
        client_id="buyer", supplier_id="supplier", source_message_id="original",
        clarification_source_message_id="answer", message="105 for two, floodlights 26",
    )
    prior = {"id": "quote-26", "rfq_id": "lights", "price": 26, "variant_label": None}
    worded = "I meant the ceiling fans for the two. Floodlights can now go for AED 25.50."
    revised = {"candidate_rfq_id": "lights", "prior_quote_id": "quote-26", "confidence": 1,
               "price": 25.5, "revision_excerpt": "Floodlights can now go for AED 25.50"}
    mapped = {"candidate_rfq_id": "fans", "confidence": 1, **fan}
    with (
        patch.object(bridge, "_require_openclaw_key"),
        patch.object(bridge, "_get_supplier_for_client"),
        patch.object(bridge.db, "get_open_rfqs_for_supplier", return_value=links),
        patch.object(bridge, "_saved_clarification_evidence", return_value={"message": worded}),
        patch.object(bridge, "_invitation_evidence", return_value=[]),
        patch.object(bridge, "_quote_conversation_history", return_value=([], [prior])),
        patch.object(bridge.db, "supabase") as database,
        patch.object(bridge, "_request_openclaw_analysis", return_value={"items": [mapped, revised]}),
        patch.object(bridge, "_record_supplier_quote_lines", return_value={
            "status": "recorded", "revisions": [{"rfq_id": "lights", "quote_id": "quote-2550"}],
        }) as record,
    ):
        lookup = database.table.return_value.select.return_value
        for _ in range(3):
            lookup = lookup.eq.return_value
        lookup.limit.return_value.execute.return_value.data = [{
            "id": "draft", "status": "awaiting_rfq_resolution", "candidate_rfq_ids": ["fans", "lights"],
            "extracted_facts": {"unresolved_items": [fan]},
        }]
        result = bridge.process_multi_item_message(req, "test")
    assert result["status"] == "MULTI_RFQ_RECORDED"
    assert result["recording"]["revisions"][0]["quote_id"] == "quote-2550"
    assert record.call_args.args[0].items[0]["candidate_rfq_id"] == "fans"
    assert record.call_args.kwargs["revisions"][0]["price"] == 25.5


@pytest.mark.parametrize("numbers_clear", [True, False])
def test_hatims_numbered_reply_saves_every_verified_line(numbers_clear):
    raw = "Item 1 not available\nItem 2: AED 26, delivery after four days\nItem 3: AED 105, 2 pieces available"
    request = bridge.MultiItemSupplierQuoteRequest(
        client_id="buyer", supplier_id="supplier", source_message_id="answer", message=raw,
    )
    links = [{"rfqs": {"id": product, "client_id": "buyer"}}
             for product in ("panel", "floodlight", "fan")]
    extracted = [
        {"candidate_rfq_id": "panel", "is_available": False, "confidence": 1},
        {"candidate_rfq_id": "floodlight", "price": 26, "delivery_time": "after four days", "confidence": 1},
        {"candidate_rfq_id": "fan" if numbers_clear else None,
         "product_reference": "Item 3", "price": 105, "quantity": 2, "confidence": 1},
    ]
    with (
        patch.object(bridge, "_require_openclaw_key"),
        patch.object(bridge, "_get_supplier_for_client"),
        patch.object(bridge.db, "get_open_rfqs_for_supplier", return_value=links),
        patch.object(bridge, "_invitation_evidence", return_value=[]),
        patch.object(bridge, "_quote_conversation_history", return_value=([], [])),
        patch.object(bridge.db, "supabase") as database,
        patch.object(bridge, "_request_openclaw_analysis", return_value={"items": extracted}),
        patch.object(bridge, "record_multi_item_quotes", return_value={"status": "recorded"}) as batch,
        patch.object(bridge, "_save_partial_supplier_reply", return_value={"draft": {"id": "draft"}}) as save,
    ):
        lookup = database.table.return_value.select.return_value
        for _ in range(3):
            lookup = lookup.eq.return_value
        lookup.limit.return_value.execute.return_value.data = []
        result = bridge.process_multi_item_message(request, "test")
    if numbers_clear:
        assert result["status"] == "MULTI_RFQ_RECORDED"
        saved = batch.call_args.args[0].items
        assert saved[2]["price"] == 105 and saved[2]["quantity"] == 2 and saved[2]["delivery_time"] is None
    else:
        assert result["status"] == "CLARIFICATION_REQUIRED"
        facts = save.call_args.args[0].extracted_facts
        saved = facts["resolved_items"]
        assert [line["product_reference"] for line in facts["unresolved_items"]] == ["Item 3"]
    assert saved[0]["is_available"] is False and saved[0]["price"] is None
    assert saved[1]["price"] == 26 and saved[1]["delivery_time"] == "after four days"
