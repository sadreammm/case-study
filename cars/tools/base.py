"""Shared tool scaffolding: typed inputs/outputs, context and safe execution."""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from typing import Any, Callable

from pydantic import BaseModel, ConfigDict, ValidationError

from cars.inventory import public_text
from cars.search import Filters


class ToolError(Exception):
    """A tool failure the model can recover from. Never escapes as a 500."""


@dataclass
class ToolContext:
    token: str
    session: str
    request_id: str
    search: Any
    store: Any
    state: dict
    profile: dict
    shown_ids: list[int] = field(default_factory=list)
    presented: dict | None = None
    tool_success: set[str] = field(default_factory=set)
    numbers: set[float] = field(default_factory=set)
    citations: set[int] = field(default_factory=set)
    notes: list[str] = field(default_factory=list)
    results: list = field(default_factory=list)
    tool_results: dict[str, list] = field(default_factory=dict)
    # The buyer's latest message. When set, token-consuming tools also check that it really confirms.
    message: str | None = None
    # True once a tool in *this* turn chose which listings are on screen (so stale cards are never re-shown).
    turn_shown_ids: list[int] = field(default_factory=list)

    def listing(self, identity: int):
        row = self.search.get(int(identity))
        if row is None:
            valid = sorted(self.search.terms)
            raise ToolError(f"Listing #{identity} does not exist. Valid IDs are {valid[0]}–{valid[-1]}.")
        return row

    def set_shown(self, rows):
        self.shown_ids = [row["id"] for row in rows]
        self.turn_shown_ids = self.shown_ids.copy()
        self.state.update(shown=self.shown_ids, focus=rows[0]["id"] if len(rows) == 1 else None)
        if rows:
            self.state["last_filters"] = self.state.get("filters")

    def record_numbers(self, payload):
        def walk(value):
            if isinstance(value, bool) or value is None:
                return
            if isinstance(value, (int, float)):
                self.numbers.add(float(value))
            elif isinstance(value, str):
                import re
                for match in re.finditer(r"\d[\d,]*(?:\.\d+)?", value):
                    try:
                        self.numbers.add(float(match.group().replace(",", "")))
                    except ValueError:
                        pass
            elif isinstance(value, dict):
                for item in value.values():
                    walk(item)
            elif isinstance(value, list):
                for item in value:
                    walk(item)
        walk(payload)


class ToolOutput(BaseModel):
    model_config = ConfigDict(extra="allow")


@dataclass(frozen=True)
class Tool:
    name: str
    description: str
    input: type[BaseModel]
    output: type[BaseModel]
    handler: Callable[[BaseModel, ToolContext], Any]
    status: Callable[[dict], str] | None = None


REGISTRY: dict[str, Tool] = {}


def register(name, description, input_model, output_model, status=None):
    def decorate(function):
        REGISTRY[name] = Tool(name, description, input_model, output_model, function, status)
        return function
    return decorate


def clean_schema(node, definitions=None, *, standard=False):
    """Inline Pydantic references and adapt the schema to the provider."""
    root = node
    definitions = definitions or root.get("$defs", {})

    def walk(value):
        if isinstance(value, list):
            return [walk(item) for item in value]
        if not isinstance(value, dict):
            return value
        if "$ref" in value:
            return walk(definitions.get(value["$ref"].rsplit("/", 1)[-1], {}))
        value = {key: walk(item) for key, item in value.items() if key not in {
            "$defs", "default", "maxLength", "maximum", "minimum", "maxItems", "minLength", "title", "format"
        }}
        if standard:
            return value
        if value.get("type") == "object" and isinstance(value.get("properties"), dict):
            value["required"] = list(value["properties"])
        if "anyOf" in value:
            options = value.pop("anyOf")
            nullable = any(isinstance(option, dict) and option.get("type") == "null" for option in options)
            concrete = [option for option in options if not (isinstance(option, dict) and option.get("type") == "null")]
            if len(concrete) == 1:
                value.update(concrete[0])
                if nullable:
                    value["nullable"] = True
                return value
            value["anyOf"] = concrete
        return value

    return walk(node)


def gemini_schema(node):
    node = clean_schema(node)

    def walk(value):
        if isinstance(value, list):
            return [walk(item) for item in value]
        if not isinstance(value, dict):
            return value
        value = {key: walk(item) for key, item in value.items() if key not in {
            "additionalProperties", "exclusiveMinimum", "exclusiveMaximum", "multipleOf", "const"
        }}
        if isinstance(value.get("type"), str):
            value["type"] = value["type"].upper()
        if isinstance(value.get("properties"), dict):
            value["propertyOrdering"] = list(value["properties"])
        return value

    return walk(node)


def claude_tools(tools):
    return [{"name": tool.name, "description": tool.description,
             "input_schema": clean_schema(tool.input.model_json_schema())} for tool in tools]


def gemini_tools(tools):
    return [{"name": tool.name, "description": tool.description,
             "parameters": gemini_schema(tool.input.model_json_schema())} for tool in tools]


async def execute(name: str, arguments: dict, ctx: ToolContext):
    tool = REGISTRY.get(name)
    if tool is None:
        return {"error": f"Unknown tool {name!r}. Use one of: {', '.join(sorted(REGISTRY))}."}, True
    try:
        parsed = tool.input.model_validate(arguments or {})
    except ValidationError as error:
        details = "; ".join(f"{'.'.join(map(str, item['loc']))}: {item['msg']}" for item in error.errors()[:4])
        return {"error": f"Invalid arguments for {name}: {details}"}, True
    try:
        result = tool.handler(parsed, ctx)
        if hasattr(result, "__await__"):
            result = await result
        if isinstance(result, BaseModel):
            result = result.model_dump(mode="json", exclude_none=True)
        if not isinstance(result, dict):
            result = {"result": result}
        ctx.record_numbers(result)
        ctx.tool_success.add(name)
        ctx.results.append(result)
        ctx.tool_results.setdefault(name, []).append(result)
        return result, False
    except ToolError as error:
        return {"error": str(error)}, True
    except Exception as error:  # tool bugs become data for the model, never a 500
        return {"error": f"{name} could not complete ({type(error).__name__}). Try a simpler request."}, True


def compact(row, *, excerpt=False):
    payload = {
        "id": row["id"], "title": row["title"], "year": row["year"],
        "make": row["make"], "model": row["model"], "trim": row["trim"],
        "asking_price_aed": row["asking_price_aed"], "monthly_instalment_aed": row.get("monthly_instalment_aed"),
        "mileage_km": row["mileage_km"], "body_type": row.get("body_type"), "fuel": row.get("fuel"),
        "transmission": row.get("transmission"), "regional_spec": row.get("regional_spec"),
        "exterior_colour": row.get("exterior_colour"), "features": row.get("features", []),
        "bookable": row["managed"], "summary": row.get("summary", ""),
    }
    if excerpt:
        payload["description_excerpt"] = public_text(row.get("description", ""))[:700]
    return {key: value for key, value in payload.items() if value is not None}


def filters_from(values: dict) -> Filters:
    return Filters.model_validate(values)


def fact_payload(row):
    """All verified facts with their seller quotes."""
    evidence = row.get("evidence", {})
    facts = {}
    for key, fact in evidence.items():
        if key in {"price", "mileage", "monthly", "features"}:
            continue
        if isinstance(fact, dict) and "value" in fact:
            facts[key] = {"value": fact["value"], "quote": fact.get("quote", "")}
    for key, alias in (("asking_price_aed", "price"), ("mileage_km", "mileage"),
                       ("monthly_instalment_aed", "monthly")):
        if fact := evidence.get(alias):
            facts[key] = {"value": fact["value"], "quote": fact.get("quote", "")}
    if features := evidence.get("features"):
        facts["features"] = features.get("items", [])
    return facts


AFFIRM = re.compile(
    r"\b(?:yes|yep|yeah|yup|sure|ok|okay|confirm(?:ed)?|go ahead|please do|do it|book it|proceed|sounds good|"
    r"that works|perfect|correct|absolutely|definitely|go for it|let'?s do it|alright|great)\b|نعم|أكد|اكد|تمام|موافق",
    re.I)
NEGATE = re.compile(r"\b(?:no(?!\s+problem)|nope|don'?t|do not|not yet|wait|stop|never ?mind|hold on)\b", re.I)
CONFIRM_HINT = ("The buyer's latest message does not clearly confirm the proposal. Ask them to reply 'yes' to the "
                "exact listing and time. The confirmation token stays valid.")


def buyer_confirmed(message):
    """Server-side guard: a token is only spent when the buyer's own message says yes.

    ``None`` means no message is attached (direct tool tests), so the guard is skipped.
    """
    if message is None:
        return True
    return bool(AFFIRM.search(message)) and not NEGATE.search(message)


def describe_search(filters):
    """A short human label for a search, saved to the buyer's profile so a later chat can recall it."""
    parts = []
    if filters.exterior_colour:
        parts.append(filters.exterior_colour)
    if filters.body_style:
        parts.append("SUV" if filters.body_style == "suv" else filters.body_style)
    if filters.fuel:
        parts.append(filters.fuel)
    if filters.transmission:
        parts.append(filters.transmission)
    makes = filters.makes or ([filters.make] if filters.make else [])
    if makes:
        parts.append(" or ".join(make.title() for make in makes))
    if filters.model:
        parts.append(filters.model.upper() if len(filters.model) <= 3 else filters.model.title())
    if filters.regional_spec:
        parts.append(f"{filters.regional_spec.upper() if len(filters.regional_spec) <= 3 else filters.regional_spec.title()} spec")
    if filters.min_year or filters.max_year:
        start, end = filters.min_year, filters.max_year
        parts.append(str(start) if start == end else f"{start}–{end}" if start and end
                     else f"{start} or newer" if start else f"{end} or older")
    if filters.max_price is not None:
        parts.append(("under" if filters.max_price_exclusive else "up to") + f" AED {filters.max_price:,}")
    if filters.min_price is not None:
        parts.append(f"from AED {filters.min_price:,}")
    if filters.max_mileage is not None:
        parts.append(f"under {filters.max_mileage:,} km")
    if filters.required_features:
        parts.append("with " + ", ".join(feature.replace("_", " ") for feature in filters.required_features))
    if filters.preference:
        parts.append(f"({filters.preference.strip()[:50]})")
    if filters.excluded_makes:
        parts.append("excluding " + ", ".join(make.title() for make in filters.excluded_makes))
    return " ".join(parts)[:140]


def price_text(value):
    return f"AED {value:,}" if value is not None else "not stated"


def mileage_text(row):
    value = row.get("mileage_km")
    return f"{value:,} km" if value is not None else "not stated"


def name(row):
    return f'{row["year"]} {row["make"].title()} {row["model"].upper() if len(row["model"]) <= 3 else row["model"].title()} (#{row["id"]})'
