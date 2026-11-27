"""Booking tools backed by the same transactional calendar used by the UI."""

import re
from datetime import date, datetime, time, timedelta

from cars.scheduling import BOOK, REFERENCE, Timing, conditional_request, timing
from cars.search import Filters
from cars.store import DUBAI, SLOT, Problem

DRAFT_TTL = timedelta(minutes=30)


def pending_viewing(state, now):
    draft = state.get("viewing")
    if draft and now - datetime.fromisoformat(draft["updated_at"]) <= DRAFT_TTL:
        return draft
    state.pop("viewing", None)
    return {}


def when(value):
    return datetime.fromisoformat(value).strftime("%a, %d %b %Y at %H:%M") + " Dubai time"


def start_ranges(values):
    groups = []
    for value in map(datetime.fromisoformat, values):
        if groups and value - groups[-1][-1] == SLOT:
            groups[-1].append(value)
        else:
            groups.append([value])
    return ", ".join(f"{group[0]:%H:%M}–{group[-1]:%H:%M}" if len(group) > 1 else f"{group[0]:%H:%M}"
                     for group in groups)


class Viewings:
    def __init__(self, store, search, listing_name, references):
        self.store, self.search = store, search
        self.listing_name, self.references = listing_name, references

    def name(self, listing_id):
        row = self.search.get(listing_id)
        return self.listing_name(row) if row else f"listing #{listing_id}"

    def booking_description(self, row):
        return f"{self.name(row['listing_id'])} on {when(row['slot'])} (reference {row['id']})"

    def available_days(self, db, listing_id, token, now, start, window=None, exclude=None, *, limit=3):
        end = now.date() + timedelta(days=30)
        day = max(now.date(), start or now.date())
        if day > end:
            day = now.date()
        days = []
        while day <= end and len(days) < limit:
            values = self.store.available_slots(db, listing_id, day, token, now, exclude)
            if window:
                values = [value for value in values if window[0] <= datetime.fromisoformat(value).time() < window[1]]
            if values:
                days.append((day, values))
            day += timedelta(days=1)
        return days

    def offer(self, db, token, now, row, reply, draft, *, prefix="", day=None, at=None, window=None, same_day=False):
        booking_id = draft.get("booking_id")
        days = self.available_days(db, row["id"], token, now, day, window, booking_id,
                                  limit=1 if same_day else 3)
        if same_day and days and days[0][0] != day:
            days = []
        if not days and window:
            days = self.available_days(db, row["id"], token, now, day, None, booking_id, limit=2)
        if not days and same_day:
            days = self.available_days(db, row["id"], token, now, day, None, booking_id, limit=2)
        text = f"{prefix} " if prefix else ""
        if not days:
            reply.update(text=text + f"There are no demo slots for {self.listing_name(row)} in the next 30 days.",
                         schedule={"status": "unavailable", "listing_id": row["id"], "calendar": True})
            return
        lines = ". ".join(f"{candidate:%a, %d %b} · {start_ranges(values)}" for candidate, values in days)
        suggestions = days[0][1]
        if at is not None and day == days[0][0]:
            target = datetime.combine(day, at, DUBAI)
            suggestions = sorted(suggestions, key=lambda value: abs(datetime.fromisoformat(value) - target))
        if draft["action"] == "availability":
            question = "Tell me the date and time if you’d like me to book one."
        else:
            question = "Which date and start time should I use?"
        if booking_id:
            question += " Your existing viewing stays booked until a new time is confirmed."
        draft["suggestions"] = suggestions[:3]
        reply.update(text=text + f"Available start times for {self.listing_name(row)} in Dubai time. {lines}. {question}",
                     schedule={"status": "options", "listing_id": row["id"], "calendar": not booking_id,
                               "booking_id": booking_id, "calendar_day": days[0][0].isoformat(), "suggestions": suggestions[:3]})

    def resolve_listing(self, decision, state, draft):
        if draft.get("choice_ids") and decision.ordinals:
            state = {**state, "shown": draft["choice_ids"]}
        explicit = decision.listing_ids or decision.ordinals or decision.find_make or decision.find_model
        if explicit:
            rows = self.references(decision, state, default=False)
            if not rows and not (decision.listing_ids or decision.ordinals):
                rows = self.search.candidates(Filters(make=decision.find_make, model=decision.find_model))
            return rows
        if draft.get("listing_id"):
            row = self.search.get(draft["listing_id"])
            return [row] if row else []
        return self.references(decision, state)

    def resolve_booking(self, message, decision, state, draft, active):
        if reference := REFERENCE.search(message):
            return [row for row in active if row["id"] == reference[0].casefold()]
        if decision.listing_ids or decision.find_make or decision.find_model:
            identities = {row["id"] for row in self.resolve_listing(decision, state, {})}
            return [row for row in active if row["listing_id"] in identities]
        choices = draft.get("booking_choices") or state.get("listed_bookings", [])
        if decision.ordinals:
            position = decision.ordinals[0] - 1
            return [row for row in active if 0 <= position < len(choices) and row["id"] == choices[position]]
        if draft.get("booking_choices"):
            return [row for row in active if row["id"] in draft["booking_choices"]]
        focus = draft.get("booking_id") or (state.get("booking_focus") if re.search(r"\b(?:it|that|this)\b", message, re.I) else None)
        return [row for row in active if row["id"] == focus] if focus else active

    def list_viewings(self, db, token, now, message, state, reply):
        active = self.store.active_bookings(db, token)
        label, records = "upcoming", [row for row in active if row["slot"] > now.isoformat()]
        if reference := REFERENCE.search(message):
            records = [row for row in active + self.store.cancelled_bookings(db, token) if row["id"] == reference[0].casefold()]
            label = "matching"
        elif re.search(r"\b(?:cancelled|canceled)\b", message, re.I):
            label, records = "cancelled", self.store.cancelled_bookings(db, token)
        elif re.search(r"\b(?:past|previous)\b", message, re.I):
            label, records = "past", [row for row in reversed(active) if row["slot"] <= now.isoformat()]
        if records:
            descriptions = [self.booking_description(row) + (" · cancelled" if row.get("status") == "cancelled" else "")
                            for row in records[:5]]
            reply["text"] = f"Your {label} demo viewings. " + ". ".join(descriptions) + "."
        else:
            reply["text"] = f"You have no {label} demo viewings."
        if len(records) > 5:
            reply["text"] += " The Bookings page shows the full list."
        state["listed_bookings"] = [row["id"] for row in records[:5] if row.get("status") != "cancelled" and row["slot"] > now.isoformat()]
        reply["schedule"] = {"status": "list", "bookings": records[:5]}

    def apply(self, db, token, request_id, decision, message, state, reply, operation, reference_day):
        now = self.store.now()
        previous = pending_viewing(state, now)
        if operation == "multiple":
            reply["text"] = "Should I move the existing viewing or cancel it? For a move, give me the new date and start time."
            return
        if operation == "abandon":
            state.pop("viewing", None)
            reply["text"] = "Okay, I’ve cleared the pending scheduling request." if previous else "Okay, this scheduling request is closed."
            return
        if operation == "list":
            self.list_viewings(db, token, now, message, state, reply)
            return

        action = previous.get("action", "availability") if operation in {"continue", "confirm"} else operation
        if operation == "confirm" and action == "availability" and BOOK.search(message):
            action = "book"
        if action in {"book", "reschedule", "cancel"} and conditional_request(message):
            state.pop("viewing", None)
            reply["text"] = "I can check the listing or availability first. Confirm the viewing request after you’ve checked that condition."
            return
        transfer = re.search(r"\bfrom\s+(.+?)\s+to\s+(.+)$", message, re.I) if action == "reschedule" else None
        read = timing(transfer[2] if transfer else message, reference_day, date_text=decision.viewing_date, time_text=decision.viewing_time)
        if option := re.fullmatch(r"(?:option|slot)\s+([1-4])[.!? ]*", message.strip(), re.I):
            suggestions = previous.get("suggestions", [])
            position = int(option[1]) - 1
            if position >= len(suggestions):
                reply["text"] = "That option isn’t in the list. Tell me the date and start time you want."
                return
            selection = datetime.fromisoformat(suggestions[position])
            read = Timing(selection.date(), selection.time())
        changing = action in {"reschedule", "cancel"}
        booking = None
        if changing:
            if len(set(decision.listing_ids)) > 1 or len(set(REFERENCE.findall(message))) > 1:
                reply["text"] = "Which single booking should I change? Send one booking reference."
                return
            bookings = [row for row in self.store.active_bookings(db, token) if row["slot"] > now.isoformat()]
            candidates = self.resolve_booking(message, decision, state, previous, bookings)
            narrowing = timing(transfer[1], reference_day) if transfer else read if action == "cancel" else None
            if narrowing:
                if narrowing.error:
                    reply["text"] = narrowing.error
                    return
                candidates = [candidate for candidate in candidates if
                              (narrowing.day is None or datetime.fromisoformat(candidate["slot"]).date() == narrowing.day)
                              and (narrowing.at is None or datetime.fromisoformat(candidate["slot"]).time() == narrowing.at)]
            if len(candidates) != 1:
                if not candidates:
                    state.pop("viewing", None)
                    reply["text"] = "I couldn't find an upcoming booking in your profile for that request. Check your reference or say ‘show my bookings’."
                    return
                state["viewing"] = {"action": action, "booking_choices": [row["id"] for row in candidates[:5]],
                                    "day": read.day.isoformat() if read.day else None,
                                    "time": read.at.isoformat() if read.at else None, "updated_at": now.isoformat()}
                reply["text"] = "Which booking should I change? " + "; ".join(map(self.booking_description, candidates[:5])) + "."
                return
            booking = candidates[0]
            if action == "cancel":
                self.store.cancel_viewing(db, token, booking, now)
                state.pop("viewing", None)
                state["booking_focus"] = booking["id"]
                reply.update(text=f"Cancelled your demo viewing for {self.booking_description(booking)}.",
                             schedule={"status": "cancelled", "booking": booking})
                return
            row = self.search.get(booking["listing_id"])
        else:
            rows = self.resolve_listing(decision, state, previous)
            if len(rows) != 1:
                managed = [row for row in rows if row["managed"]] or self.search.candidates(Filters(managed_only=True))
                state["viewing"] = {"action": action, "choice_ids": [row["id"] for row in managed],
                                    "day": read.day.isoformat() if read.day and not read.error else None,
                                    "time": read.at.isoformat() if read.at and not read.error else None,
                                    "updated_at": now.isoformat()}
                reply.update(text=(read.error + " " if read.error else "") + "Which car should I use? Send its listing number.", listings=managed)
                return
            row = rows[0]
        if not row or not row["managed"]:
            managed = self.search.candidates(Filters(managed_only=True))
            state["viewing"] = {"action": "availability", "choice_ids": [candidate["id"] for candidate in managed],
                                "updated_at": now.isoformat()}
            reply.update(text=f"{self.name(booking['listing_id'] if booking else row['id'])} has no demo viewing calendar. These cars have viewings.",
                         listings=managed)
            state["shown"] = [candidate["id"] for candidate in reply["listings"]]
            return

        selected = (not previous.get("listing_id") or previous["listing_id"] == row["id"]) and (
            not booking or not previous.get("booking_id") or previous["booking_id"] == booking["id"])
        same_action = previous.get("action") == action or operation == "confirm"
        inherit = selected and (same_action or operation == "continue")
        day = read.day or (date.fromisoformat(previous["day"]) if (inherit or selected and action == "availability") and previous.get("day") else None)
        at = read.at or (time.fromisoformat(previous["time"]) if inherit and previous.get("time") and not read.window else None)
        if read.error:
            at = None
        if booking and not day and read.at:
            day = datetime.fromisoformat(booking["slot"]).date()
        draft = {"action": action, "listing_id": row["id"], "day": day.isoformat() if day else None,
                 "time": at.isoformat() if at else None, "updated_at": now.isoformat()}
        if booking:
            draft["booking_id"] = booking["id"]
        state.update(viewing=draft, focus=row["id"])
        reply["viewing_id"] = row["id"]
        reply["schedule"] = {"status": "collecting", "listing_id": row["id"], "calendar": not changing,
                             "calendar_day": draft["day"]}
        if read.error:
            reply["text"] = read.error
            return
        if not day:
            reply["text"] = f"What date should I use for {self.listing_name(row)}? Tell me a date and a start time in Dubai time."
            return
        if not at:
            self.offer(db, token, now, row, reply, draft, day=day, window=read.window, same_day=True)
            return

        slot = datetime.combine(day, at, DUBAI)
        try:
            if action == "availability":
                self.store.check_slot(db, token, row["id"], slot, now)
                reply.update(text=f"{self.listing_name(row)} is available on {when(slot.isoformat())}. Say ‘book it’ to confirm the demo viewing.",
                             schedule={"status": "available", "listing_id": row["id"], "suggestions": [slot.isoformat()],
                                       "calendar": True, "calendar_day": day.isoformat(), "preferred_slot": slot.isoformat()})
                return
            if booking:
                confirmed = self.store.move_viewing(db, token, booking, slot, now)
                status = "rescheduled"
            else:
                confirmed = self.store.create_viewing(db, token, row["id"], slot, request_id, now)
                status = "confirmed"
        except Problem as error:
            if error.code not in {"past", "horizon", "closed", "increment", "taken", "overlap"}:
                raise
            draft["time"] = None
            if error.code in {"past", "horizon", "closed"}:
                draft["day"] = None
            self.offer(db, token, now, row, reply, draft, prefix=f"{when(slot.isoformat())} is unavailable. {error}", day=day, at=at)
            return

        state.pop("viewing", None)
        state["booking_focus"] = confirmed["id"]
        reply.update(viewing_id=None, text=f"Demo viewing {status} for {self.booking_description(confirmed)}.",
                     schedule={"status": status, "booking": confirmed})
