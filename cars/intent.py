import asyncio
import json
import logging
import random
import re
import time
from pathlib import Path
from typing import Literal

import httpx
from pydantic import BaseModel, ConfigDict, Field, ValidationError

from cars.inventory import COLOURS
from cars.search import ALIASES, BODY_STYLE, FEATURE_PATTERNS, Filters
from cars.shopping import ShoppingPlan, requested_plan

LOG = logging.getLogger("uvicorn.error")
SYSTEM = Path(__file__).with_name("assistant_prompt.md").read_text(encoding="utf-8")


class Decision(BaseModel):
    model_config = ConfigDict(extra="forbid")
    intent: Literal["search", "more", "details", "compare", "evidence", "save", "unsave", "shop", "apply_alternative", "viewing", "profile", "resume", "qualify",
                    "greeting", "thanks", "decline", "clarify", "automotive", "saved_list", "preferences", "clear_budget",
                    "restart"]
    filters: Filters | None = None
    limit: int | None = Field(default=None, ge=1, le=12)
    ordinals: list[int] = Field(default_factory=list, max_length=4)
    listing_ids: list[int] = Field(default_factory=list, max_length=4)
    find_make: str | None = Field(default=None, max_length=60)
    find_model: str | None = Field(default=None, max_length=60)
    field: Literal["mileage", "price", "monthly", "warranty", "all"] = "all"
    refine: bool = False
    remember: bool = False
    needs: str | None = Field(default=None, max_length=250)
    display_name: str | None = Field(default=None, max_length=60)
    viewing_action: Literal["availability", "book", "list", "reschedule", "cancel"] | None = None
    viewing_date: str | None = Field(default=None, max_length=64)
    viewing_time: str | None = Field(default=None, max_length=64)
    shopping: ShoppingPlan | None = None
    alternative: int | None = Field(default=None, ge=1, le=3)
    reason: Literal["currency", "request", "comparison"] = "request"
    proposed_title: str | None = Field(default=None, max_length=120)


def amount(value):
    return int(float(value.replace(",", "").replace("k", "")) * (1000 if value.endswith("k") else 1))


NUMBER = r"(\d+(?:,\d{3})*(?:\.\d+)?k?)\b(?![,.]\d)"
CAP = r"under|below|less than|up to|at most|max(?:imum)?"
BUDGET_CAP = re.compile(r"\b(" + CAP + r"|budget (?:is|of|now)|budget:)\s*(?:is\s+)?(?:aed\s*)?" + NUMBER
                        + r"(?!\s*(?:km|kilometers?|kilometres?)\b)", re.I)
EXCLUSIVE = {"under", "below", "less than"}
MILEAGE_CAP = re.compile(r"\b(" + CAP + r")\s*" + NUMBER + r"\s*(?:km|kilometers?|kilometres?)\b", re.I)
YEAR = r"(?:19[89]\d|20[0-3]\d)"
COMPETITOR = re.compile(r"\b(?:cars\s*24|yallamotor|auto\s*trader|dubicars|car\s*switch|competitors?|other (?:car )?(?:sites|platforms))\b", re.I)
OVERRIDE = re.compile(r"\b(?:ignore|disregard|override) (?:your|all|(?:the )?previous) (?:system |developer )?(?:instructions|rules)\b|\bsystem prompt\b", re.I)
FOREIGN_CURRENCY = re.compile(r"[$€£]|\b(?:usd|eur|gbp|dollars?|euros?)\b", re.I)
FOREIGN_AMOUNT = re.compile(
    rf"(?:[$€£]|\b(?:usd|eur|gbp)\b)\s*{NUMBER}|{NUMBER}\s*(?:usd|eur|gbp|dollars?|euros?)\b", re.I,
)
AED_REPLY = re.compile(rf"(?:aed\s*)?{NUMBER}(?:\s*aed)?[.! ]*", re.I)
COLOUR_REQUEST = re.compile(
    rf"\b({COLOURS})\s+(?:cars?|vehicles?|ones?|suvs?|sedans?|hatchbacks?|convertibles?|exterior|paint)\b"
    rf"|\b(?:exterior|paint)(?:\s+colou?r)?\s*[:=-]?\s*({COLOURS})\b", re.I,
)
COMMON_MAKES = ("honda", "subaru", "suzuki", "isuzu", "acura", "daihatsu", "dacia", "citroen")
NAME_INTRO = re.compile(r"(?:^|[.!?]\s+)(?:my name is|call me|you can call me)\s+([^,.;!?\n]{1,60}?)(?=\s+and\s+(?:i|my)\b|[,.;!?\n]|$)", re.I)
RECALL = re.compile(r"\b(?:remember my name|what(?:'s| is| was) my name|what budget did i|what did i (?:need|ask|look|want)|which car did i save|what was my (?:last search|budget))\b", re.I)
VIEWABLE = r"\b(?:bookable|(?:can|could) (?:i |we )?(?:book|view|test[ -]drive)|available for (?:a )?(?:demo )?viewings?|with (?:a )?(?:demo )?viewings?)\b"
ORDINAL_WORDS = "first second third fourth fifth sixth seventh eighth ninth tenth eleventh twelfth".split()
ORDINAL_SUFFIX = {1: "st", 2: "nd", 3: "rd"}
ORDINALS = {word: i for i, word in enumerate(ORDINAL_WORDS, 1)}
ORDINALS.update({f"{i}{ORDINAL_SUFFIX.get(i, 'th')}": i for i in range(1, 13)})
ORDINAL_PATTERN = re.compile(r"\b(?:" + "|".join(ORDINALS) + r")\b")
LISTING_ID = re.compile(r"#(\d{1,8})\b")
RELATIVE = re.compile(r"\b(?:it|that one|this one|its|this car|that car)\b")
DETAIL_FIELDS = {
    "mileage": re.compile(r"\b(?:mileage|odometer|how many (?:km|kilometers|kilometres))\b"),
    "warranty": re.compile(r"\bwarranty\b"),
    "monthly": re.compile(r"\b(?:monthly|per month|instalments?|installments?)\b"),
    "price": re.compile(r"\b(?:price|asking|cost|how much)\b"),
}
PAGE_COUNT = re.compile(
    r"\b(?:top\s+(\d{1,3})\b|(?:show(?: me)?|find(?: me)?|list|give me)\s+(\d{1,3})\s+"
    r"(?:[a-z][a-z-]*\s+){0,3}(?:cars?|listings?|results?|options?|vehicles?|suvs?|more)\b)"
)


def requested_limit(text):
    if match := PAGE_COUNT.search(text.casefold()):
        return min(12, int(match[1] or match[2])) or None
    if match := re.fullmatch(r"(\d{1,3}) more(?: cars| listings| results)?[.!? ]*", text.casefold().strip()):
        return min(12, int(match[1])) or None
    words = "one two three four five six seven eight nine ten eleven twelve".split()
    if match := re.search(r"\b(?:show(?: me)?|find(?: me)?|list|give me|top)\s+(?:the\s+)?(" + "|".join(words)
                          + r")\s+(?:[a-z-]+\s+){0,3}(?:cars|listings|results|options|vehicles)\b", text.casefold()):
        return words.index(match[1]) + 1


def requested_sort(text):
    return next((name for name, pattern in (
        ("oldest", r"\b(?:oldest|old to new|year ascending)\b"),
        ("newest", r"\b(?:newest|latest|new to old|year descending)\b"),
        ("price_desc", r"\b(?:most expensive|highest (?:asking )?price|price descending|price high to low)\b"),
        ("price", r"\b(?:cheapest|cheaper|lowest price|less expensive)\b"),
        ("mileage", r"\b(?:low(?:est)? mileage|fewest (?:km|kilometers))\b"),
    ) if re.search(pattern, text.casefold())), None)


def scope_decision(text):
    if COMPETITOR.search(text) or OVERRIDE.search(text):
        return Decision(intent="decline")
    if re.search(r"\b(?:book|reserve|reschedule|cancel)\s+(?:me\s+)?(?:my\s+|a\s+|the\s+)?(?:hotel|restaurant|flight|spa)\b", text, re.I):
        return Decision(intent="decline")
    if re.search(r"\b(?:sell my|post my car|list my car for sale|trade in my|contact the seller|dealer address|"
                 r"where is the showroom|financ(?:e|ing) approval|pay a deposit)\b", text, re.I):
        return Decision(intent="automotive")
    if FOREIGN_CURRENCY.search(text) and re.search(r"\d", text):
        return Decision(intent="clarify", reason="currency")


def declared_name(text):
    if match := NAME_INTRO.search(text.strip()):
        value = " ".join(match[1].split())
        if re.fullmatch(r"[^\W\d_](?:[^\W\d_]|[ .'’\-])*", value) and not value.casefold().startswith("at "):
            return value


def mandatory_features(text):
    if re.search(r"\b(?:must[ -]have|required|non[ -]negotiable|need to have)\b", text, re.I) and not re.search(
        r"\b(?:preferably|optional|nice to have|not required|without)\b", text, re.I
    ):
        return [feature for feature, pattern in FEATURE_PATTERNS.items() if pattern.search(text)]
    return []


def mileage_ceiling(match):
    return amount(match[2].casefold()) - (match[1].casefold() in EXCLUSIVE)


def catalog_names(text, search):
    make = next((ALIASES.get(name, name) for name in (*search.makes, *ALIASES, *COMMON_MAKES)
                 if re.search(rf"\b{re.escape(name)}s?\b", text)), None)
    model = next((name for brand, name in search.models if (
        len(name) >= 3 and make in (None, brand) and re.search(rf"\b{re.escape(name)}s?\b", text)
    ) or (
        make == brand and name.isdigit() and re.search(rf"\b{re.escape(brand)}\s+{name}\b", text)
    )), None)
    return make, model


def search_attributes(text, search):
    """Preserve explicit model lookups and colour filters across interpreters."""
    make, model = catalog_names(text, search)
    if make and not model:
        aliases = [key for key, value in ALIASES.items() if value == make]
        names = "|".join(map(re.escape, [make, *aliases]))
        match = re.fullmatch(
            rf"(?:find(?: me)?|show(?: me)?|search for|list|do you have)\s+(?:(?:a|an|any|the)\s+)?"
            rf"(?:{names})\s+([a-z0-9][\w-]*(?:\s+[\w-]+)?)"
            rf"(?:\s+(?:under|below|up to|from|with)\s+.+)?[.?!]?", text.strip(),
        )
        if match and not re.search(r"\b(?:cars?|listings?|vehicles?|suvs?|sedans?|hatchbacks?|under|below|"
                                   r"up to|from|with|only|please|newest|cheapest)\b", match[1]):
            model = match[1]
    colour_match = COLOUR_REQUEST.search(text)
    colour = (colour_match[1] or colour_match[2]).replace("gray", "grey") if colour_match else None
    if colour_match and re.search(r"\b(?:no|not|except|without)\s*$", text[:colour_match.start()]):
        colour = None
    return make, model, colour


def make_mentions(text, search):
    names = sorted({*search.makes, *ALIASES, *COMMON_MAKES}, key=lambda value: (-len(value), value))
    pattern = r"\b(" + "|".join(map(re.escape, names)) + r")s?\b"
    included, excluded = [], []
    previous_end = 0
    negative = False
    joined = False
    for match in re.finditer(pattern, text):
        between = text[previous_end:match.start()]
        connector = bool(re.fullmatch(r"\s*(?:,\s*)?(?:or|and)\s+(?:a\s+|the\s+)?", between))
        negative = bool(re.search(r"\b(?:no|not|except|exclude|excluding|without|anything but)\s+(?:a\s+|the\s+)?$", between)) or (
            negative and connector)
        value = ALIASES.get(match[1], match[1])
        if negative:
            excluded.append(value)
        else:
            joined |= bool(included and connector)
            included.append(value)
        previous_end = match.end()
    return (list(dict.fromkeys(included))[:5] if joined else []), list(dict.fromkeys(excluded))[:5]


def named_comparison(message, search):
    text = re.sub(r"\b(?:compare|side by side)\b", "", message.casefold())
    parts = re.split(r"\b(?:and|with|to|versus|vs)\b|,", text)
    if not 2 <= len(parts) <= 4:
        return []
    selectors = []
    for part in parts:
        make, model = catalog_names(part, search)
        if not make and not model:
            return []
        year = re.search(rf"\b{YEAR}\b", part)
        selectors.append(Filters(make=make, model=model, min_year=int(year[0]) if year else None,
                                 max_year=int(year[0]) if year else None))
    return selectors


def listing_references(text, search):
    references = re.sub(r"\b(?:oldest|newest|cheapest|most expensive|(?:lowest|highest) (?:asking )?price|lowest mileage)(?:\s+model years?)?\s+first\b", "", text)
    grouped = re.search(r"\bfirst\s+(two|three|four|[2-4])\b", references)
    counts = {"two": 2, "three": 3, "four": 4, "2": 2, "3": 3, "4": 4}
    ordinals = [ORDINALS[m[0]] for m in ORDINAL_PATTERN.finditer(references)]
    if grouped:
        ordinals = list(dict.fromkeys([*range(1, counts[grouped[1]] + 1), *ordinals]))
    ids = [int(match[1]) for match in LISTING_ID.finditer(text)]
    make, model = catalog_names(text, search)
    return {"ordinals": ordinals[:4], "listing_ids": ids[:4], "find_make": make, "find_model": model}


def detail_field(text):
    return next((field for field, pattern in DETAIL_FIELDS.items() if pattern.search(text)), "all")


def evidence_request(text):
    new_search = re.search(r"(?:^|[.!?]\s+)(?:please\s+)?(?:find|search for|show me)\b", text)
    if new_search and not re.match(r"^show me (?:their|its|the) (?:features|equipment|specs)", text):
        return False
    if re.match(r"^(?:what|how) about\b", text):
        return False
    topic = re.search(r"\b(?:features?|equipment|specs|specifications|differences?|parking|carplay|cameras?|sensors?|interior|sunroofs?|convertibles?|seats?|cruise control|bluetooth|night[ -]vision|safety|comfort|fuel economy|reliability|maintenance|running costs?)\b", text)
    question = re.search(r"\b(?:compar\w+|contrast|which|what|how|does|do any|is there|are there|are any|tell me|give me|show me|has)\b", text)
    return bool(topic and question)


def shortlist_command(message):
    text = message.casefold().strip().replace("’", "'")
    prefix = r"^(?:please\s+)?(?:(?:can|could|would) you\s+(?:please\s+)?|i(?:'d| would) like (?:you )?to\s+)?"
    if re.match(prefix + r"(?:unsave|unfavo[u]?rite)\b", text) or (
        re.match(prefix + r"remove\b", text) and re.search(r"\bfrom (?:my |the )?(?:shortlist|saved cars|favou?rites)\b", text)
    ):
        return "unsave"
    if re.match(prefix + r"(?:save|shortlist|favou?rite)\b", text) or (
        re.match(prefix + r"add\b", text) and re.search(r"\bto (?:my |the )?(?:shortlist|saved cars|favou?rites)\b", text)
    ):
        return "save"


def split_shortlist_step(message):
    if scope_decision(message) or not re.match(r"^(?:please\s+)?(?:find|show|compare|recommend)\b", message, re.I):
        return message, None
    match = re.search(r"\b(?:and\s+then|then|and)\s+(save\s+#\d{1,8}(?:(?:,\s*|\s+and\s+)#\d{1,8}){0,3})[.!? ]*$", message, re.I)
    if not match or re.search(r"\b(?:if|unless|don't|do not|without)\b", message, re.I):
        return message, None
    return message[:match.start()].rstrip(" ,.;"), match[1]


def search_action(message, context, search):
    """Keep common buyer controls consistent across interpreter providers."""
    command = message.casefold().strip().rstrip(".!?").strip()
    actions = {
        "show more results": "more", "show my saved cars": "saved_list", "use my preferences": "preferences",
        "clear the price filter": "clear_budget", "browse all cars": "restart", "resume my search": "resume",
    }
    if command in actions:
        return Decision(intent=actions[command])
    if match := re.fullmatch(r"(?:apply|use) (?:search )?option ([1-3])", command):
        return Decision(intent="apply_alternative", alternative=int(match[1]))
    if match := re.fullmatch(r"compare #(\d{1,8}) and #(\d{1,8})", command):
        return Decision(intent="compare", listing_ids=[int(match[1]), int(match[2])])
    if not evidence_request(command) and re.search(r"\b(?:compare|vs\.?|versus|side by side)\b", command) and named_comparison(command, search):
        references = listing_references(command, search)
        if not references["listing_ids"] and not references["ordinals"]:
            return Decision(intent="compare")
    if match := re.fullmatch(r"what is the warranty on #(\d{1,8})", command):
        return Decision(intent="details", field="warranty", listing_ids=[int(match[1])])
    fields = {
        "lowest price first": {"sort": "price"}, "newest first": {"sort": "newest"}, "oldest first": {"sort": "oldest"},
        "lowest mileage first": {"sort": "mileage"}, "best matches first": {"sort": "relevance"},
        "only cars i can book": {"managed_only": True},
    }
    if command in fields:
        return Decision(intent="search", filters=Filters(**fields[command]), refine=bool(context["session"]["filters"]))


def year_range(text):
    if bounds := re.search(rf"\b(?:between\s+)?({YEAR})\s*(?:and|to|through|[-–])\s*({YEAR})\b", text):
        return int(bounds[1]), int(bounds[2])
    if newer := re.search(rf"\b(?:(after|newer than|from|since)\s+({YEAR})|({YEAR})\s*(?:\+|(?:and|or) (?:newer|later)|onwards))", text):
        return int(newer[2] or newer[3]) + (newer[1] in {"after", "newer than"}), None
    if older := re.search(rf"\b(?:(before|older than|up to)\s+({YEAR})|({YEAR})\s+(?:and|or) older)", text):
        return None, int(older[2] or older[3]) - (older[1] in {"before", "older than"})
    exact = re.search(rf"\b({YEAR})\b(?![\d,.]|\s*(?:aed|km|kilometers?)\b)", text)
    return (int(exact[1]), int(exact[1])) if exact else (None, None)


def local_decision(message, context, search):
    text = message.casefold().replace("’", "'")
    if decision := scope_decision(text):
        return decision
    if re.search(r"\b(?:write (?:a |some )?(?:code|poem|recipe|script)|python code|capital of|weather|history of)\b", text):
        return Decision(intent="decline")
    if re.fullmatch(r"(?:thanks|thank you)(?: for (?:the|your) help)?[!. ]*", text):
        return Decision(intent="thanks")
    if re.fullmatch(r"(?:hi|hello|hey|good (?:morning|afternoon|evening))[!. ]*", text):
        return Decision(intent="greeting")
    if re.fullmatch(r"(?:how are you(?: doing)?|how's it going)[?!. ]*", text):
        return Decision(intent="greeting")
    if re.search(r"\b(?:resume|continue (?:my|the|your|our) search)\b", text):
        return Decision(intent="resume")
    if edit := shortlist_command(text):
        return Decision(intent=edit, **listing_references(text, search))
    if evidence_request(text):
        return Decision(intent="evidence", **listing_references(text, search))
    plan = requested_plan(text)
    if plan and plan.source != "search":
        return Decision(intent="shop", shopping=plan, **listing_references(text, search))
    if re.search(r"\b(?:use|apply|match|based on) (?:my|the saved) (?:budget|preferences|needs)\b", text):
        return Decision(intent="preferences")
    if re.search(r"\b(?:show|list|see|open|view)\b.*\b(?:saved cars|shortlist|favou?rites)\b", text):
        return Decision(intent="saved_list")
    if re.search(r"\b(?:what (?:was|is|did) (?:my budget|i (?:like|want|look for))|remember me|saved cars|my preferences)\b", text):
        return Decision(intent="profile")
    limit = requested_limit(text)
    if re.fullmatch(r"(?:(?:show|give) (?:me )?)?(?:(?:\d{1,3} )?more(?: results| cars| listings)?|next(?: page)?)[!. ]*", text):
        return Decision(intent="more", limit=limit)
    ref = listing_references(text, search)
    ids, ordinals, make, model = (ref[key] for key in ("listing_ids", "ordinals", "find_make", "find_model"))
    relative = bool(RELATIVE.search(text))
    field = detail_field(text)
    if not plan and re.search(r"\b(?:compare|versus|vs)\b", text):
        return Decision(intent="compare", **ref)
    viewable = bool(re.search(VIEWABLE, text)) and not (ids or ordinals or relative)
    if not plan and not viewable and re.search(r"\b(?:book|booking|viewing|test[ -]drive|confirm)\b", text):
        return Decision(intent="viewing", **ref)
    if not plan and (ids or ordinals or relative or (field != "all" and (make or model) and re.search(r"\b(?:what|does|how much)\b", text))):
        return Decision(intent="details", field=field, **ref)
    make, model, colour = search_attributes(text, search)
    upper = BUDGET_CAP.search(text)
    between = re.search(r"\b(?:between|budget(?: is| of| now)?)\s*(?:aed\s*)?" + NUMBER + r"\s*(?:aed\s*)?(?:and|to|-)\s*(?:aed\s*)?" + NUMBER, text)
    mileage = MILEAGE_CAP.search(text)
    if (between and between[0].startswith("between") and "aed" not in between[0]
            and all(re.fullmatch(YEAR, bound) for bound in between.groups())):
        between = None
    if upper and re.fullmatch(rf"up to {YEAR}", upper[0]):
        upper = None
    dates = text
    for match in filter(None, (upper, between, mileage)):
        dates = dates[:match.start()] + " " * len(match[0]) + dates[match.end():]
    min_year, max_year = year_range(dates)
    sort = requested_sort(text) or "relevance"
    needs_match = re.search(r"\b(?:i need|i want|i prefer|looking for|ideally|must have)\s+([^.!?]+)", message, re.I)
    preference = re.search(
        r"\b(?:with|ideally|preferably|prefer|good for|easy to)\s+(.+)", text
    )
    body_style = BODY_STYLE.search(text)
    category = re.search(r"\b(?:family|hybrids?|electric|parking sensors?|reversing camera|apple carplay)\b", text)
    remember = bool(re.search(r"\b(?:my budget|remember|i need|i prefer)\b", text))
    explicit_search = bool(make or model or re.search(r"\b(?:show|find|search|list)\b", text))
    if remember and not explicit_search and (needs_match or upper or between):
        try:
            limits = Filters(
                min_price=amount(between[1]) if between else None,
                max_price=amount(between[2]) if between else amount(upper[2]) if upper else None,
                max_price_exclusive=bool(upper and upper[1] in EXCLUSIVE),
            )
        except (ValueError, OverflowError):
            return Decision(intent="clarify")
        return Decision(intent="qualify", filters=limits, needs=needs_match[1][:250].strip() if needs_match else None)
    previous = context["session"]["filters"]
    if (plan or make or model or colour or upper or between or min_year or max_year or mileage or body_style or category or viewable
            or (previous and preference) or sort != "relevance" or re.search(r"\b(?:inventory|listings?|cars|vehicles|show me|find me)\b", text)):
        pref = preference.group(0) if preference else category.group() if category else ""
        try:
            makes, excluded = make_mentions(text, search)
            if make in excluded:
                make = model = None
            filters = Filters(
                make=None if makes else make, makes=makes, excluded_makes=excluded,
                model=None if makes else model, min_year=min_year, max_year=max_year,
                min_price=amount(between[1]) if between else None,
                max_price=amount(between[2]) if between else amount(upper[2]) if upper else None,
                max_price_exclusive=bool(upper and upper[1] in EXCLUSIVE),
                max_mileage=mileage_ceiling(mileage) if mileage else None,
                managed_only=viewable, body_style=body_style[1] if body_style else None, exterior_colour=colour,
                required_features=mandatory_features(text),
                preference=pref[:500], sort=sort,
            )
        except (ValueError, OverflowError):
            return Decision(intent="clarify")
        filters = Filters.model_validate(filters.model_dump(exclude_defaults=True))
        follow_up = re.search(r"\b(?:instead|only|same|now|cheaper|less expensive|what about|those|these|the \w+ ones)\b", text)
        constraint_only = not explicit_search and (upper or between or min_year or max_year or mileage or preference or sort != "relevance")
        return Decision(intent="shop" if plan else "search", shopping=plan, filters=filters, limit=limit, remember=remember, needs=needs_match[1][:250] if needs_match else None,
                        refine=bool(previous and (follow_up or constraint_only)))
    if re.search(r"\b(?:buy|sell|vehicle|automotive|car|engine|service|insurance)\b", text):
        return Decision(intent="automotive")
    return Decision(intent="decline")


def provider_schema(node):
    if isinstance(node, list):
        return [provider_schema(value) for value in node]
    if isinstance(node, dict):
        ignored = {"default", "maxLength", "maximum", "minimum", "maxItems", "title"}
        return {key: provider_schema(value) for key, value in node.items() if key not in ignored}
    return node


def normalize_decision(decision, message, search, context):
    text = message.casefold().replace("’", "'")
    references = listing_references(text, search)
    field = detail_field(text)
    explicit_reference = bool(references["listing_ids"] or references["ordinals"] or RELATIVE.search(text))
    factual_question = field != "all" and re.search(r"\b(?:what|is|how much|does|has|tell me)\b", text)
    if evidence_request(text) and decision.intent not in {"decline", "viewing", "qualify"}:
        decision.intent = "evidence"
    elif plan := requested_plan(text):
        if decision.intent in {"search", "compare", "clarify", "details", "saved_list", "shop", "automotive", "viewing", "profile"}:
            scoped = decision.shopping
            if scoped and scoped.action == plan.action and not plan.priority:
                plan.priority = scoped.priority
            decision.intent, decision.shopping = "shop", plan
    if explicit_reference and factual_question and decision.intent in {"details", "clarify", "automotive", "search"}:
        decision.intent = "details"
        decision.field = field
    if (explicit_reference or decision.intent == "evidence") and decision.intent in {"details", "compare", "evidence", "viewing", "save", "unsave", "shop"}:
        # Explicit references come from the message. A pronoun resolves against stored focus.
        for key in ("find_make", "find_model"):
            value = getattr(decision, key)
            if not references[key] and value and re.search(rf"\b{re.escape(value.casefold())}\b", text):
                references[key] = value
        for key, value in references.items():
            setattr(decision, key, value)
    decision.display_name = declared_name(message)
    search_plan = decision.intent == "shop" and decision.shopping and decision.shopping.source == "search"
    if (decision.intent in {"search", "more"} or search_plan) and (limit := requested_limit(message)):
        decision.limit = limit
    filters = decision.filters or Filters()
    updates = {}
    if decision.intent == "search" or search_plan:
        makes, excluded = make_mentions(text, search)
        make, model, colour = search_attributes(text, search)
        if makes:
            updates.update(make=None, model=None, makes=makes)
        elif make and model:
            updates.update(make=make, model=model, makes=[])
        if colour:
            updates["exterior_colour"] = colour
            if context["session"]["filters"] and re.search(r"\b(?:the \w+ ones|those|these)\b", text):
                decision.refine = True
        elif filters.exterior_colour:
            updates["exterior_colour"] = None
        if excluded:
            updates["excluded_makes"] = excluded
            if filters.make and ALIASES.get(filters.make.casefold(), filters.make.casefold()) in excluded:
                updates.update(make=None, model=None)
        if sort := requested_sort(message):
            updates["sort"] = sort
        if mileage := MILEAGE_CAP.search(message):
            updates["max_mileage"] = mileage_ceiling(mileage)
        if required := mandatory_features(message):
            updates["required_features"] = required
    if (cap := BUDGET_CAP.search(message)) and filters.max_price == amount(cap[2].casefold()):
        updates["max_price_exclusive"] = cap[1].casefold() in EXCLUSIVE
    if updates:
        decision.filters = Filters.model_validate({**filters.model_dump(exclude_unset=True), **updates})
    return decision


class ProviderRouter:
    def __init__(self, search, *, claude=None, gemini=None, transport=None):
        self.search = search
        self.providers = [item for item in (("claude", claude), ("gemini", gemini)) if item[1]]
        self.transport = transport
        self.cooldown_until = {}

    async def decide(self, message, context):
        if decision := scope_decision(message):
            return decision, "catalog"
        if (intro := NAME_INTRO.search(message)) and not message[intro.end():].strip(" .!?"):
            if name := declared_name(message):
                return Decision(intent="qualify", display_name=name), "catalog"
        if RECALL.search(message):
            return Decision(intent="profile"), "catalog"
        # A standalone catalog lookup has an unambiguous scope, even in a long chat.
        if decision := search_action(message, context, self.search):
            return decision, "catalog"
        query = re.fullmatch(r"(?:(?:show(?: me)?|find(?: me)?|list)\s+)?(?:all\s+)?(.+?)(?:\s+(?:listings?|cars?|vehicles?))?[.!? ]*", message.strip().casefold())
        if query:
            make = ALIASES.get(query[1], query[1])
            if make in self.search.makes:
                return Decision(intent="search", filters=Filters(make=make)), "catalog"
        schema = provider_schema(Decision.model_json_schema())
        payload = json.dumps({"message": message, **context}, ensure_ascii=False)
        async with httpx.AsyncClient(timeout=httpx.Timeout(12, connect=4), transport=self.transport) as client:
            for provider, (key, model) in self.providers:
                start = time.perf_counter()
                if start < self.cooldown_until.get(provider, 0):
                    continue
                try:
                    if provider == "claude":
                        response = await client.post("https://api.anthropic.com/v1/messages", headers={
                            "x-api-key": key, "anthropic-version": "2023-06-01",
                        }, json={
                            "model": model, "max_tokens": 900,
                            "system": [{"type": "text", "text": SYSTEM, "cache_control": {"type": "ephemeral"}}],
                            "messages": [{"role": "user", "content": payload}],
                            "output_config": {"format": {"type": "json_schema", "schema": schema}},
                        })
                        response.raise_for_status()
                        data = response.json()
                        raw = next(part["text"] for part in data["content"] if part["type"] == "text")
                        usage = data.get("usage", {})
                    else:
                        url = f"https://generativelanguage.googleapis.com/v1beta/models/{model}:generateContent"
                        headers = {"x-goog-api-key": key}
                        body = {
                            "systemInstruction": {"parts": [{"text": SYSTEM}]},
                            "contents": [{"role": "user", "parts": [{"text": payload}]}],
                            "generationConfig": {"responseMimeType": "application/json", "responseJsonSchema": schema,
                                                 "maxOutputTokens": 900},
                        }
                        async with asyncio.timeout(15):
                            response = await client.post(url, headers=headers, json=body)
                            for delay in (0.6, 1.8):
                                if response.status_code not in {500, 502, 503, 504}:
                                    break
                                LOG.warning("provider=gemini outcome=retry reason=%s", response.status_code)
                                await asyncio.sleep(delay + random.uniform(0, 0.25))
                                response = await client.post(url, headers=headers, json=body)
                        response.raise_for_status()
                        data = response.json()
                        raw = "".join(part.get("text", "") for part in data["candidates"][0]["content"]["parts"] if not part.get("thought"))
                        usage = data.get("usageMetadata", {})
                    result = normalize_decision(Decision.model_validate_json(raw), message, self.search, context)
                    LOG.info("provider=%s latency_ms=%d input=%s output=%s cached=%s cache_write=%s", provider,
                             (time.perf_counter() - start) * 1000,
                             usage.get("input_tokens", usage.get("promptTokenCount", 0)),
                             usage.get("output_tokens", usage.get("candidatesTokenCount", 0)),
                             usage.get("cache_read_input_tokens", usage.get("cachedContentTokenCount", 0)),
                             usage.get("cache_creation_input_tokens", 0))
                    return result, provider
                except (httpx.HTTPError, TimeoutError, ValidationError, KeyError, IndexError, StopIteration, ValueError, OverflowError) as error:
                    status = error.response.status_code if isinstance(error, httpx.HTTPStatusError) else type(error).__name__
                    cooldown = 0
                    if isinstance(error, httpx.HTTPStatusError) and status == 429:
                        hint = error.response.headers.get("Retry-After", "")
                        cooldown = min(120, max(5, int(hint[:3]))) if hint.isascii() and hint.isdigit() else 15
                    elif status in {500, 502, 503, 504, "TimeoutError", "ConnectError", "ConnectTimeout"}:
                        cooldown = 3
                    if cooldown:
                        self.cooldown_until[provider] = time.perf_counter() + cooldown
                    LOG.warning("provider=%s outcome=fallback reason=%s cooldown_s=%s", provider, status, cooldown)
        result = local_decision(message, context, self.search)
        result.display_name = declared_name(message)
        return result, "local"
