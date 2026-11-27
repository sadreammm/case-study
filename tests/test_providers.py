import asyncio
import json

import httpx
import pytest

from cars.providers import ClaudeProvider, GeminiProvider, ProviderFailure
from cars.tools import TOOLS
from cars.tools.base import clean_schema, gemini_schema


def sse(*payloads):
    return "".join(f"event: x\ndata: {json.dumps(payload)}\n\n" for payload in payloads)


def collect(provider, messages=None, tools=None):
    async def run():
        events = []
        async for event in provider.stream("system prompt", messages or [
            {"role": "user", "content": [{"type": "text", "text": "hello"}]}
        ], tools or TOOLS):
            events.append(event)
        return events

    return asyncio.run(run())


def test_claude_stream_text_partial_tool_json_parallel_calls_and_usage():
    stream = sse(
        {"type": "message_start", "message": {"usage": {"input_tokens": 120, "cache_read_input_tokens": 80,
                                                        "cache_creation_input_tokens": 10}}},
        {"type": "content_block_start", "index": 0, "content_block": {"type": "text", "text": ""}},
        {"type": "content_block_delta", "index": 0, "delta": {"type": "text_delta", "text": "Let me "}},
        {"type": "content_block_delta", "index": 0, "delta": {"type": "text_delta", "text": "search."}},
        {"type": "content_block_start", "index": 1,
         "content_block": {"type": "tool_use", "id": "toolu_1", "name": "search_listings"}},
        {"type": "content_block_delta", "index": 1, "delta": {"type": "input_json_delta", "partial_json": '{"body_type":"suv",'}},
        {"type": "content_block_delta", "index": 1, "delta": {"type": "input_json_delta", "partial_json": '"max_price":80000}'}},
        {"type": "content_block_stop", "index": 1},
        {"type": "content_block_start", "index": 2,
         "content_block": {"type": "tool_use", "id": "toolu_2", "name": "get_listing_details"}},
        {"type": "content_block_delta", "index": 2, "delta": {"type": "input_json_delta", "partial_json": '{"listing_ids":[12]}'}},
        {"type": "content_block_stop", "index": 2},
        {"type": "content_block_stop", "index": 0},
        {"type": "message_delta", "delta": {"stop_reason": "tool_use"}, "usage": {"output_tokens": 55}},
        {"type": "message_stop"},
    )
    transport = httpx.MockTransport(lambda request: httpx.Response(200, text=stream))
    events = collect(ClaudeProvider("key", "claude-haiku-5-5", transport=transport))
    assert "".join(event["text"] for event in events if event["type"] == "text") == "Let me search."
    tools = [event for event in events if event["type"] == "tool_end"]
    assert [(tool["id"], tool["name"], tool["input"]) for tool in tools] == [
        ("toolu_1", "search_listings", {"body_type": "suv", "max_price": 80000}),
        ("toolu_2", "get_listing_details", {"listing_ids": [12]}),
    ]
    end = next(event for event in events if event["type"] == "end")
    assert end["stop_reason"] == "tool_use"
    assert end["usage"].input_tokens == 120 and end["usage"].output_tokens == 55
    assert end["usage"].cache_read_tokens == 80 and end["usage"].cache_write_tokens == 10


def test_gemini_stream_text_tool_call_signature_and_usage():
    stream = sse(
        {"candidates": [{"content": {"parts": [{"text": "Hello "}]}}]},
        {"candidates": [{"content": {"parts": [{"text": "there"}]}}]},
        {"candidates": [{"content": {"parts": [{"functionCall": {
            "name": "search_listings", "args": {"make": "mazda", "max_price": 40000}, "id": "call_9"},
            "thoughtSignature": "sig-1"}]}, "finishReason": "STOP"}],
         "usageMetadata": {"promptTokenCount": 200, "candidatesTokenCount": 30,
                           "cachedContentTokenCount": 50}},
    )
    transport = httpx.MockTransport(lambda request: httpx.Response(200, text=stream))
    events = collect(GeminiProvider("key", "gemini-3.5-flash-lite", transport=transport))
    assert "".join(event["text"] for event in events if event["type"] == "text") == "Hello there"
    [tool] = [event for event in events if event["type"] == "tool_end"]
    assert tool["name"] == "search_listings" and tool["input"]["make"] == "mazda"
    assert tool["thought_signature"] == "sig-1"
    end = next(event for event in events if event["type"] == "end")
    assert end["stop_reason"] == "end_turn"
    assert end["usage"].input_tokens == 200 and end["usage"].output_tokens == 30
    assert end["usage"].cache_read_tokens == 50


def test_claude_malformed_partial_json_is_flagged():
    stream = sse(
        {"type": "content_block_start", "index": 0,
         "content_block": {"type": "tool_use", "id": "toolu_1", "name": "search_listings"}},
        {"type": "content_block_delta", "index": 0, "delta": {"type": "input_json_delta", "partial_json": '{"make":'}},
        {"type": "content_block_stop", "index": 0},
        {"type": "message_stop"},
    )
    transport = httpx.MockTransport(lambda request: httpx.Response(200, text=stream))
    with pytest.raises(ProviderFailure) as error:
        collect(ClaudeProvider("key", "model", transport=transport))
    assert error.value.malformed is True


def test_provider_http_errors_keep_status_and_retry_after():
    transport = httpx.MockTransport(lambda request: httpx.Response(429, headers={"Retry-After": "42"}))
    with pytest.raises(ProviderFailure) as error:
        collect(GeminiProvider("key", "model", transport=transport))
    assert error.value.status == 429 and error.value.retry_after == "42"
    assert "key" not in str(error.value)


def test_tool_schemas_generated_from_same_models_for_both_providers():
    for tool in TOOLS:
        claude = clean_schema(tool.input.model_json_schema())
        gemini = gemini_schema(tool.input.model_json_schema())
        assert claude["type"] == "object"
        assert "$ref" not in json.dumps(claude) and "$defs" not in json.dumps(claude)
        assert "additionalProperties" not in json.dumps(gemini)
        assert all(not isinstance(value.get("type"), str) or value["type"].isupper()
                   for value in gemini["properties"].values() if isinstance(value, dict))
    search = next(tool for tool in TOOLS if tool.name == "search_listings")
    schema = clean_schema(search.input.model_json_schema())
    assert {"makes", "max_price", "max_price_exclusive", "body_type", "required_features"} <= set(schema["properties"])
    declaration = gemini_schema(search.input.model_json_schema())
    assert declaration["type"] == "OBJECT" and declaration["propertyOrdering"]
