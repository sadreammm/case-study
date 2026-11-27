import asyncio
from datetime import datetime

import pytest

from cars.search import Search
from cars.store import DUBAI, Store
from cars.tools import ToolContext, execute


NOW = datetime(2026, 11, 23, 9, tzinfo=DUBAI)


@pytest.fixture
def ctx(inventory_db):
    database, version = inventory_db
    search = Search(database, version)
    store = Store(database, database.with_suffix(".csv"), now=lambda: NOW)
    token = store.start()["profile_token"]
    session = store.start(token)["session_id"]
    snapshot = store.agent_snapshot(token, session)
    return ToolContext(token=token, session=session, request_id="req-1", search=search, store=store,
                       state=snapshot["session"], profile=snapshot["profile"])


def run(name, arguments, ctx):
    return asyncio.run(execute(name, arguments, ctx))


def next_turn(ctx, request_id="req-2"):
    return ToolContext(token=ctx.token, session=ctx.session, request_id=request_id, search=ctx.search,
                       store=ctx.store, state=ctx.state, profile=ctx.profile, shown_ids=ctx.shown_ids,
                       presented=ctx.presented, tool_success=ctx.tool_success, numbers=ctx.numbers,
                       results=ctx.results, tool_results=ctx.tool_results)


def test_search_filters_caps_sort_and_facets(ctx):
    inclusive = run("search_listings", {"makes": ["mazda"], "max_price": 35_000, "limit": 12}, ctx)[0]
    assert inclusive["total"] == 1 and inclusive["listings"][0]["id"] == 12
    exclusive = run("search_listings", {"makes": ["mazda"], "max_price": 35_000, "max_price_exclusive": True}, ctx)[0]
    assert exclusive["total"] == 0
    cheapest = run("search_listings", {"max_price": 100_000, "sort": "price", "limit": 12}, ctx)[0]
    prices = [row["asking_price_aed"] for row in cheapest["listings"]]
    assert prices == sorted(prices) and all(price <= 100_000 for price in prices)
    suv = run("search_listings", {"body_type": "suv", "limit": 12}, ctx)[0]
    assert suv["total"] and all(row["body_type"] == "suv" for row in suv["listings"])
    features = run("search_listings", {"required_features": ["parking sensors"], "limit": 12}, ctx)[0]
    assert any(row["id"] == 12 for row in features["listings"])
    specs = run("search_listings", {"regional_spec": "gcc", "limit": 12}, ctx)[0]
    assert specs["total"] and all(row["regional_spec"] == "gcc" for row in specs["listings"])


def test_listing_details_compare_stats_and_similarity(ctx):
    details = run("get_listing_details", {"listing_ids": [21]}, ctx)[0]
    facts = details["listings"][0]["facts"]
    assert facts["mileage_km"]["value"] == 142_774
    assert "142,774" in facts["mileage_km"]["quote"]
    compared = run("compare_listings", {"listing_ids": [12, 20, 60]}, ctx)[0]
    assert len(compared["listings"]) == 3
    assert compared["spreads"]["mileage_km"] == 128_000
    stats = run("inventory_stats", {"make": "mercedes-benz", "group_by": "make"}, ctx)[0]
    assert stats["total"] >= 10 and stats["groups"][0]["count"] == stats["total"]
    priced = run("inventory_stats", {"make": "mazda", "group_by": "make"}, ctx)[0]
    assert priced["groups"][0]["price_min"] is not None
    similar = run("find_similar", {"listing_id": 12, "k": 3}, ctx)[0]
    assert len(similar["listings"]) == 3 and all(row["id"] != 12 for row in similar["listings"])


def test_price_position_reports_small_samples(ctx):
    result = run("price_position", {"listing_id": 12}, ctx)[0]
    assert result["asking_price_aed"] == 35_000
    assert result["sample_size"] >= 0
    if result["sample_size"] < 3:
        assert result["reliable"] is False and "small" in result["caveat"].casefold() or "cannot" in result["caveat"].casefold()


def test_money_tools_are_labelled_estimates(ctx):
    finance = run("finance_calculator", {"price_aed": 35_000, "down_payment_pct": 20,
                                         "annual_rate_pct": 4.9, "months": 60}, ctx)[0]
    assert finance["estimate"] is True and 400 < finance["monthly_payment_aed"] < 600
    assert finance["down_payment_aed"] == 7_000 and finance["financed_aed"] == 28_000
    ownership = run("cost_of_ownership", {"listing_id": 12, "years": 3, "km_per_year": 30_000}, ctx)[0]
    assert ownership["estimate"] is True and ownership["total"]["with_depreciation_low_aed"] > 0
    converted = run("convert_currency", {"amount": 20_000, "currency": "USD"}, ctx)[0]
    assert converted["aed"] == 73_450 and converted["rate"] == 3.6725
    guide = run("search_buying_guide", {"query": "GCC spec"}, ctx)[0]
    assert guide["guidance"] is True and guide["articles"]


def test_booking_token_flow_is_two_step_and_single_use(ctx):
    proposal = run("book_viewing", {"listing_id": 12, "date": "2026-11-24", "time": "10:00"}, ctx)[0]
    assert proposal["status"] == "proposal" and proposal["confirmation_token"]
    assert ctx.store.bookings(ctx.token) == []
    same_turn = run("book_viewing", {"listing_id": 12, "date": "2026-11-24", "time": "10:00",
                                     "confirmation_token": proposal["confirmation_token"]}, ctx)
    assert same_turn[1] is True and not ctx.store.bookings(ctx.token)
    confirmed = run("book_viewing", {"listing_id": 12, "date": "2026-11-24", "time": "10:00",
                                     "confirmation_token": proposal["confirmation_token"]}, next_turn(ctx))[0]
    assert confirmed["status"] == "confirmed"
    assert len(ctx.store.bookings(ctx.token)) == 1
    again = run("book_viewing", {"listing_id": 12, "date": "2026-11-24", "time": "10:00",
                                 "confirmation_token": proposal["confirmation_token"]}, next_turn(ctx, "req-3"))
    assert again[1] is True and ("expired" in again[0]["error"] or "used" in again[0]["error"])
    assert len(ctx.store.bookings(ctx.token)) == 1


def test_booking_rejects_bad_tokens_and_closed_days(ctx):
    bad = run("book_viewing", {"listing_id": 12, "date": "2026-11-24", "time": "10:00",
                               "confirmation_token": "not-a-token"}, ctx)
    assert bad[1] is True and not ctx.store.bookings(ctx.token)
    check = run("check_viewing_availability", {"listing_ids": [12], "date": "2026-11-29"}, ctx)[0]
    assert check["slots"][0]["slots"] == []
    unmanaged = run("book_viewing", {"listing_id": 1, "date": "2026-11-24", "time": "10:00"}, ctx)
    assert unmanaged[1] is True and "calendar" in unmanaged[0]["error"].casefold()


def test_reschedule_and_cancel_need_confirmation(ctx):
    proposal = run("book_viewing", {"listing_id": 12, "date": "2026-11-24", "time": "10:00"}, ctx)[0]
    booking = run("book_viewing", {"listing_id": 12, "date": "2026-11-24", "time": "10:00",
                                   "confirmation_token": proposal["confirmation_token"]}, next_turn(ctx))[0]
    move = run("reschedule_viewing", {"booking_id": booking["booking_id"], "date": "2026-11-25",
                                      "time": "11:00"}, next_turn(ctx, "req-3"))[0]
    assert move["status"] == "proposal"
    assert ctx.store.bookings(ctx.token)[0]["slot"].startswith("2026-11-24")
    moved = run("reschedule_viewing", {"booking_id": booking["booking_id"], "date": "2026-11-25", "time": "11:00",
                                       "confirmation_token": move["confirmation_token"]},
                next_turn(ctx, "req-4"))[0]
    assert moved["status"] == "rescheduled" and len(ctx.store.bookings(ctx.token)) == 1
    cancel = run("cancel_viewing", {"booking_id": booking["booking_id"]}, next_turn(ctx, "req-5"))[0]
    assert cancel["status"] == "proposal" and len(ctx.store.bookings(ctx.token)) == 1
    cancelled = run("cancel_viewing", {"booking_id": booking["booking_id"],
                                       "confirmation_token": cancel["confirmation_token"]},
                    next_turn(ctx, "req-6"))[0]
    assert cancelled["status"] == "cancelled" and ctx.store.bookings(ctx.token) == []


def test_profile_shortlist_alert_and_lead_writes(ctx):
    updated = run("update_profile", {"display_name": "Sara", "budget_min": 60_000,
                                     "budget_max": 90_000, "needs": "seven seats"}, ctx)[0]
    assert updated["display_name"] == "Sara" and updated["budget_max"] == 90_000
    saved = run("update_shortlist", {"add": [12, 80]}, ctx)[0]
    assert saved["count"] == 2
    removed = run("update_shortlist", {"remove": [12]}, ctx)[0]
    assert [row["id"] for row in removed["listings"]] == [80]
    invalid = run("update_shortlist", {"add": [12, 999]}, ctx)
    assert invalid[1] is True and [row["id"] for row in run("get_shortlist", {}, ctx)[0]["listings"]] == [80]
    alert = run("create_search_alert", {"filters": {"body_type": "suv", "max_price": 70_000,
                                                   "exterior_colour": "white"}, "label": "White SUV"}, ctx)[0]
    assert alert["alert_id"].startswith("AL-") and len(ctx.store.alerts(ctx.token)) == 1
    lead = run("request_seller_contact", {"listing_id": 6, "preferred_time": "tomorrow evening"}, ctx)[0]
    assert lead["reference"].startswith("CR-") and len(ctx.store.contact_requests(ctx.token)) == 1
    assert "phone" not in str(lead).casefold()


def test_present_listings_layout(ctx):
    cards = run("present_listings", {"listing_ids": [12, 80], "layout": "cards"}, ctx)[0]
    assert cards["shown"] is True and cards["count"] == 2
    assert [row["id"] for row in ctx.presented["listings"]] == [12, 80]
    none = run("present_listings", {"listing_ids": [12], "layout": "none"}, ctx)[0]
    assert none["shown"] is False and ctx.presented["listings"] == []
