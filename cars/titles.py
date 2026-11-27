import re

from cars.inventory import public_text
from cars.scheduling import CLOCK, DATE, PERIOD
from cars.search import FEATURE_LABELS


TITLE_VERSION = 3
UNTITLED_CHAT = "Starting a used-car search"
NUMBER = re.compile(r"\d+(?:,\d{3})*(?:\.\d+)?(?:k\b)?", re.I)
COUNT = re.compile(r"\b(\d{1,2}|two|three|four|five|six)\s+(?:\w+\s+){0,2}(?:cars|vehicles|listings|suvs|sedans)\b", re.I)
SMALL_TALK = re.compile(r"(?:hi|hello|hey|thanks|thank you|good (?:morning|afternoon|evening))[ !?.]*", re.I)
FILLER = re.compile(r"^(?:please[ ,]+|(?:can|could|would) you\s+|i(?:'d| would) like (?:you )?to\s+)+", re.I)


def tidy_title(value):
    text = " ".join((value or "").split())
    if len(text) <= 70:
        return text
    return (text[:70].rsplit(" ", 1)[0] or text[:69]) + "…"


def numbers(text):
    return {float(part.rstrip("kK").replace(",", "")) * (1000 if part.lower().endswith("k") else 1)
            for part in NUMBER.findall(text)}


def make_name(make):
    return make.upper() if make in {"bmw", "gmc", "mg", "byd"} else make.title()


def car_name(row):
    return f'{make_name(row["make"])} {row["model"].title()}'


def budget_phrase(filters):
    def amount(value):
        return f"AED {value // 1000:,}k" if value >= 1000 and value % 1000 == 0 else f"AED {value:,}"

    low, high = filters.get("min_price"), filters.get("max_price")
    if low is not None and high is not None:
        return f"from {amount(low)} to {amount(high)}"
    if high is not None:
        return f"{'under' if filters.get('max_price_exclusive') else 'up to'} {amount(high)}"
    return f"from {amount(low)}" if low is not None else ""


def search_title(message, filters):
    makes = filters.get("makes") or ([filters["make"]] if filters.get("make") else [])
    make = " or ".join(map(make_name, makes[:2])) if len(makes) <= 2 else "multiple makes"
    model = (filters.get("model") or "").title()
    body = {"suv": "SUVs", "sedan": "sedans", "hatchback": "hatchbacks", "convertible": "convertibles"}.get(filters.get("body_style"), "")
    sort = filters.get("sort")
    qualifier = "family" if re.search(r"\bfamily\b", message, re.I) else ""
    if filters.get("max_mileage") is not None or sort == "mileage":
        qualifier = "low-mileage"
    color = re.search(r"\b(?:white|black|silver|blue|grey|gray)\s+(?:SUVs?|cars?|sedans?|hatchbacks?|convertibles?)\b", message, re.I)
    color = color[0].split()[0].lower() if color else ""
    count = COUNT.search(message)
    count = count[1].lower() if count else ""
    noun = body or ("" if model else "cars" if make or body or color or qualifier else "used cars")
    sort_label = "cheapest" if sort == "price" else "newest" if sort == "newest" else "oldest" if sort == "oldest" else ""
    subject = " ".join(filter(None, (count, sort_label, color, make, model, qualifier, noun)))
    budget = budget_phrase(filters)
    feature = next((label for key, label in FEATURE_LABELS.items() if key in filters.get("required_features", [])
                    or label.lower() in message.lower()), "")
    year, max_year = filters.get("min_year"), filters.get("max_year")
    if year and max_year:
        year_range = str(year) if year == max_year else f"{year}–{max_year}"
    else:
        year_range = f"{year} or newer" if year else f"through {max_year}" if max_year else ""
    parts = [subject, budget, year_range, f"with {feature}" if feature else ""]
    title = " ".join(filter(None, parts))
    return title[:1].upper() + title[1:]


def opening_title(message, reply, lookup, generated=None):
    """Title the opening intent. Return None for a greeting or acknowledgement."""
    cleaned = FILLER.sub("", public_text(message.strip())).strip(" ?!.,")
    if not cleaned or SMALL_TALK.fullmatch(cleaned):
        return None
    mode, rows = reply.get("mode"), reply.get("listings") or []
    schedule = reply.get("schedule") or {}
    reference = re.search(r"\(#(\d+)\)", reply.get("text", ""))
    filters = reply.get("filters") or {}
    original_numbers = numbers(cleaned)
    budgets = {filters[key] for key in ("min_price", "max_price") if filters.get(key) in original_numbers}
    label = (generated or "").strip().strip('"').rstrip(".?!")
    simple = not re.search(r"[\n<>\[\]`]|https?://|\b(?:confirmed|booked|cancelled)\b", label, re.I)
    count = COUNT.search(cleaned)
    count_preserved = not count or (count[1].isdigit() and int(count[1]) in numbers(label)) or bool(
        re.search(rf"\b{re.escape(count[1])}\b", label, re.I))
    if (simple and count_preserved and 2 <= len(label.split()) <= 13 and len(label) <= 70 and budgets <= numbers(label) <= original_numbers
            and label.casefold() not in {"car shopping", "car search", "used cars", "used car search"}):
        return label
    if schedule or reply.get("viewing_id"):
        listing_id = (schedule.get("booking") or {}).get("listing_id") or schedule.get("listing_id") or reply.get("viewing_id")
        car = lookup(listing_id) if listing_id else None
        subject = car_name(car) if car else f"listing #{listing_id}" if listing_id else "car"
        if schedule.get("status") == "list":
            return "Upcoming car viewings"
        day, start = DATE.search(cleaned), CLOCK.search(cleaned)
        period = PERIOD.search(cleaned) if not start else None
        suffix = (f" {day[0]}" if day else "") + (f" at {start[0]}" if start else f" {period[0]}" if period else "")
        action = "Rescheduling" if re.search(r"\b(?:move|reschedule)\b", cleaned, re.I) else "Cancelling" if re.search(r"\bcancel\b", cleaned, re.I) else "Booking" if re.search(r"\b(?:book|reserve|schedule)\b", cleaned, re.I) else "Availability for"
        return f"{action} a {subject} viewing{suffix}"
    if mode in {"compare", "evidence"} and len(rows) > 1:
        if filters:
            title = search_title(cleaned, filters)
            return f"Comparing {title[:1].lower() + title[1:]}"
        names = list(dict.fromkeys(car_name(row) for row in rows))
        purpose = next((text for needle, text in (("park", " for parking"), ("mileage", " by mileage"),
                       ("feature", " by features")) if needle in cleaned.lower()), "")
        return "Comparing " + (" and ".join(names) if len(names) < 3 else f"{', '.join(names[:2])} and {len(names) - 2} more") + purpose
    if mode == "results":
        return search_title(cleaned, filters)
    if mode == "shortlist":
        return "Saved cars shortlist"
    if reference and (row := lookup(int(reference[1]))):
        field = next((name for name in ("warranty", "mileage", "price") if name in cleaned.lower()), "listing details")
        return f"{car_name(row)} {field}"
    if re.search(r"\b(?:my budget|my preferences|last search|what did i save)\b", cleaned, re.I):
        return "Saved buying preferences"
    if re.search(r"\b(?:choose|recommend|help me (?:find|buy))\b", cleaned, re.I):
        return "Used-car buying advice"
    return cleaned[:1].upper() + cleaned[1:]
