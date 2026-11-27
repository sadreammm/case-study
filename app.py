from base64 import b64encode
import os
import queue as queue_module
import threading
from datetime import date, datetime, timedelta
from hashlib import sha256
from html import escape
from pathlib import Path
from uuid import uuid4
from zoneinfo import ZoneInfo

import httpx
import streamlit as st
from dotenv import load_dotenv

from cars.sse import parse_sse

ROOT = Path(__file__).resolve().parent
load_dotenv(ROOT / ".env")
API = os.getenv("API_URL", "http://127.0.0.1:8000").rstrip("/")
DUBAI = ZoneInfo("Asia/Dubai")

st.set_page_config(
    page_title="dubizzle AI", page_icon=str(ROOT / "assets" / "flame.png"),
    layout="wide", initial_sidebar_state="expanded",
)
st.html(f"<style>{(ROOT / 'cars_ui.css').read_text(encoding='utf-8')}</style>")

browser_session = st.components.v2.component(
    "car_search_session",
    js="""
        export default function ({ data, setStateValue }) {
            const viewport = window.matchMedia("(max-width: 700px)");
            const reportViewport = ({ matches }) => setStateValue("compact", matches);
            if (!data.token) reportViewport(viewport);
            viewport.addEventListener('change', reportViewport);
            const handlePhotoError = (event) => {
                if (event.target.matches?.('.vehicle-media img')) event.target.hidden = true;
            };
            document.addEventListener('error', handlePhotoError, true);
            document.querySelectorAll('.vehicle-media img').forEach((img) => {
                if (img.complete && !img.naturalWidth) img.hidden = true;
            });
            const key = "car-search-session:" + data.backend;
            try {
                if (data.token) {
                    localStorage.setItem(key, data.token);
                } else {
                    setStateValue("token", localStorage.getItem(key) || "");
                }
            } catch {
                if (!data.token) setStateValue("token", "");
            }
            return () => {
                viewport.removeEventListener('change', reportViewport);
                document.removeEventListener('error', handlePhotoError, true);
            };
        }
    """,
)

state = st.session_state
for key, value in {
    "profile_token": None, "session_id": None, "history": [], "chat_title": "",
    "page": "chat", "view": None, "pending": None, "booking": None, "detail": None, "compare_rows": [],
    "profile": {}, "turn_error": "", "flash": "",
}.items():
    state.setdefault(key, value)


@st.cache_resource
def http(base_url):
    return httpx.Client(base_url=base_url, timeout=8)


class ApiError(ValueError):
    def __init__(self, message, status, code=None):
        super().__init__(message)
        self.status = status
        self.code = code


def api_error(response):
    try:
        body = response.json()
    except ValueError:
        body = None
    detail = body.get("detail") if isinstance(body, dict) else None
    code = body.get("code") if isinstance(body, dict) else None
    return ApiError(detail if isinstance(detail, str) else "The assistant service could not complete the request.",
                    response.status_code, code)


def api(method, path, *, token=None, **kwargs):
    token = state.profile_token if token is None else token
    headers = {"X-Profile-Token": token} if token else {}
    response = http(API).request(method, path, headers=headers, **kwargs)
    if not response.is_success:
        raise api_error(response)
    return response.json()


def open_chat(session_id, token=None):
    chat = api("GET", f"/sessions/{session_id}", token=token)
    state.update(
        session_id=session_id, chat_title=chat["title"], history=chat["turns"],
        page="chat", pending=None, turn_error="", view=None, booking=None, detail=None, compare_rows=[],
    )
    if state.get("mobile"):
        state.compact = True


def new_chat(token=None, *, switch_buyer=False):
    if state.session_id and not state.history and not state.pending and not switch_buyer:
        state.update(page="chat", view=None, booking=None, detail=None, compare_rows=[])
        if state.get("mobile"):
            state.compact = True
        return
    chat = api("POST", "/sessions", token="" if switch_buyer else token)
    state.update(
        session_id=chat["session_id"], profile_token=chat["profile_token"], profile=chat["profile"],
        chat_title="New chat", history=[], page="chat", pending=None, turn_error="", view=None, booking=None,
        detail=None, compare_rows=[],
    )
    if switch_buyer:
        for key in ("booking_attempt", "moving_booking", "cancelling_booking", "search_open", "view_day", "view_slot", "flash"):
            state.pop(key, None)
    if state.get("mobile"):
        state.compact = True


def restore_profile(token):
    profile = api("GET", "/profile", token=token)
    chats = api("GET", "/sessions", token=token, params={"limit": 1})
    if chats:
        open_chat(chats[0]["id"], token=token)
        state.update(profile_token=token, profile=profile)
    else:
        new_chat(token)


def navigate(page):
    state.update(page=page, view=None, booking=None, detail=None, compare_rows=[], search_open=False,
                 moving_booking=None, cancelling_booking=None)
    if state.get("mobile"):
        state.compact = True
    st.rerun()


def act(function, *args):
    try:
        function(*args)
    except (httpx.HTTPError, ValueError) as error:
        st.error(str(error) if isinstance(error, ValueError) else "Couldn’t reach the assistant service. Try again.")
    else:
        st.rerun()


def money(value):
    return f"AED {value:,}" if value is not None else "Price on request"


def car_name(row):
    return f'{row["year"]} {row["make"].title()} {row["model"].upper() if len(row["model"]) <= 3 else row["model"].title()}'


def plain(value):
    return value.translate(str.maketrans({symbol: "\\" + symbol for symbol in "\\[]*_~<>" + chr(96)}))


def prose(value):
    return value.translate(str.maketrans({symbol: "\\" + symbol for symbol in "\\[]<>" + chr(96)}))


def queue(message):
    if state.pending is None:
        state.update(pending={"request_id": str(uuid4()), "message": message}, turn_error="", page="chat",
                     view=None, detail=None, compare_rows=[])
        st.rerun()


def set_saved(listing_id, saved):
    api("PUT" if saved else "DELETE", f"/profile/saved/{listing_id}")
    state.flash = "Car saved to your shortlist." if saved else "Car removed from your shortlist."


def open_view(row, day=None, slot=None):
    state.update(view=row, booking=None, detail=None, view_day=day, view_slot=slot, moving_booking=None)
    st.rerun()


def vehicle_media(row, *, badge=True):
    photo = row.get("photo_url")
    image = f'<img src="{escape(photo, quote=True)}" alt="" loading="lazy">' if photo else ""
    tag = '<span class="vehicle-tag">Bookable</span>' if badge and row.get("managed") else ""
    return (f'<div class="vehicle-media"><span class="vehicle-placeholder">Photo unavailable</span>{image}{tag}</div>')


def vehicle_facts(row):
    odometer = row.get("mileage_km")
    mileage = f"{odometer:,} km" if odometer is not None else "Mileage not listed"
    extras = [row.get("body_type"), row.get("fuel"), row.get("transmission"),
              (row.get("regional_spec") or "").upper()]
    labels = [value.title() if value not in {"suv"} else "SUV" for value in extras if value]
    spec = row["trim"].upper() if row["trim"] else ""
    chips = "".join(f"<span>{escape(label)}</span>" for label in [spec, *labels] if label)
    return f'<span>{mileage}</span>' + chips


def car_card(row, key):
    saved = row["id"] in state.profile.get("saved", [])
    title = escape(car_name(row))
    asking = row.get("asking_price_aed")
    with st.container(key=f"car-{key}"):
        st.html(f'{vehicle_media(row)}<div class="vehicle-info">'
                f'<div class="vehicle-kicker">Listing #{row["id"]}</div><h3>{title}</h3>'
                f'<div class="vehicle-facts">{vehicle_facts(row)}</div>'
                f'<div class="vehicle-price {"unlisted" if asking is None else ""}">{money(asking)}</div></div>')
        with st.container(horizontal=True, key=f"actions-{key}", gap="small"):
            if row["managed"]:
                if st.button("Book viewing", key=f"view-{key}", type="primary", disabled=bool(state.pending)):
                    open_view(row)
                label = "Details"
            else:
                label = "View details"
            if st.button(label, key=f"details-{key}", disabled=bool(state.pending)):
                state.detail = row
                st.rerun()
            label = "Remove saved car" if saved and state.page == "saved" else "Saved" if saved else "Save car"
            if st.button(label, icon=":material/bookmark_added:" if saved else ":material/bookmark_border:",
                         key=f"{'saved' if saved else 'save'}-{key}", help=label, disabled=bool(state.pending)):
                act(set_saved, row["id"], not saved)


def gallery(rows, key):
    with st.container(key=f"gallery-{key}"):
        for row in rows:
            car_card(row, f"{key}-{row['id']}")


def filter_labels(filters):
    labels = []
    if filters.get("makes"):
        labels.append(" or ".join(make.title() for make in filters["makes"]))
    if filters.get("excluded_makes"):
        labels.append("Exclude " + ", ".join(make.title() for make in filters["excluded_makes"]))
    if filters.get("make") or filters.get("model"):
        labels.append(" ".join(value.title() for key in ("make", "model") if (value := filters.get(key))))
    low, high = filters.get("min_price"), filters.get("max_price")
    if high is not None:
        comparator = "<" if filters.get("max_price_exclusive") else "≤"
        labels.append(f"{money(low)} to {comparator} {money(high)}" if low is not None else f"{comparator} {money(high)}")
    elif low is not None:
        labels.append(f"From {money(low)}")
    start, end = filters.get("min_year"), filters.get("max_year")
    if start or end:
        labels.append(str(start) if start == end else f"{start}–{end}" if start and end else f"{start}+" if start else f"Through {end}")
    if filters.get("max_mileage") is not None:
        labels.append(f'≤ {filters["max_mileage"]:,} km')
    if filters.get("managed_only"):
        labels.append("Bookable")
    if body := filters.get("body_style"):
        labels.append("SUV" if body == "suv" else body.title())
    if colour := filters.get("exterior_colour"):
        labels.append(f"{colour.title()} exterior")
    labels.extend(feature.replace("_", " ").title().replace("Carplay", "CarPlay")
                  for feature in filters.get("required_features", []))
    if sort := {"price": "Lowest price", "price_desc": "Highest price", "mileage": "Lowest mileage", "newest": "Newest", "oldest": "Oldest"}.get(filters.get("sort")):
        labels.append(sort)
    return labels


def render_comparison(rows):
    cards = []
    for row in rows:
        odometer = row.get("mileage_km")
        mileage = f"{odometer:,} km" if odometer is not None else "Not stated"
        evidence = row.get("evidence") or {}
        warranty = evidence.get("warranty", {}).get("quote", "Not stated")
        instalment = row.get("monthly_instalment_aed")
        entries = [("Asking price", money(row.get("asking_price_aed"))), ("Mileage", mileage),
                   ("Monthly instalment", money(instalment) if instalment is not None else "Not stated"),
                   ("Body", (row.get("body_type") or "Not stated").title()),
                   ("Fuel", (row.get("fuel") or "Not stated").title()),
                   ("Transmission", (row.get("transmission") or "Not stated").title()),
                   ("Regional spec", (row.get("regional_spec") or "Not stated").upper()),
                   ("Exterior", (row.get("exterior_colour") or "Not stated").title()),
                   ("Accident history", evidence.get("accident_history", {}).get("value", "Not stated")),
                   ("Service history", evidence.get("service_history", {}).get("value", "Not stated")),
                   ("Features", ", ".join(row.get("features", [])) or "Not stated"),
                   ("Warranty wording", warranty),
                   ("Demo viewing", "Eligible" if row["managed"] else "No demo calendar")]
        specs = "".join(f'<div><dt>{label}</dt><dd>{escape(str(value))}</dd></div>' for label, value in entries)
        cards.append(f'<article class="comparison-card">{vehicle_media(row, badge=False)}<div class="comparison-info">'
                     f'<div class="vehicle-kicker">Listing #{row["id"]}</div><h3>{escape(car_name(row))}</h3>'
                     f'<dl>{specs}</dl></div></article>')
    st.html(f'<div class="comparison-grid">{"".join(cards)}</div>')


def render_user(message, key):
    with st.container(key=f"user-turn-{key}"):
        with st.chat_message("user", avatar=":material/person:"):
            st.text(message)


def show_reply(reply):
    with st.chat_message("assistant", avatar=str(ROOT / "assets" / "flame.png")):
        if reply.get("schedule", {}).get("status") in {"confirmed", "rescheduled"}:
            st.success(plain(reply["text"]), icon=":material/check_circle:")
        else:
            st.markdown(prose(reply["text"]) if reply.get("answer_provider") else plain(reply["text"]))
        if labels := filter_labels(reply.get("filters") or {}):
            chips = "".join(f'<span>{escape(label)}</span>' for label in labels)
            st.html(f'<div class="filter-chips" aria-label="Search filters">{chips}</div>')
        display = reply.get("presentation", "comparison" if reply["mode"] == "compare" else "cards")
        if display == "comparison":
            with st.expander("Show side-by-side comparison"):
                render_comparison(reply["listings"])
        elif display == "cards" and reply["listings"]:
            gallery(reply["listings"], reply["request_id"])
        if sources := reply.get("sources"):
            with st.expander("Seller descriptions"):
                for source in sources:
                    st.markdown(f'**{plain(source["label"])} (#{source["id"]})**')
                    st.text(source["text"])


def schedule_actions(reply):
    schedule = reply.get("schedule")
    if not schedule:
        return
    with st.container(horizontal=True, key="result-actions", gap="small"):
        if schedule["status"] in {"confirmed", "rescheduled", "cancelled", "list"}:
            if st.button("See my bookings", icon=":material/calendar_month:", key="chat-bookings"):
                navigate("bookings")
            return
        booking_id = schedule.get("booking_id")
        for i, value in enumerate(schedule.get("suggestions", [])):
            slot = datetime.fromisoformat(value).astimezone(DUBAI)
            if st.button(f'{"Move to" if booking_id else "Book"} {slot:%a %H:%M}', key=f"chat-slot-{i}",
                         help=f"{slot:%A, %d %B at %H:%M} Dubai time"):
                action = f"Move booking {booking_id} to" if booking_id else f'Book #{schedule["listing_id"]} on'
                queue(f"{action} {slot:%Y-%m-%d} at {slot:%H:%M}")
        if schedule.get("calendar") and st.button("Open calendar", icon=":material/calendar_month:", key="chat-calendar"):
            try:
                open_view(api("GET", f'/inventory/{schedule["listing_id"]}'), schedule.get("calendar_day"),
                          schedule.get("preferred_slot"))
            except (httpx.HTTPError, ValueError):
                st.warning("The calendar is temporarily unavailable. You can still try a date and time in chat.")


def stream_turn(payload):
    endpoint = f"/sessions/{state.session_id}"
    request_id = payload["request_id"]
    render_user(payload["message"], request_id)
    with st.chat_message("assistant", avatar=str(ROOT / "assets" / "flame.png")):
        box = st.status("Checking your request…", expanded=True)
        placeholder = st.empty()
        final = None
        reset = False
        events: queue_module.Queue = queue_module.Queue()
        profile_token = state.profile_token

        def reader():
            try:
                with httpx.Client(base_url=API, timeout=httpx.Timeout(8, read=90)) as client:
                    with client.stream("POST", endpoint + "/chat",
                                       headers={"X-Profile-Token": profile_token}, json=payload) as response:
                        if not response.is_success:
                            response.read()
                            events.put(("__http_error__", api_error(response)))
                            return
                        for kind, data in parse_sse(response.iter_lines()):
                            events.put((kind, data))
            except Exception as error:  # marshalled to the main thread
                events.put(("__exception__", error))
            finally:
                events.put(("__end__", None))

        threading.Thread(target=reader, daemon=True).start()

        def chunks():
            nonlocal final, reset
            writing = False
            while True:
                kind, data = events.get()
                if kind == "__end__":
                    return
                if kind == "__exception__":
                    raise data
                if kind == "__http_error__":
                    raise data
                if kind == "status":
                    box.update(label=data.get("message") or "Working…")
                elif kind == "tool":
                    if data.get("phase") == "end":
                        tool = data["name"].replace("_", " ").title()
                        box.write(f'{tool} · {data.get("duration_ms", 0)} ms')
                elif kind in {"listings", "results"}:
                    box.update(label=f'{len(data.get("listings", []))} listings ready')
                elif kind == "text":
                    if not writing:
                        writing = True
                        box.update(label="Writing the answer…", state="complete", expanded=False)
                    yield prose(data.get("delta", ""))
                elif kind == "text_reset":
                    reset = True
                    return
                elif kind == "choices":
                    pass
                elif kind == "done":
                    final = data
                    return
                elif kind == "error":
                    raise ApiError(data["message"], data.get("status", 503), data.get("code"))

        try:
            while True:
                reset = False
                with placeholder.container():
                    st.write_stream(chunks())
                if not reset:
                    break
                placeholder.empty()
            box.update(state="complete", expanded=False)
            if final is None:
                final = api("GET", endpoint + f"/turns/{request_id}")
        except (httpx.HTTPError, ValueError) as error:
            if isinstance(error, ApiError) and error.code == "conversation_changed":
                try:
                    open_chat(state.session_id)
                except (httpx.HTTPError, ValueError):
                    state.pending = None
                state.flash = "This chat changed elsewhere. Review the latest messages before sending the request again."
                st.rerun()
            try:
                final = api("GET", endpoint + f"/turns/{request_id}")
            except (httpx.HTTPError, ValueError):
                state.turn_error = (str(error) if isinstance(error, ApiError) else
                                    "The reply was interrupted. Retry the same message to check whether it completed.")
                box.update(label="The assistant couldn’t finish this reply", state="error", expanded=False)
                st.rerun()
        state.chat_title = final.get("chat_title", state.chat_title)
        state.history.append({"message": payload["message"], "reply": final})
        state.pending = None
        state.turn_error = ""
        if final["viewing_id"] and not final.get("schedule"):
            try:
                state.view = api("GET", f'/inventory/{final["viewing_id"]}')
                state.booking = None
                state.view_day = state.view_slot = None
            except (httpx.HTTPError, ValueError):
                state.flash = "The viewing calendar is temporarily unavailable."
        st.rerun()


def initial_viewing_day(now):
    day = now.date()
    if now.hour >= 20 or (now.hour == 19 and now.minute >= 30):
        day += timedelta(days=1)
    if day.weekday() == 6:
        day += timedelta(days=1)
    return day


def close_view():
    state.view = state.booking = state.moving_booking = None


def close_details():
    state.detail = None


def close_compare():
    state.compare_rows = []


@st.dialog("Listing details", on_dismiss=close_details)
def detail_panel():
    row = state.detail
    st.html(f'{vehicle_media(row)}<div class="detail-intro"><div class="vehicle-kicker">Listing #{row["id"]}</div>'
            f'<h3>{escape(car_name(row))}</h3><div class="vehicle-facts">{vehicle_facts(row)}</div>'
            f'<div class="vehicle-price">{money(row.get("asking_price_aed"))}</div></div>')
    evidence = row["evidence"]
    if row.get("summary"):
        st.markdown(plain(row["summary"]))
    if evidence:
        names = {"price": "Asking price", "mileage": "Mileage", "warranty": "Warranty",
                 "monthly": "Advertised instalment", "asking_price_aed": "Asking price",
                 "mileage_km": "Mileage", "monthly_instalment_aed": "Advertised instalment",
                 "exterior_colour": "Exterior colour", "interior_colour": "Interior colour",
                 "body_type": "Body type", "fuel": "Fuel", "transmission": "Transmission",
                 "regional_spec": "Regional spec", "engine": "Engine", "cylinders": "Cylinders",
                 "accident_history": "Accident history", "service_history": "Service history",
                 "warranty_end": "Warranty end", "service_contract": "Service contract",
                 "seller_type": "Seller type", "condition_summary": "Condition"}
        entries = []
        aliases = {"price": "asking_price_aed", "mileage": "mileage_km", "monthly": "monthly_instalment_aed"}
        for key, fact in evidence.items():
            if key in aliases and aliases[key] in evidence:
                continue
            if key == "features":
                for item in fact.get("items", [{"value": name, "quote": fact.get("quote", "")}
                                               for name in fact.get("value", [])]):
                    entries.append(("Feature", item["value"], item["quote"]))
                continue
            entries.append((names.get(key, key.replace("_", " ").title()), fact.get("value"), fact.get("quote")))
        notes = "".join(f'<div><dt>{escape(label)}</dt><dd>{escape(str(value))}'
                        f'<small>“{escape(str(quote))}”</small></dd></div>' for label, value, quote in entries)
        st.html(f'<div class="seller-notes"><h4>Extracted facts and seller wording</h4><dl>{notes}</dl></div>')
    if row.get("description"):
        with st.expander("Full seller description"):
            st.text(row["description"])
    if row.get("match_excerpt"):
        st.caption(plain(f'From the listing description · {row["match_excerpt"]}'))
    if not row["managed"]:
        st.caption("A demo viewing is unavailable for this listing.")
    with st.container(horizontal=True, gap="small"):
        if row["managed"] and st.button("Book viewing", key="view-from-details", type="primary"):
            open_view(row)
        if st.button("Ask about warranty", icon=":material/chat_bubble_outline:"):
            queue(f'What is the warranty on #{row["id"]}?')


@st.dialog("Compare cars", on_dismiss=close_compare)
def compare_panel():
    cars = {row["id"]: row for row in state.compare_rows}
    identities = list(cars)

    def label(identity):
        return f"{car_name(cars[identity])} · #{identity}"

    first = st.selectbox("First car", identities, format_func=label)
    second = st.selectbox("Second car", [identity for identity in identities if identity != first], format_func=label)
    if st.button("Compare in chat", type="primary", width="stretch"):
        queue(f"Compare #{first} and #{second}")


def compare_button(rows, key):
    if len(rows) > 1 and st.button("Compare cars", icon=":material/compare_arrows:", key=key):
        state.compare_rows = rows
        st.rerun()


def confirm_viewing(payload):
    retry = state.get("booking_attempt") == payload
    state.booking_attempt = payload
    try:
        confirmed = api("POST", "/bookings", json=payload)
        if retry and not any(
            item["id"] == confirmed["id"] and item["slot"] == confirmed["slot"] and item["upcoming"]
            for item in api("GET", "/bookings")
        ):
            raise ApiError("That viewing is no longer active at this time. Choose an available start time.", 409)
    except httpx.HTTPError:
        st.rerun()
    except ApiError as error:
        if error.status < 500:
            state.booking_attempt = None
            state.flash = str(error)
            st.rerun()
        st.warning(str(error))
    else:
        state.booking = confirmed
        state.booking_attempt = None
        st.rerun()


def calendar_preferences():
    profile = state.profile
    ask_budget, ask_needs = profile.get("budget_max") is None, not profile.get("needs")
    if not (ask_budget or ask_needs):
        return
    with st.expander("Share your buying preferences (optional)", expanded=True):
        with st.form("calendar-preferences"):
            values = {}
            if ask_budget:
                values["budget_max"] = st.number_input("Maximum budget (AED)", value=None,
                                                       min_value=profile.get("budget_min") or 0, max_value=1_000_000_000, step=1000)
            if ask_needs:
                values["needs"] = st.text_area("What do you need from the car?", max_chars=250).strip()
            if st.form_submit_button("Save buying preferences"):
                changes = {key: value for key, value in values.items() if value is not None and value != ""}
                if changes:
                    act(update_account, changes)


@st.dialog("Viewing calendar", on_dismiss=close_view)
def booking_panel():
    row = state.view
    moving = state.get("moving_booking")
    with st.container(key="booking-pane"):
        st.html(vehicle_media(row, badge=False))
        st.subheader(plain(car_name(row)))
        if state.booking:
            slot = datetime.fromisoformat(state.booking["slot"])
            action = "rescheduled" if moving else "confirmed"
            st.success(f"Viewing {action} for {slot:%a, %d %b at %H:%M} Dubai time. Reference {state.booking['id']}.",
                       icon=":material/check_circle:")
            if not moving:
                calendar_preferences()
            if st.button("See my bookings", icon=":material/calendar_month:"):
                navigate("bookings")
            return
        pending = state.get("booking_attempt")
        if not moving and pending and pending["listing_id"] == row["id"]:
            slot = datetime.fromisoformat(pending["slot"])
            st.warning(f"Confirmation was interrupted for {slot:%a, %d %b at %H:%M} Dubai time.")
            if st.button("Retry confirmation", type="primary"):
                confirm_viewing(pending)
            return
        st.caption("Demo viewing · 30 minutes · Dubai time")
        now = datetime.now(DUBAI)
        last_day = now.date() + timedelta(days=30)
        requested_day = date.fromisoformat(state.view_day) if state.get("view_day") else initial_viewing_day(now)
        default_day = min(last_day, max(now.date(), requested_day))
        day = st.date_input("Viewing date", value=default_day, min_value=now.date(), max_value=last_day, key=f"day-{row['id']}")
        try:
            params = {"day": day.isoformat()}
            if moving:
                params["booking_id"] = moving["id"]
            slots = api("GET", f"/inventory/{row['id']}/slots", params=params)["slots"]
        except (httpx.HTTPError, ValueError):
            st.warning("The viewing calendar is temporarily unavailable.")
            return
        if not slots:
            st.info("No times available. Select a different date between Monday and Saturday.")
            return
        preferred = state.get("view_slot")
        slot = st.selectbox("Time in Dubai", slots, format_func=lambda value: datetime.fromisoformat(value).strftime("%H:%M"),
                            index=slots.index(preferred) if preferred in slots else None, placeholder="Choose a start time",
                            key=f"slot-{row['id']}-{day.isoformat()}")
        label = "Confirm new time" if moving else "Confirm demo viewing"
        if st.button(label, type="primary", width="stretch", key=f"confirm-{row['id']}", disabled=slot is None):
            if moving:
                try:
                    state.booking = api("PUT", f"/bookings/{moving['id']}/slot",
                                        json={"expected_slot": moving["slot"], "slot": slot})
                except (httpx.HTTPError, ValueError) as error:
                    st.warning(str(error) if isinstance(error, ValueError) else "The change was interrupted. Retry to check the booking.")
                else:
                    st.rerun()
            else:
                confirm_viewing({"request_id": str(uuid4()), "listing_id": row["id"], "slot": slot})


@st.cache_data
def brand_image(name):
    encoded = b64encode((ROOT / "assets" / name).read_bytes()).decode("ascii")
    return f"data:image/png;base64,{encoded}"


def brand(full=True):
    if full:
        return (f'<span class="brand"><img src="{brand_image("dubizzle.png")}" alt="dubizzle">'
                '<span class="brand-ai">AI</span></span>')
    return f'<img class="brand-flame" src="{brand_image("flame.png")}" alt="dubizzle AI">'


def sidebar_button(label, icon, key):
    return st.button(label, icon=f":material/{icon}:", key=key, help=label if state.compact or key in {"toggle", "search-chats"} else None,
                     type="tertiary", width="stretch", disabled=bool(state.pending))


def close_search():
    state.search_open = False


@st.dialog("Search chats", on_dismiss=close_search)
def search_chats():
    query = st.text_input("Search chats", placeholder="Search titles and messages", label_visibility="collapsed",
                          icon=":material/search:", max_chars=150)
    try:
        chats = api("GET", "/sessions", params={"q": query.strip(), "limit": 30})
    except (httpx.HTTPError, ValueError):
        st.warning("Chat search is temporarily unavailable. Try again in a moment.")
        return
    if not chats:
        st.caption("No matching chats." if query.strip() else "Your conversations will appear here.")
    for chat in chats:
        if st.button(plain(chat["title"]), key=f"result-{chat['id']}", icon=":material/chat_bubble_outline:",
                     type="tertiary", width="stretch"):
            close_search()
            act(open_chat, chat["id"])


def render_sidebar():
    compact = state.compact
    with st.sidebar:
        with st.container(key="rail" if compact else "drawer"):
            with st.container(key="nav-toolbar", horizontal=True, gap=None, vertical_alignment="center"):
                st.html(brand(not compact), width="content")
                if sidebar_button("Expand sidebar" if compact else "Collapse sidebar", "left_panel_open" if compact
                                  else "left_panel_close", "toggle"):
                    state.compact = not compact
                    st.rerun()
                if sidebar_button("Search chats", "search", "search-chats"):
                    state.search_open = True
            with st.container(key="sidebar-links"):
                if sidebar_button("New chat", "add", "compose"):
                    act(new_chat, state.profile_token)
                for page, label, icon in (("saved", "Saved cars", "bookmark"), ("bookings", "Bookings", "calendar_month")):
                    if sidebar_button(label, icon, f"{'selected' if state.page == page else 'nav'}-{page}"):
                        navigate(page)
            if not compact:
                try:
                    chats = api("GET", "/sessions", params={"limit": 30})
                except (httpx.HTTPError, ValueError):
                    chats = []
                    st.caption("Chat history unavailable.")
                if chats:
                    with st.container(key="sidebar-chats"):
                        st.html('<div class="sidebar-label">Recent chats</div>')
                        for chat in chats:
                            active = state.page == "chat" and state.session_id == chat["id"]
                            if st.button(plain(chat["title"]), type="tertiary", width="stretch", icon=":material/chat_bubble_outline:",
                                         key=f"history-{'selected-' if active else ''}{chat['id']}",
                                         disabled=bool(state.pending), help=chat["title"]):
                                act(open_chat, chat["id"])
            with st.container(key="sidebar-account"):
                if sidebar_button("Buyer profile", "account_circle",
                                  "selected-account" if state.page == "account" else "nav-account"):
                    navigate("account")


def landing():
    with st.container(key="empty-chat"):
        st.html(f'<div class="welcome"><div class="welcome-mark">{brand(False)}</div>'
                '<h1>Find your next car<span>.</span></h1>'
                '<p>Search used cars in the UAE, compare your favourites, and book a viewing.</p></div>')
        if message := st.chat_input("Try ‘A Mazda under AED 40,000’", max_chars=1500, key="first-message"):
            queue(message)
        with st.container(key="starters"):
            for key, label, hint, icon, prompt in (
                ("budget", "Under AED 50k", "See asking prices", "payments", "Show me cars under AED 50,000"),
                ("family", "Family SUVs", "Explore family options", "directions_car", "Show me family SUVs"),
                ("mileage", "Low mileage", "Browse the lowest first", "speed", "Show me cars with low mileage"),
                ("viewing", "Bookable cars", "Explore demo viewings", "calendar_month", "Only cars I can book"),
            ):
                with st.container(key=f"starter-{key}"):
                    if st.button(label, key=f"start-{key}", icon=f":material/{icon}:", width="stretch"):
                        queue(prompt)
                    st.html(f'<span class="starter-hint">{hint}</span>')
        if state.profile.get("last_search"):
            with st.container(horizontal=True, key="returning", horizontal_alignment="center", gap="small"):
                if st.button("Resume my search", icon=":material/history:", type="tertiary"):
                    queue("Resume my search")
        elif any(state.profile.get(key) is not None for key in ("budget_min", "budget_max")) or state.profile.get("needs"):
            with st.container(horizontal=True, key="returning", horizontal_alignment="center"):
                if st.button("Use my preferences", icon=":material/tune:", type="tertiary"):
                    queue("Use my preferences")


def result_actions(reply):
    if reply["mode"] not in {"results", "shortlist"} and not reply.get("has_more"):
        return
    rows = reply["listings"]
    filters = reply.get("filters") or {}
    with st.container(horizontal=True, key="result-actions", gap="small"):
        if rows:
            compare_button(rows, "compare-matches")
            if reply.get("has_more") and st.button("Show more listings", icon=":material/expand_more:"):
                queue("Show more results")
        else:
            if any(filters.get(key) is not None for key in ("max_price", "min_price")):
                if st.button("Clear price limit", icon=":material/filter_alt_off:"):
                    queue("Clear the price filter")
            if st.button("Browse all cars", icon=":material/directions_car:"):
                queue("Browse all cars")


def shopping_actions(reply):
    if choices := reply.get("choices"):
        with st.container(horizontal=True, key="shopping-actions", gap="small"):
            for index, choice in enumerate(choices):
                if st.button(choice["label"], key=f"shopping-choice-{index}"):
                    queue(choice["message"])


def render_chat():
    if not state.history and not state.pending:
        landing()
        return

    st.html(f'<div class="thread-heading"><span>Conversation</span><strong>{escape(state.chat_title)}</strong></div>')
    for turn in state.history:
        render_user(turn["message"], turn["reply"]["request_id"])
        show_reply(turn["reply"])
    if state.history and not state.pending:
        last_reply = state.history[-1]["reply"]
        if last_reply.get("schedule"):
            schedule_actions(last_reply)
        else:
            result_actions(last_reply)
            shopping_actions(last_reply)

    if state.pending and state.turn_error:
        render_user(state.pending["message"], state.pending["request_id"])
        st.warning(state.turn_error)
        with st.container(horizontal=True, gap="small"):
            if st.button("Retry message", icon=":material/refresh:"):
                state.turn_error = ""
                st.rerun()
            if st.button("Discard message", type="tertiary"):
                state.pending = None
                state.turn_error = ""
                st.rerun()
    if message := st.chat_input("Ask a follow-up or change your search…", max_chars=1500,
                                disabled=bool(state.pending), key="next-message"):
        queue(message)
    if state.pending and not state.turn_error:
        stream_turn(state.pending)


def render_saved():
    cars = api("GET", "/profile/saved")
    page_heading("Saved cars", f'{len(cars)} {"car" if len(cars) == 1 else "cars"} in your shortlist.')
    if not cars:
        with st.container(key="saved-empty"):
            st.subheader("Build your shortlist")
            st.caption("Use the bookmark on any listing to keep it here.")
            if st.button("Go to chat", icon=":material/chat_bubble_outline:"):
                navigate("chat")
    else:
        compare_button(cars, "compare-saved")
        gallery(cars, "saved")


def page_heading(title, description):
    st.html(f'<div class="page-heading"><h1>{title}</h1><p>{description}</p></div>')


def booking_card(booking):
    row = booking["listing"]
    label = car_name(row) if row else f'Listing #{booking["listing_id"]}'
    slot = datetime.fromisoformat(booking["slot"]).astimezone(DUBAI)
    status = "Cancelled" if booking.get("status") == "cancelled" else "Confirmed" if booking["upcoming"] else "Past viewing"
    status_class = "" if booking["upcoming"] else " past"
    media = vehicle_media(row, badge=False) if row else ""
    st.html(f'<article class="booking-card">{media}<div class="booking-info">'
            f'<span class="booking-status{status_class}">{status}</span><h3>{escape(label)}</h3>'
            f'<div class="booking-meta"><strong>{slot:%a, %d %b %Y} · {slot:%H:%M}</strong> Dubai time'
            f'<br>Reference {escape(booking["id"])}</div></div></article>')
    if booking["upcoming"]:
        with st.container(horizontal=True, gap="small"):
            if row and st.button("Reschedule", key=f"move-{booking['id']}"):
                state.update(view=row, booking=None, view_day=slot.date().isoformat(), view_slot=booking["slot"],
                             moving_booking=booking)
                st.rerun()
            if st.button("Cancel viewing", key=f"cancel-{booking['id']}"):
                state.cancelling_booking = booking
                st.rerun()


def close_cancellation():
    state.cancelling_booking = None


@st.dialog("Cancel viewing?", on_dismiss=close_cancellation)
def cancel_panel():
    booking = state.cancelling_booking
    slot = datetime.fromisoformat(booking["slot"])
    st.write(f"Cancel your demo viewing on {slot:%a, %d %b at %H:%M} Dubai time?")
    if st.button("Confirm cancellation", type="primary"):
        try:
            api("POST", f"/bookings/{booking['id']}/cancel", json={"expected_slot": booking["slot"]})
        except (httpx.HTTPError, ValueError) as error:
            st.warning(str(error) if isinstance(error, ValueError) else "Cancellation was interrupted. Retry to check the booking.")
        else:
            close_cancellation()
            state.flash = "Viewing cancelled."
            st.rerun()
    if st.button("Keep viewing"):
        close_cancellation()
        st.rerun()


def render_bookings():
    page_heading("Bookings", "See your demo viewings or book a time with a managed car.")
    bookings = api("GET", "/bookings", params={"include_cancelled": True})
    sections = {
        "Upcoming viewings": [item for item in bookings if item["upcoming"]],
        "Past viewings": [item for item in bookings if not item["upcoming"] and item.get("status") != "cancelled"],
        "Cancelled viewings": [item for item in bookings if item.get("status") == "cancelled"],
    }
    for section, section_bookings in sections.items():
        if section == "Upcoming viewings" or section_bookings:
            st.subheader(section)
            if not section_bookings:
                st.html('<div class="booking-empty">No upcoming viewings. Choose a car below to book a time.</div>')
            for booking in sorted(section_bookings, key=lambda item: item["slot"], reverse=section != "Upcoming viewings"):
                booking_card(booking)
    st.subheader("Available for a viewing")
    gallery(api("GET", "/viewings/inventory"), "bookable")


def update_account(values):
    changes = {key: value for key, value in values.items() if value != state.profile.get(key, "" if isinstance(value, str) else None)}
    if changes:
        state.profile = api("PUT", "/profile/preferences", json=changes)
    state.flash = "Buying preferences saved."


def switch_profile():
    new_chat(switch_buyer=True)


def profile_key():
    return sha256(state.profile_token.encode()).hexdigest()[:12]


def render_account():
    page_heading("Buyer profile", "See and edit what the assistant remembers across chats in this browser.")
    profile = state.profile
    with st.container(key="buyer-profile"):
        with st.form(f"account-{profile_key()}"):
            name = st.text_input("Display name", value=profile.get("display_name", ""), max_chars=60)
            left, right = st.columns(2)
            low = left.number_input("Minimum budget (AED)", value=profile.get("budget_min"),
                                    min_value=0, max_value=1_000_000_000, step=1000)
            high = right.number_input("Maximum budget (AED)", value=profile.get("budget_max"),
                                      min_value=0, max_value=1_000_000_000, step=1000)
            needs = st.text_area("What do you need from the car?", value=profile.get("needs", ""), max_chars=250)
            if st.form_submit_button("Save preferences", type="primary"):
                act(update_account, {"display_name": name.strip(), "budget_min": low, "budget_max": high, "needs": needs.strip()})
    if profile.get("needs") or any(profile.get(key) is not None for key in ("budget_min", "budget_max")):
        if st.button("Search with my preferences", icon=":material/search:"):
            queue("Use my preferences")
    if profile.get("inquiries"):
        st.caption(plain(f'Last search · {profile["inquiries"][-1]}'))
    st.caption("Opening the app in a different browser starts a separate profile.")
    with st.expander("Switch buyer"):
        st.write("Start a fresh profile on this browser. This replaces the browser’s access to the current buyer’s chats, saved cars and bookings.")
        if st.button("Start a separate buyer profile"):
            act(switch_profile)
    if state.history:
        provider = state.history[-1]["reply"].get("provider")
        route = {"gemini": "Google Gemini", "claude": "Anthropic Claude", "openrouter": "OpenRouter · Claude Haiku 5.5",
                 "openrouter-fallback": "OpenRouter · fallback model", "catalog": "Built-in action",
                 "local": "Local rules"}.get(provider)
        if route:
            st.caption(f"Latest reply in this conversation · {route}")

browser = browser_session(
    data={"backend": API, "token": state.profile_token}, default={"token": None, "compact": False},
    on_compact_change=lambda: None, on_token_change=lambda: None, key="browser-session",
)
mobile = bool(browser.compact)
if state.get("mobile") != mobile:
    state.update(mobile=mobile, compact=mobile)
if not state.session_id:
    if browser.token is None:
        st.stop()
    try:
        if browser.token:
            try:
                restore_profile(browser.token)
            except ApiError as error:
                if error.status not in {404, 422}:
                    raise
                new_chat()
        else:
            new_chat()
        st.rerun()
    except (httpx.HTTPError, ValueError):
        st.error("The assistant API is unavailable. Start FastAPI and reload this page.")
        st.stop()

try:
    state.profile = api("GET", "/profile")
except (httpx.HTTPError, ValueError):
    st.warning("Account information is temporarily unavailable.")
render_sidebar()
if state.get("search_open"):
    search_chats()
if state.flash:
    st.toast(state.flash)
    state.flash = ""
try:
    {"chat": render_chat, "saved": render_saved, "bookings": render_bookings, "account": render_account}[state.page]()
    if state.view:
        booking_panel()
    elif state.get("cancelling_booking") and state.page == "bookings":
        cancel_panel()
    elif state.detail:
        detail_panel()
    elif state.compare_rows:
        compare_panel()
except (httpx.HTTPError, ValueError):
    st.error("This page couldn’t be loaded. Check that FastAPI is running and try again.")
