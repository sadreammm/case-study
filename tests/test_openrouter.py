"""OpenRouter adapter (Claude Haiku 5.5 by default) and provider selection."""

import asyncio
import json

import httpx
import pytest

from cars.providers import OpenRouterProvider, ProviderFailure, configured_providers
from cars.tools import TOOLS


def sse(*payloads):
    return "".join(f"data: {json.dumps(payload)}\n\n" for payload in payloads)


def collect(provider, messages=None, tools=None):
    async def run():
        return [event async for event in provider.stream("system prompt", messages or [
            {"role": "user", "content": [{"type": "text", "text": "hello"}]}], TOOLS if tools is None else tools)]

    return asyncio.run(run())


def test_stream_text_partial_tool_json_reasoning_details_and_usage():
    stream = ": OPENROUTER PROCESSING\n\n" + sse(
        {"choices": [{"delta": {"role": "assistant", "content": "Let me "}}]},
        {"choices": [{"delta": {"content": "search."}}]},
        {"choices": [{"delta": {"reasoning_details": [{"type": "reasoning.encrypted", "data": "abc"}],
                                "tool_calls": [{"index": 0, "id": "call_1", "type": "function",
                                                "function": {"name": "search_listings", "arguments": '{"body_type":'}}]}}]},
        {"choices": [{"delta": {"tool_calls": [{"index": 0, "function": {"arguments": '"suv","max_price":80000}'}}]}}]},
        {"choices": [{"delta": {"tool_calls": [{"index": 1, "id": "call_2", "type": "function",
                                                "function": {"name": "get_listing_details",
                                                             "arguments": '{"listing_ids":[12]}'}}]}}]},
        {"choices": [{"delta": {}, "finish_reason": "tool_calls"}]},
        {"choices": [], "usage": {"prompt_tokens": 150, "completion_tokens": 40,
                                  "prompt_tokens_details": {"cached_tokens": 100}}},
    ) + "data: [DONE]\n\n"
    transport = httpx.MockTransport(lambda request: httpx.Response(200, text=stream))
    events = collect(OpenRouterProvider("key", "anthropic/claude-haiku-5.5", transport=transport))
    assert "".join(event["text"] for event in events if event["type"] == "text") == "Let me search."
    tools = [event for event in events if event["type"] == "tool_end"]
    assert [(tool["id"], tool["name"], tool["input"]) for tool in tools] == [
        ("call_1", "search_listings", {"body_type": "suv", "max_price": 80000}),
        ("call_2", "get_listing_details", {"listing_ids": [12]}),
    ]
    assert tools[0]["reasoning_details"] == [{"type": "reasoning.encrypted", "data": "abc"}]
    assert "reasoning_details" not in tools[1]
    end = next(event for event in events if event["type"] == "end")
    assert end["stop_reason"] == "tool_use"
    assert (end["usage"].input_tokens, end["usage"].output_tokens, end["usage"].cache_read_tokens) == (150, 40, 100)


def test_request_translates_the_conversation_and_tools():
    seen = {}

    def handler(request):
        seen["url"], seen["auth"] = str(request.url), request.headers["authorization"]
        seen["body"] = json.loads(request.content)
        return httpx.Response(200, text=sse({"choices": [{"delta": {"content": "ok"}, "finish_reason": "stop"}]}))

    messages = [
        {"role": "user", "content": [{"type": "text", "text": "Find SUVs"}]},
        {"role": "assistant", "content": [
            {"type": "text", "text": "Searching."},
            {"type": "tool_use", "id": "call_1", "name": "search_listings", "input": {"body_type": "suv"},
             "reasoning_details": [{"type": "reasoning.encrypted", "data": "abc"}]}]},
        {"role": "user", "content": [{"type": "tool_result", "tool_use_id": "call_1", "content": '{"total": 2}'}]},
    ]
    collect(OpenRouterProvider("secret", "anthropic/claude-haiku-5.5", transport=httpx.MockTransport(handler)),
            messages=messages)
    body = seen["body"]
    assert seen["url"] == "https://openrouter.ai/api/v1/chat/completions" and seen["auth"] == "Bearer secret"
    assert body["model"] == "anthropic/claude-haiku-5.5" and body["stream"] is True
    assert body["messages"][0] == {"role": "system", "content": [
        {"type": "text", "text": "system prompt", "cache_control": {"type": "ephemeral"}}]}
    assert body["messages"][1] == {"role": "user", "content": "Find SUVs"}
    assistant = body["messages"][2]
    assert assistant["content"] == "Searching." and assistant["reasoning_details"][0]["data"] == "abc"
    assert assistant["tool_calls"] == [{"id": "call_1", "type": "function", "function": {
        "name": "search_listings", "arguments": '{"body_type": "suv"}'}}]
    assert body["messages"][3] == {"role": "tool", "tool_call_id": "call_1", "content": '{"total": 2}'}
    assert {tool["type"] for tool in body["tools"]} == {"function"}
    assert {tool["function"]["name"] for tool in body["tools"]} == {tool.name for tool in TOOLS}
    assert all(tool["function"]["parameters"]["type"] == "object" for tool in body["tools"])
    booking = next(tool["function"]["parameters"] for tool in body["tools"]
                   if tool["function"]["name"] == "book_viewing")
    assert set(booking["required"]) == {"listing_id", "date", "time"}
    assert {"type": "null"} in booking["properties"]["confirmation_token"]["anyOf"]

    seen.clear()
    collect(OpenRouterProvider("secret", "google/gemini-3.5-flash-lite", transport=httpx.MockTransport(handler)))
    assert seen["body"]["messages"][0] == {"role": "system", "content": "system prompt"}


@pytest.mark.parametrize("response, expected", [
    (httpx.Response(429, headers={"Retry-After": "7"}, text="slow down"), {"status": 429, "retry_after": "7"}),
    (httpx.Response(402, text="no credits"), {"status": 402}),
    (httpx.Response(200, text=sse({"error": {"code": 503, "message": "upstream down"}})), {"status": 503}),
    (httpx.Response(200, text=sse({"choices": [{"delta": {}, "finish_reason": "error"}]})), {}),
    (httpx.Response(200, text=sse({"choices": [{"delta": {"content": "half"}}]})), {}),
    (httpx.Response(200, text=sse({"choices": [{"delta": {"tool_calls": [{"index": 0, "id": "c", "function": {
        "name": "search_listings", "arguments": '{"make": '}}]}, "finish_reason": "tool_calls"}]})),
     {"malformed": True}),
])
def test_failures_become_provider_failures(response, expected):
    transport = httpx.MockTransport(lambda request: response)
    with pytest.raises(ProviderFailure) as failure:
        collect(OpenRouterProvider("key", "anthropic/claude-haiku-5.5", transport=transport))
    for attribute, value in expected.items():
        assert getattr(failure.value, attribute) == value


KEYS = ("ANTHROPIC_API_KEY", "OPENROUTER_API_KEY", "GEMINI_API_KEY", "FORCE_PROVIDER", "OPENROUTER_MODEL",
        "OPENROUTER_FALLBACK_MODEL")


@pytest.fixture
def clean_env(monkeypatch):
    for key in KEYS:
        monkeypatch.delenv(key, raising=False)
    return monkeypatch


def test_provider_order_and_defaults(clean_env):
    clean_env.setenv("ANTHROPIC_API_KEY", "a-key")
    clean_env.setenv("OPENROUTER_API_KEY", "or-key")
    clean_env.setenv("GEMINI_API_KEY", "g-key")
    providers = configured_providers()
    assert [provider.name for provider in providers] == ["claude", "openrouter", "openrouter-fallback", "gemini"]
    assert providers[1].model == "anthropic/claude-haiku-5.5"
    assert providers[2].model == "google/gemini-3.5-flash-lite"


def test_openrouter_alone_gives_haiku_with_a_gemini_fallback_on_the_same_key(clean_env):
    clean_env.setenv("OPENROUTER_API_KEY", "or-key")
    assert [(p.name, p.model) for p in configured_providers()] == [
        ("openrouter", "anthropic/claude-haiku-5.5"), ("openrouter-fallback", "google/gemini-3.5-flash-lite")]
    clean_env.setenv("OPENROUTER_FALLBACK_MODEL", "")
    assert [p.name for p in configured_providers()] == ["openrouter"]
    clean_env.setenv("OPENROUTER_MODEL", "anthropic/claude-sonnet-5.5")
    assert configured_providers()[0].model == "anthropic/claude-sonnet-5.5"


def test_force_provider_and_mock_keys(clean_env):
    clean_env.setenv("ANTHROPIC_API_KEY", "a-key")
    clean_env.setenv("OPENROUTER_API_KEY", "or-key")
    clean_env.setenv("GEMINI_API_KEY", "g-key")
    clean_env.setenv("FORCE_PROVIDER", "openrouter")
    assert [p.name for p in configured_providers()] == ["openrouter", "openrouter-fallback"]
    clean_env.setenv("FORCE_PROVIDER", "gemini")
    assert [p.name for p in configured_providers()] == ["gemini"]
    clean_env.delenv("FORCE_PROVIDER")
    clean_env.setenv("OPENROUTER_API_KEY", "mock-key")
    clean_env.setenv("ANTHROPIC_API_KEY", "")
    clean_env.setenv("GEMINI_API_KEY", "")
    assert configured_providers() == []
    mock = httpx.MockTransport(lambda request: httpx.Response(200))
    assert [p.name for p in configured_providers(transport=mock)] == ["openrouter", "openrouter-fallback"]
