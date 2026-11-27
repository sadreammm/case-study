"""LLM-assisted listing extraction with verified quotes and a SQLite cache.

The workbook only has title and description text.  A single structured call per
listing turns that text into typed facts.  Every stored value carries a quote
that must be an exact (whitespace-normalised) substring of the listing text;
anything else is dropped and logged.  Results are cached by workbook hash and
extraction-schema version, so re-imports cost nothing.

When no API key is configured the deterministic regex extractor in
``cars.inventory`` is used instead.  That path is deliberately kept simple and
never invents a value.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import os
import re
import sqlite3
from contextlib import closing
from pathlib import Path
from typing import Any

import httpx
from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator


LOG = logging.getLogger("uvicorn.error")
SCHEMA_VERSION = 3
ROOT = Path(__file__).resolve().parent
SEED = ROOT / "data" / "extraction_seed.json"
DEFAULT_CACHE = ROOT.parent / "runtime" / "extraction-cache.sqlite3"


class Fact(BaseModel):
    model_config = ConfigDict(extra="forbid")
    value: Any
    quote: str = Field(min_length=1, max_length=600)


class Feature(BaseModel):
    model_config = ConfigDict(extra="forbid")
    name: str = Field(min_length=1, max_length=80)
    quote: str = Field(min_length=1, max_length=600)


class ListingExtraction(BaseModel):
    """Structured listing facts. ``None`` means the seller did not state it."""

    model_config = ConfigDict(extra="forbid")

    asking_price_aed: Fact | None = None
    monthly_instalment_aed: Fact | None = None
    mileage_km: Fact | None = None
    exterior_colour: Fact | None = None
    interior_colour: Fact | None = None
    body_type: Fact | None = None
    fuel: Fact | None = None
    transmission: Fact | None = None
    engine: Fact | None = None
    cylinders: Fact | None = None
    regional_spec: Fact | None = None
    accident_history: Fact | None = None
    service_history: Fact | None = None
    warranty: Fact | None = None
    warranty_end: Fact | None = None
    service_contract: Fact | None = None
    seller_type: Fact | None = None
    condition_summary: Fact | None = None
    features: list[Feature] = Field(default_factory=list, max_length=30)
    summary: str = Field(default="", max_length=700)

    @field_validator("asking_price_aed", "monthly_instalment_aed", "mileage_km", "cylinders", mode="before")
    @classmethod
    def numeric_facts(cls, value):
        return _coerce_fact_number(value)

    @model_validator(mode="after")
    def normalise(self):
        allowed = {"suv", "sedan", "hatchback", "convertible", "coupe", "pickup", "van"}
        for attr in ("body_type", "fuel", "transmission", "regional_spec", "seller_type"):
            fact = getattr(self, attr)
            if fact and isinstance(fact.value, str):
                fact.value = fact.value.strip().casefold()
        if self.body_type:
            value = str(self.body_type.value)
            self.body_type.value = next((item for item in allowed if item in value), value)
        if self.regional_spec:
            value = str(self.regional_spec.value).casefold()
            self.regional_spec.value = next(
                (label for label in ("gcc", "us", "japanese", "european") if label in value), "other"
            )
        if self.seller_type:
            value = str(self.seller_type.value).casefold()
            self.seller_type.value = "private" if "private" in value else "dealer"
        for attr in ("exterior_colour", "interior_colour"):
            fact = getattr(self, attr)
            if fact and isinstance(fact.value, str):
                fact.value = canonical_colour(fact.value)
        return self


def _coerce_fact_number(value):
    if value is None:
        return None
    if isinstance(value, dict):
        value = {**value}
        raw = value.get("value")
        if isinstance(raw, str):
            digits = re.sub(r"[^\d.]", "", raw)
            value["value"] = int(float(digits)) if digits else None
        return value
    return value


COLOURS = ("black", "white", "red", "blue", "silver", "grey", "green", "brown", "beige", "gold", "orange",
           "yellow", "purple", "burgundy")


def canonical_colour(value: str) -> str:
    text = value.casefold().replace("gray", "grey")
    return next((colour for colour in COLOURS if colour in text), text.strip())


def normalise_whitespace(text: str) -> str:
    return " ".join(text.split())


QUOTE_HINTS = {
    "asking_price_aed": re.compile(r"\b(?:aed|price|asking|cash|selling|sale)\b", re.I),
    "monthly_instalment_aed": re.compile(r"\b(?:monthly|month|mo|instal+ments?|p\.?m\.?)\b", re.I),
    "mileage_km": re.compile(r"(?:km|kilomet|odometer)", re.I),
    "warranty_end": re.compile(r"\d|year|until|till|expire", re.I),
}


def verify(extraction: ListingExtraction, source: str, listing_id: int) -> ListingExtraction:
    """Drop every fact whose quote is not a whitespace-normalised substring."""
    haystack = normalise_whitespace(source)
    for name in ListingExtraction.model_fields:
        fact = getattr(extraction, name)
        if name == "features":
            kept = []
            for feature in fact:
                if normalise_whitespace(feature.quote) in haystack:
                    kept.append(feature)
                else:
                    LOG.warning("extraction listing=%s field=features dropped_quote=%r", listing_id, feature.quote[:90])
            extraction.features = kept
            continue
        if name == "summary" or fact is None:
            continue
        if normalise_whitespace(fact.quote) not in haystack:
            LOG.warning("extraction listing=%s field=%s dropped_quote=%r", listing_id, name, fact.quote[:90])
            setattr(extraction, name, None)
            continue
        hint = QUOTE_HINTS.get(name)
        if hint and not hint.search(fact.quote):
            LOG.warning("extraction listing=%s field=%s dropped_semantics=%r", listing_id, name, fact.quote[:90])
            setattr(extraction, name, None)
    # A price quote that is really a repair or service cost is not an asking price.
    if extraction.asking_price_aed and re.search(
        r"\b(?:service|repair|maintenance|insurance|registration|down[- ]?payment|deposit|cost of)\b",
        extraction.asking_price_aed.quote, re.I,
    ) and not re.search(r"\b(?:asking|price|selling|for sale)\b", extraction.asking_price_aed.quote, re.I):
        LOG.warning("extraction listing=%s field=asking_price_aed dropped_cost_quote", listing_id)
        extraction.asking_price_aed = None
    return extraction


SYSTEM = """You extract structured facts from used-car listings in the UAE.

Return one JSON object matching the schema. Rules:
- Copy the `quote` verbatim from the title or description. Never paraphrase,
  translate, join non-adjacent fragments, or invent a quote.
- Use null when the seller does not state a fact. Never infer price, mileage,
  engine size, equipment, accident history or warranty from the model, trim or
  year.
- asking_price_aed is the cash asking price only, not a monthly instalment,
  down payment or service fee. monthly_instalment_aed is a monthly payment.
- mileage_km is the odometer reading, not a warranty limit or service interval.
- body_type is one of suv, sedan, hatchback, convertible, coupe, pickup, van.
- regional_spec is one of gcc, us, japanese, european, other.
- seller_type is dealer or private.
- condition_summary is one neutral sentence about condition that the seller
  actually states.
- features lists equipment the seller states, each with its own quote.
- summary is 2-3 neutral sentences about the car, its stated facts and
  condition. It must not contain phone numbers, emails, URLs, dealer names or
  sales calls to action.
"""


def schema() -> dict:
    return ListingExtraction.model_json_schema()


PROMPT = "Extract the listing below.\n\nTITLE: {title}\n\nDESCRIPTION:\n{description}"


class Extractor:
    """One structured extraction provider with graceful regex fallback."""

    def __init__(self, claude=None, gemini=None, transport=None, concurrency=8):
        self.claude = claude
        self.gemini = gemini
        self.transport = transport
        self.concurrency = concurrency

    @property
    def available(self) -> bool:
        return bool(self.claude or self.gemini)

    async def one(self, listing_id: int, title: str, description: str) -> ListingExtraction:
        if not self.available:
            raise RuntimeError("no extraction provider")
        payload = PROMPT.format(title=title, description=description[:9000])
        last: Exception | None = None
        for provider in ("claude", "gemini"):
            config = getattr(self, provider)
            if not config:
                continue
            try:
                if provider == "claude":
                    raw = await self._claude(config, payload)
                else:
                    raw = await self._gemini(config, payload)
                data = json.loads(raw)
                result = ListingExtraction.model_validate(data)
                return verify(result, f"{title}\n{description}", listing_id)
            except Exception as error:  # provider failures are data-quality failures, never fatal
                last = error
                LOG.warning("extraction listing=%s provider=%s outcome=fallback reason=%s", listing_id, provider,
                            type(error).__name__)
        raise RuntimeError(f"extraction failed: {type(last).__name__}")

    async def _claude(self, config, payload):
        key, model = config
        async with httpx.AsyncClient(timeout=httpx.Timeout(45, connect=8), transport=self.transport) as client:
            response = await client.post("https://api.anthropic.com/v1/messages", headers={
                "x-api-key": key, "anthropic-version": "2023-06-01",
            }, json={
                "model": model, "max_tokens": 1400,
                "system": [{"type": "text", "text": SYSTEM, "cache_control": {"type": "ephemeral"}}],
                "messages": [{"role": "user", "content": payload}],
                "output_config": {"format": {"type": "json_schema", "schema": provider_schema(schema())}},
            })
            response.raise_for_status()
            data = response.json()
            return next(part["text"] for part in data["content"] if part["type"] == "text")

    async def _gemini(self, config, payload):
        key, model = config
        url = f"https://generativelanguage.googleapis.com/v1beta/models/{model}:generateContent"
        async with httpx.AsyncClient(timeout=httpx.Timeout(45, connect=8), transport=self.transport) as client:
            for attempt in range(5):
                response = await client.post(url, headers={"x-goog-api-key": key}, json={
                    "systemInstruction": {"parts": [{"text": SYSTEM}]},
                    "contents": [{"role": "user", "parts": [{"text": payload}]}],
                    "generationConfig": {
                        "responseMimeType": "application/json",
                        "responseJsonSchema": gemini_schema(schema()),
                        "maxOutputTokens": 1400,
                        "temperature": 0,
                    },
                })
                if response.status_code not in {429, 500, 502, 503, 504} or attempt == 4:
                    response.raise_for_status()
                    break
                hint = response.headers.get("Retry-After", "")
                delay = float(hint) if hint.replace(".", "", 1).isdigit() else min(20, 2 * (attempt + 1))
                await asyncio.sleep(delay)
            data = response.json()
            return "".join(part.get("text", "") for part in data["candidates"][0]["content"]["parts"]
                           if not part.get("thought"))

    async def many(self, listings):
        semaphore = asyncio.Semaphore(max(1, self.concurrency))

        async def run(row):
            async with semaphore:
                return row[0], await self.one(*row)

        results = await asyncio.gather(*(run(row) for row in listings), return_exceptions=True)
        found = {}
        for row, result in zip(listings, results):
            if isinstance(result, Exception):
                continue
            found[result[0]] = result[1]
        return found


def provider_schema(node):
    """Inline refs and strip hints that the provider JSON-schema dialects reject."""
    definitions = node.get("$defs", {}) if isinstance(node, dict) else {}

    def walk(value):
        if isinstance(value, list):
            return [walk(item) for item in value]
        if isinstance(value, dict):
            if "$ref" in value:
                name = value["$ref"].rsplit("/", 1)[-1]
                return walk(definitions.get(name, {}))
            value = {key: walk(item) for key, item in value.items() if key not in {
                "$defs", "title", "default", "maxLength", "maximum", "minimum", "maxItems", "minLength"
            }}
            if value.get("type") == "object" and isinstance(value.get("properties"), dict):
                value["required"] = list(value["properties"])
            return value
        return value

    return walk(node)


def gemini_schema(node):
    """Gemini's JSON-schema subset wants explicit nullable types instead of anyOf-null."""
    node = provider_schema(node)

    def walk(value):
        if isinstance(value, list):
            return [walk(item) for item in value]
        if not isinstance(value, dict):
            return value
        value = {key: walk(item) for key, item in value.items() if key != "format"}
        if "anyOf" in value:
            options = value.pop("anyOf")
            nullable = any(option.get("type") == "null" for option in options if isinstance(option, dict))
            concrete = [option for option in options if isinstance(option, dict) and option.get("type") != "null"]
            if len(concrete) == 1:
                value.update(concrete[0])
                if nullable:
                    value["nullable"] = True
                return value
            value["anyOf"] = concrete
        if isinstance(value.get("type"), str):
            value["type"] = value["type"].upper()
        if isinstance(value.get("properties"), dict):
            value["propertyOrdering"] = list(value["properties"])
        return value

    return walk(node)


# ---------------------------------------------------------------------------
# Cache


def cache_path() -> Path:
    return Path(os.getenv("CARS_EXTRACTION_CACHE") or DEFAULT_CACHE)


def _open(path: Path):
    path.parent.mkdir(parents=True, exist_ok=True)
    db = sqlite3.connect(path, timeout=20)
    db.row_factory = sqlite3.Row
    db.execute("""CREATE TABLE IF NOT EXISTS listing_extractions (
        workbook TEXT NOT NULL, schema_version INTEGER NOT NULL, listing_id INTEGER NOT NULL,
        payload TEXT NOT NULL, created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
        PRIMARY KEY (workbook, schema_version, listing_id)
    )""")
    return db


def load_seed(workbook_hash: str) -> dict[int, dict]:
    if not SEED.exists():
        return {}
    try:
        data = json.loads(SEED.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    if data.get("workbook") != workbook_hash or data.get("schema_version") != SCHEMA_VERSION:
        return {}
    return {int(key): value for key, value in data.get("listings", {}).items()}


def cached(workbook_hash: str, path: Path | None = None) -> dict[int, ListingExtraction]:
    path = path or cache_path()
    found: dict[int, ListingExtraction] = {}
    with closing(_open(path)) as db:
        for row in db.execute("SELECT listing_id,payload FROM listing_extractions WHERE workbook=? AND schema_version=?",
                              (workbook_hash, SCHEMA_VERSION)):
            try:
                found[row["listing_id"]] = ListingExtraction.model_validate_json(row["payload"])
            except ValueError:
                continue
    return found


def store_cache(workbook_hash: str, values: dict[int, ListingExtraction], path: Path | None = None):
    path = path or cache_path()
    with closing(_open(path)) as db, db:
        db.executemany(
            "INSERT OR REPLACE INTO listing_extractions (workbook,schema_version,listing_id,payload) VALUES (?,?,?,?)",
            [(workbook_hash, SCHEMA_VERSION, listing_id, value.model_dump_json())
             for listing_id, value in values.items()],
        )


def seed_values(found: dict[int, ListingExtraction]) -> dict:
    return {"schema_version": SCHEMA_VERSION, "listings": {str(k): v.model_dump(mode="json") for k, v in found.items()}}


def workbook_hash(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()[:24]
