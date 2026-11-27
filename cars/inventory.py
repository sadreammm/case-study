import hashlib
import html
import json
import re
import sqlite3
from contextlib import closing
from pathlib import Path
from urllib.parse import urlsplit

from openpyxl import load_workbook

AMOUNT = r"(\d{1,3}(?:,\d{3})+|\d{4,8})(?:\.00)?(?![\d,]|\.\d)"
CURRENCY = re.compile(rf"\bAED\s*{AMOUNT}|(?<![\d,.]){AMOUNT}\s*AED\b", re.I)
MONTHLY = re.compile(r"\b(?:per\s+month|monthly|monthy|installment|p\.?m\.?)\b|/\s*mo(?:nth)?\b", re.I)
TAG = re.compile(r"<[^>]*>")
FORMAT_VERSION = "inventory-v5"
COLOURS = r"black|white|red|blue|silver|gr[ae]y|green|brown|beige|gold|orange|yellow|purple|burgundy"
EXTERIOR_COLOUR = re.compile(
    rf"\b(?:exterior(?:\s+colou?r)?|paint(?:\s+colou?r)?)\s*[:=-]?\s*({COLOURS})\b"
    rf"|\b({COLOURS})\s+(?:exterior|paint|colou?r)\b(?!\s+(?:interior|leather|stitching|seats?))", re.I,
)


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
        evidence["warranty"] = {"value": "Seller mentions warranty", "quote": " … ".join(warranty[:3])}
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


def connect(path):
    db = sqlite3.connect(path, timeout=10)
    db.row_factory = sqlite3.Row
    db.execute("PRAGMA foreign_keys = ON")
    return db


def import_inventory(workbook: Path, database: Path, managed_ids: frozenset[int]):
    version = hashlib.sha256(
        workbook.read_bytes() + f"{FORMAT_VERSION}:{sorted(managed_ids)}".encode()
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
                facts = extract_facts(f"{title}\n{description}")
                photo = str(row["photo_url"] or "")
                parsed = urlsplit(photo)
                if parsed.scheme != "https" or parsed.netloc != "dbz-images.dubizzle.com":
                    photo = ""
                listings.append((
                    identity, int(row["year"]), clean_text(row["make"]).casefold(),
                    clean_text(row["model"]).casefold(), clean_text(row["trim"]).casefold(),
                    title, description, photo, facts.get("price", {}).get("value"),
                    facts.get("mileage", {}).get("value"), json.dumps(facts), int(identity in managed_ids),
                ))
            if not listings or not managed_ids.issubset(seen):
                raise ValueError("Workbook has no listings or is missing the configured managed IDs")
        finally:
            wb.close()
        db.execute("DELETE FROM inventory")
        db.executemany("INSERT INTO inventory VALUES (?,?,?,?,?,?,?,?,?,?,?,?)", listings)
        db.execute("DELETE FROM inventory_meta")
        db.execute("INSERT INTO inventory_meta VALUES (?)", (version,))
        return version


def listing_payload(row):
    result = dict(row)
    result["evidence"] = json.loads(result["evidence"])
    result["managed"] = bool(result["managed"])
    return result
