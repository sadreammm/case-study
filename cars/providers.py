"""Streaming adapters for Claude Messages, OpenRouter chat completions and Gemini generateContent.

Both providers consume the same canonical conversation and emit the same
small event vocabulary, so the agent loop and the HTTP layer are provider
agnostic.  Only ``httpx`` is used; SSE parsing is deliberately explicit so the
tests can replay recorded streams through a MockTransport.
"""

from __future__ import annotations

import json
import logging
import os
from dataclasses import dataclass
from typing import AsyncIterator

import httpx

from cars.tools.base import clean_schema, gemini_schema

LOG = logging.getLogger("uvicorn.error")
CLAUDE_URL = "https://api.anthropic.com/v1/messages"
OPENROUTER_URL = "https://openrouter.ai/api/v1/chat/completions"
OPENROUTER_DEFAULT_MODEL = "anthropic/claude-haiku-5.5"
OPENROUTER_FALLBACK_MODEL = "google/gemini-3.5-flash-lite"
GEMINI_URL = "https://generativelanguage.googleapis.com/v1beta/models/{model}:streamGenerateContent?alt=sse"


class ProviderFailure(Exception):
    def __init__(self, message, *, status=None, retry_after=None, malformed=False):
        super().__init__(message)
        self.status = status
        self.retry_after = retry_after
        self.malformed = malformed


@dataclass
class Usage:
    input_tokens: int = 0
    output_tokens: int = 0
    cache_read_tokens: int = 0
    cache_write_tokens: int = 0
    cost_usd: float = 0.0

    def add(self, other: "Usage"):
        self.input_tokens += other.input_tokens
        self.output_tokens += other.output_tokens
        self.cache_read_tokens += other.cache_read_tokens
        self.cache_write_tokens += other.cache_write_tokens
        self.cost_usd += other.cost_usd


def text_message(role, text):
    return {"role": role, "content": [{"type": "text", "text": text}]}


def assistant_text(messages):
    parts = []
    for message in messages:
        if message["role"] != "assistant":
            continue
        for block in message["content"]:
            if block.get("type") == "text":
                parts.append(block.get("text", ""))
    return "".join(parts)


async def _parse_sse(lines):
    """Yield decoded JSON payloads from an async SSE line iterator."""
    data = []
    async for line in lines:
        if line.startswith("data:"):
            data.append(line[5:].lstrip())
        elif not line.strip() and data:
            payload = "\n".join(data)
            data = []
            if payload != "[DONE]":
                yield json.loads(payload)
    if data:
        payload = "\n".join(data)
        if payload != "[DONE]":
            yield json.loads(payload)


class ClaudeProvider:
    name = "claude"

    def __init__(self, key, model, transport=None):
        self.key, self.model, self.transport = key, model, transport

    async def stream(self, system, messages, tools, *, max_tokens=1200, temperature=0.3) -> AsyncIterator[dict]:
        tool_specs = [{"name": tool.name, "description": tool.description,
                       "input_schema": clean_schema(tool.input.model_json_schema())} for tool in tools]
        if tool_specs:
            tool_specs[-1]["cache_control"] = {"type": "ephemeral"}
        body = {
            "model": self.model, "max_tokens": max_tokens, "stream": True, "temperature": temperature,
            "system": [{"type": "text", "text": system, "cache_control": {"type": "ephemeral"}}],
            "messages": messages,
        }
        if tool_specs:
            body["tools"] = tool_specs
        calls: dict[int, dict] = {}
        usage = Usage()
        stop_reason = None
        saw_message_stop = False
        try:
            async with httpx.AsyncClient(timeout=httpx.Timeout(60, connect=8), transport=self.transport) as client:
                async with client.stream("POST", CLAUDE_URL, headers={
                    "x-api-key": self.key, "anthropic-version": "2023-06-01",
                    "accept": "text/event-stream",
                }, json=body) as response:
                    if response.status_code >= 400:
                        detail = (await response.aread()).decode("utf-8", "replace")[:600]
                        raise ProviderFailure(f"claude HTTP {response.status_code}: {detail}",
                                              status=response.status_code,
                                              retry_after=response.headers.get("Retry-After"))
                    async for payload in _parse_sse(response.aiter_lines()):
                        kind = payload.get("type")
                        if kind == "content_block_start":
                            block = payload.get("content_block", {})
                            if block.get("type") == "tool_use":
                                index = payload.get("index", 0)
                                calls[index] = {"id": block.get("id"), "name": block.get("name"), "json": ""}
                                yield {"type": "tool_start", "id": block.get("id"), "name": block.get("name")}
                        elif kind == "content_block_delta":
                            delta = payload.get("delta", {})
                            if delta.get("type") == "text_delta" and delta.get("text"):
                                yield {"type": "text", "text": delta["text"]}
                            elif delta.get("type") == "input_json_delta":
                                index = payload.get("index", 0)
                                if index in calls:
                                    calls[index]["json"] += delta.get("partial_json", "")
                        elif kind == "content_block_stop":
                            index = payload.get("index", 0)
                            call = calls.pop(index, None)
                            if call:
                                try:
                                    args = json.loads(call["json"]) if call["json"] else {}
                                except ValueError as error:
                                    raise ProviderFailure("claude malformed tool arguments", malformed=True) from error
                                yield {"type": "tool_end", "id": call["id"], "name": call["name"], "input": args}
                        elif kind == "message_delta":
                            stop_reason = payload.get("delta", {}).get("stop_reason", stop_reason)
                            raw = payload.get("usage", {})
                            usage.output_tokens = raw.get("output_tokens", usage.output_tokens)
                        elif kind == "message_start":
                            raw = payload.get("message", {}).get("usage", {})
                            usage.input_tokens = raw.get("input_tokens", 0)
                            usage.cache_read_tokens = raw.get("cache_read_input_tokens", 0)
                            usage.cache_write_tokens = raw.get("cache_creation_input_tokens", 0)
                        elif kind == "message_stop":
                            saw_message_stop = True
                        elif kind == "error":
                            raise ProviderFailure(str(payload.get("error", "claude stream error")))
        except httpx.TimeoutException as error:
            raise ProviderFailure("claude timeout") from error
        except httpx.HTTPError as error:
            raise ProviderFailure(f"claude connection error ({type(error).__name__})") from error
        if calls:
            raise ProviderFailure("claude stream ended with an incomplete tool call", malformed=True)
        if not saw_message_stop:
            raise ProviderFailure("claude stream ended before message_stop")
        yield {"type": "end", "stop_reason": stop_reason, "usage": usage}


class GeminiProvider:
    name = "gemini"

    def __init__(self, key, model, transport=None):
        self.key, self.model, self.transport = key, model, transport

    def _contents(self, messages):
        contents = []
        names = {}
        signed = {}
        for message in messages:
            if message["role"] != "assistant":
                continue
            for block in message["content"]:
                if block.get("type") == "tool_use":
                    names[block.get("id")] = block.get("name")
                    signed[block.get("id")] = bool(block.get("thought_signature"))
        for message in messages:
            role = "model" if message["role"] == "assistant" else "user"
            parts = []
            for block in message["content"]:
                if block.get("type") == "text" and block.get("text"):
                    parts.append({"text": block["text"]})
                elif block.get("type") == "tool_use":
                    if signed.get(block.get("id")):
                        part = {"functionCall": {"name": block["name"], "args": block.get("input", {})},
                                "thoughtSignature": block["thought_signature"]}
                        if block.get("id"):
                            part["functionCall"]["id"] = block["id"]
                    else:
                        # A Claude tool call has no Gemini thought signature. Replaying it as a
                        # functionCall is rejected, so carry it as a readable trace instead.
                        part = {"text": f"[Called tool {block['name']} with "
                                        f"{json.dumps(block.get('input', {}), ensure_ascii=False)}]"}
                    parts.append(part)
                elif block.get("type") == "tool_result":
                    try:
                        response = json.loads(block.get("content") or "{}")
                    except ValueError:
                        response = {"result": block.get("content", "")}
                    if not isinstance(response, dict):
                        response = {"result": response}
                    if signed.get(block.get("tool_use_id")):
                        part = {"functionResponse": {"name": names.get(block.get("tool_use_id"), "tool"),
                                                     "response": response}}
                        if block.get("tool_use_id"):
                            part["functionResponse"]["id"] = block["tool_use_id"]
                    else:
                        part = {"text": f"[Tool result {names.get(block.get('tool_use_id'), 'tool')}: "
                                        f"{json.dumps(response, ensure_ascii=False)}]"}
                    parts.append(part)
            if parts:
                contents.append({"role": role, "parts": parts})
        return contents

    async def stream(self, system, messages, tools, *, max_tokens=1200, temperature=0.3) -> AsyncIterator[dict]:
        declarations = [{"name": tool.name, "description": tool.description,
                         "parameters": gemini_schema(tool.input.model_json_schema())} for tool in tools]
        body = {
            "systemInstruction": {"parts": [{"text": system}]},
            "contents": self._contents(messages),
            "generationConfig": {"maxOutputTokens": max_tokens, "temperature": temperature},
        }
        if declarations:
            body["tools"] = [{"functionDeclarations": declarations}]
        usage = Usage()
        stop_reason = None
        saw_finish = False
        emitted: set[str] = set()
        try:
            async with httpx.AsyncClient(timeout=httpx.Timeout(60, connect=8), transport=self.transport) as client:
                async with client.stream("POST", GEMINI_URL.format(model=self.model),
                                         headers={"x-goog-api-key": self.key, "accept": "text/event-stream"},
                                         json=body) as response:
                    if response.status_code >= 400:
                        detail = (await response.aread()).decode("utf-8", "replace")[:600]
                        raise ProviderFailure(f"gemini HTTP {response.status_code}: {detail}",
                                              status=response.status_code,
                                              retry_after=response.headers.get("Retry-After"))
                    async for payload in _parse_sse(response.aiter_lines()):
                        usage_meta = payload.get("usageMetadata", {})
                        if usage_meta:
                            usage.input_tokens = usage_meta.get("promptTokenCount", usage.input_tokens)
                            usage.output_tokens = usage_meta.get("candidatesTokenCount", usage.output_tokens)
                            usage.cache_read_tokens = usage_meta.get("cachedContentTokenCount", usage.cache_read_tokens)
                        for candidate in payload.get("candidates", []):
                            for part in candidate.get("content", {}).get("parts", []):
                                if "text" in part and not part.get("thought"):
                                    if part["text"]:
                                        yield {"type": "text", "text": part["text"]}
                                elif call := part.get("functionCall"):
                                    identity = call.get("id") or f"{call.get('name')}-{len(emitted)}"
                                    if identity in emitted:
                                        continue
                                    emitted.add(identity)
                                    yield {"type": "tool_start", "id": identity, "name": call.get("name")}
                                    yield {"type": "tool_end", "id": identity, "name": call.get("name"),
                                           "input": call.get("args") or {},
                                           "thought_signature": part.get("thoughtSignature")}
                            if candidate.get("finishReason"):
                                saw_finish = True
                                stop_reason = {"STOP": "end_turn", "MAX_TOKENS": "max_tokens",
                                               "SAFETY": "safety"}.get(candidate["finishReason"], candidate["finishReason"])
        except httpx.TimeoutException as error:
            raise ProviderFailure("gemini timeout") from error
        except httpx.HTTPError as error:
            raise ProviderFailure(f"gemini connection error ({type(error).__name__})") from error
        if not saw_finish:
            raise ProviderFailure("gemini stream ended before a finish reason")
        yield {"type": "end", "stop_reason": stop_reason, "usage": usage}


class OpenRouterProvider:
    """OpenAI-compatible streaming chat completions through OpenRouter.

    One key reaches many models. The default is Claude Haiku 5.5; a second instance with a different model
    (``name="openrouter-fallback"``) gives a same-key fallback when the first model is rate limited or down.
    """

    def __init__(self, key, model, transport=None, name="openrouter"):
        self.key, self.model, self.transport, self.name = key, model, transport, name

    def _messages(self, system, messages):
        if self.model.startswith("anthropic/"):
            # Anthropic models cache a marked prefix (tools + system); other models ignore the marker.
            system_message = {"role": "system", "content": [
                {"type": "text", "text": system, "cache_control": {"type": "ephemeral"}}]}
        else:
            system_message = {"role": "system", "content": system}
        converted = [system_message]
        for message in messages:
            blocks = message["content"]
            if message["role"] == "assistant":
                text = "".join(block.get("text", "") for block in blocks if block.get("type") == "text")
                calls = [{"id": block["id"], "type": "function",
                          "function": {"name": block["name"],
                                       "arguments": json.dumps(block.get("input") or {}, ensure_ascii=False)}}
                         for block in blocks if block.get("type") == "tool_use"]
                if not text and not calls:
                    continue
                entry = {"role": "assistant", "content": text or None}
                if calls:
                    entry["tool_calls"] = calls
                    # Reasoning models (for example Gemini 3) need their reasoning details replayed with tool calls.
                    reasoning = next((block["reasoning_details"] for block in blocks
                                      if block.get("type") == "tool_use" and block.get("reasoning_details")), None)
                    if reasoning:
                        entry["reasoning_details"] = reasoning
                converted.append(entry)
            else:
                for block in blocks:
                    if block.get("type") == "tool_result":
                        converted.append({"role": "tool", "tool_call_id": block["tool_use_id"],
                                          "content": block.get("content") or ""})
                texts = [block["text"] for block in blocks if block.get("type") == "text" and block.get("text")]
                if texts:
                    converted.append({"role": "user", "content": "\n".join(texts)})
        return converted

    async def stream(self, system, messages, tools, *, max_tokens=1200, temperature=0.3) -> AsyncIterator[dict]:
        body = {
            "model": self.model, "messages": self._messages(system, messages), "stream": True,
            "max_tokens": max_tokens, "temperature": temperature, "usage": {"include": True},
        }
        if tools:
            body["tools"] = [{"type": "function", "function": {
                "name": tool.name, "description": tool.description,
                "parameters": clean_schema(tool.input.model_json_schema(), standard=True)}} for tool in tools]
            body["tool_choice"] = "auto"
        calls: dict[int, dict] = {}
        reasoning: list = []
        usage = Usage()
        finish = None
        try:
            async with httpx.AsyncClient(timeout=httpx.Timeout(60, connect=8), transport=self.transport) as client:
                async with client.stream("POST", OPENROUTER_URL, headers={
                    "Authorization": f"Bearer {self.key}", "accept": "text/event-stream",
                }, json=body) as response:
                    if response.status_code >= 400:
                        detail = (await response.aread()).decode("utf-8", "replace")[:600]
                        raise ProviderFailure(f"{self.name} HTTP {response.status_code}: {detail}",
                                              status=response.status_code,
                                              retry_after=response.headers.get("Retry-After"))
                    async for payload in _parse_sse(response.aiter_lines()):
                        failure = payload.get("error")
                        raw = payload.get("usage") or {}
                        if raw:
                            usage.input_tokens = raw.get("prompt_tokens", usage.input_tokens)
                            usage.output_tokens = raw.get("completion_tokens", usage.output_tokens)
                            cached = raw.get("prompt_tokens_details") or {}
                            usage.cache_read_tokens = cached.get("cached_tokens", usage.cache_read_tokens)
                            usage.cache_write_tokens = cached.get("cache_write_tokens", usage.cache_write_tokens)
                            usage.cost_usd = float(raw.get("cost") or usage.cost_usd)
                        for choice in payload.get("choices") or []:
                            failure = failure or choice.get("error")
                            delta = choice.get("delta") or {}
                            if delta.get("content"):
                                yield {"type": "text", "text": delta["content"]}
                            if delta.get("reasoning_details"):
                                reasoning.extend(delta["reasoning_details"])
                            for part in delta.get("tool_calls") or []:
                                index = part.get("index", 0)
                                slot = calls.setdefault(index, {"id": None, "name": None, "json": ""})
                                function = part.get("function") or {}
                                if part.get("id"):
                                    slot["id"] = part["id"]
                                if function.get("name") and not slot["name"]:
                                    slot["name"] = function["name"]
                                    yield {"type": "tool_start", "id": slot["id"], "name": slot["name"]}
                                slot["json"] += function.get("arguments") or ""
                            if choice.get("finish_reason"):
                                finish = choice["finish_reason"]
                        if failure:
                            code = failure.get("code") if isinstance(failure, dict) else None
                            message = failure.get("message") if isinstance(failure, dict) else str(failure)
                            raise ProviderFailure(f"{self.name} stream error: {message}",
                                                  status=code if isinstance(code, int) else None)
        except httpx.TimeoutException as error:
            raise ProviderFailure(f"{self.name} timeout") from error
        except httpx.HTTPError as error:
            raise ProviderFailure(f"{self.name} connection error ({type(error).__name__})") from error
        if finish is None:
            raise ProviderFailure(f"{self.name} stream ended before a finish reason")
        if finish == "error":
            raise ProviderFailure(f"{self.name} ended the stream with an error")
        for index in sorted(calls):
            slot = calls[index]
            try:
                arguments = json.loads(slot["json"]) if slot["json"].strip() else {}
            except ValueError as error:
                raise ProviderFailure(f"{self.name} malformed tool arguments", malformed=True) from error
            if not slot["name"] or not isinstance(arguments, dict):
                raise ProviderFailure(f"{self.name} malformed tool call", malformed=True)
            event = {"type": "tool_end", "id": slot["id"] or f"call_{index}", "name": slot["name"], "input": arguments}
            if reasoning and index == min(calls):
                event["reasoning_details"] = reasoning
            yield event
        yield {"type": "end", "usage": usage, "stop_reason": {
            "stop": "end_turn", "tool_calls": "tool_use", "length": "max_tokens"}.get(finish, finish)}


def configured_providers(transport=None):
    """Providers in priority order. ``FORCE_PROVIDER`` narrows the list to one family.

    Order: Anthropic direct, OpenRouter (Claude Haiku 5.5 by default), the same-key OpenRouter fallback model,
    then Google Gemini direct. Keys starting with ``mock`` are ignored when talking to the real network.
    """
    force = os.getenv("FORCE_PROVIDER", "").casefold()

    def key(name):
        value = os.getenv(name) or ""
        return None if not value or (transport is None and value.startswith("mock")) else value

    providers = []
    if force in {"", "claude"} and (anthropic := key("ANTHROPIC_API_KEY")):
        providers.append(ClaudeProvider(anthropic, os.getenv("ANTHROPIC_MODEL", "claude-haiku-5-5"),
                                        transport=transport))
    if force in {"", "openrouter"} and (router := key("OPENROUTER_API_KEY")):
        model = os.getenv("OPENROUTER_MODEL") or OPENROUTER_DEFAULT_MODEL
        providers.append(OpenRouterProvider(router, model, transport=transport))
        fallback = os.getenv("OPENROUTER_FALLBACK_MODEL", OPENROUTER_FALLBACK_MODEL).strip()
        if fallback and fallback != model:
            providers.append(OpenRouterProvider(router, fallback, transport=transport, name="openrouter-fallback"))
    if force in {"", "gemini"} and (gemini := key("GEMINI_API_KEY")):
        providers.append(GeminiProvider(gemini, os.getenv("GEMINI_MODEL", "gemini-3.5-flash-lite"),
                                        transport=transport))
    return providers
