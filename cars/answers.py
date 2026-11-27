"""Tool-calling and prose generation over the records resolved for one chat turn."""

import asyncio
import json
import logging
import re
import time
from itertools import combinations
from pathlib import Path

import httpx
from pydantic import BaseModel, ConfigDict, Field, ValidationError

from cars.evidence import EQUIPMENT, comparison_facts, identity, listing_evidence, lists_equipment


LOG = logging.getLogger("uvicorn.error")
SYSTEM = Path(__file__).with_name("answer_prompt.md").read_text(encoding="utf-8")
LISTING_REF = re.compile(r"(?:#\s*|\blisting\s+)(\d+)\b", re.I)
NUMBER = re.compile(r"\d+(?:,\d{3})*(?:\.\d+)?(?:k\b)?", re.I)
EQUIPMENT_CLAIM = re.compile(r"\b(?:equipped with|comes with|fitted with|features|includes)\s+([^.;!?]+)", re.I)
QUOTED = re.compile(r'[“"]([^”"\n]+)[”"]')


class EvidenceArguments(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    listing_ids: list[int] = Field(min_length=1, max_length=6)


DECLARATIONS = [
    {"name": name, "description": description, "parameters": {
        "type": "OBJECT", "properties": {"listing_ids": {"type": "ARRAY", "items": {"type": "INTEGER"}}},
        "required": ["listing_ids"],
    }}
    for name, description in (
        ("read_listing_evidence", "Read seller descriptions, equipment, stated trim, and source quotes for the given listing IDs."),
        ("compare_listing_facts", "Read normalized prices, mileage, warranty wording, and demo-viewing eligibility for the given listings."),
    )
]


def numbers(value):
    return {float(match[0].rstrip("kK").replace(",", "")) * (1000 if match[0][-1].casefold() == "k" else 1)
            for match in NUMBER.finditer(value)}


def supported_equipment(section, facts):
    notes = " ".join(facts.get(key, "") for key in ("seller_title", "seller_description")).casefold()
    for pattern in EQUIPMENT.values():
        if lists_equipment(section, pattern) and not lists_equipment(notes, pattern):
            return False
    if re.search(r"\bwarranty\b", section, re.I):
        wording = facts.get("warranty_wording") or ""
        # Quote the seller's terms verbatim so "available" cannot turn into "included".
        if not wording or wording.casefold() not in {quote.casefold() for quote in QUOTED.findall(section)}:
            return False
        if re.search(r"\bwarranty\b", QUOTED.sub("", section), re.I):
            return False
    for match in EQUIPMENT_CLAIM.finditer(section):
        phrase = match[1].strip().casefold()
        residual = phrase
        for pattern in EQUIPMENT.values():
            if lists_equipment(notes, pattern):
                residual = pattern.sub("", residual)
        residual = re.sub(r"\b(?:and|as well as|front|rear|factory|standard|a|an|the)\b|[, *]", "", residual)
        if residual and phrase not in notes:
            return False
    return True


def valid_answer(text, payload, grounded, rows, kind):
    if not 30 <= len(text) <= 2200 or re.search(r"https?://|www\.|<[^>]+>|```|\b(?:booking|reservation) (?:is |was )?confirmed\b", text, re.I):
        return False
    cited = {int(match[1]) for match in LISTING_REF.finditer(text)}
    if not cited or not cited <= grounded:
        return False
    if kind in {"comparison", "evidence"} and cited != set(rows):
        return False
    evidence_numbers = numbers(json.dumps(payload, ensure_ascii=False))
    for field in ("asking_price_aed", "mileage_km"):
        known = [rows[identity][field] for identity in grounded if rows[identity][field] is not None]
        evidence_numbers.update(abs(left - right) for left, right in combinations(known, 2))
    exposed = {}
    for result in payload.get("results", []) if isinstance(payload, dict) else []:
        for facts in result.get("listings", []):
            exposed.setdefault(facts["id"], {}).update(facts)
    references = set()
    for section in re.split(r'(?<=[.!?])\s+(?=[^”"])|\n', text):
        if not section.strip():
            continue
        references = {int(match[1]) for match in LISTING_REF.finditer(section)}
        vehicle_names = {identity for identity, row in rows.items() if any(
            re.search(rf"\b{re.escape(row[key])}\b", section, re.I) for key in ("make", "model")
            if row.get(key) and len(row[key]) > 2
        )}
        claim_scope = references | vehicle_names or grounded
        if any(not supported_equipment(section, exposed.get(identity, {})) for identity in claim_scope):
            return False
        if len(references) != 1 or re.search(r"\b(?:difference|more|less|cheaper|under|spread|above|below|gap)\b", section, re.I):
            continue
        row = rows[next(iter(references))]
        for pattern, field in ((r"\bAED\s*(\d[\d,]*(?:\.\d+)?k?)|\b(\d[\d,]*(?:\.\d+)?k?)\s*AED\b", "asking_price_aed"),
                               (r"\b(\d[\d,]*(?:\.\d+)?k?)\s*(?:kms?|kilometres?|kilometers?)\b", "mileage_km")):
            if re.search(r"\b(?:per month|monthly|installments?|instalments?)\b", section, re.I) and field == "asking_price_aed":
                continue
            stated = {value for match in re.finditer(pattern, section, re.I) for value in numbers(match[0])}
            if stated and stated != {row[field]}:
                return False
    # The buyer's request is deliberately excluded from the numeric evidence.
    return numbers(text) <= evidence_numbers


class AnswerAgent:
    def __init__(self, gemini, *, cooldown, transport=None):
        self.gemini = gemini
        self.cooldown = cooldown
        self.transport = transport

    async def write(self, message, listings, *, kind, search_summary=None):
        if not self.gemini or time.perf_counter() < self.cooldown.get("gemini", 0):
            return None
        key, model = self.gemini
        rows = {row["id"]: row for row in listings[:6]}
        scope = {"question": message, "task": kind, "cars": [{"id": i, "car": identity(row)} for i, row in rows.items()],
                 "search": search_summary}
        contents = [{"role": "user", "parts": [{"text": json.dumps(scope, ensure_ascii=False)}]}]
        grounded, read_descriptions, tool_names, results = set(), set(), [], []
        url = f"https://generativelanguage.googleapis.com/v1beta/models/{model}:generateContent"
        try:
            async with asyncio.timeout(20), httpx.AsyncClient(timeout=httpx.Timeout(9, connect=4), transport=self.transport) as client:
                for mode in ("ANY", "AUTO", "NONE"):
                    calling = {"mode": mode}
                    if mode == "ANY" and kind == "evidence":
                        calling["allowedFunctionNames"] = ["read_listing_evidence"]
                    body = {
                        "systemInstruction": {"parts": [{"text": SYSTEM}]}, "contents": contents,
                        "tools": [{"functionDeclarations": DECLARATIONS}],
                        "toolConfig": {"functionCallingConfig": calling},
                        "generationConfig": {"temperature": 0.25, "maxOutputTokens": 800},
                    }
                    response = await client.post(url, headers={"x-goog-api-key": key}, json=body)
                    if response.status_code in {500, 502, 503, 504}:
                        await asyncio.sleep(0.5)
                        response = await client.post(url, headers={"x-goog-api-key": key}, json=body)
                    response.raise_for_status()
                    candidate = response.json()["candidates"][0]
                    if candidate.get("finishReason", "STOP") != "STOP":
                        return None
                    content = candidate["content"]
                    calls = [part["functionCall"] for part in content["parts"] if "functionCall" in part]
                    if not calls:
                        text = "".join(part.get("text", "") for part in content["parts"] if not part.get("thought")).strip()
                        if kind == "evidence" and read_descriptions != set(rows):
                            LOG.info("answer_generation outcome=fallback reason=incomplete_listing_evidence")
                            return None
                        context = {"results": results, "search": search_summary, "count": len(rows)}
                        if valid_answer(text, context, grounded, rows, kind):
                            return text, tool_names
                        if mode != "AUTO" or not grounded or (kind == "comparison" and grounded != set(rows)):
                            LOG.info("answer_generation outcome=fallback reason=evidence_validation")
                            return None
                        contents.extend([content, {"role": "user", "parts": [{"text":
                            "Revise the draft using only the tool results above. Cite each requested listing as #ID. "
                            "Keep the prices and odometer readings attached to their own listings and omit uncertain numbers."}]}])
                        continue
                    if mode == "NONE" or len(calls) > 4:
                        return None
                    outputs = []
                    for call in calls:
                        name = call["name"]
                        if name not in {"read_listing_evidence", "compare_listing_facts"}:
                            return None
                        ids = list(dict.fromkeys(EvidenceArguments.model_validate(call.get("args")).listing_ids))
                        if any(identity not in rows for identity in ids):
                            return None
                        selected = [rows[identity] for identity in ids]
                        if name == "read_listing_evidence":
                            data = {"listings": [listing_evidence(row) for row in selected]}
                            read_descriptions.update(ids)
                        else:
                            data = comparison_facts(selected)
                        function_response = {"name": name, "response": data}
                        if call.get("id"):
                            function_response["id"] = call["id"]
                        outputs.append({"functionResponse": function_response})
                        results.append(data)
                        tool_names.append(name)
                        grounded.update(ids)
                    # Replay Gemini's model parts unchanged, including its thought signatures.
                    contents.extend([content, {"role": "user", "parts": outputs}])
        except (httpx.HTTPError, TimeoutError, KeyError, IndexError, TypeError, ValueError, ValidationError) as error:
            if isinstance(error, httpx.HTTPStatusError) and error.response.status_code == 429:
                self.cooldown["gemini"] = time.perf_counter() + 15
            outcome = error.response.status_code if isinstance(error, httpx.HTTPStatusError) else type(error).__name__
            LOG.warning("answer_generation outcome=fallback reason=%s", outcome)
        return None
