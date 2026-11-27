"""Profile, shortlist, calendar, lead and alert tools."""

from __future__ import annotations

from datetime import datetime
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field

from cars.scheduling import timing
from cars.store import DUBAI, Problem
from cars.tools.base import CONFIRM_HINT, ToolContext, ToolError, buyer_confirmed, compact, name, register
from cars.tools.catalog import ListingFilters


def _profile(profile):
    return {key: profile.get(key) for key in ("display_name", "budget_min", "budget_max", "budget_exclusive",
                                              "needs", "saved", "inquiries")}


class GetProfileInput(BaseModel):
    pass


class ProfileOutput(BaseModel):
    display_name: str | None = None
    budget_min: int | None = None
    budget_max: int | None = None
    budget_exclusive: bool = False
    needs: str = ""
    saved: list[int] = Field(default_factory=list)
    inquiries: list[str] = Field(default_factory=list)


@register(
    "get_profile",
    "Read the buyer's remembered name, budget range, needs and shortlist. Use it when the buyer asks what you "
    "remember about them, or before applying saved preferences in a new chat. It never exposes another buyer.",
    GetProfileInput, ProfileOutput,
)
def get_profile(args: GetProfileInput, ctx: ToolContext):
    return _profile(ctx.store.profile(ctx.token))


class UpdateProfileInput(BaseModel):
    model_config = ConfigDict(extra="forbid")
    display_name: str | None = Field(default=None, max_length=60)
    budget_min: int | None = Field(default=None, ge=0, le=1_000_000_000)
    budget_max: int | None = Field(default=None, ge=0, le=1_000_000_000)
    needs: str | None = Field(default=None, max_length=250)


@register(
    "update_profile",
    "Save only what the buyer explicitly stated in this conversation: their name, budget range or needs. Do not "
    "infer a budget from a car they looked at. Use get_profile first if you are unsure. Example: "
    "update_profile(display_name='Sara', budget_min=60000, budget_max=90000, needs='seven seats').",
    UpdateProfileInput, ProfileOutput,
)
def update_profile(args: UpdateProfileInput, ctx: ToolContext):
    changes = args.model_dump(exclude_none=True)
    if not changes:
        return _profile(ctx.store.profile(ctx.token))
    if "budget_max" in changes:
        changes["budget_exclusive"] = False
    try:
        profile = ctx.store.update_profile(ctx.token, changes)
    except Problem as error:
        raise ToolError(str(error)) from error
    ctx.profile = profile
    return _profile(profile)


class GetShortlistInput(BaseModel):
    pass


class ShortlistOutput(BaseModel):
    listings: list[dict]
    count: int


@register(
    "get_shortlist",
    "Read the buyer's saved cars with current listing data. Use it for 'show my saved cars', 'which of my saved "
    "cars has the lowest mileage', or before comparing the shortlist. It is read-only.",
    GetShortlistInput, ShortlistOutput,
)
def get_shortlist(args: GetShortlistInput, ctx: ToolContext):
    IDs = list(reversed(ctx.store.profile(ctx.token).get("saved", [])))
    rows = [row for identity in IDs if (row := ctx.search.get(identity))]
    ctx.set_shown(rows)
    return {"listings": [compact(row) for row in rows], "count": len(rows)}


class UpdateShortlistInput(BaseModel):
    add: list[int] = Field(default_factory=list, max_length=12)
    remove: list[int] = Field(default_factory=list, max_length=12)


@register(
    "update_shortlist",
    "Add or remove listing IDs on the buyer's shortlist. Only use IDs the buyer explicitly named in this turn or "
    "an unambiguous reference to a listed result. Validate all IDs before writing; an invalid ID changes nothing. "
    "Example: update_shortlist(add=[12, 80]) or update_shortlist(remove=[12]).",
    UpdateShortlistInput, ShortlistOutput,
)
def update_shortlist(args: UpdateShortlistInput, ctx: ToolContext):
    add, remove = list(dict.fromkeys(args.add)), list(dict.fromkeys(args.remove))
    if not add and not remove:
        raise ToolError("No listing IDs were supplied. Ask which cars to save or remove.")
    for identity in [*add, *remove]:
        ctx.listing(identity)
    try:
        profile = ctx.store.update_profile(ctx.token, {"shortlist_add": add, "shortlist_remove": remove})
    except Problem as error:
        raise ToolError(str(error)) from error
    ctx.profile = profile
    rows = [row for identity in reversed(profile["saved"]) if (row := ctx.search.get(identity))]
    return {"listings": [compact(row) for row in rows], "count": len(rows)}


class AvailabilityInput(BaseModel):
    listing_ids: list[int] = Field(min_length=1, max_length=6)
    date: str | None = Field(default=None, max_length=80, description="A date phrase or ISO date.")
    time: str | None = Field(default=None, max_length=40, description="A time, range or part of day.")
    booking_id: str | None = Field(default=None, max_length=20)


class AvailabilityOutput(BaseModel):
    date: str
    weekday: str
    slots: list[dict]
    note: str


@register(
    "check_viewing_availability",
    "Check the demo calendar for one to six bookable listings. This is read-only and never books anything. Date "
    "and time accept ordinary phrases ('tomorrow', 'Saturday', '10am', 'morning'). Sunday is closed. Example: "
    "check_viewing_availability(listing_ids=[12], date='Saturday', time='10:00').",
    AvailabilityInput, AvailabilityOutput,
)
def check_viewing_availability(args: AvailabilityInput, ctx: ToolContext):
    now = ctx.store.now()
    parsed = timing(" ".join(part for part in (args.date, args.time) if part) or "today", now.date())
    if parsed.error:
        raise ToolError(parsed.error)
    day = parsed.day or now.date()
    rows = [ctx.listing(identity) for identity in dict.fromkeys(args.listing_ids)]
    result = []
    for row in rows:
        if not row["managed"]:
            result.append({"listing_id": row["id"], "name": name(row), "managed": False, "slots": [],
                           "note": "This listing has no demo-viewing calendar."})
            continue
        slots = ctx.store.slots(row, day, ctx.token, args.booking_id)
        if parsed.at:
            slots = [slot for slot in slots if datetime.fromisoformat(slot).time() == parsed.at]
        elif parsed.window:
            slots = [slot for slot in slots if parsed.window[0] <= datetime.fromisoformat(slot).time() < parsed.window[1]]
        result.append({"listing_id": row["id"], "name": name(row), "managed": True, "slots": slots[:12],
                       "slot_count": len(slots)})
    return {"date": day.isoformat(), "weekday": day.strftime("%A"), "slots": result,
            "note": "Free start times in Dubai time. Asking about availability does not create a booking. "
                    "Use the weekday returned here; do not recompute it."}


class BookInput(BaseModel):
    listing_id: int
    date: str = Field(max_length=80)
    time: str = Field(max_length=40)
    confirmation_token: str | None = Field(default=None, max_length=60)


class BookOutput(BaseModel):
    status: Literal["proposal", "confirmed"]
    listing_id: int
    listing: str
    slot: str | None = None
    confirmation_token: str | None = None
    booking_id: str | None = None
    message: str


def _slot(row, day_text, time_text, today):
    parsed = timing(" ".join(part for part in (day_text, time_text) if part), today)
    if parsed.error:
        raise ToolError(parsed.error)
    if not parsed.day or not parsed.at:
        raise ToolError("I need a specific date and start time, for example 'Saturday 28 November at 11:00'.")
    return datetime.combine(parsed.day, parsed.at, DUBAI)


@register(
    "book_viewing",
    "Two-step demo-viewing booking. First call WITHOUT confirmation_token: it validates the slot and returns a "
    "proposal plus a single-use token; show the proposal and ask the buyer to confirm explicitly. Only call again "
    "with that token after the buyer confirms the exact slot. Never claim a booking before the confirmed result. "
    "Example: book_viewing(listing_id=12, date='2026-11-28', time='11:00'), then repeat with confirmation_token.",
    BookInput, BookOutput,
)
def book_viewing(args: BookInput, ctx: ToolContext):
    row = ctx.listing(args.listing_id)
    if not row["managed"]:
        raise ToolError(f"{name(row)} has no demo-viewing calendar. Offer a bookable car or request a seller callback.")
    now = ctx.store.now()
    slot = _slot(row, args.date, args.time, now.date())
    slot_text = slot.isoformat()
    if args.confirmation_token:
        if not buyer_confirmed(ctx.message):
            raise ToolError(CONFIRM_HINT)
        try:
            payload = ctx.store.consume_action(ctx.token, args.confirmation_token, "book_viewing", current_request=ctx.request_id)
        except Problem as error:
            raise ToolError(str(error)) from error
        if payload.get("listing_id") != row["id"] or payload.get("slot") != slot_text:
            raise ToolError("That confirmation is for a different car or time. Ask for a fresh proposal.")
        if payload.get("created_request") == ctx.request_id:
            raise ToolError("The buyer has not confirmed yet. Show the proposal, ask for an explicit yes, and only "
                            "book on their next message.")
        try:
            booking = ctx.store.book(ctx.token, row, slot_text, ctx.request_id)
        except Problem as error:
            raise ToolError(f"{error} Ask for another time.") from error
        ctx.state["booking_focus"] = booking["id"]
        ctx.state.pop("pending_confirmation", None)
        return {"status": "confirmed", "listing_id": row["id"], "listing": name(row), "slot": booking["slot"],
                "booking_id": booking["id"], "message": f"Demo viewing confirmed for {name(row)} on "
                f"{datetime.fromisoformat(booking['slot']):%a, %d %b %Y at %H:%M} Dubai time."}
    free = ctx.store.slots(row, slot.date(), ctx.token)
    if slot_text not in free:
        raise ToolError(f"{slot:%a, %d %b at %H:%M} is not available for {name(row)}. "
                        f"Use check_viewing_availability to offer another slot.")
    proposal = ctx.store.create_action(ctx.token, "book_viewing", {
        "listing_id": row["id"], "slot": slot_text, "created_request": ctx.request_id})
    ctx.state["pending_confirmation"] = {"tool": "book_viewing", "listing_id": row["id"], "slot": slot_text,
                                         "token": proposal}
    return {"status": "proposal", "listing_id": row["id"], "listing": name(row), "slot": slot_text,
            "confirmation_token": proposal,
            "message": f"Proposed viewing for {name(row)} on {slot:%a, %d %b %Y at %H:%M} Dubai time. "
                       f"Ask the buyer to confirm before booking."}


class ListViewingsInput(BaseModel):
    include_cancelled: bool = False


class ViewingRow(BaseModel):
    booking_id: str
    listing_id: int
    listing: str | None = None
    slot: str
    status: str | None = None


class ListViewingsOutput(BaseModel):
    viewings: list[ViewingRow]
    count: int


@register(
    "list_viewings",
    "List the buyer's own demo viewings, including the booking reference, listing and slot. Use it for 'show my "
    "bookings' or before rescheduling/cancelling. Read-only.",
    ListViewingsInput, ListViewingsOutput,
)
def list_viewings(args: ListViewingsInput, ctx: ToolContext):
    rows = ctx.store.bookings(ctx.token, args.include_cancelled)
    viewings = [{"booking_id": row["id"], "listing_id": row["listing_id"],
                 "listing": name(ctx.search.get(row["listing_id"])) if ctx.search.get(row["listing_id"]) else None,
                 "slot": row["slot"], "status": row.get("status")} for row in rows]
    ctx.state["listed_bookings"] = [row["booking_id"] for row in viewings if row.get("status") != "cancelled"]
    return {"viewings": viewings, "count": len(viewings)}


class ChangeViewingInput(BaseModel):
    booking_id: str | None = Field(default=None, max_length=20,
                                   description="Booking reference; omit if the buyer has one active booking.")
    date: str | None = Field(default=None, max_length=80)
    time: str | None = Field(default=None, max_length=40)
    confirmation_token: str | None = Field(default=None, max_length=60)


class ChangeViewingOutput(BaseModel):
    status: Literal["proposal", "rescheduled", "cancelled"]
    booking_id: str
    listing_id: int
    previous_slot: str | None = None
    slot: str | None = None
    confirmation_token: str | None = None
    message: str


def _active(ctx, booking_id=None):
    rows = [row for row in ctx.store.bookings(ctx.token) if row["upcoming"]]
    if booking_id:
        found = [row for row in rows if row["id"] == booking_id]
        if not found:
            raise ToolError(f"I could not find upcoming booking {booking_id} on this profile.")
        return found[0]
    if len(rows) != 1:
        raise ToolError("Which booking should I change? List the viewings and use its reference.")
    return rows[0]


@register(
    "reschedule_viewing",
    "Move an existing viewing. First call without confirmation_token to get a proposal and token; after the buyer "
    "explicitly confirms the new slot, call again with the token. Validate the new slot server-side. Example: "
    "reschedule_viewing(booking_id='abc123', date='Saturday', time='14:00').",
    ChangeViewingInput, ChangeViewingOutput,
)
def reschedule_viewing(args: ChangeViewingInput, ctx: ToolContext):
    booking = _active(ctx, args.booking_id)
    row = ctx.listing(booking["listing_id"])
    slot = _slot(row, args.date or "", args.time or "", ctx.store.now().date())
    if args.confirmation_token:
        if not buyer_confirmed(ctx.message):
            raise ToolError(CONFIRM_HINT)
        try:
            payload = ctx.store.consume_action(ctx.token, args.confirmation_token, "reschedule_viewing", current_request=ctx.request_id)
        except Problem as error:
            raise ToolError(str(error)) from error
        if payload.get("booking_id") != booking["id"] or payload.get("slot") != slot.isoformat():
            raise ToolError("That confirmation is for a different booking or time.")
        if payload.get("created_request") == ctx.request_id:
            raise ToolError("The buyer has not confirmed yet. Ask for an explicit yes in their next message.")
        try:
            changed = ctx.store.change_booking(ctx.token, booking["id"], payload["expected_slot"], slot)
        except Problem as error:
            raise ToolError(f"{error} Ask for another time.") from error
        ctx.state.pop("pending_confirmation", None)
        return {"status": "rescheduled", "booking_id": changed["id"], "listing_id": changed["listing_id"],
                "previous_slot": booking["slot"], "slot": changed["slot"],
                "message": f"Viewing rescheduled to {datetime.fromisoformat(changed['slot']):%a, %d %b at %H:%M} Dubai time."}
    free = ctx.store.slots(row, slot.date(), ctx.token, booking_id=booking["id"])
    if slot.isoformat() not in free:
        raise ToolError(f"{slot:%a, %d %b at %H:%M} is not available. Check availability and offer another slot.")
    token = ctx.store.create_action(ctx.token, "reschedule_viewing",
                                    {"booking_id": booking["id"], "expected_slot": booking["slot"],
                                     "slot": slot.isoformat(), "created_request": ctx.request_id})
    ctx.state["pending_confirmation"] = {"tool": "reschedule_viewing", "listing_id": row["id"],
                                         "slot": slot.isoformat(), "token": token}
    return {"status": "proposal", "booking_id": booking["id"], "listing_id": row["id"],
            "previous_slot": booking["slot"], "slot": slot.isoformat(), "confirmation_token": token,
            "message": f"Proposed move from {booking['slot']} to {slot.isoformat()}. Ask the buyer to confirm."}


@register(
    "cancel_viewing",
    "Cancel an existing viewing. First call without confirmation_token to get a proposal and token; only call "
    "again with the token after explicit buyer confirmation. Explaining how cancellation works must not cancel. "
    "Example: cancel_viewing(booking_id='abc123').",
    ChangeViewingInput, ChangeViewingOutput,
)
def cancel_viewing(args: ChangeViewingInput, ctx: ToolContext):
    booking = _active(ctx, args.booking_id)
    if args.confirmation_token:
        if not buyer_confirmed(ctx.message):
            raise ToolError(CONFIRM_HINT)
        try:
            payload = ctx.store.consume_action(ctx.token, args.confirmation_token, "cancel_viewing", current_request=ctx.request_id)
        except Problem as error:
            raise ToolError(str(error)) from error
        if payload.get("booking_id") != booking["id"]:
            raise ToolError("That confirmation is for a different booking.")
        if payload.get("created_request") == ctx.request_id:
            raise ToolError("The buyer has not confirmed yet. Ask for an explicit yes in their next message.")
        try:
            changed = ctx.store.change_booking(ctx.token, booking["id"], payload["expected_slot"])
        except Problem as error:
            raise ToolError(str(error)) from error
        ctx.state.pop("pending_confirmation", None)
        return {"status": "cancelled", "booking_id": changed["id"], "listing_id": changed["listing_id"],
                "previous_slot": changed["slot"], "slot": changed["slot"],
                "message": f"Viewing on {changed['slot']} is cancelled."}
    token = ctx.store.create_action(ctx.token, "cancel_viewing",
                                    {"booking_id": booking["id"], "expected_slot": booking["slot"],
                                     "created_request": ctx.request_id})
    ctx.state["pending_confirmation"] = {"tool": "cancel_viewing", "listing_id": booking["listing_id"],
                                         "slot": booking["slot"], "token": token}
    return {"status": "proposal", "booking_id": booking["id"], "listing_id": booking["listing_id"],
            "previous_slot": booking["slot"], "confirmation_token": token,
            "message": "Ask the buyer to confirm the cancellation. Nothing has changed yet."}


class ContactInput(BaseModel):
    listing_id: int
    preferred_time: str = Field(default="", max_length=120)
    min_price: int | None = Field(default=None, ge=0, le=1_000_000_000)
    max_price: int | None = Field(default=None, ge=0, le=1_000_000_000)
    needs: str = Field(default="", max_length=250)


class ContactOutput(BaseModel):
    reference: str
    listing_id: int
    listing: str
    message: str


@register(
    "request_seller_contact",
    "Record a callback request from the seller for a listing, with the buyer's stated budget, needs and preferred "
    "time. Returns a reference. It never exposes a seller phone number and does not promise the seller will call. "
    "Use it when a car is not bookable or the buyer asks to be contacted. Example: "
    "request_seller_contact(listing_id=6, preferred_time='tomorrow evening').",
    ContactInput, ContactOutput,
)
def request_seller_contact(args: ContactInput, ctx: ToolContext):
    row = ctx.listing(args.listing_id)
    profile = ctx.store.profile(ctx.token)
    reference = ctx.store.contact_request(
        ctx.token, row["id"], min_price=args.min_price if args.min_price is not None else profile.get("budget_min"),
        max_price=args.max_price if args.max_price is not None else profile.get("budget_max"),
        needs=args.needs or profile.get("needs", ""), preferred_time=args.preferred_time,
    )
    return {"reference": reference, "listing_id": row["id"], "listing": name(row),
            "message": f"Callback request recorded for {name(row)}. Reference {reference}. "
                       "The demo does not send messages to sellers."}


class AlertInput(BaseModel):
    filters: ListingFilters
    label: str = Field(default="", max_length=140)


class AlertOutput(BaseModel):
    alert_id: str
    label: str
    filters: dict
    message: str


@register(
    "create_search_alert",
    "Save the current search filters as an alert in SQLite. Delivery is out of scope: the reply must say that "
    "notifications are not sent in this demo. Use only when the buyer asks to be told about future matches. "
    "Example: create_search_alert(filters={body_type='suv', exterior_colour='white', max_price=70000}).",
    AlertInput, AlertOutput,
)
def create_search_alert(args: AlertInput, ctx: ToolContext):
    filters = args.filters.filters()
    label = args.label or describe(filters)
    alert_id = ctx.store.create_alert(ctx.token, filters.model_dump(), label)
    return {"alert_id": alert_id, "label": label, "filters": filters.model_dump(exclude_none=True),
            "message": f"Alert {alert_id} saved for “{label}”. Notifications are not delivered in this demo."}


def describe(filters):
    parts = []
    if filters.exterior_colour:
        parts.append(filters.exterior_colour)
    if filters.body_style:
        parts.append("SUV" if filters.body_style == "suv" else filters.body_style)
    if filters.make:
        parts.append(filters.make.title())
    if filters.max_price is not None:
        parts.append(f"under AED {filters.max_price:,}" if filters.max_price_exclusive else f"up to AED {filters.max_price:,}")
    return " ".join(parts) or "inventory update"
