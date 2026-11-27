"""Long-term memory, short-term context, card display, booking confirmation and source hygiene."""

import asyncio
import re
from datetime import datetime
from pathlib import Path

import pytest

from cars.agent import Agent, TEXT_REQUEST, context_block
from cars.providers import Usage
from cars.search import Filters, Search
from cars.store import DUBAI, Store
from cars.tools import ToolContext, execute
from cars.tools.base import buyer_confirmed, describe_search

NOW = datetime(2026, 11, 23, 9, tzinfo=DUBAI)
ROOT = Path(__file__).resolve().parents[1]


class Recorder:
    """Scripted provider that remembers the system prompt of every round."""

    name = "recorder"

    def __init__(self, scripts):
        self.scripts, self.systems = list(scripts), []

    async def stream(self, system, messages, tools, **kwargs):
        self.systems.append(system)
        for item in self.scripts.pop(0) if self.scripts else [("text", "Done.")]:
            if item[0] == "text":
                yield {"type": "text", "text": item[1]}
            elif item[0] == "tool":
                _, identity, name, arguments = item
                yield {"type": "tool_end", "id": identity, "name": name, "input": arguments}
        yield {"type": "end", "stop_reason": "end_turn", "usage": Usage(input_tokens=1, output_tokens=1)}


@pytest.fixture
def runtime(inventory_db):
    database, version = inventory_db
    search = Search(database, version)
    store = Store(database, database.with_suffix(".csv"), now=lambda: NOW)
    token = store.start()["profile_token"]
    session = store.start(token)["session_id"]
    return search, store, token, session


def turn(agent, runtime, request_id, message, session=None):
    _, _, token, default_session = runtime

    async def run():
        return [event async for event in agent.stream(token, session or default_session, request_id, message)]

    events = asyncio.run(run())
    return next(event["turn"] for event in events if event["type"] == "done")


SEARCH_MAZDA = ("tool", "t1", "search_listings", {"make": "mazda", "max_price": 60000})


def test_a_search_is_remembered_and_offered_in_a_new_chat(runtime):
    search, store, token, _ = runtime
    provider = Recorder([[SEARCH_MAZDA], [("text", "Here are Mazdas.")], [("text", "Welcome back.")]])
    agent = Agent(search, store, [provider])
    turn(agent, runtime, "r1", "Show me Mazdas up to 60k")
    assert any("Mazda" in item and "60,000" in item for item in store.profile(token)["inquiries"])
    assert store.profile(token)["last_search"]["make"] == "mazda"
    assert "first message of a new chat." in provider.systems[0]  # nothing to remember yet

    new_chat = store.start(token)["session_id"]
    store.update_profile(token, {"display_name": "Omar"})
    turn(agent, runtime, "r2", "Hi again", session=new_chat)
    system = provider.systems[-1]
    assert "Recent searches from earlier chats" in system and "Mazda" in system
    assert "returning buyer" in system and "Omar" in system


def test_pagination_does_not_pollute_memory(runtime):
    search, store, token, _ = runtime
    filters = {"max_price": 150000, "limit": 3}
    provider = Recorder([
        [("tool", "t1", "search_listings", filters)], [("text", "Here are three cars.")],
        [("tool", "t2", "search_listings", {**filters, "offset": 3})], [("text", "Here are the next three.")],
    ])
    agent = Agent(search, store, [provider])
    first = turn(agent, runtime, "r1", "Show me three cars up to 150k")
    second = turn(agent, runtime, "r2", "Show me three more")
    first_ids = {row["id"] for row in first["listings"]}
    next_ids = {row["id"] for row in second["listings"]}
    assert len(first_ids) == len(next_ids) == 3
    assert not first_ids & next_ids
    assert store.profile(token)["inquiries"] == ["up to AED 150,000"]


def test_cards_from_an_earlier_turn_are_not_shown_again(runtime):
    search, store, token, _ = runtime
    provider = Recorder([[SEARCH_MAZDA], [("text", "Here are Mazdas.")], [("text", "You're welcome!")]])
    agent = Agent(search, store, [provider])
    first = turn(agent, runtime, "r1", "Show me Mazdas up to 60k")
    assert first["listings"] and first["presentation"] == "cards"
    second = turn(agent, runtime, "r2", "Thanks!")
    assert second["listings"] == [] and second["presentation"] == "none"


def test_agent_remembers_it_has_asked_for_lead_details(runtime):
    search, store, _, _ = runtime
    provider = Recorder([[("text", "Here are Mazdas. What is your budget?")], [("text", "Mileage is not stated.")]])
    agent = Agent(search, store, [provider])
    turn(agent, runtime, "r1", "Show me Mazdas")
    turn(agent, runtime, "r2", "What is the mileage?")
    assert "already asked for lead details" in provider.systems[-1]


@pytest.mark.parametrize("message", ["Compare them, give it to me in text", "Just words please", "in plain text",
                                     "explain it as prose", "no cards"])
def test_text_requests_suppress_default_cards(runtime, message):
    assert TEXT_REQUEST.search(message)
    search, store, token, _ = runtime
    provider = Recorder([[SEARCH_MAZDA], [("text", "Here is the comparison in words.")]])
    done = turn(Agent(search, store, [provider]), runtime, "r1", message)
    assert done["listings"] == []


def test_context_block_names_the_cars_and_flags_missing_lead_details(runtime):
    search, *_ = runtime
    first = sorted(search.terms)[0]
    row = search.get(first)
    profile = {"display_name": "Omar", "saved": [first], "inquiries": ["white SUV under AED 70,000"],
               "budget_min": None, "budget_max": None, "needs": ""}
    block = context_block(profile, [first], "2026-11-23", "", {}, search=search, turns=0)
    assert f"1. #{first} {row['year']} {row['make'].title()}" in block
    assert "Shortlist: #" in block and str(row["year"]) in block
    assert "Recent searches from earlier chats (oldest first): white SUV under AED 70,000." in block
    assert "returning buyer" in block
    assert "Lead details still missing: budget and needs" in block
    done = {**profile, "budget_max": 80000, "needs": "seven seats"}
    assert "complete; do not ask again" in context_block(done, [], "2026-11-23", "", {}, search=search, turns=3)
    assert "first message of a new chat" not in context_block(done, [], "2026-11-23", "", {}, turns=3)
    assert "Lead details still missing: needs" in context_block({**profile, "budget_max": 1}, [], "d", "")


def test_search_labels_are_short_and_readable():
    assert describe_search(Filters(exterior_colour="white", body_style="suv", max_price=70000,
                                   max_price_exclusive=True)) == "white SUV under AED 70,000"
    assert describe_search(Filters(makes=["toyota", "nissan"], min_year=2018, excluded_makes=["kia"])) == (
        "Toyota or Nissan 2018 or newer excluding Kia")
    assert describe_search(Filters()) == ""


@pytest.mark.parametrize("message", ["Yes, confirm.", "yep go ahead", "Sure", "book it", "No problem, yes please do",
                                     "نعم", "Sounds good!"])
def test_clear_confirmations_pass(message):
    assert buyer_confirmed(message)


@pytest.mark.parametrize("message", ["Hmm, what about the price?", "No, wait", "not yet", "Can I think about it?",
                                     "yes but hold on", "don't book it", ""])
def test_unclear_or_negative_messages_do_not_confirm(message):
    assert not buyer_confirmed(message)


def test_no_attached_message_skips_the_guard():
    assert buyer_confirmed(None)


def test_a_token_is_not_spent_on_a_message_that_is_not_a_yes(runtime):
    search, store, token, session = runtime
    snapshot = store.agent_snapshot(token, session)

    def context(request_id, message):
        return ToolContext(token=token, session=session, request_id=request_id, search=search, store=store,
                           state=snapshot["session"], profile=snapshot["profile"], message=message)

    def run(arguments, ctx):
        return asyncio.run(execute("book_viewing", arguments, ctx))

    booking = {"listing_id": 12, "date": "2026-11-24", "time": "10:00"}
    proposal = run(booking, context("r1", "Book #12 tomorrow at 10"))[0]
    assert proposal["status"] == "proposal"
    unsure, is_error = run({**booking, "confirmation_token": proposal["confirmation_token"]},
                           context("r2", "Hmm, what about the price?"))
    assert is_error and "does not clearly confirm" in unsure["error"] and not store.bookings(token)
    confirmed, is_error = run({**booking, "confirmation_token": proposal["confirmation_token"]},
                              context("r3", "Yes, confirm."))
    assert not is_error and confirmed["status"] == "confirmed" and len(store.bookings(token)) == 1


def test_source_files_contain_no_double_encoded_text():
    """UTF-8 text that was read as cp1252 and saved again turns an ellipsis into three garbage characters."""
    broken = re.compile("[Â-ô][\u0080-¿€‚-„…™]")
    paths = [ROOT / "app.py", ROOT / "main.py", ROOT / "README.md", *ROOT.glob("cars/**/*.py"),
             *ROOT.glob("cars/**/*.md"), *ROOT.glob("tests/**/*.py"), *ROOT.glob("knowledge/*.md")]
    offenders = [f"{path.relative_to(ROOT)}:{number}" for path in paths if path.is_file()
                 for number, line in enumerate(path.read_text(encoding="utf-8", errors="replace").splitlines(), 1)
                 if broken.search(line)]
    assert not offenders, offenders[:10]
