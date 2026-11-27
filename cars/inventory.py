import hashlib
import html
import json
import logging
import os
import re
import sqlite3
from contextlib import closing
from pathlib import Path
from urllib.parse import urlsplit

from openpyxl import load_workbook

from cars import extraction

LOG = logging.getLogger("uvicorn.error")
AMOUNT = r"(\d{1,3}(?:,\d{3})+|\d{4,8})(?:\.00)?(?![\d,]|\.\d)"
CURRENCY = re.compile(rf"\bAED\s*{AMOUNT}|(?<![\d,.]){AMOUNT}\s*AED\b", re.I)
MONTHLY = re.compile(r"\b(?:per\s+month|monthly|monthy|installment|p\.?m\.?)\b|/\s*mo(?:nth)?\b", re.I)
TAG = re.compile(r"<[^>]*>")
FORMAT_VERSION = "inventory-v6"
COLOURS = r"black|white|red|blue|silver|gr[ae]y|green|brown|beige|gold|orange|yellow|purple|burgundy"
EXTERIOR_COLOUR = re.compile(
    rf"\b(?:exterior(?:\s+colou?r)?|paint(?:\s+colou?r)?)\s*[:=-]?\s*({COLOURS})\b"
    rf"|\b({COLOURS})\s+(?:exterior|paint|colou?r)\b(?!\s+(?:interior|leather|stitching|seats?))", re.I,
)
INTERIOR_COLOUR = re.compile(
    rf"\b(?:interior(?:\s+colou?r)?)\s*[:=-]?\s*({COLOURS})\b|\b({COLOURS})\s+(?:interior|leather seats?)\b", re.I,
)
BODY = re.compile(r"\b(suv|sedan|hatchback|convertible|coupe|pickup|van)\b", re.I)
FUEL = re.compile(r"\b(petrol|diesel|hybrid|electric|plug-in hybrid)\b", re.I)
TRANSMISSION = re.compile(r"\b(automatic|manual|cvt|dct|dual clutch)\b", re.I)
SPEC = re.compile(r"\b(GCC|US|USA|American|Japanese|Japan|European|Canadian)\s*(?:spec(?:ification)?s?)?\b", re.I)
ENGINE = re.compile(r"\b(\d\.\d)\s*L\b|\b([VW])\s?(\d{1,2})\b", re.I)
CYLINDERS = re.compile(r"\b(\d{1,2})\s*(?:cylinders?|cyl)\b|\b[VWI]\s?(\d{1,2})\b", re.I)
FEATURES = {
    "Apple CarPlay": re.compile(r"\b(?:apple\s+)?car[ -]?play\b", re.I),
    "parking sensors": re.compile(r"\bpark(?:ing)?[ -]+sensors?\b", re.I),
    "reversing camera": re.compile(r"\b(?:revers(?:e|ing)|rear[ -]?(?:view)?|back[ -]?up)\s+cameras?\b", re.I),
    "ventilated seats": re.compile(r"\bventilated seats?\b", re.I),
    "heated seats": re.compile(r"\bheated seats?\b", re.I),
    "night vision": re.compile(r"\bnight[ -]vision\b", re.I),
    "sunroof": re.compile(r"\b(?:sunroof|panoramic roof)\b", re.I),
    "cruise control": re.compile(r"\bcruise control\b", re.I),
    "Bluetooth": re.compile(r"\bbluetooth\b", re.I),
    "keyless entry": re.compile(r"\bkeyless (?:entry|open|start)\b", re.I),
}


def clean_text(value):
    if isinstance(value, float) and value.is_integer():
        value = int(value)
    text = html.unescape(str(value if value is not None else ""))
    text = re.sub(r"<\s*(?:br\b[^>]*|/p)\s*>", "\n", text, flags=re.I)
    return "\n".join(line for raw in TAG.sub("", text).splitlines() if (line := " ".join(raw.split())))


def public_text(value):
    value = re.sub(r"https?://\S+|www\.\S+|[\w.+-]+@[\w.-]+\.\w+", "", value)
    return re.sub(r"(?<!\w)(?:\+971|00971|0)[\s().-]*[2-9](?:[\s().-]*\d){7,8}(?!\d)", "", value)


def search_text(listing):
    description = listing["description"]
    description = re.split(
        r"\b(?:contact us|follow us|our location|showroom address)\b", description, maxsplit=1, flags=re.I
    )[0]
    return " ".join(str(listing[field]) for field in ("year", "make", "model", "trim", "title")) + " " + description[:1800]


def extract_facts(text):
    evidence = {}
    prices, installments = [], []
    for m in CURRENCY.finditer(text):
        group = 1 if m.group(1) else 2
        amount = int(m.group(group).replace(",", ""))
        left = text[max(0, m.start() - 40):m.start()]
        right = text[m.end():m.end() + 40]
        prefix = re.split(r"[\n|•;]", left)[-1].strip()
        suffix = re.split(r"[\n|•;]", right)[0]
        snippet = (prefix[-30:] + " " + m.group() + suffix[:32]).strip()
        if re.search(r"(?:down\s*payment|deposit|service\s+fee)\s*[:=-]?\s*$", prefix, re.I):
            continue
        if re.match(r"\s*(?:down\s*payment|deposit|service\s+fee)\b", suffix, re.I):
            continue
        if MONTHLY.match(suffix.lstrip(" -:")) or re.search(r"(?:monthly|installments?|per month)\s*[:=-]?\s*$", prefix, re.I):
            installments.append((amount, snippet))
        elif (
            re.search(r"(?:price(?:\s+reduced)?|asking|cash|selling|payment)\s*[:=#-]?\s*(?:[^\w\s]\s*)?$", prefix, re.I)
            or re.match(r"\s+(?:in\s+)?cash\b", suffix, re.I)
            or (not suffix.strip() and re.search(r"\d\s*kms?\s*$", prefix, re.I)
                and not re.search(r"\b(?:service|warranty|deposit|installments?|monthly)\b", prefix, re.I))
            or (re.match(r"\s*/-", suffix) and (not prefix.strip("-_= ") or prefix.endswith((".", "---"))))
            or re.match(r"\s*/\s*(?:AED|\d)", suffix, re.I)
        ):
            prices.append((amount, snippet))
    for key, matches in (("price", prices), ("monthly", installments)):
        if len({value for value, _ in matches}) == 1:
            evidence[key] = {"value": matches[0][0], "quote": matches[0][1]}
    mileage = []
    title_end = text.find("\n")
    for m in re.finditer(r"(?<![\d,.])(\d{1,3}(?:,\d{3})+|\d{1,7})\s*\(?kms?\b\)?", text, re.I):
        left = text[max(0, m.start() - 42):m.start()]
        labeled = re.search(r"(?:mileage|odometer)\s*[:=-]?\s*$", left, re.I)
        in_title = m.start() < title_end and not re.search(r"\b(?:warranty|service|every|until|up to|remaining)\b", left, re.I)
        # Seller descriptions often separate a standalone odometer entry with dashes.
        right = text[m.end():]
        standalone = (re.search(r"(?:^|\n|[-–—•]|\b(?:american|gcc|european|japanese|canadian) spec(?:ification)?s?)\s*$", left, re.I)
                      and re.match(r"[ \t]*(?:$|\n|[-–—•])", right)
                      and not re.search(r"\b(?:warranty|service|every|until|up to|remaining|range)\b", left, re.I))
        before_price = (
            CURRENCY.fullmatch(right.split("\n", 1)[0].strip()) and "price" in evidence
            and not re.search(r"\b(?:warranty|service|every|until|up to|remaining|range)\b", left, re.I)
        )
        if labeled or in_title or standalone or before_price:
            quote = m.group() if standalone and not labeled else (left[-15:] + m.group()).strip()
            mileage.append((int(m.group(1).replace(",", "")), quote))
    if len({value for value, _ in mileage}) == 1:
        evidence["mileage"] = {"value": mileage[0][0], "quote": mileage[0][1]}
    warranty = []
    for line in text.splitlines():
        for m in re.finditer(r"\bwarranty\b", line, re.I):
            excerpt = line[max(0, m.start() - 47):m.end() + 55].strip()
            if excerpt not in warranty:
                warranty.append(excerpt)
    if warranty:
        evidence["warranty"] = {"value": "Seller mentions warranty", "quote": warranty[0]}
    colours = {}
    for match in EXTERIOR_COLOUR.finditer(text):
        preceding = text[max(0, match.start() - 30):match.start()]
        if re.search(r"\b(?:interior|leather|stitching|seats?)\s*[:=-]?\s*$", preceding, re.I):
            continue
        colours[(match[1] or match[2]).casefold().replace("gray", "grey")] = match[0]
    if len(colours) == 1:
        colour, quote = next(iter(colours.items()))
        evidence["exterior_colour"] = {"value": colour, "quote": quote}
    return evidence


def _value(text, pattern, group=1):
    if match := pattern.search(text):
        return match[group] if group <= (match.lastindex or 0) else match[0]


def regex_extraction(title, description):
    """Offline fallback. Conservative: only facts with usable seller wording."""
    text = f"{title}\n{description}"
    base = extract_facts(text)
    found = extraction.ListingExtraction()
    mapping = {"price": "asking_price_aed", "monthly": "monthly_instalment_aed", "mileage": "mileage_km",
               "exterior_colour": "exterior_colour", "warranty": "warranty"}
    for old, new in mapping.items():
        if fact := base.get(old):
            setattr(found, new, extraction.Fact(value=fact["value"], quote=fact["quote"]))
    found.features = []
    for label, pattern in FEATURES.items():
        if match := pattern.search(text):
            found.features.append(extraction.Feature(name=label, quote=match[0]))
    for attr, pattern in (("body_type", BODY), ("fuel", FUEL), ("transmission", TRANSMISSION)):
        if match := pattern.search(text):
            setattr(found, attr, extraction.Fact(value=match[1].casefold(), quote=match[0]))
    if match := SPEC.search(text):
        value = {"us": "us", "usa": "us", "american": "us", "japanese": "japanese", "japan": "japanese",
                 "gcc": "gcc", "european": "european", "canadian": "other"}[match[1].casefold()]
        found.regional_spec = extraction.Fact(value=value, quote=match[0])
    if match := ENGINE.search(text):
        value = match[1] or f"{match[2]}{match[3]}"
        found.engine = extraction.Fact(value=value, quote=match[0])
    if match := CYLINDERS.search(text):
        found.cylinders = extraction.Fact(value=int(match[1] or match[2]), quote=match[0])
    if match := INTERIOR_COLOUR.search(text):
        found.interior_colour = extraction.Fact(value=match[1] or match[2], quote=match[0])
    if re.search(r"\b(?:accident[- ]free|no accident|clean title)\b", text, re.I):
        quote = re.search(r"\b(?:accident[- ]free|no accident|clean title)\b", text, re.I)[0]
        found.accident_history = extraction.Fact(value="no accidents stated", quote=quote)
    if re.search(r"\b(?:full (?:service|agency) (?:history|service)|service history)\b", text, re.I):
        quote = re.search(r"\b(?:full (?:service|agency) (?:history|service)|service history)\b", text, re.I)[0]
        found.service_history = extraction.Fact(value="service history stated", quote=quote)
    parts = []
    if found.asking_price_aed:
        parts.append(f"Asking price AED {found.asking_price_aed.value:,}.")
    if found.mileage_km:
        parts.append(f"Odometer reads {found.mileage_km.value:,} km.")
    if found.features:
        parts.append("Seller lists " + ", ".join(feature.name for feature in found.features) + ".")
    found.summary = " ".join(parts) or "Seller gives limited structured details."
    found = extraction.verify(found, text, 0)
    return found


def fact_dict(fact):
    return {"value": fact.value, "quote": fact.quote} if fact else None


def extraction_facts(value: extraction.ListingExtraction):
    facts = {}
    for name in ("asking_price_aed", "monthly_instalment_aed", "mileage_km", "exterior_colour", "interior_colour",
                 "body_type", "fuel", "transmission", "engine", "cylinders", "regional_spec", "accident_history",
                 "service_history", "warranty", "warranty_end", "service_contract", "seller_type", "condition_summary"):
        if fact := fact_dict(getattr(value, name)):
            facts[name] = fact
    if value.features:
        facts["features"] = {
            "value": [item.name for item in value.features],
            "quote": value.features[0].quote,
            "items": [{"value": item.name, "quote": item.quote} for item in value.features],
        }
    # Keep the historical evidence keys used by existing UI and tests.
    aliases = {"asking_price_aed": "price", "monthly_instalment_aed": "monthly", "mileage_km": "mileage"}
    for old, new in aliases.items():
        if old in facts:
            facts[new] = facts[old]
    return facts


def connect(path):
    db = sqlite3.connect(path, timeout=10)
    db.row_factory = sqlite3.Row
    db.execute("PRAGMA foreign_keys = ON")
    return db


COLUMNS = {
    "monthly_instalment_aed": "INTEGER", "exterior_colour": "TEXT", "interior_colour": "TEXT",
    "body_type": "TEXT", "fuel": "TEXT", "transmission": "TEXT", "regional_spec": "TEXT",
    "features": "TEXT NOT NULL DEFAULT '[]'", "summary": "TEXT NOT NULL DEFAULT ''",
    "condition_summary": "TEXT", "seller_type": "TEXT", "warranty": "TEXT",
    "engine": "TEXT", "cylinders": "INTEGER", "accident_history": "TEXT", "service_history": "TEXT",
    "warranty_end": "TEXT", "service_contract": "TEXT", "extraction": "TEXT NOT NULL DEFAULT '{}'",
}
INSERT_COLUMNS = ["id", "year", "make", "model", "trim", "title", "description", "photo_url", "asking_price_aed",
                  "mileage_km", "evidence", "managed", *COLUMNS]


def import_inventory(workbook: Path, database: Path, managed_ids: frozenset[int], *, extractor=None,
                     cache: Path | None = None):
    workbook_hash = extraction.workbook_hash(workbook)
    version = hashlib.sha256(
        workbook.read_bytes() + f"{FORMAT_VERSION}:{extraction.SCHEMA_VERSION}:{sorted(managed_ids)}".encode()
    ).hexdigest()[:24]
    database.parent.mkdir(parents=True, exist_ok=True)
    with closing(connect(database)) as db, db:
        db.executescript("""
            PRAGMA journal_mode = WAL;
            CREATE TABLE IF NOT EXISTS inventory (
                id INTEGER PRIMARY KEY, year INTEGER NOT NULL, make TEXT NOT NULL,
                model TEXT NOT NULL, trim TEXT NOT NULL, title TEXT NOT NULL,
                description TEXT NOT NULL, photo_url TEXT NOT NULL, asking_price_aed INTEGER,
                mileage_km INTEGER, evidence TEXT NOT NULL, managed INTEGER NOT NULL
            );
            CREATE TABLE IF NOT EXISTS inventory_meta (version TEXT PRIMARY KEY);
        """)
        existing_columns = {row["name"] for row in db.execute("PRAGMA table_info(inventory)")}
        for column, kind in COLUMNS.items():
            if column not in existing_columns:
                db.execute(f"ALTER TABLE inventory ADD COLUMN {column} {kind}")
        existing = db.execute("SELECT version FROM inventory_meta").fetchone()
        if existing and existing["version"] == version:
            return version
        wb = load_workbook(workbook, read_only=True, data_only=True)
        try:
            rows = iter(wb["cleaned dataset"].iter_rows(max_col=8, values_only=True))
            headers = next(rows)
            listings = []
            seen = set()
            for values in rows:
                if all(value is None for value in values):
                    continue
                row = dict(zip(headers, values, strict=True))
                identity = int(row["Listing_ID"])
                if identity in seen or identity <= 0:
                    raise ValueError(f"Invalid or duplicate listing ID: {identity}")
                seen.add(identity)
                title = public_text(clean_text(row["title"]))
                description = public_text(clean_text(row["description"]))
                photo = str(row["photo_url"] or "")
                parsed = urlsplit(photo)
                if parsed.scheme != "https" or parsed.netloc != "dbz-images.dubizzle.com":
                    photo = ""
                listings.append({
                    "id": identity, "year": int(row["year"]), "make": clean_text(row["make"]).casefold(),
                    "model": clean_text(row["model"]).casefold(), "trim": clean_text(row["trim"]).casefold(),
                    "title": title, "description": description, "photo_url": photo,
                    "managed": int(identity in managed_ids), "source": f"{title}\n{description}",
                })
            if not listings or not managed_ids.issubset(seen):
                raise ValueError("Workbook has no listings or is missing the configured managed IDs")
        finally:
            wb.close()

        values = resolve_extractions(workbook_hash, listings, extractor=extractor, cache=cache)
        records = []
        for listing in listings:
            value = values[listing["id"]]
            facts = extraction_facts(value)
            records.append((
                listing["id"], listing["year"], listing["make"], listing["model"], listing["trim"],
                listing["title"], listing["description"], listing["photo_url"],
                facts.get("asking_price_aed", {}).get("value"), facts.get("mileage_km", {}).get("value"),
                json.dumps(facts), listing["managed"], facts.get("monthly_instalment_aed", {}).get("value"),
                facts.get("exterior_colour", {}).get("value"), facts.get("interior_colour", {}).get("value"),
                facts.get("body_type", {}).get("value"), facts.get("fuel", {}).get("value"),
                facts.get("transmission", {}).get("value"), facts.get("regional_spec", {}).get("value"),
                json.dumps(facts.get("features", {}).get("value", [])), value.summary,
                facts.get("condition_summary", {}).get("value"), facts.get("seller_type", {}).get("value"),
                facts.get("warranty", {}).get("quote"),
                facts.get("engine", {}).get("value"), facts.get("cylinders", {}).get("value"),
                facts.get("accident_history", {}).get("value"), facts.get("service_history", {}).get("value"),
                facts.get("warranty_end", {}).get("value"), facts.get("service_contract", {}).get("value"),
                value.model_dump_json(),
            ))
        db.execute("DELETE FROM inventory")
        db.executemany("INSERT INTO inventory (" + ",".join(INSERT_COLUMNS) + ") VALUES (" +
                       ",".join("?" for _ in INSERT_COLUMNS) + ")", records)
        db.execute("DELETE FROM inventory_meta")
        db.execute("INSERT INTO inventory_meta VALUES (?)", (version,))
    return version


def resolve_extractions(workbook_hash, listings, *, extractor=None, cache=None):
    values = extraction.cached(workbook_hash, cache)
    missing = [listing for listing in listings if listing["id"] not in values]
    if missing:
        seed = extraction.load_seed(workbook_hash)
        for listing in missing:
            if listing["id"] in seed:
                try:
                    values[listing["id"]] = extraction.ListingExtraction.model_validate(seed[listing["id"]])
                except ValueError:
                    pass
        missing = [listing for listing in listings if listing["id"] not in values]
    if missing:
        mode = os.getenv("CARS_EXTRACTION", "auto").casefold()
        engine = extractor or default_extractor()
        if engine and mode != "regex":
            triples = [(row["id"], row["title"], row["description"]) for row in missing]
            try:
                found = _run_async(engine.many(triples))
            except RuntimeError:
                found = {}
            for identity, value in found.items():
                values[identity] = value
            if found:
                extraction.store_cache(workbook_hash, found, cache)
            LOG.info("extraction source=llm requested=%d succeeded=%d", len(missing), len(found))
        missing = [listing for listing in listings if listing["id"] not in values]
    if missing:
        LOG.warning("extraction source=regex listings=%d", len(missing))
        for listing in missing:
            values[listing["id"]] = regex_extraction(listing["title"], listing["description"])
    return values


def _run_async(coroutine):
    import asyncio
    try:
        asyncio.get_running_loop()
    except RuntimeError:
        return asyncio.run(coroutine)
    from concurrent.futures import ThreadPoolExecutor
    with ThreadPoolExecutor(max_workers=1) as pool:
        return pool.submit(asyncio.run, coroutine).result()


def default_extractor():
    mode = os.getenv("AI_MODE", "auto").casefold()
    if mode == "local":
        return None
    claude = os.getenv("ANTHROPIC_API_KEY")
    gemini = os.getenv("GEMINI_API_KEY")
    if claude and claude.startswith("mock"):
        claude = None
    if gemini and gemini.startswith("mock"):
        gemini = None
    if not (claude or gemini):
        return None
    return extraction.Extractor(
        claude=(claude, os.getenv("ANTHROPIC_MODEL", "claude-haiku-5-5")) if claude else None,
        gemini=(gemini, os.getenv("GEMINI_MODEL", "gemini-3.5-flash-lite")) if gemini else None,
    )


def listing_payload(row):
    result = dict(row)
    result["evidence"] = json.loads(result["evidence"])
    try:
        result["features"] = json.loads(result.get("features") or "[]")
    except ValueError:
        result["features"] = []
    result["managed"] = bool(result["managed"])
    return result


def coverage(database: Path) -> dict:
    with closing(connect(database)) as db:
        rows = [listing_payload(row) for row in db.execute("SELECT * FROM inventory")]
    fields = ["asking_price_aed", "monthly_instalment_aed", "mileage_km", "exterior_colour", "interior_colour",
              "body_type", "fuel", "transmission", "regional_spec", "accident_history", "service_history",
              "warranty", "service_contract", "seller_type", "condition_summary"]
    return {
        "total": len(rows),
        "summary": sum(bool(row.get("summary")) for row in rows),
        "features": sum(bool(row.get("features")) for row in rows),
        **{field: sum(row.get(field) is not None for row in rows) for field in fields},
    }


def _report():
    database = Path(os.getenv("CARS_RUNTIME", Path(__file__).resolve().parent.parent / "runtime")) / "cars.sqlite3"
    if not database.exists():
        print(f"No database at {database}. Start the app once or run import_inventory first.")
        return
    data = coverage(database)
    print("Field coverage (LLM extraction + verified quotes)")
    for name, count in data.items():
        print(f"  {name:24} {count}/{data['total']}" if name != "total" else f"  listings                 {count}")


if __name__ == "__main__":
    _report()
