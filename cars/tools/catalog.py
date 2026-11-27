"""Listing discovery, detail, comparison and presentation tools."""

from __future__ import annotations

import logging
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, model_validator

from cars.search import Filters
from cars.tools.base import ToolContext, compact, describe_search, fact_payload, name, register

LOG = logging.getLogger("uvicorn.error")


class ListingFilters(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)
    make: str | None = Field(default=None, max_length=60, description="Single make, e.g. 'mazda'.")
    makes: list[str] = Field(default_factory=list, max_length=5, description="Several makes, e.g. ['toyota','nissan'].")
    excluded_makes: list[str] = Field(default_factory=list, max_length=5, description="Makes to exclude.")
    model: str | None = Field(default=None, max_length=60)
    min_year: int | None = Field(default=None, ge=1886, le=2100)
    max_year: int | None = Field(default=None, ge=1886, le=2100)
    min_price: int | None = Field(default=None, ge=0, le=1_000_000_000)
    max_price: int | None = Field(default=None, ge=0, le=1_000_000_000)
    max_price_exclusive: bool = Field(default=False, description="True for 'under', false for 'up to'.")
    max_mileage: int | None = Field(default=None, ge=0, le=10_000_000)
    body_type: Literal["suv", "sedan", "hatchback", "convertible", "coupe", "pickup", "van"] | None = None
    fuel: Literal["petrol", "diesel", "hybrid", "electric"] | None = None
    transmission: Literal["automatic", "manual"] | None = None
    regional_spec: Literal["gcc", "us", "japanese", "european", "other"] | None = None
    exterior_colour: str | None = Field(default=None, max_length=30)
    required_features: list[str] = Field(default_factory=list, max_length=6,
                                         description="Feature labels such as 'Apple CarPlay', 'reversing camera'.")
    bookable_only: bool = Field(default=False, description="Only cars with a demo-viewing calendar.")

    @model_validator(mode="after")
    def coherent(self):
        if self.min_price is not None and self.max_price is not None and self.min_price > self.max_price:
            raise ValueError("minimum price exceeds maximum")
        if self.min_year is not None and self.max_year is not None and self.min_year > self.max_year:
            raise ValueError("minimum year exceeds maximum")
        return self

    def filters(self, *, query: str = "", sort: str = "relevance") -> Filters:
        features = []
        aliases = {"apple carplay": "apple_carplay", "parking sensors": "parking_sensors",
                   "reversing camera": "reversing_camera", "ventilated seats": "ventilated_seats",
                   "heated seats": "heated_seats", "night vision": "night_vision"}
        for feature in self.required_features:
            key = feature.casefold().strip()
            key = aliases.get(key, key.replace(" ", "_"))
            if key in aliases.values() and key not in features:
                features.append(key)
        return Filters(
            make=self.make, makes=self.makes, excluded_makes=self.excluded_makes, model=self.model,
            min_year=self.min_year, max_year=self.max_year, min_price=self.min_price,
            max_price=self.max_price, max_price_exclusive=self.max_price_exclusive,
            max_mileage=self.max_mileage, managed_only=self.bookable_only, body_style=self.body_type,
            fuel=self.fuel, transmission=self.transmission, regional_spec=self.regional_spec,
            exterior_colour=(self.exterior_colour or "").casefold() or None,
            required_features=features, preference=query, sort=sort,
        )


class ListingRow(BaseModel):
    model_config = ConfigDict(extra="allow")
    id: int
    title: str
    year: int
    make: str
    model: str
    trim: str
    asking_price_aed: int | None = None
    monthly_instalment_aed: int | None = None
    mileage_km: int | None = None
    body_type: str | None = None
    fuel: str | None = None
    transmission: str | None = None
    regional_spec: str | None = None
    exterior_colour: str | None = None
    features: list[str] = Field(default_factory=list)
    bookable: bool
    summary: str = ""


class SearchListingsInput(ListingFilters):
    query: str = Field(default="", max_length=500,
                       description="Meaning-based ranking text, e.g. 'fun weekend car' or 'family friendly'.")
    sort: Literal["relevance", "price", "price_desc", "newest", "oldest", "mileage"] = "relevance"
    limit: int = Field(default=6, ge=1, le=12)
    offset: int = Field(default=0, ge=0, le=500)


class SearchListingsOutput(BaseModel):
    listings: list[ListingRow]
    total: int
    priced: int
    price_coverage: str
    offset: int
    has_more: bool
    filters_applied: dict
    facets: dict


@register(
    "search_listings",
    "Search the 100 used-car listings with hard filters and optional meaning-based ranking. Use it for "
    "discovery, refinements ('only automatics', 'cheapest first') and pagination. Do not use it to look up one "
    "known listing; use get_listing_details. Example: search_listings(body_type='suv', max_price=80000, "
    "max_price_exclusive=True, sort='price'). Cards are not shown automatically; call present_listings when a "
    "visual answer helps.",
    SearchListingsInput, SearchListingsOutput,
)
def search_listings(args: SearchListingsInput, ctx: ToolContext):
    filters = args.filters(query=args.query, sort=args.sort)
    result = ctx.search.run(filters, limit=args.limit, offset=args.offset)
    rows = [compact(row) for row in result["listings"]]
    if args.offset == 0:
        ctx.state["filters"] = filters.model_dump()
        ctx.set_shown(result["listings"])
        # Long-term memory: remember what the buyer looked for so a later chat can pick up where they left off.
        if label := describe_search(filters):
            try:
                ctx.store.record_search(ctx.token, label, filters.model_dump())
            except Exception:  # memory must never break a search
                LOG.warning("could not record the search for long-term memory", exc_info=True)
    else:
        ctx.turn_shown_ids = [row["id"] for row in result["listings"]]
        ctx.shown_ids = list(dict.fromkeys([*ctx.shown_ids, *ctx.turn_shown_ids]))
        ctx.state["shown"] = ctx.shown_ids
    coverage = result.get("price_coverage")
    priced = coverage["priced"] if coverage else sum(row["asking_price_aed"] is not None
                                                    for row in ctx.search.candidates(filters.model_copy(
                                                        update={"min_price": None, "max_price": None})))
    candidates = coverage["candidates"] if coverage else len(ctx.search.candidates(
        filters.model_copy(update={"min_price": None, "max_price": None})))
    makes = sorted({row["make"] for row in ctx.search.candidates(filters)})
    ctx.state["last_total"] = result["total"]
    ctx.state["next_offset"] = args.offset + len(rows)
    return {
        "listings": rows,
        "total": result["total"],
        "priced": priced,
        "price_coverage": f"{priced} of {candidates} matching listings state an asking price.",
        "offset": args.offset,
        "has_more": args.offset + len(rows) < result["total"],
        "filters_applied": {key: value for key, value in filters.model_dump().items() if value not in (None, "", [], False)},
        "facets": {"makes": makes[:8], "body_types": sorted({row.get("body_type") for row in
                                                             ctx.search.candidates(filters)} - {None})},
    }


class DetailInput(BaseModel):
    listing_ids: list[int] = Field(min_length=1, max_length=6,
                                   description="Listing IDs such as [21]. Use #ID numbers from the buyer.")


class DetailOutput(BaseModel):
    listings: list[dict]


@register(
    "get_listing_details",
    "Read every verified extracted fact (with the seller's exact quote), the neutral summary and a description "
    "excerpt for 1–6 known listing IDs. Use it for 'tell me about #21' or a warranty/accident/mileage question. "
    "Never state a listing fact that is not in this result.",
    DetailInput, DetailOutput,
)
def get_listing_details(args: DetailInput, ctx: ToolContext):
    listings = []
    for identity in dict.fromkeys(args.listing_ids):
        row = ctx.listing(identity)
        listings.append({
            "id": row["id"], "name": name(row), "summary": row.get("summary", ""),
            "description_excerpt": row.get("description", "")[:1500],
            "facts": fact_payload(row), "bookable": row["managed"],
        })
    ctx.set_shown([ctx.search.get(identity) for identity in dict.fromkeys(args.listing_ids)])
    return {"listings": listings}


class CompareInput(BaseModel):
    listing_ids: list[int] = Field(min_length=2, max_length=4)
    aspects: list[str] = Field(default_factory=list, max_length=6,
                               description="Optional attributes, e.g. ['price','mileage','warranty','space'].")


class CompareOutput(BaseModel):
    listings: list[dict]
    spreads: dict
    notes: list[str]


@register(
    "compare_listings",
    "Build an aligned comparison for 2–4 listing IDs, including verified facts and measurable spreads. Use it "
    "for 'compare #12 and #60' or 'which of these two'. Do not use it for a single listing. Example: "
    "compare_listings(listing_ids=[12,60], aspects=['price','mileage','features']).",
    CompareInput, CompareOutput,
)
def compare_listings(args: CompareInput, ctx: ToolContext):
    rows = [ctx.listing(identity) for identity in dict.fromkeys(args.listing_ids)]
    listings = [{"id": row["id"], "name": name(row), "facts": fact_payload(row),
                 "summary": row.get("summary", "")} for row in rows]
    spreads, notes = {}, []
    for field in ("asking_price_aed", "mileage_km", "year"):
        values = [row[field] for row in rows if row.get(field) is not None]
        if len(values) >= 2:
            spreads[field] = max(values) - min(values)
        else:
            notes.append(f"{field} has fewer than two stated values, so no spread is available.")
    ctx.set_shown(rows)
    return {"listings": listings, "spreads": spreads, "notes": notes}


class StatsInput(ListingFilters):
    group_by: Literal["make", "body_type", "year", "fuel", "regional_spec"] = "make"


class StatsOutput(BaseModel):
    total: int
    groups: list[dict]
    overall: dict


@register(
    "inventory_stats",
    "Count listings and compute price, mileage and year ranges, grouped by make, body type, year, fuel or "
    "regional spec. Use for 'how many Mercedes' or 'what is the price range of SUVs'. Optional filters apply "
    "first. Example: inventory_stats(make='mercedes-benz', group_by='make').",
    StatsInput, StatsOutput,
)
def inventory_stats(args: StatsInput, ctx: ToolContext):
    filters = args.filters()
    rows = ctx.search.candidates(filters)
    groups = {}
    for row in rows:
        key = row.get(args.group_by)
        key = str(key) if key is not None else "not stated"
        groups.setdefault(key, []).append(row)

    def summary(values):
        prices = [row["asking_price_aed"] for row in values if row["asking_price_aed"] is not None]
        mileage = [row["mileage_km"] for row in values if row["mileage_km"] is not None]
        years = [row["year"] for row in values]
        return {"count": len(values), "priced": len(prices),
                "price_min": min(prices) if prices else None, "price_max": max(prices) if prices else None,
                "mileage_min": min(mileage) if mileage else None, "mileage_max": max(mileage) if mileage else None,
                "year_min": min(years) if years else None, "year_max": max(years) if years else None}

    output = [{"key": key, **summary(values)} for key, values in sorted(groups.items())]
    ctx.set_shown(rows)
    return {"total": len(rows), "groups": output, "overall": summary(rows)}


class SimilarInput(BaseModel):
    listing_id: int
    k: int = Field(default=4, ge=1, le=6)
    filters: ListingFilters | None = None


class SimilarOutput(BaseModel):
    source: dict
    listings: list[ListingRow]
    method: str


@register(
    "find_similar",
    "Find the k listings most similar to a known listing, optionally restricted by the same hard filters. Use "
    "when the exact car is unavailable or the buyer wants alternatives. Do not call it without a source ID. "
    "Example: find_similar(listing_id=12, k=3).",
    SimilarInput, SimilarOutput,
)
def find_similar(args: SimilarInput, ctx: ToolContext):
    source = ctx.listing(args.listing_id)
    filters = args.filters.filters() if args.filters else Filters()
    pool = [row for row in ctx.search.candidates(filters) if row["id"] != source["id"]]
    method = "embeddings"
    if ctx.search.vectors and source["id"] in ctx.search.vectors:
        vector = ctx.search.vectors[source["id"]]
        ranked = sorted(pool, key=lambda row: -float(ctx.search.vectors.get(row["id"], vector) @ vector)
                        if row["id"] in ctx.search.vectors else 0)
    else:
        method = "shared words"
        from cars.search import tokens
        source_terms = tokens(source.get("summary", "") + " " + " ".join(source.get("features", [])))
        ranked = sorted(pool, key=lambda row: -len(source_terms & tokens(
            row.get("summary", "") + " " + " ".join(row.get("features", [])))) or row["id"])
    rows = ranked[:args.k]
    ctx.set_shown(rows)
    return {"source": compact(source), "listings": [compact(row) for row in rows], "method": method}


class PricePositionInput(BaseModel):
    listing_id: int


class PricePositionOutput(BaseModel):
    listing_id: int
    asking_price_aed: int | None
    sample_size: int
    cohort: str
    median_aed: int | None
    min_aed: int | None
    max_aed: int | None
    difference_from_median: int | None
    position: str
    reliable: bool
    caveat: str


@register(
    "price_position",
    "Compare one listing's stated asking price with similar listings (same make and model, ±2 years, then wider "
    "same make cohorts). Returns the sample size and an explicit caveat when the sample is small. Use it for "
    "'is this a good price?'. Never present it as a valuation. Example: price_position(listing_id=12).",
    PricePositionInput, PricePositionOutput,
)
def price_position(args: PricePositionInput, ctx: ToolContext):
    row = ctx.listing(args.listing_id)
    price = row["asking_price_aed"]
    if price is None:
        return {"listing_id": row["id"], "asking_price_aed": None, "sample_size": 0, "cohort": "none",
                "median_aed": None, "min_aed": None, "max_aed": None, "difference_from_median": None,
                "position": "unknown", "reliable": False,
                "caveat": "This listing does not state an asking price, so there is nothing to compare."}
    tiers = [
        ("same make and model, ±2 years", Filters(make=row["make"], model=row["model"],
                                                   min_year=row["year"] - 2, max_year=row["year"] + 2)),
        ("same make, ±2 years", Filters(make=row["make"], min_year=row["year"] - 2, max_year=row["year"] + 2)),
        ("same body type, ±2 years", Filters(body_style=row.get("body_type"),
                                             min_year=row["year"] - 2, max_year=row["year"] + 2)
         if row.get("body_type") else Filters(min_year=row["year"] - 2, max_year=row["year"] + 2)),
    ]
    cohort, sample = "", []
    for label, filters in tiers:
        values = [candidate for candidate in ctx.search.candidates(filters) if
                  candidate["id"] != row["id"] and candidate["asking_price_aed"] is not None]
        cohort, sample = label, values
        if len(values) >= 3:
            break
    prices = sorted(candidate["asking_price_aed"] for candidate in sample)
    if not prices:
        return {"listing_id": row["id"], "asking_price_aed": price, "sample_size": 0, "cohort": cohort,
                "median_aed": None, "min_aed": None, "max_aed": None, "difference_from_median": None,
                "position": "unknown", "reliable": False,
                "caveat": "No comparable listing states a price, so I cannot position this one."}
    median = int(statistics_median(prices))
    difference = price - median
    position = "below" if difference < 0 else "above" if difference > 0 else "at"
    reliable = len(prices) >= 3
    return {"listing_id": row["id"], "asking_price_aed": price, "sample_size": len(prices), "cohort": cohort,
            "median_aed": median, "min_aed": min(prices), "max_aed": max(prices),
            "difference_from_median": difference, "position": position, "reliable": reliable,
            "caveat": (f"Based on {len(prices)} comparable listings; this is a rough positioning, not a valuation."
                       if reliable else
                       f"Only {len(prices)} comparable listing(s) state a price. That sample is too small to judge.")}


def statistics_median(values):
    ordered = sorted(values)
    middle = len(ordered) // 2
    return ordered[middle] if len(ordered) % 2 else (ordered[middle - 1] + ordered[middle]) / 2


class PresentInput(BaseModel):
    listing_ids: list[int] = Field(min_length=1, max_length=12)
    layout: Literal["cards", "comparison", "none"] = "cards"


class PresentOutput(BaseModel):
    shown: bool
    layout: str
    count: int


@register(
    "present_listings",
    "Tell the UI which listings to render under the answer: cards, a comparison table, or none. Use cards for "
    "discovery, comparison for 2–4 cars compared across several attributes, and none when the buyer asks for "
    "'just text' or 'no cards' in any wording. It does not fetch data; use IDs already returned by another tool. "
    "Example: present_listings(listing_ids=[12,20,60], layout='cards').",
    PresentInput, PresentOutput,
)
def present_listings(args: PresentInput, ctx: ToolContext):
    if args.layout == "none":
        ctx.presented = {"listings": [], "layout": "none"}
        return {"shown": False, "layout": "none", "count": 0}
    rows = []
    for identity in dict.fromkeys(args.listing_ids):
        row = ctx.listing(identity)
        rows.append({**compact(row, excerpt=True), "photo_url": row.get("photo_url", ""),
                     "managed": row["managed"], "evidence": row.get("evidence", {}),
                     "description": row.get("description", ""), "monthly_instalment_aed":
                     row.get("monthly_instalment_aed")})
    ctx.presented = {"listings": rows, "layout": args.layout}
    return {"shown": True, "layout": args.layout, "count": len(rows)}
