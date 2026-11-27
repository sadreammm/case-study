from contextlib import closing
from datetime import datetime
from uuid import uuid4

from cars.inventory import connect, extract_facts, import_inventory, listing_payload
from cars.search import Search
from cars.store import DUBAI, Store
from conftest import WORKBOOK


def test_real_catalog_and_reimport(inventory_db):
    path, version = inventory_db
    assert import_inventory(WORKBOOK, path, frozenset({4, 12, 80})) == version
    with closing(connect(path)) as db:
        rows = {row["id"]: listing_payload(row) for row in db.execute("SELECT * FROM inventory")}
    assert len(rows) == 100
    assert rows[12]["asking_price_aed"] == 35_000
    assert rows[15]["asking_price_aed"] == 1_349_999
    assert rows[15]["evidence"]["monthly"]["value"] == 25_683
    assert rows[4]["mileage_km"] == 56_000
    assert rows[3]["asking_price_aed"] == 119_750 and rows[44]["asking_price_aed"] == 159_750
    assert rows[61]["asking_price_aed"] == 36_999 and rows[61]["mileage_km"] == 169_859
    assert rows[16]["evidence"]["exterior_colour"]["value"] == "red"
    assert rows[20]["asking_price_aed"] == 21_500
    assert rows[20]["mileage_km"] == 164_000
    assert rows[32]["asking_price_aed"] == 70_000
    assert rows[60]["asking_price_aed"] == 32_000
    assert rows[60]["mileage_km"] == 36_000
    assert rows[66]["asking_price_aed"] == 79_999
    assert rows[97]["asking_price_aed"] == 299_000
    assert rows[12]["managed"] and not rows[15]["managed"]


def test_ambiguous_facts():
    assert "price" not in extract_facts("AED 54,400 per month with AED 75,000 down payment")
    assert "price" not in extract_facts("Cash AED 80,000\nAsking price AED 90,000")
    assert "mileage" not in extract_facts("Warranty: 100,000 km")
    assert "mileage" not in extract_facts("Warranty - 100,000 km - coverage")
    assert extract_facts("A warranty can be arranged")["warranty"]["quote"] == "A warranty can be arranged"
    assert "exterior_colour" not in extract_facts("Red leather interior and white stitching")
    assert "exterior_colour" not in extract_facts("Interior: red colour")
    assert "price" not in extract_facts("AED 2,111.00 monthly with 10% down payment")


def test_old_import_refreshes_inventory_without_touching_profile_or_bookings(inventory_db):
    database, version = inventory_db
    store = Store(database, database.with_suffix(".csv"), now=lambda: datetime(2026, 11, 26, 9, tzinfo=DUBAI))
    token = store.start()["profile_token"]
    store.update_profile(token, {"display_name": "Demo Buyer"})
    search = Search(database, version)
    expected = search.get(61)
    booking = store.book(token, search.get(12), "2026-11-27T09:00:00+04:00", str(uuid4()))
    with closing(connect(database)) as db, db:
        db.execute("UPDATE inventory_meta SET version='old-format'")
        db.execute("UPDATE inventory SET asking_price_aed=NULL, mileage_km=NULL, evidence='{}' WHERE id=61")
    assert import_inventory(WORKBOOK, database, frozenset({4, 12, 80})) == version
    assert search.get(61) == expected
    assert store.bookings(token)[0]["id"] == booking["id"]
    assert store.profile(token)["display_name"] == "Demo Buyer"
