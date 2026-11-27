import hashlib
import logging
import math
import os
import re
import tempfile
import threading
import time
from collections import Counter, OrderedDict
from contextlib import closing
from importlib.metadata import version as package_version
from pathlib import Path
from typing import Literal

import numpy as np
from httpx import HTTPError
from pydantic import BaseModel, ConfigDict, Field, model_validator

from cars.inventory import connect, listing_payload, search_text

LOG = logging.getLogger("uvicorn.error")
MODEL = "BAAI/bge-small-en-v1.5"
STOP = {"a", "an", "the", "with", "for", "to", "of", "and", "or", "car", "cars", "show", "me", "find", "want", "some", "something", "preferably", "ideally"}
ALIASES = {"rolls royce": "rolls-royce", "rollsroyce": "rolls-royce", "merc": "mercedes-benz", "mercedes": "mercedes-benz", "vw": "volkswagen", "landrover": "land rover"}
BODY_STYLE = re.compile(r"\b(suv|sedan|hatchback|convertible)s?\b", re.I)
Feature = Literal["apple_carplay", "parking_sensors", "reversing_camera", "ventilated_seats", "heated_seats", "night_vision"]
FEATURE_LABELS = {"apple_carplay": "Apple CarPlay", "parking_sensors": "parking sensors", "reversing_camera": "reversing camera",
                  "ventilated_seats": "ventilated seats", "heated_seats": "heated seats", "night_vision": "night vision"}
FEATURE_PATTERNS = {
    "apple_carplay": re.compile(r"\b(?:apple\s+)?car[ -]?play\b", re.I),
    "parking_sensors": re.compile(r"\bpark(?:ing)?[ -]+sensors?\b", re.I),
    "reversing_camera": re.compile(r"\b(?:revers(?:e|ing)|rear[ -]?(?:view)?|back[ -]?up)\s+cameras?\b", re.I),
    "ventilated_seats": re.compile(r"\bventilated seats?\b", re.I),
    "heated_seats": re.compile(r"\bheated seats?\b", re.I),
    "night_vision": re.compile(r"\bnight[ -]vision\b", re.I),
}


def tokens(text):
    return set(re.findall(r"[a-z0-9]+", text.casefold())) - STOP


def mentions_feature(text, feature):
    return any(not re.search(r"\b(?:no|without|lacks?)\s+(?:factory\s+)?$", text[max(0, match.start() - 25):match.start()], re.I)
               for match in FEATURE_PATTERNS[feature].finditer(text))


class Filters(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)
    make: str | None = Field(default=None, max_length=60)
    makes: list[str] = Field(default_factory=list, max_length=5)
    excluded_makes: list[str] = Field(default_factory=list, max_length=5)
    model: str | None = Field(default=None, max_length=60)
    min_year: int | None = Field(default=None, ge=1886, le=2100)
    max_year: int | None = Field(default=None, ge=1886, le=2100)
    min_price: int | None = Field(default=None, ge=0, le=1_000_000_000)
    max_price: int | None = Field(default=None, ge=0, le=1_000_000_000)
    max_price_exclusive: bool = False
    max_mileage: int | None = Field(default=None, ge=0, le=10_000_000)
    managed_only: bool = False
    body_style: Literal["suv", "sedan", "hatchback", "convertible", "coupe", "pickup", "van"] | None = None
    exterior_colour: str | None = Field(default=None, pattern=r"^(black|white|red|blue|silver|grey|green|brown|beige|gold|orange|yellow|purple|burgundy)$")
    fuel: Literal["petrol", "diesel", "hybrid", "electric"] | None = None
    transmission: Literal["automatic", "manual"] | None = None
    regional_spec: Literal["gcc", "us", "japanese", "european", "other"] | None = None
    required_features: list[Feature] = Field(default_factory=list, max_length=6)
    preference: str = Field(default="", max_length=500)
    sort: Literal["relevance", "price", "price_desc", "newest", "oldest", "mileage"] = "relevance"

    @model_validator(mode="after")
    def coherent_ranges(self):
        for low, high in ((self.min_price, self.max_price), (self.min_year, self.max_year)):
            if low is not None and high is not None and low > high:
                raise ValueError("minimum exceeds maximum")
        return self


class LocalEmbedder:
    def __init__(self, folder, download=False):
        from fastembed import TextEmbedding

        self.version = f"{MODEL}:{package_version('fastembed')}"
        self.name = MODEL
        self.model = TextEmbedding(MODEL, cache_dir=str(folder), local_files_only=not download, threads=2)
        self.lock = threading.Lock()

    def __call__(self, texts, *, query=False):
        with self.lock:
            vectors = np.asarray(list(self.model.query_embed(texts) if query else self.model.passage_embed(texts)))
        return vectors / np.maximum(np.linalg.norm(vectors, axis=1, keepdims=True), 1e-9)


def embedding_text(row):
    summary = row.get("summary") or ""
    features = ", ".join(row.get("features") or [])
    return " ".join(part for part in (row["title"], summary, features) if part)[:1600]


class Search:
    def __init__(self, database, version, embedder=None, cache_threshold=0.96):
        self.database = database
        self.embedder = embedder
        self.cache_threshold = cache_threshold
        self.cache = OrderedDict()
        self.lock = threading.Lock()
        self.vectors = {}
        with closing(connect(database)) as db:
            catalog = [listing_payload(row) for row in db.execute("SELECT * FROM inventory ORDER BY id")]
        self.terms = {row["id"]: tokens(search_text(row) + " " + row.get("summary", "") + " " + " ".join(row.get("features", [])))
                      for row in catalog}
        counts = Counter(token for terms in self.terms.values() for token in terms)
        self.idf = {token: math.log((len(catalog) + 1) / count) for token, count in counts.items()}
        self.makes = sorted({row["make"] for row in catalog}, key=lambda value: (-len(value), value))
        self.models = sorted({(row["make"], row["model"]) for row in catalog}, key=lambda item: (-len(item[1]), item))
        if embedder:
            key = hashlib.sha256(f"{version}:{embedder.version}:listing-summary-v2".encode()).hexdigest()[:20]
            target = Path(database).parent / f"vectors-{key}.npy"
            if target.exists():
                matrix = np.load(target, allow_pickle=False)
                if matrix.ndim != 2 or matrix.shape[0] != len(catalog) or not np.isfinite(matrix).all():
                    raise ValueError("Invalid embedding matrix")
            else:
                matrix = embedder([embedding_text(row) for row in catalog])
                with tempfile.NamedTemporaryFile(dir=target.parent, delete=False) as handle:
                    candidate = Path(handle.name)
                    np.save(handle, matrix, allow_pickle=False)
                try:
                    os.replace(candidate, target)
                finally:
                    candidate.unlink(missing_ok=True)
            self.vectors = dict(zip([row["id"] for row in catalog], matrix, strict=True))

    def get(self, identity):
        with closing(connect(self.database)) as db:
            row = db.execute("SELECT * FROM inventory WHERE id = ?", (identity,)).fetchone()
        return listing_payload(row) if row else None

    def candidates(self, filters):
        where, args = [], []
        if filters.managed_only:
            where.append("managed = 1")
        if filters.makes:
            where.append("make IN (" + ",".join("?" for _ in filters.makes) + ")")
            args.extend(ALIASES.get(value.casefold(), value.casefold()) for value in filters.makes)
        if filters.excluded_makes:
            where.append("make NOT IN (" + ",".join("?" for _ in filters.excluded_makes) + ")")
            args.extend(ALIASES.get(value.casefold(), value.casefold()) for value in filters.excluded_makes)
        for column, value in (("make", filters.make), ("model", filters.model)):
            if value:
                where.append(f"{column} = ?")
                args.append(ALIASES.get(value.casefold(), value.casefold()) if column == "make" else value.casefold())
        for field, operator, value in (
            ("year", ">=", filters.min_year), ("year", "<=", filters.max_year),
            ("asking_price_aed", ">=", filters.min_price),
            ("asking_price_aed", "<" if filters.max_price_exclusive else "<=", filters.max_price),
            ("mileage_km", "<=", filters.max_mileage),
            ("body_type", "=", filters.body_style), ("exterior_colour", "=", filters.exterior_colour),
            ("fuel", "=", filters.fuel), ("transmission", "=", filters.transmission),
            ("regional_spec", "=", filters.regional_spec),
        ):
            if value is not None:
                where.append(f"{field} {operator} ?")
                args.append(value)
        clause = " WHERE " + " AND ".join(where) if where else ""
        with closing(connect(self.database)) as db:
            rows = [listing_payload(row) for row in db.execute(
                "SELECT * FROM inventory" + clause + " ORDER BY id", args
            )]
        if filters.body_style:
            rows = [row for row in rows if filters.body_style == row.get("body_type") or (
                not row.get("body_type") and filters.body_style in {
                    match[1].casefold() for match in BODY_STYLE.finditer(search_text(row))
                })]
        if filters.required_features:
            rows = [row for row in rows if all(
                feature.replace("_", " ") in {name.casefold() for name in row.get("features", [])}
                or mentions_feature(row["title"] + "\n" + row["description"], feature)
                for feature in filters.required_features
            )]
        if filters.exterior_colour:
            rows = [row for row in rows if (row.get("exterior_colour") or
                                            row["evidence"].get("exterior_colour", {}).get("value")) == filters.exterior_colour]
        return rows

    def run(self, filters, *, limit=3, offset=0, semantic=True, use_cache=True):
        rows = self.candidates(filters)
        coverage = {}
        if filters.min_price is not None or filters.max_price is not None:
            candidates = self.candidates(filters.model_copy(update={"min_price": None, "max_price": None}))
            coverage = {"price_coverage": {"priced": sum(row["asking_price_aed"] is not None for row in candidates),
                                          "candidates": len(candidates)}}
        term = filters.preference.casefold().strip()
        hits = "bypass"
        if filters.sort != "relevance":
            field = {"price": "asking_price_aed", "price_desc": "asking_price_aed", "newest": "year",
                     "oldest": "year", "mileage": "mileage_km"}[filters.sort]
            direction = -1 if filters.sort in {"newest", "price_desc"} else 1
            rows.sort(key=lambda row: (row[field] is None, (row[field] or 0) * direction, row["id"]))
        elif rows and term:
            rows, hits = self.rank(rows, term, filters, semantic=semantic, use_cache=use_cache)
        return {"listings": rows[offset:offset + limit], "total": len(rows), "cache": hits, **coverage}

    def rank(self, rows, term, filters, *, semantic, use_cache):
        ids = [row["id"] for row in rows]
        indexed = {row["id"]: row for row in rows}
        bucket = filters.model_dump_json(exclude={"preference"})
        dense_enabled = bool(self.embedder and semantic)
        now = time.monotonic()
        if use_cache:
            exact_key = (bucket, term, dense_enabled)
            with self.lock:
                cached = self.cache.get(exact_key)
                if cached and cached[0] > now:
                    self.cache.move_to_end(exact_key)
                    return [indexed[identity] for identity in cached[2] if identity in indexed], "exact"
        query = None
        if dense_enabled:
            try:
                query = self.embedder([term], query=True)[0]
                if query.shape != next(iter(self.vectors.values())).shape:
                    raise ValueError("Query and index dimensions differ")
            except (HTTPError, RuntimeError, ValueError, OSError) as error:
                query = None
                LOG.warning("Query embedding failed (%s); using lexical ranking", type(error).__name__)
        key = (bucket, term, query is not None)
        if use_cache and query is not None:
            with self.lock:
                for candidate_key in reversed(self.cache):
                    group, _, is_dense = candidate_key
                    expiry, previous, order = self.cache[candidate_key]
                    if expiry <= now or group != bucket or is_dense != (query is not None):
                        continue
                    if candidate_key == key or (
                        query is not None and previous is not None
                        and float(query @ previous) >= self.cache_threshold
                        and tokens(term) == tokens(candidate_key[1])
                        and not tokens(term) & {"without", "no", "not", "except", "only"}
                    ):
                        self.cache.move_to_end(candidate_key)
                        if candidate_key != key:
                            self.cache_result(key, now, previous, order)
                        return [indexed[identity] for identity in order if identity in indexed], (
                            "exact" if candidate_key == key else "semantic"
                        )
        query_terms = tokens(term)
        lexical = {identity: sum(self.idf[token] for token in query_terms & self.terms[identity]) for identity in ids}
        ranks = sorted((identity for identity in ids if lexical[identity]), key=lambda i: (-lexical[i], i))
        scores = {identity: 1 / (20 + rank) for rank, identity in enumerate(ranks)}
        if query is not None:
            dense = sorted(ids, key=lambda i: (-float(self.vectors[i] @ query), i))
            for rank, identity in enumerate(dense):
                scores[identity] = scores.get(identity, 0) + 1 / (20 + rank)
        order = sorted(ids, key=lambda i: (-scores.get(i, 0), i))
        if use_cache:
            with self.lock:
                self.cache_result(key, now, query, order)
        return [indexed[identity] for identity in order], "miss" if use_cache else "bypass"

    def cache_result(self, key, now, query, order):
        self.cache[key] = (now + 600, query, order)
        self.cache.move_to_end(key)
        if len(self.cache) > 128:
            self.cache.popitem(last=False)
