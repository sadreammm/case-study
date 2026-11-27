import re

from cars.inventory import public_text
from cars.search import FEATURE_LABELS, FEATURE_PATTERNS, mentions_feature, tokens


SELLER_FOOTER = re.compile(
    r"\b(?:for more details|contact (?:us|for)|call (?:us|to view)|whats\s*app|bank auto finance|service we provide)\b", re.I,
)
EQUIPMENT = {label: FEATURE_PATTERNS[key] for key, label in FEATURE_LABELS.items()} | {
    label: re.compile(pattern, re.I) for label, pattern in (
        ("cruise control", r"\bcruise control\b"), ("Bluetooth", r"\bbluetooth\b"),
        ("keyless entry", r"\bkeyless entry\b"), ("ABS", r"\babs\b"),
        ("climate control", r"\bclimate control\b"), ("soft-top convertible", r"\bsoft[ -]top convertible\b"),
        ("fog lights", r"\bfog lights?\b"), ("dual exhaust", r"\bdual exhaust\b"),
        ("sunroof", r"\bsunroof\b"),
        ("adaptive suspension", r"\badaptive suspension\b"), ("massage seats", r"\bmassag(?:e|ing) seats?\b"),
    )
}


def seller_notes(row):
    return public_text(SELLER_FOOTER.split(row["description"], maxsplit=1)[0]).strip()[:1600]


def identity(row):
    return f'{row["year"]} {row["make"].title()} {row["model"].title()}'


def facts(row):
    return {"id": row["id"], "car": identity(row), "trim": row["trim"], "asking_price_aed": row["asking_price_aed"],
            "mileage_km": row["mileage_km"], "demo_eligible": row["managed"],
            "warranty_wording": row["evidence"].get("warranty", {}).get("quote")}


def listing_evidence(row):
    return {**facts(row), "seller_title": row["title"], "seller_description": seller_notes(row),
            "source_quotes": {key: fact["quote"] for key, fact in row["evidence"].items()}}


def comparison_facts(rows):
    result = {"listings": [facts(row) for row in rows]}
    for field in ("asking_price_aed", "mileage_km"):
        known = sorted((row for row in rows if row[field] is not None), key=lambda row: row[field])
        if len(known) >= 2:
            result[field + "_spread"] = known[-1][field] - known[0][field]
    return result


def excerpts(row, question):
    notes = seller_notes(row)
    features = [label for feature, label in FEATURE_LABELS.items() if mentions_feature(notes, feature)]
    terms = tokens(question) - {"features", "feature", "these", "their", "does", "they", "compare", "any", "description"}
    passages = [item.strip(" .") for item in re.split(r"(?:\s*[-–—]{3,}\s*|\n|(?<=\s)\d{1,2}\.\s+)", notes) if item.strip(" .")]
    if not passages:
        return features, ""
    snippet = max(passages, key=lambda part: len(tokens(part) & terms))
    if len(passages) == 1 and terms and len(snippet) > 260:
        match = next((match for match in re.finditer(r"[\w-]+", snippet) if match[0].casefold() in terms), None)
        if match:
            start = snippet.rfind(" ", 0, max(0, match.start() - 90)) + 1
            snippet = snippet[start:]
    if len(snippet) > 260:
        snippet = snippet[:260].rsplit(" ", 1)[0] + "…"
    return features, snippet


def lists_equipment(text, pattern):
    return any(not re.search(r"\b(?:no|without|lacks?|optional|does not (?:have|list))\s+$",
                             text[max(0, match.start() - 35):match.start()], re.I)
               and not re.match(r"\s+(?:is\s+)?(?:optional|available separately)\b", text[match.end():], re.I)
               for match in pattern.finditer(text))


def fallback_text(rows, question, *, feature_focus=False):
    lines = []
    requested = [label for label, pattern in EQUIPMENT.items() if pattern.search(question)]
    for row in rows:
        car = f'**{identity(row)} (#{row["id"]})**'
        features, snippet = excerpts(row, question)
        if feature_focus:
            notes = seller_notes(row)
            equipment = features + [label for label, pattern in EQUIPMENT.items() if label not in FEATURE_LABELS.values()
                                    and lists_equipment(notes, pattern)]
            description = "The seller lists " + ", ".join(equipment) + "." if equipment else "The seller gives limited equipment details."
            missing = [label for label in requested if label not in equipment]
            if missing:
                description += " The description leaves these unstated: " + ", ".join(missing) + "."
            if snippet:
                if not equipment or not requested:
                    description += f" “{snippet}”"
        else:
            amount = row["asking_price_aed"]
            mileage = row["mileage_km"]
            description = f"AED {amount:,}" if amount is not None else "Asking price unstated"
            if mileage is not None:
                description += f" · {mileage:,} km"
            if features:
                description += " · Seller mentions " + ", ".join(features)
            if row["managed"]:
                description += " · Demo viewings offered"
        lines.append(f"- {car}. {description}")
    return "\n".join(lines)
