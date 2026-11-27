import json
import os

import pytest

from cars.extraction import Extractor, ListingExtraction, normalise_whitespace
from cars.inventory import connect, import_inventory, listing_payload
from support import WORKBOOK

# Hand-labelled reference set. Values are the facts the seller actually states.
REFERENCE = {
    3: {"price": 119_750, "mileage": 68_000, "spec": "gcc", "body": "suv"},
    6: {"price": None, "mileage": 120_000, "spec": "gcc"},
    12: {"price": 35_000, "mileage": None, "spec": "gcc"},
    15: {"price": 1_349_999, "mileage": 18_845, "colour": "black"},
    16: {"price": None, "mileage": None, "colour": "red"},
    20: {"price": 21_500, "mileage": 164_000, "colour": "silver", "body": "convertible"},
    21: {"price": None, "mileage": 142_774, "colour": "black", "spec": "japanese", "body": "suv"},
    32: {"price": 70_000, "mileage": 100_271},
    44: {"price": 159_750, "mileage": 102_000, "spec": "gcc", "body": "suv"},
    60: {"price": 32_000, "mileage": 36_000, "spec": "us"},
    61: {"price": 36_999, "mileage": 169_859, "colour": "blue", "spec": "us"},
    65: {"price": None, "mileage": 71_000},
    66: {"price": 79_999, "spec": "gcc"},
    77: {"price": None, "mileage": 98_000, "spec": "us"},
    79: {"price": None, "mileage": 73_000, "spec": "gcc"},
    92: {"price": None, "mileage": 23_900, "colour": "white", "spec": "japanese"},
    97: {"price": 299_000, "mileage": 65_699, "body": "convertible"},
}


@pytest.fixture(scope="module")
def extracted(tmp_path_factory):
    path = tmp_path_factory.mktemp("extraction") / "cars.sqlite3"
    import_inventory(WORKBOOK, path, frozenset({4, 12, 80}))
    with connect(path) as db:
        rows = {row["id"]: listing_payload(row) for row in db.execute("SELECT * FROM inventory")}
    return rows


def test_reference_precision_and_mileage_recall(extracted):
    correct = total = 0
    mileage_expected = mileage_found = 0
    for identity, expected in REFERENCE.items():
        row = extracted[identity]
        for field, column in (("price", "asking_price_aed"), ("mileage", "mileage_km"),
                              ("colour", "exterior_colour"), ("spec", "regional_spec"), ("body", "body_type")):
            if field not in expected:
                continue
            total += 1
            correct += row.get(column) == expected[field]
            if field == "mileage":
                mileage_expected += 1
                mileage_found += row.get(column) == expected[field]
    assert total and correct / total >= 0.95, (correct, total)
    assert mileage_expected and mileage_found / mileage_expected >= 0.90, (mileage_found, mileage_expected)


def test_known_hard_mileage_cases(extracted):
    for identity, value in ((21, 142_774), (65, 71_000), (77, 98_000), (79, 73_000), (92, 23_900)):
        assert extracted[identity]["mileage_km"] == value


def test_every_stored_quote_is_a_verified_substring(extracted):
    for identity, row in extracted.items():
        source = normalise_whitespace(row["title"] + "\n" + row["description"])
        for field, fact in row["evidence"].items():
            if field == "features":
                for item in fact.get("items", []):
                    assert normalise_whitespace(item["quote"]) in source, (identity, field, item)
                continue
            assert normalise_whitespace(fact["quote"]) in source, (identity, field, fact)
        payload = json.loads(row["extraction"])
        parsed = ListingExtraction.model_validate(payload)
        for name, field in ListingExtraction.model_fields.items():
            if name in {"summary", "features"}:
                continue
            fact = getattr(parsed, name)
            if fact is not None:
                assert normalise_whitespace(fact.quote) in source, (identity, name)


def test_unstated_facts_are_null_not_guessed(extracted):
    for identity, expected in REFERENCE.items():
        if expected.get("price") is None:
            assert extracted[identity]["asking_price_aed"] is None, identity
    # A repair cost in a Bentley listing must not become an asking price.
    assert extracted[79]["asking_price_aed"] is None


@pytest.mark.live
@pytest.mark.skipif(os.getenv("LIVE_EVAL") != "1" or os.getenv("FORCE_PROVIDER") == "openrouter"
                    or not (os.getenv("GEMINI_API_KEY") or os.getenv("ANTHROPIC_API_KEY")),
                    reason="live extraction needs LIVE_EVAL=1 and a direct Gemini or Anthropic key")
def test_live_extraction_on_reference_listings():
    pytest.importorskip("openpyxl")
    from openpyxl import load_workbook

    book = load_workbook(WORKBOOK, read_only=True, data_only=True)
    rows = iter(book["cleaned dataset"].iter_rows(max_col=8, values_only=True))
    headers = next(rows)
    samples = {}
    for values in rows:
        if values[0] is None:
            continue
        row = dict(zip(headers, values))
        if int(row["Listing_ID"]) in {21, 65, 79, 92}:
            samples[int(row["Listing_ID"])] = row
    extractor = Extractor(
        gemini=(os.getenv("GEMINI_API_KEY"), os.getenv("GEMINI_MODEL", "gemini-3.5-flash-lite"))
        if os.getenv("GEMINI_API_KEY") else None,
        claude=(os.getenv("ANTHROPIC_API_KEY"), os.getenv("ANTHROPIC_MODEL", "claude-haiku-5-5"))
        if os.getenv("ANTHROPIC_API_KEY") else None,
    )

    import asyncio
    values = asyncio.run(extractor.many([(identity, row["title"], row["description"])
                                         for identity, row in samples.items()]))
    assert values[21].mileage_km.value == 142_774
    assert values[65].mileage_km.value == 71_000
    assert values[92].mileage_km.value == 23_900
    assert values[79].asking_price_aed is None
