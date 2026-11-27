import asyncio
from datetime import datetime

import pytest

from cars.agent import Agent
from cars.providers import ProviderFailure, Usage
from cars.search import Search
from cars.store import DUBAI, Store


NOW = datetime(2026, 11, 23, 9, tzinfo=DUBAI)


class Scripted:
    def __init__(self, name, script):
        self.name = name
        self.scripts = script if script and isinstance(script[0], list) else [script]
        self.calls = []

    async def stream(self, system, messages, tools, **kwargs):
        self.calls.append([dict(message) for message in messages])
        items = self.scripts.pop(0) if self.scripts else [("text", "Done.")]
        for item in items:
            if item[0] == "text":
                yield {"type": "text", "text": item[1]}
            elif item[0] == "tool":
                _, identity, name, arguments = item
                yield {"type": "tool_end", "id": identity, "name": name, "input": arguments}
            elif item[0] == "fail":
                raise ProviderFailure("simulated", status=item[1], malformed=item[2] if len(item) > 2 else False)
        yield {"type": "end", "stop_reason": "end_turn", "usage": Usage(input_tokens=1, output_tokens=1)}


@pytest.fixture
def runtime(inventory_db):
    database, version = inventory_db
    search = Search(database, version)
    store = Store(database, database.with_suffix(".csv"), now=lambda: NOW)
    token = store.start()["profile_token"]
    session = store.start(token)["session_id"]
    return search, store, token, session


def drive(agent, runtime, request_id="req-fallback"):
    search, store, token, session = runtime

    async def run():
        return [event async for event in agent.stream(token, session, request_id, "test")]

    return asyncio.run(run())


def test_429_before_text_falls_back_and_honours_cooldown(runtime):
    claude = Scripted("claude", [("fail", 429)])
    gemini = Scripted("gemini", [("text", "Gemini completed the turn.")])
    search, store, token, session = runtime
    agent = Agent(search, store, [claude, gemini])
    events = drive(agent, runtime)
    done = next(event["turn"] for event in events if event["type"] == "done")
    assert done["text"] == "Gemini completed the turn." and done["provider"] == "gemini"
    assert done["fallback_reason"].startswith("claude:429")
    assert agent.cooldown_until["claude"] > 0
    second = Scripted("gemini", [("text", "Second turn.")])
    agent.providers = [claude, second]
    drive(agent, runtime, "req-fallback-2")
    assert len(claude.calls) == 1  # claude was skipped during cooldown
    assert len(second.calls) == 1


def test_500_after_tool_round_resumes_without_rerunning_the_tool(runtime):
    claude = Scripted("claude", [
        [("tool", "t1", "search_listings", {"max_price": 40_000})],
        [("fail", 500)],
    ])
    gemini = Scripted("gemini", [("text", "Continuing from the search results.")])
    search, store, token, session = runtime
    events = drive(Agent(search, store, [claude, gemini]), runtime)
    done = next(event["turn"] for event in events if event["type"] == "done")
    assert done["text"] == "Continuing from the search results."
    assert done["tools"] == ["search_listings"]
    carried = [block for message in gemini.calls[0] if message["role"] == "user"
               for block in message["content"] if block.get("type") == "tool_result"]
    assert carried and carried[0]["tool_use_id"] == "t1"


def test_mid_text_failure_sends_text_reset_then_finishes_on_gemini(runtime):
    claude = Scripted("claude", [("text", "This is a partial "), ("fail", 500)])
    gemini = Scripted("gemini", [("text", "This is the complete answer.")])
    search, store, token, session = runtime
    events = drive(Agent(search, store, [claude, gemini]), runtime)
    kinds = [event["type"] for event in events]
    assert "text_reset" in kinds
    streamed = "".join(event.get("text", "") for event in events if event["type"] == "text")
    assert streamed.startswith("This is a partial ")
    done = next(event["turn"] for event in events if event["type"] == "done")
    assert done["text"] == "This is the complete answer."


def test_both_providers_down_gives_error_and_persists_no_partial_turn(runtime):
    claude = Scripted("claude", [("fail", 500)])
    gemini = Scripted("gemini", [("fail", 503)])
    search, store, token, session = runtime
    events = drive(Agent(search, store, [claude, gemini]), runtime)
    assert any(event["type"] == "error" for event in events)
    assert not any(event["type"] == "done" for event in events)
    assert store.get_turn(token, session, "req-fallback") is None


def test_malformed_tool_call_retries_once_on_the_same_provider(runtime):
    claude = Scripted("claude", [[("fail", None, True)], [("text", "Recovered on the retry.")]])
    gemini = Scripted("gemini", [("text", "Should not be needed.")])
    search, store, token, session = runtime
    events = drive(Agent(search, store, [claude, gemini]), runtime)
    done = next(event["turn"] for event in events if event["type"] == "done")
    assert done["text"] == "Recovered on the retry."
    assert len(claude.calls) == 2 and not gemini.calls
