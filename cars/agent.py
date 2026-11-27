"""The streaming, tool-using agent loop."""

from __future__ import annotations

import asyncio
import json
import logging
import re
import time
from pathlib import Path
from typing import AsyncIterator

from cars.intent import COMPETITOR
from cars.providers import ProviderFailure, Usage, configured_providers, text_message
from cars.tools import TOOLS, ToolContext, execute
from cars.tools.base import name as listing_name

LOG = logging.getLogger("uvicorn.error")
PROMPT = Path(__file__).with_name("agent_prompt.md")
MAX_ROUNDS = 8
SOFT_ROUNDS = 4
TURN_SECONDS = 25.0
TEXT_REQUEST = re.compile(
    r"\b(?:text only|just (?:text|words)|(?:in|as|with) (?:plain )?(?:text|words|prose|writing)|written (?:out|form)|"
    r"no cards|without (?:the )?cards|no (?:pictures|photos|images))\b", re.I)
CONFIRM = re.compile(r"\b(?:booking|reservation|viewing)\b[^.!?\n]{0,60}\b(?:confirmed|booked|scheduled|rescheduled|cancelled|canceled)\b"
                     r"|\b(?:confirmed|booked|scheduled|rescheduled|cancelled|canceled)\b[^.!?\n]{0,40}\b(?:booking|reservation|viewing)\b", re.I)
NUMBER = re.compile(r"\d[\d,]*(?:\.\d+)?")
CITATION = re.compile(r"#(\d{1,8})\b")
QUALIFICATION_QUESTION = re.compile(
    r"[^.!?\n]*\b(?:budget|price range|how much .{0,35}spend|what .{0,35}need|"
    r"what .{0,35}looking for|use .{0,25}car for|must.haves)\b[^.!?\n]*\?", re.I,
)


def status_for(tool, arguments):
    args = arguments or {}
    if tool == "search_listings":
        bits = []
        if args.get("body_type"):
            bits.append(str(args["body_type"]).upper())
        if args.get("makes"):
            bits.append(" or ".join(str(value).title() for value in args["makes"][:3]))
        elif args.get("make"):
            bits.append(str(args["make"]).title())
        if args.get("max_price"):
            bits.append(("under " if args.get("max_price_exclusive") else "up to ") + f"AED {int(args['max_price']):,}")
        if args.get("query"):
            bits.append(f"matching “{args['query'][:40]}”")
        return "Searching " + (" ".join(bits) if bits else "the inventory") + "…"
    if tool == "get_listing_details":
        ids = args.get("listing_ids") or []
        return f"Reading {len(ids)} listing{'s' if len(ids) != 1 else ''}…"
    if tool == "compare_listings":
        return f"Comparing {len(args.get('listing_ids') or [])} listings…"
    if tool == "inventory_stats":
        return "Counting inventory…"
    if tool == "find_similar":
        return f"Finding cars similar to #{args.get('listing_id')}…"
    if tool == "price_position":
        return f"Checking the price of #{args.get('listing_id')}…"
    if tool == "finance_calculator":
        return "Calculating an estimated monthly payment…"
    if tool == "cost_of_ownership":
        return "Estimating running costs…"
    if tool == "convert_currency":
        return f"Converting {args.get('currency', 'currency')} to AED…"
    if tool == "search_buying_guide":
        return "Checking the buying guide…"
    if tool == "get_profile":
        return "Reading your saved preferences…"
    if tool == "update_profile":
        return "Saving your preferences…"
    if tool == "get_shortlist":
        return "Reading your shortlist…"
    if tool == "update_shortlist":
        return "Updating your shortlist…"
    if tool == "check_viewing_availability":
        return "Checking the demo calendar…"
    if tool == "book_viewing":
        return "Booking your viewing…" if args.get("confirmation_token") else "Preparing a viewing proposal…"
    if tool == "list_viewings":
        return "Reading your bookings…"
    if tool in {"reschedule_viewing", "cancel_viewing"}:
        return "Updating your booking…" if args.get("confirmation_token") else "Preparing a change for confirmation…"
    if tool == "request_seller_contact":
        return "Recording a callback request…"
    if tool == "create_search_alert":
        return "Saving your search alert…"
    if tool == "present_listings":
        return "Preparing the results…"
    return f"Using {tool.replace('_', ' ')}…"


def context_block(profile, shown, today, older_summary, state=None, search=None, turns=None):
    """Compact buyer context appended to the system prompt: profile, memory, and what is on screen."""

    def label(identity):
        row = search.get(identity) if search is not None else None
        return f"#{identity} {row['year']} {row['make'].title()} {row['model'].title()}" if row else f"#{identity}"

    visible = ", ".join(f"{position}. {label(identity)}" for position, identity in enumerate(shown[:12], 1)) or "none"
    saved = ", ".join(label(identity) for identity in profile.get("saved", [])) or "empty"
    needs = profile.get("needs") or "not stated"
    budget = "not stated"
    if profile.get("budget_max") is not None:
        low = profile.get("budget_min")
        budget = (f"AED {low:,}–{profile['budget_max']:,}" if low is not None else f"up to AED {profile['budget_max']:,}")
        if profile.get("budget_exclusive"):
            budget = budget.replace("–", " to under ") if low is not None else f"under AED {profile['budget_max']:,}"
    block = (
        f"Today in Dubai: {today}. Buyer name: {profile.get('display_name') or 'not stated'}. "
        f"Saved budget: {budget}. Saved needs: {needs}. Shortlist: {saved}. "
        f"Listing IDs currently on screen (position. listing): {visible}."
    )
    searches = [item for item in profile.get("inquiries", []) if item]
    if searches:
        block += "\nRecent searches from earlier chats (oldest first): " + "; ".join(searches[-5:]) + "."
    returning = bool(profile.get("display_name") or searches or profile.get("saved") or profile.get("needs")
                     or profile.get("budget_max") is not None)
    if turns == 0:
        block += ("\nThis is the first message of a new chat" +
                  (" from a returning buyer: greet them by name if known and briefly mention what you remember, "
                   "then offer to pick up where they left off." if returning else "."))
    missing = [name for name, known in (("budget", profile.get("budget_max") is not None),
                                        ("needs", bool(profile.get("needs")))) if not known]
    state = state or {}
    if not missing:
        block += "\nLead details (budget and needs) are complete; do not ask again."
    elif state.get("qualification_asked"):
        block += "\nYou already asked for lead details in this chat. Only save details if the buyer volunteers them."
    else:
        block += ("\nLead details still missing: " + " and ".join(missing) + ". Ask for one, once, in a natural moment "
                  "after you have helped (and after a confirmed booking). Save the answer with update_profile.")
    filters = state.get("filters") or {}
    active = {key: value for key, value in filters.items() if value not in (None, "", [], False)}
    if active:
        block += (f"\nActive search filters: {json.dumps(active, ensure_ascii=False)}. "
                  f"Next offset: {state.get('next_offset', 0)}.")
    pending = state.get("pending_confirmation")
    if pending:
        block += (f"\nPending confirmation: {pending.get('tool')} for listing #{pending.get('listing_id')} "
                  f"at {pending.get('slot')}. Internal token: {pending.get('token')}. Use this token only after "
                  "the buyer explicitly confirms that exact listing and time; never show the token.")
    if older_summary:
        block += "\n" + older_summary
    return block


class GroundingChecker:
    """Light post-check: flag numeric/citation issues, block only false booking claims."""

    def __init__(self, search, ctx):
        self.search, self.ctx = search, ctx

    def check(self, text):
        issues = []
        cited = {int(match) for match in CITATION.findall(text)}
        for identity in cited:
            if self.search.get(identity) is None:
                issues.append(f"cited listing #{identity} does not exist")
        for sentence in re.split(r"(?<=[.!?])\s+|\n+", text):
            ids = {int(match) for match in CITATION.findall(sentence)}
            if len(ids) != 1:
                continue
            row = self.search.get(next(iter(ids)))
            if row is None:
                continue
            values = {float(value) for value in NUMBER.findall(sentence.replace(",", ""))}
            if re.search(r"\bAED\b|price|cost|asks?\b", sentence, re.I):
                stated = row["asking_price_aed"]
                if stated is not None and values and stated not in values and not values <= self.ctx.numbers:
                    issues.append(f"price next to #{row['id']} may not match the listing")
            if re.search(r"\bkm\b|mileage|odometer", sentence, re.I):
                stated = row["mileage_km"]
                if stated is not None and values and stated not in values and not values <= self.ctx.numbers:
                    issues.append(f"mileage next to #{row['id']} may not match the listing")
        booking_tools = {"book_viewing", "reschedule_viewing", "cancel_viewing"}
        confirmed_tool = any(
            name in self.ctx.tool_success and any(
                result.get("status") in {"confirmed", "rescheduled", "cancelled"}
                for result in self.ctx.tool_results.get(name, []))
            for name in booking_tools
        )
        listed = "list_viewings" in self.ctx.tool_success
        blocking = bool(CONFIRM.search(text)) and not confirmed_tool and not listed
        return issues, blocking


class Agent:
    def __init__(self, search, store, providers=None):
        self.search, self.store = search, store
        self.providers = providers if providers is not None else configured_providers()
        self.cooldown_until = {}

    @property
    def provider_names(self):
        return [provider.name for provider in self.providers]

    async def stream(self, token, session, request_id, message) -> AsyncIterator[dict]:
        started = time.perf_counter()
        try:
            replay = self.store.get_turn(token, session, request_id, message)
        except Exception as error:
            yield {"type": "error", "message": str(error), "status": getattr(error, "status", 400)}
            return
        if replay:
            yield {"type": "status", "message": "Loading the saved reply…"}
            if replay.get("listings"):
                yield {"type": "listings", "listings": replay["listings"],
                       "layout": replay.get("presentation", "cards")}
            if replay.get("text"):
                yield {"type": "text", "text": replay["text"]}
            yield {"type": "done", "turn": replay, "replay": True}
            return
        if not self.providers:
            yield {"type": "error", "message": "No AI provider is configured. Add a key or use local demo mode.",
                   "status": 503, "code": "no_provider"}
            return
        snapshot = self.store.agent_snapshot(token, session)
        state = snapshot["session"]
        profile = snapshot["profile"]
        shown = state.get("shown", [])
        today = self.store.now().date().isoformat()
        system = PROMPT.read_text(encoding="utf-8") + "\n\n" + context_block(
            profile, shown, today, snapshot["older_summary"], state, search=self.search,
            turns=snapshot.get("turn_count"))
        messages = []
        for turn in snapshot["history"]:
            messages.append(text_message("user", turn["user"]))
            if turn.get("assistant"):
                messages.append(text_message("assistant", turn["assistant"]))
        messages.append(text_message("user", message))
        ctx = ToolContext(token=token, session=session, request_id=request_id, search=self.search,
                          store=self.store, state=state, profile=profile, shown_ids=list(shown), message=message)
        yield {"type": "status", "message": "Thinking about your request…"}
        trace, usage = [], Usage()
        final_text, final_provider, rounds = "", None, 0
        first_token_at = None
        fallback_reason = None
        malformed_retry_used = False
        competitor_request = bool(COMPETITOR.search(message))
        if competitor_request:
            final_text = "I can only discuss prices and listings in this inventory. I can help you compare cars here."
            first_token_at = time.perf_counter()
            yield {"type": "text", "text": final_text}
        while not final_text and rounds < MAX_ROUNDS:
            if time.perf_counter() - started > TURN_SECONDS or rounds >= SOFT_ROUNDS:
                break
            rounds += 1
            provider = self._pick()
            if provider is None:
                yield {"type": "error", "message": "The assistant providers are temporarily unavailable. Please retry.",
                       "status": 503, "code": "providers_down"}
                return
            round_text, calls, failure = "", [], None
            first_token = None
            try:
                async with asyncio.timeout(max(1.0, TURN_SECONDS - (time.perf_counter() - started))):
                    async for event in provider.stream(system, messages, TOOLS):
                        if event["type"] == "text":
                            if first_token is None:
                                first_token = time.perf_counter()
                            if first_token_at is None:
                                first_token_at = first_token
                            if event["text"]:
                                round_text += event["text"]
                                yield {"type": "text", "text": event["text"]}
                        elif event["type"] == "tool_end":
                            calls.append(event)
                        elif event["type"] == "end":
                            usage.add(event["usage"])
                            final_provider = provider.name
            except ProviderFailure as error:
                failure = error
            except TimeoutError:
                failure = ProviderFailure("turn timeout")
            if failure is not None and failure.malformed and not malformed_retry_used and not round_text:
                # One retry of the same provider is allowed for a malformed tool call.
                malformed_retry_used = True
                rounds -= 1
                LOG.warning("provider=%s outcome=retry reason=malformed_tool_call", provider.name)
                continue
            if failure is not None:
                fallback = self._next(exclude=provider.name)
                if fallback and time.perf_counter() - started < TURN_SECONDS:
                    self._cool(provider.name, failure)
                    fallback_reason = f"{provider.name}:{failure.status or type(failure).__name__}"
                    if round_text:
                        yield {"type": "text_reset"}
                        messages.append(text_message(
                            "user", "The previous attempt was interrupted. Write the complete answer from scratch "
                                    "using the conversation and tool results. Do not mention the interruption."))
                    elif any(block.get("type") == "tool_result" for message in messages
                             for block in message.get("content", [])):
                        messages.append(text_message(
                            "user", "Continue from the tool results already in this conversation. Do not call a tool "
                                    "that has already succeeded; answer with what you have."))
                    LOG.warning("provider=%s outcome=fallback reason=%s status=%s latency_ms=%d",
                                provider.name, type(failure).__name__, failure.status,
                                (time.perf_counter() - started) * 1000)
                    rounds -= 1
                    continue
                self._cool(provider.name, failure)
                yield {"type": "error", "message": "The assistant could not finish that request. Please retry.",
                       "status": 503, "code": "provider_failed"}
                return
            if calls:
                messages.append({"role": "assistant", "content": [
                    *([{"type": "text", "text": round_text}] if round_text.strip() else []),
                    *[{"type": "tool_use", "id": call["id"], "name": call["name"], "input": call["input"],
                       "thought_signature": call.get("thought_signature"),
                       **({"reasoning_details": call["reasoning_details"]} if call.get("reasoning_details") else {})}
                      for call in calls],
                ]})
                round_trace = []
                for call in calls:
                    label = status_for(call["name"], call["input"])
                    yield {"type": "status", "message": label}
                    yield {"type": "tool", "name": call["name"], "phase": "start", "duration_ms": None}
                    round_trace.append({"name": call["name"], "arguments": call["input"], "status": label})
                tool_started = time.perf_counter()
                outcomes = await asyncio.gather(*(execute(call["name"], call["input"], ctx) for call in calls))
                results = []
                for call, (payload, is_error), item in zip(calls, outcomes, round_trace):
                    duration = int((time.perf_counter() - tool_started) * 1000)
                    item["duration_ms"] = duration
                    item["error"] = is_error
                    results.append({"type": "tool_result", "tool_use_id": call["id"],
                                    "content": json.dumps(payload, ensure_ascii=False, default=str),
                                    "is_error": is_error})
                    yield {"type": "tool", "name": call["name"], "phase": "end", "duration_ms": duration,
                           "error": is_error}
                trace.extend(round_trace)
                messages.append({"role": "user", "content": results})
                continue
            final_text = round_text
            break
        if not final_text.strip():
            # Round or time cap reached with tool work in hand: force a tool-free answer.
            remaining = TURN_SECONDS - (time.perf_counter() - started)
            provider = self._pick()
            if provider is not None and remaining > 2:
                messages.append(text_message(
                    "user", "Stop calling tools. Answer the buyer now, in a natural, grounded reply, using the tool "
                            "results above. Say clearly if something is unknown or could not be completed."))
                try:
                    async with asyncio.timeout(max(3.0, remaining)):
                        async for event in provider.stream(system, messages, [], max_tokens=900):
                            if event["type"] == "text" and event["text"]:
                                if first_token_at is None:
                                    first_token_at = time.perf_counter()
                                final_text += event["text"]
                                yield {"type": "text", "text": event["text"]}
                            elif event["type"] == "end":
                                usage.add(event["usage"])
                                final_provider = provider.name
                except (ProviderFailure, TimeoutError):
                    pass
        if not final_text.strip():
            final_text = self._fallback_text(ctx)
            yield {"type": "text", "text": final_text}
        checker = GroundingChecker(self.search, ctx)
        issues, blocking = checker.check(final_text)
        if issues:
            LOG.warning("grounding request=%s issues=%s", request_id, issues[:6])
        if blocking:
            provider = self._pick()
            if provider is not None:
                yield {"type": "text_reset"}
                messages.append(text_message("assistant", final_text))
                messages.append(text_message(
                    "user", "Your draft claimed a booking or cancellation that did not happen. Rewrite the answer "
                            "without claiming any state change. Explain that confirmation is still required."))
                final_text = ""
                try:
                    async with asyncio.timeout(8):
                        async for event in provider.stream(system, messages, [], max_tokens=700):
                            if event["type"] == "text" and event["text"]:
                                final_text += event["text"]
                                yield {"type": "text", "text": event["text"]}
                            elif event["type"] == "end":
                                usage.add(event["usage"])
                except (ProviderFailure, TimeoutError):
                    final_text = ("I haven't changed any booking. Please confirm the exact listing, date and time "
                                  "and I'll prepare the booking.")
                    yield {"type": "text", "text": final_text}
        display_name = profile.get("display_name")
        if display_name and snapshot.get("turn_count") == 0 and not competitor_request:
            mentioned = re.search(rf"(?<!\w){re.escape(display_name)}(?!\w)", final_text, re.I)
            if not mentioned:
                final_text = f"Welcome back, {display_name}.\n\n{final_text}"
                yield {"type": "text_reset"}
                yield {"type": "text", "text": final_text}
        # Default cards show only the listings chosen in this turn.
        if ctx.presented is None and ctx.turn_shown_ids and not TEXT_REQUEST.search(message):
            from cars.tools.base import compact
            rows = [row for identity in ctx.turn_shown_ids if (row := ctx.search.get(identity))]
            if rows:
                ctx.presented = {"layout": "cards", "listings": [
                    {**compact(row, excerpt=True), "photo_url": row.get("photo_url", ""), "managed": row["managed"],
                     "evidence": row.get("evidence", {}), "description": row.get("description", ""),
                     "monthly_instalment_aed": row.get("monthly_instalment_aed")} for row in rows]}
        presented = ctx.presented or {"listings": [], "layout": "none"}
        if presented.get("listings"):
            yield {"type": "listings", "listings": presented["listings"], "layout": presented["layout"]}
        reply = {
            "text": final_text.strip(), "listings": presented.get("listings", []),
            "mode": ("compare" if presented.get("layout") == "comparison" else
                     "results" if presented.get("listings") else "chat"),
            "presentation": presented.get("layout", "none"), "filters": state.get("filters") or state.get("last_filters"),
            "tools": [item["name"] for item in trace], "tool_trace": trace,
            "provider": "catalog" if competitor_request else final_provider or self.providers[0].name,
            "answer_provider": final_provider, "request_id": request_id,
            "total": state.get("last_total", len(presented.get("listings", []))), "offset": 0, "has_more": False,
            "viewing_id": None, "fallback_reason": fallback_reason,
            "latency_ms": int((time.perf_counter() - started) * 1000),
            "first_token_ms": int((first_token_at - started) * 1000) if first_token_at else None,
            "usage": {"input_tokens": usage.input_tokens, "output_tokens": usage.output_tokens,
                      "cache_read_tokens": usage.cache_read_tokens, "cache_write_tokens": usage.cache_write_tokens,
                      "cost_usd": usage.cost_usd},
            "rounds": rounds,
        }
        schedule = next((result for result in reversed(ctx.results)
                         if isinstance(result, dict) and result.get("status") in
                         {"confirmed", "rescheduled", "cancelled", "proposal"}), None)
        if schedule:
            reply["schedule"] = schedule
        if QUALIFICATION_QUESTION.search(final_text):
            state["qualification_asked"] = True
        try:
            reply = self.store.complete(token, session, request_id, message, snapshot["revision"], state, reply, {})
        except Exception as error:
            LOG.exception("turn persistence failed request=%s", request_id)
            yield {"type": "error", "message": str(error), "status": getattr(error, "status", 503)}
            return
        LOG.info("turn=%s provider=%s fallback_reason=%s latency_ms=%d first_token_ms=%s tools=%d input_tokens=%d "
                 "output_tokens=%d rounds=%d", request_id, reply.get("provider"), reply.get("fallback_reason"),
                 (time.perf_counter() - started) * 1000, reply.get("first_token_ms"), len(trace),
                 usage.input_tokens, usage.output_tokens, rounds)
        yield {"type": "done", "turn": reply}

    def _pick(self):
        now = time.perf_counter()
        available = [provider for provider in self.providers if now >= self.cooldown_until.get(provider.name, 0)]
        return available[0] if available else None

    def _next(self, exclude):
        now = time.perf_counter()
        return next((provider for provider in self.providers
                     if provider.name != exclude and now >= self.cooldown_until.get(provider.name, 0)), None)

    def _cool(self, provider, failure):
        if failure.status == 429:
            hint = failure.retry_after
            seconds = min(120, max(5, int(hint))) if hint and str(hint).isdigit() else 15
        elif failure.status and 500 <= failure.status < 600:
            seconds = 3
        elif failure.malformed:
            seconds = 1
        else:
            seconds = 3
        self.cooldown_until[provider] = time.perf_counter() + seconds
        LOG.warning("provider=%s cooldown_s=%s reason=%s", provider, seconds, failure.status or type(failure).__name__)

    def _fallback_text(self, ctx):
        if ctx.shown_ids:
            rows = [ctx.search.get(identity) for identity in ctx.shown_ids[:4] if ctx.search.get(identity)]
            return ("I found these listings, but the writing step timed out. " +
                    "; ".join(listing_name(row) for row in rows) + ". Ask me to narrow the list or compare them.")
        return "I couldn't finish that request in time. Please retry with a shorter question."
