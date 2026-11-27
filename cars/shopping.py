"""Bounded, read-only shopping plans over inventory, shortlist and calendar tools."""

import re
from collections import Counter
from datetime import date, datetime, time
from typing import Literal

from pydantic import BaseModel, ConfigDict

from cars.inventory import search_text
from cars.scheduling import CLOCK, DATE, PERIOD, timing
from cars.search import FEATURE_LABELS, Filters, mentions_feature, tokens
from cars.viewings import start_ranges


class ShoppingPlan(BaseModel):
    model_config = ConfigDict(extra="forbid")

    action: Literal["recommend", "compare", "explain", "alternatives", "availability", "catalog"]
    source: Literal["current", "search", "saved"] = "current"
    priority: Literal["price", "mileage", "newest", "viewing"] | None = None


def requested_plan(text):
    text = text.casefold().replace("’", "'")
    saved = bool(re.search(r"\b(?:my (?:saved cars|shortlist|favorites|favourites)|(?:ones|cars) i saved)\b", text))
    source = "saved" if saved else "current"
    if re.search(r"\b(?:what|which) (?:makes|brands)\b|\b(?:inventory overview|catalog summary|catalogue summary)\b|\bhow many (?:cars|listings) (?:are there|do you have)\b", text):
        return ShoppingPlan(action="catalog")
    if re.search(r"\b(?:show|suggest|find|what are)\b.*\b(?:search alternatives|near matches|closest matches|other options)\b|\bwhat (?:could|can) i relax\b", text):
        return ShoppingPlan(action="alternatives")
    viewing = bool(re.search(r"\b(?:view|viewings?|test[ -]drive|bookable)\b", text))
    if saved and (viewing or re.search(r"\b(?:available|free)\b", text)) and not re.match(r"^(?:please )?(?:book|reserve|cancel|move)\b", text):
        return ShoppingPlan(action="availability", source=source)
    if (viewing and any(pattern.search(text) for pattern in (DATE, CLOCK, PERIOD))
            and re.match(r"^(?:please\s+)?(?:find|show|which|what|search for)\b", text)
            and re.search(r"\b(?:cars|vehicles|listings)\b", text)
            and "#" not in text):
        return ShoppingPlan(action="availability", source="search")
    if re.search(r"\b(?:why|explain)\b.*(?:\b(?:match|recommend|suggest|rank|pick)|#\d+)", text):
        return ShoppingPlan(action="explain", source=source)
    search = bool(re.match(r"^(?:please\s+)?(?:find|search for|show me)\b", text))
    if re.search(r"\b(?:compare|side by side)\b", text) and (saved or search or re.search(r"\b(?:these|all of them|the results)\b", text)):
        return ShoppingPlan(action="compare", source="search" if search and not saved else source)
    priority = next((key for key, pattern in (
        ("price", r"\b(?:price|cheapest|cheaper|lowest asking|affordable|upfront cost)\b"),
        ("mileage", r"\b(?:mileage|odometer|fewest km)\b"),
        ("newest", r"\b(?:newest|newer|latest year)\b"),
        ("viewing", r"\b(?:viewing|bookable|test[ -]drive)\b"),
    ) if re.search(pattern, text)), None)
    ask = re.search(r"\b(?:recommend|help me choose|which (?:one|car|of these) (?:would you|should i|is (?:best|better|cheapest|newest|lowest)|has (?:the )?(?:lowest|least|fewest))|best (?:option|fit|choice)|pick one)\b", text)
    if not ask and not (priority and saved and re.search(r"\bwhich\b", text)):
        return None
    return ShoppingPlan(action="recommend", source="search" if search and not saved else source, priority=priority)


def money(value):
    return f"AED {value:,}"


def fact_line(row, name):
    facts = [money(row["asking_price_aed"]) if row["asking_price_aed"] is not None else "asking price unstated",
             f'{row["mileage_km"]:,} km' if row["mileage_km"] is not None else "mileage unstated"]
    if row["managed"]:
        facts.append("demo viewing available")
    return f"{name(row)} · " + " · ".join(facts)


class Shopping:
    def __init__(self, search, store, name):
        self.search, self.store, self.name = search, store, name

    def catalog(self, reply):
        rows = self.search.candidates(Filters())
        makes = Counter(row["make"] for row in rows)
        common = ", ".join(f"{make.title()} ({count})" for make, count in makes.most_common(6))
        priced = sum(row["asking_price_aed"] is not None for row in rows)
        mileage = sum(row["mileage_km"] is not None for row in rows)
        managed = sum(row["managed"] for row in rows)
        reply.update(text=f"The sample inventory has {len(rows)} cars from {len(makes)} makes. The largest groups are {common}. "
                          f"{priced} listings state an asking price, {mileage} state mileage, and {managed} offer demo viewings.",
                     tools=["catalog_summary"], stats={"total": len(rows), "priced": priced, "mileage": mileage, "managed": managed})

    def compare(self, rows, reply):
        if not 2 <= len(rows) <= 4:
            reply["text"] = "Choose two to four cars to compare by listing number, or tell me which shortlist to use."
            return
        known = sorted((r for r in rows if r["asking_price_aed"] is not None), key=lambda r: r["asking_price_aed"])
        text = f"Here’s how the {len(rows)} listings compare."
        if len(known) >= 2:
            difference = known[-1]["asking_price_aed"] - known[0]["asking_price_aed"]
            if difference:
                text += f" Among the listed prices, {self.name(known[0])} is {money(difference)} below {self.name(known[-1])}."
        if len(known) != len(rows):
            text += " Some sellers haven’t stated an asking price."
        reply.update(text=text, mode="compare", listings=rows)
        reply.setdefault("tools", []).append("compare_listings")

    def recommend(self, rows, priority, reply):
        reply.setdefault("tools", []).append("evaluate_tradeoffs")
        if not rows:
            reply["text"] = "What’s your maximum budget in AED, and what matters most in the car? I can use those details to find and compare a few options."
            return
        field = {"price": "asking_price_aed", "mileage": "mileage_km", "newest": "year", "viewing": "managed"}.get(priority)
        if not field:
            reply.update(text="What matters most to you among price, mileage, model year and viewing availability? "
                         + " ".join(fact_line(row, self.name) + "." for row in rows[:3]), listings=rows[:3],
                         choices=[{"label": label, "message": f"Recommend based on {phrase}"} for label, phrase in (
                             ("Lowest price", "lowest price"), ("Lowest mileage", "lowest mileage"),
                             ("Newest year", "newest year"), ("Demo viewing", "viewing availability"),
                         )])
            return
        eligible = [row for row in rows if row[field] is not None and (field != "managed" or row[field])]
        if not eligible:
            reply.update(text=f"I don’t have enough seller evidence or viewing availability to rank these cars for {priority}. "
                              "Choose a different priority to compare the same cars.", listings=rows[:3])
            return
        ranked = sorted(eligible, key=lambda row: (-row[field] if field in {"year", "managed"} else row[field], row["id"]))
        best = ranked[0]
        tied = [row for row in ranked if row[field] == best[field]]
        label = {"price": "lowest stated asking price", "mileage": "lowest stated mileage", "newest": "newest listed model year",
                 "viewing": "eligible for a demo viewing"}[priority]
        reply["text"] = f"{self.name(best)} has the {label} among these options." if len(tied) == 1 and priority != "viewing" else (
            f"{self.name(best)} is {label}." if len(tied) == 1 else f"{len(tied)} cars share the same result on your chosen criterion.")
        reply["text"] += f" {fact_line(best, self.name)}."
        if len(ranked) > 1 and ranked[1][field] != best[field]:
            reply["text"] += f" Next on that criterion is {fact_line(ranked[1], self.name)}."
        if len(eligible) < len(rows) and field != "managed":
            reply["text"] += f" {len(rows) - len(eligible)} listings omit that fact."
        reply.update(listings=ranked[:3], recommended_ids=[row["id"] for row in tied[:3]])

    def explain(self, rows, filters, reply):
        reply.setdefault("tools", []).append("listing_evidence")
        if len(rows) != 1:
            reply["text"] = "Which listing should I explain? Use its number or position in the results."
            return
        row = rows[0]
        text = search_text(row)
        evidence = [FEATURE_LABELS[feature] for feature in FEATURE_LABELS if mentions_feature(text, feature)]
        reply["text"] = fact_line(row, self.name) + "."
        if evidence:
            reply["text"] += " Seller text mentions " + ", ".join(evidence) + "."
        preference = tokens(filters.preference) if filters else set()
        if preference:
            matched = sorted(preference & tokens(text))
            if matched:
                reply["text"] += " Words shared with your search include " + ", ".join(matched[:6]) + "."
            else:
                reply["text"] += " The listing has no direct wording match for your stated preferences."
        reply["listings"] = rows

    def availability(self, rows, token, message, reply, source, previous):
        now = self.store.now()
        requested = timing(message, now.date())
        reply.setdefault("tools", []).append("check_viewing_slots")
        day = requested.day or (date.fromisoformat(previous["day"]) if previous.get("day") else None)
        at, window = requested.at, requested.window
        if not at and not window and not requested.error:
            if previous.get("at"):
                at = time.fromisoformat(previous["at"])
            if previous.get("window"):
                window = tuple(time.fromisoformat(value) for value in previous["window"])
        if requested.error or not day:
            group = "your shortlist" if source == "saved" else "the matching cars"
            reply["text"] = requested.error or f"Which date should I check for {group}? Times are in Dubai time."
            return {"day": day.isoformat() if day else None, "at": at.isoformat() if at else None,
                    "window": [value.isoformat() for value in window] if window else None}
        managed = [row for row in rows if row["managed"]]
        lines, available, other_times = [], [], []
        for row in managed:
            slots = self.store.slots(row, day, token)
            if slots:
                other_times.append(f"{self.name(row)} · {start_ranges(slots)}")
            if at:
                slots = [slot for slot in slots if datetime.fromisoformat(slot).time() == at]
            elif window:
                start, end = window
                slots = [slot for slot in slots if start <= datetime.fromisoformat(slot).time() < end]
            if slots:
                available.append(row)
                lines.append(f"{self.name(row)} · {start_ranges(slots)}")
        heading = f"{day:%A, %d %B} in Dubai time"
        group = "saved cars" if source == "saved" else "cars matching those filters"
        if lines:
            reply["text"] = f"I checked {group} for {heading}. " + ". ".join(lines) + ". Tell me which car and start time to book."
        elif day.weekday() == 6:
            reply["text"] = "Demo viewings run Monday through Saturday, 08:00 to 20:00 Dubai time. Which other day should I check?"
        elif not 0 <= (day - now.date()).days <= 30:
            reply["text"] = "I can check viewings from today through 30 days ahead. Which date in that range works for you?"
        else:
            reply["text"] = f"I found no open viewing starts for {group} on {heading} at your requested time. Try another day or time."
            if other_times:
                reply["text"] += " Other available starts that day. " + ". ".join(other_times) + ". Which start works for you?"
        without_calendar = len(rows) - len(managed)
        if without_calendar:
            subject = "listing lacks" if without_calendar == 1 else "listings lack"
            reply["text"] += f" {without_calendar} saved {subject} a demo calendar."
        reply.update(listings=available, availability_ids=[row["id"] for row in available])
        if not available and managed:
            return {"day": day.isoformat(), "at": None, "window": None}

    def alternatives(self, filters):
        """Probe one active restriction at a time without changing the search."""
        options = []
        baseline = self.search.candidates(filters)
        if baseline:
            return options

        def probe(updates, describe, narrow=None):
            adjusted = filters.model_copy(update=updates)
            matches = self.search.candidates(adjusted)
            if not matches:
                return
            if narrow:
                adjusted = adjusted.model_copy(update=narrow(matches))
                matches = self.search.candidates(adjusted)
            label = describe(adjusted)
            options.append({"label": label, "total": len(matches), "filters": adjusted.model_dump()})

        if filters.max_price is not None:
            probe({"max_price": 1_000_000_000, "max_price_exclusive": False}, lambda f: f"Budget up to {money(f.max_price)}",
                  lambda rows: {"max_price": min(row["asking_price_aed"] for row in rows)})
        if filters.max_mileage is not None:
            probe({"max_mileage": 10_000_000}, lambda f: f"Mileage up to {f.max_mileage:,} km",
                  lambda rows: {"max_mileage": min(row["mileage_km"] for row in rows)})
        if filters.min_year is not None:
            probe({"min_year": None}, lambda f: f"Model year from {f.min_year}",
                  lambda rows: {"min_year": max(row["year"] for row in rows)})
        if filters.model:
            probe({"model": None}, lambda f: f"Any {f.make.title()} model" if f.make else "Any model")
        if filters.required_features:
            for feature in filters.required_features:
                probe({"required_features": [value for value in filters.required_features if value != feature]},
                      lambda _, feature=feature: f"Make {FEATURE_LABELS[feature]} optional")
        if filters.managed_only:
            probe({"managed_only": False}, lambda _: "Include seller listings")
        return options[:3]
