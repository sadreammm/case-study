import asyncio
import logging
import re
import time
from functools import partial

from pydantic import ValidationError

from cars.evidence import identity, seller_notes
from cars.intent import (AED_REPLY, FOREIGN_AMOUNT, Decision, amount, listing_references, local_decision,
                         named_comparison, shortlist_command, split_shortlist_step)
from cars.inventory import public_text
from cars.scheduling import command, is_timing_followup
from cars.search import ALIASES, FEATURE_LABELS, Filters, tokens
from cars.shopping import Shopping, ShoppingPlan
from cars.viewings import Viewings, pending_viewing

LOG = logging.getLogger("uvicorn.error")
PAGE_SIZE = 6
LEGACY_PAGE_SIZE = 3
TEXT_ONLY = re.compile(r"\b(?:text only|just (?:text|words)|(?:give|write|put|say) it (?:to me )?(?:in|as) (?:plain )?(?:text|words)|in (?:plain )?text|without (?:the )?cards|no cards|not? cards?)\b", re.I)


def name(row):
    return f'{row["year"]} {row["make"].title()} {row["model"].upper()} (#{row["id"]})'


def price(amount):
    return f"AED {amount:,}" if amount is not None else "Not stated"


def profile_text(profile):
    parts = []
    if display_name := profile.get("display_name"):
        parts.append(f"Your saved name is {display_name}.")
    if profile["budget_max"] is not None:
        budget = price(profile["budget_max"])
        if profile["budget_min"] is not None:
            endpoint = " to under " if profile.get("budget_exclusive") else " to "
            budget = price(profile["budget_min"]) + endpoint + budget
        else:
            budget = f'{"under" if profile.get("budget_exclusive") else "up to"} {budget}'
        parts.append(f"Your saved budget is {budget}.")
    elif profile["budget_min"] is not None:
        parts.append(f'Your saved budget starts at {price(profile["budget_min"])}.')
    if profile["needs"]:
        parts.append(f'You told me you need {profile["needs"]}.')
    if profile["saved"]:
        parts.append("Saved cars: " + ", ".join(f"#{i}" for i in profile["saved"]) + ".")
    if profile["inquiries"]:
        parts.append(f'Last search: {profile["inquiries"][-1]}.')
    return " ".join(parts) or "You haven't saved any preferences or cars yet."


def inquiry(filters):
    parts = [part for part in (filters.make or " or ".join(filters.makes), filters.model, filters.exterior_colour,
                               filters.body_style, filters.preference) if part]
    if filters.max_price is not None:
        parts.append(("under " if filters.max_price_exclusive else "up to ") + price(filters.max_price))
    return public_text(", ".join(parts))[:250] or "inventory"


def details(row, field):
    fact = row["evidence"].get(field)
    label = {"price": "asking price", "mileage": "mileage", "monthly": "monthly instalment", "warranty": "warranty"}[field]
    if not fact:
        return f"The listing for {name(row)} does not state a verified {label}."
    if field == "warranty":
        return f'The seller’s wording for {name(row)} is “{fact["quote"]}”.'
    if field == "monthly":
        return f'The seller advertises {price(fact["value"])} per month for {name(row)}. The listing says “{fact["quote"]}”.'
    value = price(fact["value"]) if field == "price" else f'{fact["value"]:,} km'
    return f'{name(row)} lists {value} as its {label}. The source says “{fact["quote"]}”.'


def refine_filters(previous, incoming):
    updates = incoming.model_dump(exclude_unset=True, exclude_none=True)
    if incoming.makes:
        updates.update(make=None, model=None)
    elif incoming.make and incoming.make != previous.get("make"):
        updates["makes"] = []
        updates.setdefault("model", None)
    if incoming.model and not incoming.make and incoming.model != previous.get("model"):
        updates["make"] = None
    if incoming.min_year is not None or incoming.max_year is not None:
        updates.update(min_year=incoming.min_year, max_year=incoming.max_year)
    if incoming.max_price is not None:
        updates["max_price_exclusive"] = incoming.max_price_exclusive
    return {**previous, **updates}


class Chat:
    """Deterministic, keyless demo agent. The LLM path never uses this class."""

    def __init__(self, search, store, router):
        self.search, self.store, self.router = search, store, router
        self.viewings = Viewings(store, search, name, self.references)
        self.shopping = Shopping(search, store, name)

    async def process(self, token, session, request_id, message):
        started = time.perf_counter()
        replay = self.store.get_turn(token, session, request_id, message)
        if replay:
            return replay
        snapshot = self.store.snapshot(token, session)
        state = snapshot["session"]
        profile = snapshot["profile"]
        now = self.store.now()
        draft = pending_viewing(state, now)
        context = {
            "session": state,
            "needs_title": snapshot["needs_title"],
            "today_in_dubai": now.date().isoformat(),
            "profile": {key: profile[key] for key in ("budget_min", "budget_max", "needs", "saved")},
            "history": snapshot["history"],
            "makes": self.search.makes,
            "models": self.search.models,
            "visible": [{"id": i, "make": row["make"], "model": row["model"]} for i in state["shown"]
                        if (row := self.search.get(i))],
        }
        read_request, shortlist_step = split_shortlist_step(message)
        text_only = TEXT_ONLY.search(read_request)
        interpreted_request = (TEXT_ONLY.sub("", read_request).strip(" ,.!?") or read_request) if text_only else read_request
        if context["needs_title"] and interpreted_request != message:
            context["opening_message"] = message
        pending_budget = state.get("currency_search")
        aed = AED_REPLY.fullmatch(interpreted_request.casefold()) if pending_budget else None
        if aed and len(aed[1]) <= 16 and amount(aed[1]) <= 1_000_000_000:
            filters = Filters.model_validate({**pending_budget, "max_price": amount(aed[1])})
            decision, provider = Decision(intent="search", filters=filters), "catalog"
        else:
            decision, provider = await self.router.decide(interpreted_request, context)
        if decision.reason == "currency":
            # Parse the requested car with an AED placeholder, then wait for the buyer's budget.
            corrected = FOREIGN_AMOUNT.sub("AED 1", interpreted_request, count=1)
            if corrected != interpreted_request:
                parsed = local_decision(corrected, context, self.search)
                if parsed.intent in {"search", "qualify"} and parsed.filters and parsed.filters.max_price == 1:
                    values = (refine_filters(state["filters"], parsed.filters) if parsed.refine
                              else parsed.filters.model_dump())
                    state["currency_search"] = {**values, "min_price": None, "max_price": None}
        operation = command(message, draft, state.get("booking_focus"))
        if text_only and not operation and decision.intent in {"shop", "clarify", "evidence"}:
            explicit_search = local_decision(interpreted_request, context, self.search)
            if explicit_search.intent == "search" and re.match(r"^(?:find|show|list|search)\b", interpreted_request, re.I):
                decision = explicit_search
        if state.get("buyer_brief") and not operation and decision.intent in {"qualify", "search", "clarify"}:
            provided = local_decision(read_request, context, self.search)
            if provided.intent == "qualify":
                decision = provided
        priority = {"price": "price", "cheapest": "price", "lowest price": "price", "mileage": "mileage",
                    "lowest mileage": "mileage", "newest": "newest", "newest year": "newest",
                    "viewing": "viewing", "demo viewing": "viewing"}.get(message.casefold().strip(" .!?"))
        if priority and state.get("advice_ids") and not operation:
            decision = decision.model_copy(update={"intent": "shop", "shopping": ShoppingPlan(action="recommend", priority=priority)})
        pending = state.get("shopping_pending")
        if (isinstance(pending, dict) and not draft and operation in {None, "availability"}
                and is_timing_followup(message.casefold()) and not (provider == "catalog" and decision.intent == "decline")):
            decision = decision.model_copy(update={"intent": "shop", "shopping": ShoppingPlan(action="availability", source=pending["source"]),
                                                   "filters": Filters.model_validate(pending["filters"]) if pending.get("filters") else None})
            operation = None
        if (provider == "catalog" and decision.intent in {"decline", "clarify"}) or (
            decision.intent == "decline" and provider != "local" and operation != "abandon"
        ):
            operation = None
        elif decision.intent in {"shop", "evidence"} and operation in {None, "availability"}:
            operation = None
        elif not operation and decision.intent == "viewing":
            operation = "list" if decision.viewing_action in {"list", "cancel", "reschedule"} else "availability"
        if not operation and decision.intent not in {"decline", "clarify"} and (edit := shortlist_command(message)):
            decision = decision.model_copy(update={"intent": edit})
        action = None
        if operation:
            state.pop("shopping_pending", None)
            references = listing_references(message.casefold(), self.search)
            decision = decision.model_copy(update=references)
            reply = {"text": "", "listings": [], "mode": "chat", "viewing_id": None}
            changes = {}
            action = partial(self.schedule, token, request_id, decision, message, state, profile, reply, operation, now.date())
        else:
            reply, changes = await asyncio.to_thread(self.handle, decision, state, profile, token, read_request, context)
            await self.with_prose(reply, read_request)
            if coverage := reply.get("price_coverage"):
                priced, candidates = coverage["priced"], coverage["candidates"]
                if candidates:
                    reply["text"] += f"\n\n{priced} of {candidates} listings that meet the other filters have an asking price recorded."
            if shortlist_step:
                requested = set(listing_references(shortlist_step, self.search)["listing_ids"])
                surfaced = {row["id"] for row in reply["listings"]}
                if requested and requested <= surfaced:
                    written, changes = self.edit_shortlist(decision, state, profile, {"text": ""}, changes, shortlist_step)
                    reply["text"] += " " + written["text"]
                    reply["tools"] = list(dict.fromkeys([*reply.get("tools", ["search_inventory"]), *written.get("tools", [])]))
                else:
                    reply["text"] += " Which car from these results would you like to save?"
        reply["request_id"] = request_id
        reply["provider"] = provider
        result = await asyncio.to_thread(self.store.complete, token, session, request_id, message, snapshot["revision"],
                                         state, reply, changes, action,
                                         proposed_title=decision.proposed_title if snapshot["needs_title"] else None)
        LOG.info("turn=%s intent=%s provider=%s duration_ms=%d cache=%s listings=%s viewing_status=%s", request_id,
                 operation or decision.intent, provider, (time.perf_counter() - started) * 1000, result.get("cache"),
                 [row["id"] for row in result["listings"]], result.get("schedule", {}).get("status"))
        return result

    async def with_prose(self, reply, message):
        rows, mode = reply["listings"], reply["mode"]
        if not rows or mode not in {"results", "compare", "evidence"}:
            if TEXT_ONLY.search(message):
                reply["presentation"] = "none"
            return
        display = {"results": "cards", "compare": "comparison", "evidence": "none"}[mode]
        if TEXT_ONLY.search(message):
            display = "none"
        reply.update(presentation=display, answer_provider="inventory")
        if mode == "evidence":
            reply["text"] = self.local_evidence(rows, message)
            reply["sources"] = [{"id": row["id"], "label": identity(row), "text": note}
                                for row in rows if (note := seller_notes(row))]

    @staticmethod
    def local_evidence(rows, message):
        text = message.casefold()
        lines = []
        for row in rows:
            notes = seller_notes(row)
            features = [label for label, pattern in (
                ("Apple CarPlay", r"\b(?:apple\s+)?car[ -]?play\b"), ("parking sensors", r"\bpark(?:ing)?[ -]+sensors?\b"),
                ("reversing camera", r"\b(?:revers\w*|rear|back[ -]?up)\s+cameras?\b"),
                ("cruise control", r"\bcruise control\b"), ("sunroof", r"\bsunroof\b"),
                ("dual exhaust", r"\bdual exhaust\b"), ("keyless entry", r"\bkeyless (?:entry|open|start)\b"),
                ("Bluetooth", r"\bbluetooth\b"), ("ABS", r"\babs\b"), ("climate control", r"\bclimate control\b"),
                ("soft-top convertible", r"\bsoft[ -]top convertible\b"), ("fog lights", r"\bfog lights?\b"),
            ) if re.search(pattern, notes, re.I)]
            requested = [label for label, pattern in (
                ("Apple CarPlay", r"\bcar[ -]?play\b"), ("parking sensors", r"\bpark(?:ing)?[ -]+sensors?\b"),
                ("reversing camera", r"\brevers\w* cameras?\b")) if re.search(pattern, text)]
            facts = []
            if row["asking_price_aed"] is not None:
                facts.append(f'AED {row["asking_price_aed"]:,}')
            if row["mileage_km"] is not None:
                facts.append(f'{row["mileage_km"]:,} km')
            if features:
                facts.append("seller mentions " + ", ".join(features))
            line = f'**{identity(row)} (#{row["id"]})** — ' + ("; ".join(facts) or "limited seller details") + "."
            missing = [label for label in requested if label not in features]
            if missing:
                line += " The description leaves these unstated: " + ", ".join(missing) + "."
            lines.append(line)
        return "\n".join(lines)

    def schedule(self, token, request_id, decision, message, state, profile, reply, operation, reference_day, db):
        self.viewings.apply(db, token, request_id, decision, message, state, reply, operation, reference_day)
        if reply.get("schedule", {}).get("status") == "confirmed":
            if profile["budget_max"] is None and not profile["needs"]:
                reply["text"] += " What’s your budget range, and what do you need from the car?"
            elif profile["budget_max"] is None:
                reply["text"] += " What’s your budget range in AED?"
            elif not profile["needs"]:
                reply["text"] += " What features or uses should I keep in mind?"

    def references(self, decision, state, default=True):
        ids = list(decision.listing_ids)
        visible = state["shown"]
        named = decision.find_make or decision.find_model
        if named:
            make = (decision.find_make or "").casefold()
            model = (decision.find_model or "").casefold()
            make = ALIASES.get(make, make)
            visible = [i for i in visible if (row := self.search.get(i))
                       and (not make or row["make"] == make) and (not model or row["model"] == model)]
        if any(not 1 <= position <= len(visible) for position in decision.ordinals):
            return []
        if any(self.search.get(identity) is None for identity in ids):
            return []
        ids.extend(visible[position - 1] for position in decision.ordinals)
        if not ids and named:
            ids = visible
        if not ids and default and not named:
            if state["focus"] is not None:
                ids.append(state["focus"])
            elif len(state["shown"]) == 1:
                ids.extend(state["shown"])
        return [row for i in dict.fromkeys(ids) if (row := self.search.get(i))]

    def handle(self, d, state, profile, token, message, context):
        changes = {}
        if d.display_name and d.intent in {"search", "qualify", "profile", "greeting"}:
            changes["display_name"] = d.display_name
        reply = {"text": "", "listings": [], "mode": "chat", "viewing_id": None}
        if d.intent == "shop":
            return self.run_shopping_plan(d, state, profile, reply, changes, token, message, context)
        state.pop("shopping_pending", None)
        if d.intent == "evidence":
            return self.answer_from_listings(d, state, profile, reply, changes, message)
        if d.intent == "apply_alternative":
            choices = state.get("search_alternatives", [])
            position = (d.alternative or 0) - 1
            if not 0 <= position < len(choices):
                reply["text"] = "I don’t have that search option. Ask me for close matches first."
                return reply, changes
            selected = choices[position]
            followup = d.model_copy(update={"intent": "search", "filters": Filters.model_validate(selected["filters"])})
            reply, changes = self.search_reply(followup, state, profile, reply, changes)
            reply["text"] = f"Applying this option. {selected['label']}. " + reply["text"]
            return reply, changes
        if d.intent in {"search", "resume", "more", "preferences", "clear_budget", "restart"}:
            return self.search_reply(d, state, profile, reply, changes)
        if d.intent == "saved_list":
            rows = [row for i in reversed(profile["saved"]) if (row := self.search.get(i))]
            if rows:
                state.update(shown=[row["id"] for row in rows], focus=rows[0]["id"] if len(rows) == 1 else None)
                reply.update(text=f'You have {len(rows)} saved {"car" if len(rows) == 1 else "cars"}.', listings=rows,
                             mode="shortlist")
            else:
                reply["text"] = "Your shortlist is empty. Save a car from search results to find it here."
            return reply, changes
        if d.intent == "qualify":
            filters = d.filters or Filters()
            if filters.max_price is not None:
                changes.update(budget_min=filters.min_price, budget_max=filters.max_price,
                               budget_exclusive=filters.max_price_exclusive)
            elif filters.min_price is not None:
                if profile["budget_max"] is not None and filters.min_price > profile["budget_max"]:
                    reply["text"] = "That minimum is above your saved maximum. What full budget range should I use?"
                    return reply, changes
                changes["budget_min"] = filters.min_price
            if d.needs:
                changes["needs"] = public_text(d.needs).strip().rstrip(".!?")
            updated = {**profile, **changes}
            if state.get("buyer_brief") and updated["budget_max"] is not None and updated["needs"]:
                state.pop("buyer_brief", None)
                guided = d.model_copy(update={"intent": "search", "filters": Filters(
                    min_price=updated["budget_min"], max_price=updated["budget_max"],
                    max_price_exclusive=updated.get("budget_exclusive", False), preference=updated["needs"]),
                    "refine": False, "remember": False})
                return self.search_reply(guided, state, updated, reply, changes)
            if not changes:
                reply["text"] = "What budget in AED and features should I save for your search?"
            else:
                reply["text"] = profile_text(updated)
                if updated["budget_max"] is None:
                    reply["text"] += " What is your maximum budget in AED?"
                elif not updated["needs"]:
                    reply["text"] += " What features or uses should I keep in mind?"
            return reply, changes
        display_name = changes.get("display_name") or profile.get("display_name")
        greeting = f"Welcome back, {display_name}. " if display_name else ""
        fixed = {
            "greeting": greeting + "I can help you find a car, compare listings, or arrange a demo viewing. What are you looking for?",
            "thanks": "You’re welcome. Ask me anytime if you’d like to compare cars or arrange a viewing.",
            "decline": "I can help with the used-car inventory here. Tell me the car or budget you have in mind.",
            "automotive": "I can help with the cars in this sample inventory, their listing details, and demo viewings. What would you like to find?",
            "profile": profile_text(profile),
            "clarify": {
                "request": "What make, model, or budget should I look for?",
                "currency": "What budget in AED should I use?",
                "comparison": "Which two listings should I compare? Use their listing numbers, or search for the cars first.",
            }[d.reason],
        }
        if d.intent in fixed:
            reply["text"] = fixed[d.intent]
            return reply, changes
        if d.intent in {"save", "unsave"} or shortlist_command(message):
            return self.edit_shortlist(d, state, profile, reply, changes, message)
        rows = self.references(d, state, default=d.intent != "compare")
        if d.intent == "compare":
            if not (d.listing_ids or d.ordinals or d.find_make or d.find_model):
                rows = [row for i in state["shown"][:2] if (row := self.search.get(i))]
            self.compare(d, rows, state, reply, message)
            return reply, changes
        if len(rows) != 1:
            reply["text"] = "Which car do you mean? Use a listing number like #12 or its position in the latest results."
            return reply, changes
        row = rows[0]
        state["focus"] = row["id"]
        if d.field == "all":
            reply["text"] = f"Here are the listing details for {name(row)}."
            reply["listings"] = rows
        else:
            reply["text"] = details(row, d.field)
        return reply, changes

    def answer_from_listings(self, decision, state, profile, reply, changes, message):
        text = message.casefold()
        shown = state["shown"]
        if re.search(r"\b(?:my shortlist|my saved cars|cars i saved)\b", text):
            shown = list(reversed(profile["saved"]))
        scoped = {**state, "shown": shown}
        explicit = decision.listing_ids or decision.ordinals or decision.find_make or decision.find_model
        if explicit:
            if not (decision.listing_ids or decision.ordinals) and (selectors := named_comparison(message, self.search)):
                matching = [self.search.candidates(filters) for filters in selectors]
                rows = [group[0] for group in matching] if all(len(group) == 1 for group in matching) else []
            else:
                rows = self.references(decision, scoped, default=False)
                if not rows and not (decision.listing_ids or decision.ordinals):
                    matches = self.search.candidates(Filters(make=decision.find_make, model=decision.find_model))
                    rows = matches if len(matches) == 1 else []
        elif re.search(r"\b(?:it|its|that one|this car|the car)\b", text) and state["focus"]:
            rows = self.references(decision, state)
        else:
            rows = [row for listing_id in shown if (row := self.search.get(listing_id))]
        if not rows or len(rows) > 6:
            reply["text"] = "Which cars should I check? Send up to six listing numbers or name the cars you want to compare."
            return reply, changes
        if len(rows) == 1:
            state["focus"] = rows[0]["id"]
        reply.update(mode="evidence", listings=rows, tools=["listing_evidence"])
        return reply, changes

    def compare(self, decision, rows, state, reply, message):
        if not decision.listing_ids and not decision.ordinals and (selectors := named_comparison(message, self.search)):
            rows = []
            reply.setdefault("tools", []).append("search_inventory")
            for filters in selectors:
                choices = self.search.candidates(filters)
                shown = [row for row in choices if row["id"] in state["shown"]]
                if len(shown) == 1:
                    choices = shown
                if len(choices) != 1:
                    label = " ".join(part for part in (str(filters.min_year or ""), (filters.make or "").title(),
                                                       (filters.model or "").upper()) if part)
                    if not choices:
                        reply["text"] = f"I found no listings for {label}. Which other car should I compare?"
                    else:
                        reply.update(text=f"I found {len(choices)} listings for {label}. Which listing numbers should I compare?",
                                     listings=choices[:6])
                    return
                rows.append(choices[0])
            rows = list({row["id"]: row for row in rows}.values())
        self.shopping.compare(rows, reply)
        if reply["mode"] == "compare":
            state.update(shown=[row["id"] for row in rows], focus=None)

    def edit_shortlist(self, d, state, profile, reply, changes, message):
        edit = shortlist_command(message)
        if not edit or re.search(r"\b(?:don't|do not|never|unless|if)\b", message.casefold().replace("’", "'")):
            reply["text"] = "Tell me which listing numbers to save or remove from your shortlist."
            return reply, changes
        if re.search(r"\b(?:and|then)\s+(?:save|unsave|remove|book|cancel)\b", message, re.I):
            reply["text"] = "Which listings should I save, and which should I remove? Send each request separately."
            return reply, changes
        explicit = listing_references(message.casefold(), self.search)
        decision = d.model_copy(update=explicit)
        if edit == "unsave" and re.search(r"\b(?:first|second|third|fourth)\b", message, re.I) and "shortlist" in message.casefold():
            state = {**state, "shown": list(reversed(profile["saved"]))}
        rows = self.references(decision, state)
        if not rows or (not decision.listing_ids and not decision.ordinals and len(rows) != 1):
            reply["text"] = "Which cars should I update? Send their listing numbers or positions in the results."
            return reply, changes
        if edit == "unsave":
            rows = [row for row in rows if row["id"] in profile["saved"]]
            if not rows:
                reply["text"] = "I couldn’t find those listings on your shortlist."
                return reply, changes
        if len(rows) == 1:
            state["focus"] = rows[0]["id"]
        changes["shortlist_add" if edit == "save" else "shortlist_remove"] = [row["id"] for row in rows]
        reply["text"] = f'{"Saved" if edit == "save" else "Removed"} ' + ", ".join(map(name, rows)) + (
            " to your shortlist." if edit == "save" else " from your shortlist.")
        reply["tools"] = ["update_shortlist"]
        return reply, changes

    def run_shopping_plan(self, d, state, profile, reply, changes, token, message, context):
        plan = d.shopping
        if not plan:
            reply["text"] = "Tell me whether you want to compare cars, check a listing, or find more options."
            return reply, changes
        pending = state.pop("shopping_pending", None)
        if plan.action == "catalog":
            self.shopping.catalog(reply)
            return reply, changes
        if plan.action == "alternatives":
            if state.get("filters") is None:
                reply["text"] = "Tell me what you’re looking for first, and I can suggest which filters to adjust."
            else:
                self.offer_alternatives(state, reply, Filters.model_validate(state["filters"]))
                if not reply["text"]:
                    reply["text"] = "I couldn’t find a better match by changing just one supported filter. Which requirements are flexible?"
            return reply, changes
        filters = None
        if plan.source == "search":
            interpreted = local_decision(message, context, self.search)
            explicit = interpreted.filters.model_dump(exclude_unset=True, exclude={"preference"}) if interpreted.filters else {}
            provider = d.filters.model_dump(exclude_unset=True) if d.filters else {}
            try:
                filters = Filters.model_validate({**provider, **explicit})
            except ValidationError:
                reply["text"] = "Those filters conflict. What price or year range would you like to use?"
                return reply, changes
            if plan.action == "availability":
                filters = filters.model_copy(update={"managed_only": True})
                rows = self.search.candidates(filters)
                reply.update(tools=["search_inventory"], filters=filters.model_dump())
                if not rows:
                    reply["text"] = "I found no cars with demo calendars that match those filters. Which requirement could you adjust?"
                    state.pop("search_alternatives", None)
                    return reply, changes
            else:
                limit = min(4 if plan.action == "compare" else 6, d.limit or (4 if plan.action == "compare" else 6))
                query = d.model_copy(update={"intent": "search", "filters": filters, "limit": limit})
                reply, changes = self.search_reply(query, state, profile, reply, changes)
                reply["tools"] = ["search_inventory", *reply.get("tools", [])]
                if not reply["listings"]:
                    return reply, changes
                rows = reply["listings"]
        elif plan.source == "saved":
            rows = [row for identity in reversed(profile["saved"]) if (row := self.search.get(identity))]
            reply["tools"] = ["read_shortlist"]
            if not rows:
                reply["text"] = "Your shortlist is empty. Save a car from search results to compare or check it later."
                return reply, changes
            if d.listing_ids or d.ordinals:
                references = self.references(d, {**state, "shown": [row["id"] for row in rows]}, default=False)
                if not references or any(row["id"] not in profile["saved"] for row in references):
                    reply["text"] = "I couldn’t find those references on your shortlist. Which saved listings should I use?"
                    return reply, changes
                rows = references
        else:
            explicit = d.listing_ids or d.ordinals or d.find_make or d.find_model
            if explicit or plan.action == "explain":
                rows = self.references(d, state)
            else:
                pool = state.get("advice_ids") if plan.action == "recommend" and plan.priority else None
                rows = [row for identity in (pool if pool else state["shown"]) if (row := self.search.get(identity))]
        if plan.action == "availability":
            state.pop("viewing", None)
            earlier = pending if isinstance(pending, dict) and pending["source"] == plan.source and is_timing_followup(message.casefold()) else {}
            waiting = self.shopping.availability(rows, token, message, reply, plan.source, earlier)
            if waiting is not None:
                state["shopping_pending"] = {**waiting, "source": plan.source, "filters": filters.model_dump() if filters else None}
        elif plan.action == "compare":
            if plan.source == "current":
                self.compare(d, rows, state, reply, message)
                return reply, changes
            self.shopping.compare(rows, reply)
        elif plan.action == "recommend":
            state["advice_ids"] = [row["id"] for row in rows]
            if not rows:
                state["buyer_brief"] = True
            self.shopping.recommend(rows, plan.priority, reply)
        else:
            self.shopping.explain(rows, Filters.model_validate(state["filters"]) if state.get("filters") else None, reply)
        if plan.action == "explain" and reply["listings"]:
            state["focus"] = reply["listings"][0]["id"]
        elif reply["listings"]:
            state.update(shown=[row["id"] for row in reply["listings"]],
                         focus=reply["listings"][0]["id"] if len(reply["listings"]) == 1 else None)
        return reply, changes

    def offer_alternatives(self, state, reply, filters):
        options = self.shopping.alternatives(filters)
        state["search_alternatives"] = options
        if not options:
            return
        labels = ". ".join(f'{option["label"]} opens {option["total"]} {"match" if option["total"] == 1 else "matches"}'
                           for option in options)
        reply["text"] = (reply.get("text", "") + " " + labels + ". Which adjustment would you like?").strip()
        reply.setdefault("tools", []).append("probe_near_matches")
        reply["choices"] = [{"label": option["label"], "message": f"Apply search option {i}"} for i, option in enumerate(options, 1)]

    def search_reply(self, d, state, profile, reply, changes):
        state.pop("currency_search", None)
        state.pop("search_alternatives", None)
        state.pop("advice_ids", None)
        state.pop("buyer_brief", None)
        if d.intent == "resume":
            values = profile["last_search"]
        elif d.intent == "more":
            values = state["filters"]
        elif d.intent == "preferences":
            if profile["budget_max"] is None and profile["budget_min"] is None and not profile["needs"]:
                reply["text"] = "Tell me your budget or what you need from the car, and I can use it to find matches."
                return reply, changes
            values = {"min_price": profile["budget_min"], "max_price": profile["budget_max"],
                      "max_price_exclusive": profile.get("budget_exclusive", False), "preference": profile["needs"]}
        elif d.intent == "clear_budget":
            values = {**(state["filters"] or {}), "min_price": None, "max_price": None, "max_price_exclusive": False}
        else:
            incoming = d.filters or Filters()
            values = refine_filters(state["filters"], incoming) if d.refine and state["filters"] else incoming.model_dump()
        if values is None:
            reply["text"] = "Tell me what kind of car you’re looking for to start a search."
            return reply, changes
        try:
            filters = Filters.model_validate(values)
        except ValidationError:
            reply["text"] = "Those filters conflict. What price or year range would you like to use?"
            return reply, changes
        previous_size = state.get("page_size", LEGACY_PAGE_SIZE)
        paging = d.intent == "more"
        offset = state.get("next_offset", state["offset"] + previous_size) if paging else 0
        limit = d.limit or (previous_size if paging else PAGE_SIZE)
        personal = d.intent in {"resume", "preferences", "clear_budget"} or d.refine or d.remember or (d.intent == "more" and state["personal"])
        result = self.search.run(filters, limit=limit, offset=offset, use_cache=not personal)
        rows = result["listings"]
        reply["cache"] = result["cache"]
        if d.intent == "more" and not rows:
            reply["text"] = "You’ve reached the end of these results."
            return reply, changes
        state.update(filters=filters.model_dump(), shown=[row["id"] for row in rows],
                     focus=rows[0]["id"] if len(rows) == 1 else None, offset=offset,
                     next_offset=offset + len(rows), page_size=limit, personal=personal)
        if d.intent in {"search", "preferences", "clear_budget", "restart"}:
            changes.update(last_search=filters.model_dump(), inquiry=inquiry(filters))
            if d.remember and filters.max_price is not None:
                changes.update(budget_min=filters.min_price, budget_max=filters.max_price,
                               budget_exclusive=filters.max_price_exclusive)
            if d.remember and d.needs:
                changes["needs"] = public_text(d.needs).strip().rstrip(".!?")
        total = result["total"]
        reply.update(listings=rows, mode="results", filters=filters.model_dump(), total=total, offset=offset,
                     has_more=offset + len(rows) < total)
        if coverage := result.get("price_coverage"):
            reply["price_coverage"] = coverage
        if not rows:
            if filters.make and ALIASES.get(filters.make.casefold(), filters.make.casefold()) not in self.search.makes:
                reply["text"] = f"This inventory has no {filters.make.title()} listings. Tell me another make to check."
                return reply, changes
            if filters.model and not self.search.candidates(Filters(make=filters.make, model=filters.model)):
                suggestion = f"Search for other {filters.make.title()} models or try a different model." if filters.make else "Try a different model."
                reply["text"] = f"This inventory has no {filters.model.title()} listings for that search. {suggestion}"
                return reply, changes
            if filters.exterior_colour:
                suggestion = f"I could not verify a {filters.exterior_colour} exterior for a car meeting the other filters."
            elif filters.max_price is not None or filters.min_price is not None:
                suggestion = "Cars without a stated asking price are excluded from a budget search. You can widen or clear the price range."
            elif filters.managed_only:
                suggestion = "Try a different make or open Bookings to see all cars with demo viewings."
            elif filters.body_style:
                suggestion = "Try a different body style or broaden the search."
            elif filters.required_features:
                suggestion = "Try making a required feature optional to browse more seller descriptions."
            else:
                suggestion = "Try a different model or a wider year range."
            reply["text"] = f"I found no listings that meet those filters. {suggestion}"
            self.offer_alternatives(state, reply, filters)
            return reply, changes
        kind = f"{filters.make.title()} " if filters.make else ""
        noun = "listing" if total == 1 else "listings"
        reply["text"] = f"I found {total} {kind}{noun}"
        if filters.max_price is not None:
            limit = "under" if filters.max_price_exclusive else "up to"
            reply["text"] += f" {limit} {price(filters.max_price)}"
        reply["text"] += "."
        if filters.body_style:
            label = "SUV" if filters.body_style == "suv" else filters.body_style
            reply["text"] += f" The seller’s listing mentions {label} for each match."
        if filters.exterior_colour:
            reply["text"] += f" Each seller lists a {filters.exterior_colour} exterior."
        if filters.required_features:
            feature_labels = ", ".join(FEATURE_LABELS[feature] for feature in filters.required_features)
            reply["text"] += f" Each seller description mentions {feature_labels}."
        if total > len(rows):
            reply["text"] += f" Showing {offset + 1}–{offset + len(rows)}."
        if sort := {"oldest": "oldest model year", "newest": "newest model year", "price": "lowest asking price",
                    "price_desc": "highest asking price",
                    "mileage": "lowest listed mileage"}.get(filters.sort):
            reply["text"] += f" Sorted by {sort}."
        if filters.preference and filters.sort == "relevance":
            reply["text"] += " Best matches are ranked by the seller’s listing text."
        terms = tokens(filters.preference)
        for row in rows:
            phrases = []
            for match in re.finditer(r"\b[\w-]+\b", row["description"]):
                if match.group().casefold() in terms:
                    snippet = row["description"][max(0, match.start() - 55):match.end() + 78].strip()
                    phrases.append(snippet)
            row["match_excerpt"] = max(phrases, key=lambda phrase: len(tokens(phrase) & terms), default="")
        return reply, changes
