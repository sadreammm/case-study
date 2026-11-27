"""Parse buyer-supplied Dubai dates and times and resolve the scheduling operation."""

import re
from dataclasses import dataclass
from datetime import date, time, timedelta

MONTHS = "january february march april may june july august september october november december".split()
MONTH_NUMBERS = {name: i for i, month in enumerate(MONTHS, 1) for name in (month, month[:3])}
WEEKDAYS = "monday tuesday wednesday thursday friday saturday sunday".split()
WEEKDAY_NUMBERS = {name: i for i, day in enumerate(WEEKDAYS) for name in (day, day[:3])}


def options(values):
    return "|".join(sorted(values, key=len, reverse=True))


MONTH = rf"(?:{options(MONTH_NUMBERS)})"
DAY = r"\d{1,2}(?:st|nd|rd|th)?"
DATE = re.compile(
    rf"\b(?:\d{{4}}-\d{{2}}-\d{{2}}|\d{{1,2}}/\d{{1,2}}/\d{{4}}|{DAY}(?:\s+of)?\s+{MONTH}(?:,?\s+\d{{4}})?|"
    rf"{MONTH}\s+{DAY}(?:,?\s+\d{{4}})?|day after tomorrow|tomorrow|today|"
    rf"(?:next\s+|this\s+)?(?:{options(WEEKDAY_NUMBERS)}))\b", re.I,
)
ZONE = re.compile(r"\b(?:utc|gmt|bst|cet|est|edt|pst|pdt|ist|cet|cest|eet)\b(?:\s*[+-]\s*\d+)?|\b(?:london|india|new york|pacific)\s+time\b", re.I)
CLOCK = re.compile(
    r"(?<![\w/#])(?:(?:[01]?\d|2[0-3])(?::\d{2})?\s*[ap]\.?m\.?|\d{1,2}:\d{2}|noon|midnight)(?!\w)", re.I,
)
HOURS = "one two three four five six seven eight nine ten eleven twelve".split()
SPOKEN_CLOCK = re.compile(
    r"\b(?:(half past|quarter past|quarter to)\s+)?(" + "|".join(HOURS) + r"|\d{1,2})"
    r"\s+(?:in the )?(morning|afternoon|evening|at night)\b", re.I,
)
PERIOD = re.compile(r"\b(morning|afternoon|evening|after lunch|before lunch)\b", re.I)
BOOK = re.compile(r"\b(?:book|reserve|schedule|arrange|set up|lock in)\b", re.I)
MOVE = re.compile(r"\b(?:reschedul\w*|rebook|move|push|change|shift)\b", re.I)
CANCEL = re.compile(r"\b(?:cancel|call off)\b", re.I)
SCHEDULE_CONTEXT = re.compile(r"\b(?:booking|appointment|viewing|test[ -]drive|reservation|reference|ref)\b", re.I)
LOOKUP = re.compile(r"\b(?:my (?:(?:upcoming|past|previous|cancelled|canceled) )?(?:bookings|viewings|appointments)|am i booked|(?:when is|where is|do i have) my (?:booking|viewing|appointment)|did (?:the|my) booking go through|booking status|status of (?:my )?booking)\b", re.I)
AVAILABILITY = re.compile(r"\b(?:available|availability|open(?:ings)?|free|slots?|earliest|any times?|could i (?:view|see)|can i (?:view|see))\b", re.I)
NEGATED = re.compile(r"\b(?:don['’]t|do not|not yet|hold off|no need to|without booking|no booking|just check|only check)\b", re.I)
REFERENCE = re.compile(r"\b[0-9a-f]{12}\b", re.I)
YES = re.compile(r"(?:yes(?:,? please)?|confirm(?: it)?|(?:go ahead|that works)(?:,? please)?|book it|do it)[.! ]*", re.I)
NO = re.compile(r"(?:no(?:,? thanks)?|never ?mind|forget it|cancel (?:that|the request))[.! ]*", re.I)
ACTION_HEAD = r"^(?:please\s+)?(?:(?:can|could|would)\s+(?:i|we|you)\s+(?:please\s+)?|i(?:'d| would) like (?:you )?to\s+|i (?:want|need) to\s+)?"
APPROVED_CONDITION = re.compile(r"^(?:(?:it|the (?:slot|time|car))\s+(?:is\s+|is\s+still\s+)|it['’]s\s+(?:still\s+)?|still\s+)?(?:available|free|open)\b", re.I)


@dataclass(frozen=True)
class Timing:
    day: date | None = None
    at: time | None = None
    window: tuple[time, time] | None = None
    error: str | None = None


def calendar_day(value, today):
    text = value.casefold().strip().replace(",", "")
    if text == "today":
        return today
    if text.endswith("tomorrow"):
        return today + timedelta(days=2 if text.startswith("day after") else 1)
    if text[-3:] in WEEKDAY_NUMBERS or text.split()[-1] in WEEKDAY_NUMBERS:
        weekday = WEEKDAY_NUMBERS.get(text.split()[-1], WEEKDAY_NUMBERS.get(text[-3:]))
        delta = (weekday - today.weekday()) % 7
        if text.startswith("next ") and delta == 0:
            delta = 7
        return today + timedelta(days=delta)
    if text[:4].isdigit() and "-" in text:
        return date.fromisoformat(text)
    if "/" in text:
        first, second, year = map(int, text.split("/"))
        if first <= 12 and second <= 12 and first != second:
            raise ValueError("ambiguous numeric date")
        return date(year, second if first > 12 else first, first if first > 12 else second)
    parts = text.split()
    month = next(MONTH_NUMBERS[part] for part in parts if part in MONTH_NUMBERS)
    numbers = [int(re.match(r"\d+", part)[0]) for part in parts if re.match(r"\d+", part)]
    day = date(numbers[1] if len(numbers) == 2 else today.year, month, numbers[0])
    # Resolve unqualified December/January dates across the year boundary within the demo horizon.
    if len(numbers) == 1 and day < today and today.month == 12 and month == 1:
        candidate = day.replace(year=today.year + 1)
        if (candidate - today).days <= 30:
            day = candidate
    return day


def clock_time(value, meridiem=None):
    text = re.sub(r"[.\s]", "", value.casefold())
    if text in {"noon", "midnight"}:
        return time(12 if text == "noon" else 0)
    tagged = text[-2:] in {"am", "pm"}
    suffix = text[-2:] if tagged else meridiem
    fields = (text[:-2] if tagged else text).split(":")
    hour, minute = int(fields[0]), int(fields[1]) if len(fields) == 2 else 0
    if suffix:
        if not 1 <= hour <= 12:
            raise ValueError
        hour = hour % 12 + (12 if suffix == "pm" else 0)
    elif len(fields) == 1 and hour <= 12:
        raise ValueError
    return time(hour, minute)


def timing(message, today, *, date_text=None, time_text=None):
    text = message.casefold().strip()
    text = re.sub(r"\b(?:utc|gmt)\s*\+\s*0?4(?::00)?\b|(?<=\d)\+04:?00\b", "", text)
    if ZONE.search(text) or re.search(r"\b\d{1,2}:\d{2}\s*(?:z\b|[+-]\d{2}:?\d{2})", text):
        return Timing(error="Please give the time in Dubai time (UTC+4) so I use the intended slot.")
    text = re.sub(r"(\d{4}-\d{2}-\d{2})t(?=\d{2}:\d{2})", r"\1 ", text)
    if re.search(rf"\b{DAY}\s+(?:or|and)\s+{DAY}\s+{MONTH}\b", text):
        return Timing(error="Which one of those dates should I use?")
    matches = list(DATE.finditer(text))
    day = None
    if matches:
        try:
            days = {calendar_day(match[0], today) for match in matches}
        except (ValueError, OverflowError):
            return Timing(error="I couldn’t read that date. Please use a date like 27 November or 2026-11-27.")
        if len(days) != 1:
            return Timing(error="Which one of those dates should I use?")
        day = days.pop()
        text = DATE.sub(" ", text)
    elif date_text and date_text.casefold() in text:
        # The model can isolate an explicit date span from a longer utterance.
        date_match = DATE.fullmatch(date_text)
        if date_match:
            try:
                day = calendar_day(date_text, today)
            except (ValueError, OverflowError):
                return Timing(error="Please give a valid date, such as 27 November.")
    if re.search(r"\b(?:at\s+)?\d{1,2}\s+(?:or|and)\s+\d{1,2}\s*[ap]m\b", text):
        return Timing(day, error="Which single start time should I use?")
    if spoken := SPOKEN_CLOCK.search(text):
        qualifier, hour, part = spoken.groups()
        numeric = HOURS.index(hour) + 1 if hour in HOURS else int(hour)
        if not 1 <= numeric <= 12:
            return Timing(day, error="Please give a valid start time in Dubai time.")
        base = numeric % 12 + (12 if part != "morning" else 0)
        adjust = {"half past": 30, "quarter past": 15, "quarter to": -15}.get(qualifier, 0)
        minutes = (base * 60 + adjust) % 1440
        if CLOCK.search(text[:spoken.start()] + text[spoken.end():]):
            return Timing(day, error="Which single start time should I use?")
        return Timing(day, time(*divmod(minutes, 60)))
    clocks = [match[0] for match in CLOCK.finditer(text)]
    if len(clocks) > 1:
        if len(clocks) == 2 and re.search(r"\b(?:between|from)\b", text) and not re.search(r"\bor\b", text):
            try:
                window = tuple(clock_time(value) for value in clocks)
                if window[0] < window[1]:
                    return Timing(day, window=window)
            except ValueError:
                pass
        return Timing(day, error="Which single start time should I use?")
    explicit = clocks[0] if clocks else None
    if not explicit and time_text and time_text.casefold() in text and CLOCK.fullmatch(time_text):
        explicit = time_text
    if explicit:
        try:
            at = clock_time(explicit)
            if re.search(r"\b(?:around|about|approximately)\b", text):
                base = at.hour * 60 + at.minute
                return Timing(day, window=(time(*divmod(max(0, base - 30), 60)), time(*divmod(min(1439, base + 31), 60))))
            return Timing(day, at)
        except ValueError:
            return Timing(day, error="Please give a valid start time, such as 09:00 or 9am Dubai time.")
    bare_clock = re.search(r"\b(?:at|around|about)\s+(\d{1,2})\b", text) or re.fullmatch(r"\s*(\d{1,2})\s*[.!?]?\s*", text)
    if bare_clock:
        hour = int(bare_clock[1])
        if 13 <= hour < 24 or re.fullmatch(r"0\d", bare_clock[1]):
            return Timing(day, time(hour))
        return Timing(day, error="Do you mean AM or PM? Please give the start time in Dubai time.")
    if period := PERIOD.search(text):
        first, end = {"morning": (8, 12), "before lunch": (8, 12), "afternoon": (12, 17),
                      "after lunch": (13, 17), "evening": (17, 20)}[period[1]]
        return Timing(day, window=(time(first), time(end)))
    return Timing(day)


def command(message, draft, focus=None):
    text = message.casefold().strip().replace("’", "'")
    anchor = bool(draft or focus or SCHEDULE_CONTEXT.search(text) or REFERENCE.search(text))
    if NO.fullmatch(text) and draft:
        return "abandon"
    if NEGATED.search(text) and (anchor or BOOK.search(text)):
        return "availability" if AVAILABILITY.search(text) or "check" in text else "abandon"
    if CANCEL.search(text) and re.search(r"\b(?:and|then)\s+(?:please\s+)?(?:book|reserve|reschedule|move)\b", text):
        return "multiple"
    if LOOKUP.search(text) and not re.match(ACTION_HEAD + r"(?:cancel|reschedule|move|change)\b", text):
        return "list"
    if CANCEL.search(text) and anchor:
        return "cancel" if re.match(ACTION_HEAD + r"(?:cancel|call off)\b", text) else "list"
    moving_appointment = SCHEDULE_CONTEXT.search(text) or REFERENCE.search(text) or (
        re.search(r"\b(?:it|this|that)\b", text) and (DATE.search(text) or CLOCK.search(text))
    )
    if MOVE.search(text) and anchor and moving_appointment:
        return "reschedule" if re.match(ACTION_HEAD + r"(?:reschedule|rebook|move|push|change|shift)\b", text) else "list"
    if YES.fullmatch(text) and draft:
        return "confirm"
    if re.match(ACTION_HEAD + r"(?:book|reserve|schedule|arrange|set up|lock in)\b", text):
        return "reschedule" if draft and draft["action"] == "reschedule" and "it" in text else "book"
    if AVAILABILITY.search(text) and (anchor or DATE.search(text) or "#" in text):
        return "availability"
    if draft and re.fullmatch(r"(?:#\d{1,8}|the (?:first|second|third)(?: one)?|(?:option|slot)\s+[1-4])[.!? ]*", text):
        return "continue"
    if draft and REFERENCE.fullmatch(text.rstrip(".!?")):
        return "continue"
    if draft and draft["action"] != "cancel" and is_timing_followup(text):
        return "continue"


def is_timing_followup(text):
    if re.fullmatch(r"(?:at\s+)?\d{1,2}[.!? ]*", text):
        return True
    has_timing = any(pattern.search(text) for pattern in (DATE, CLOCK, SPOKEN_CLOCK, PERIOD))
    if not has_timing:
        return False
    remainder = text
    for pattern in (DATE, SPOKEN_CLOCK, CLOCK, PERIOD, ZONE):
        remainder = pattern.sub(" ", remainder)
    remainder = re.sub(r"\b(?:on|at|for|and|or|please|yes|okay|ok|instead|actually|rather|make|it|works?|me|fine|dubai|time|between|from|to|around|about|same|day|would|work|how|what|let's|do)\b", " ", remainder)
    remainder = re.sub(r"\bat\s+\d{1,2}\b|\b\d{1,2}\b", " ", remainder)
    return not re.search(r"[a-z\d]", remainder)


def conditional_request(text):
    if match := re.search(r"\b(if|provided that|as long as|unless)\s+(.+)", text, re.I):
        if match[1].casefold() == "unless" or not (approved := APPROVED_CONDITION.match(match[2])):
            return True
        remainder = match[2][approved.end():].strip(" ,.;!?")
        return bool(remainder and not is_timing_followup(remainder.casefold()))
    return False
