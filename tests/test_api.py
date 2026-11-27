import csv
import json
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime
from uuid import uuid4

import pytest
from fastapi.testclient import TestClient

from cars.store import DUBAI
from main import create_app


@pytest.fixture(autouse=True)
def safe_settings(monkeypatch):
    monkeypatch.setenv("AI_MODE", "local")
    monkeypatch.setenv("EMBEDDINGS", "off")
    monkeypatch.setenv("DEMO_MANAGED_IDS", "4,12,80")


def app_for(directory, **kwargs):
    return create_app(runtime=directory, now=lambda: datetime(2026, 11, 23, 9, tzinfo=DUBAI), **kwargs)


def start(client, token=None):
    data = client.post("/sessions", headers={"X-Profile-Token": token} if token else {}).json()
    return data["session_id"], {"X-Profile-Token": data["profile_token"]}


def turn(client, session, headers, text, request_id=None):
    response = client.post(f"/sessions/{session}/chat", headers=headers, json={
        "request_id": request_id or str(uuid4()), "message": text,
    })
    assert response.status_code == 200, response.text
    assert response.headers["content-type"].startswith("text/event-stream")
    frames = {}
    for frame in response.text.strip().split("\n\n"):
        kind, body = frame.split("\n", 1)
        frames.setdefault(kind.removeprefix("event: "), []).append(json.loads(body.removeprefix("data: ")))
    assert "status" in frames
    assert "done" in frames, frames
    result = frames["done"][0]
    assert "".join(part["delta"] for part in frames["text"]) == result["text"]
    return result


def test_multiturn_replay_compare_and_scope(tmp_path):
    with TestClient(app_for(tmp_path)) as client:
        session, headers = start(client)
        a = turn(client, session, headers, "Show me Mercedes cars")
        ids = [car["id"] for car in a["listings"]]
        assert len(ids) == 6
        b = turn(client, session, headers, "Compare the first and second")
        assert [car["id"] for car in b["listings"]] == ids[:2]
        mileage = turn(client, session, headers, "What's the mileage of the second one?")
        assert "#4" in mileage["text"] and "56,000 km" in mileage["text"]
        request = str(uuid4())
        warranty = turn(client, session, headers, "Does it have a warranty?", request)
        assert "#4" in warranty["text"] and "does not state" in warranty["text"]
        assert turn(client, session, headers, "Does it have a warranty?", request) == warranty
        assert client.get(f"/sessions/{session}/turns/{request}", headers=headers).json() == warranty
        assert client.post(f"/sessions/{session}/chat", headers=headers, json={
            "request_id": request, "message": "Different request",
        }).status_code == 409
        _, different_user = start(client)
        assert client.get(f"/sessions/{session}/turns/{request}", headers=different_user).status_code == 404
        assert "inventory here" in turn(client, session, headers, "Compare with Cars24")["text"]
        assert "inventory here" in turn(client, session, headers, "Write Python code")["text"]
        assert "AED" in turn(client, session, headers, "Find a car under $20k")["text"]


def test_returning_profile_and_csv_across_restart(tmp_path):
    with TestClient(app_for(tmp_path)) as client:
        session, headers = start(client)
        results = turn(client, session, headers, "My budget is AED 40000. I need parking sensors. Show me Mazda cars.")
        assert [row["id"] for row in results["listings"]] == [12]
        assert "Saved" in turn(client, session, headers, "Save the first one")["text"]
        with (tmp_path / "leads.csv").open(encoding="utf-8") as handle:
            lead = list(csv.DictReader(handle))
        assert len(lead) == 1 and lead[0]["max_price"] == "40000"
        assert lead[0]["profile_ref"] != headers["X-Profile-Token"]
    with TestClient(app_for(tmp_path)) as client:
        new_session, headers = start(client, headers["X-Profile-Token"])
        assert new_session != session
        recalled = turn(client, new_session, headers, "What was my budget?")
        assert "AED 40,000" in recalled["text"] and "#12" in recalled["text"]
        assert [row["id"] for row in turn(client, new_session, headers, "Resume my search")["listings"]] == [12]
        assert client.get("/profile", headers=start(client)[1]).json()["saved"] == []


def test_named_ordinal_uses_the_matching_shown_cars(tmp_path):
    with TestClient(app_for(tmp_path)) as client:
        session, headers = start(client)
        result = turn(client, session, headers, "Show me cars")
        assert result["listings"][0]["id"] == 1
        followup = turn(client, session, headers, "What is the warranty on the first Mercedes?")
        assert "#2" in followup["text"] and "#1" not in followup["text"]


def test_refinements_retain_scope_and_allow_recovery(tmp_path):
    with TestClient(app_for(tmp_path)) as client:
        session, headers = start(client)
        turn(client, session, headers, "Show me Mercedes cars")
        cheaper = turn(client, session, headers, "Anything cheaper?")
        assert cheaper["filters"]["make"] == "mercedes-benz" and cheaper["filters"]["sort"] == "price"
        mileage = turn(client, session, headers, "Under 80k km")
        assert mileage["filters"]["max_price"] is None and mileage["filters"]["max_mileage"] == 79_999
        assert mileage["listings"] and all(row["mileage_km"] < 80_000 for row in mileage["listings"])
        bookable = turn(client, session, headers, "Only cars I can book")
        assert [row["id"] for row in bookable["listings"]] == [4]
        empty = turn(client, session, headers, "Under AED 1,000.")
        assert empty["mode"] == "results" and empty["total"] == 0
        widened = turn(client, session, headers, "Clear the price filter")
        assert [row["id"] for row in widened["listings"]] == [4]
        fresh = turn(client, session, headers, "Show me Nissan cars")
        assert fresh["filters"]["max_mileage"] is None and not fresh["filters"]["managed_only"]
        years = turn(client, session, headers, "Between 2019 and 2024")
        assert years["filters"]["min_year"] == 2019 and years["filters"]["max_year"] == 2024
        assert years["filters"]["max_price"] is None
        unknown_make = turn(client, session, headers, "Do you have any Honda cars?")
        assert unknown_make["filters"]["make"] == "honda" and unknown_make["total"] == 0


def test_result_counts_and_oldest_sort_are_paginated(tmp_path):
    with TestClient(app_for(tmp_path)) as client:
        session, headers = start(client)
        initial = turn(client, session, headers, "Show me 8 oldest cars")
        later = turn(client, session, headers, "Show me 4 more cars")
        assert initial["filters"]["sort"] == later["filters"]["sort"] == "oldest"
        assert len(initial["listings"]) == 8 and len(later["listings"]) == 4
        assert later["offset"] == 8
        rows = initial["listings"] + later["listings"]
        assert len({row["id"] for row in rows}) == 12
        assert [row["year"] for row in rows] == sorted(row["year"] for row in rows)
        selected = turn(client, session, headers, "What is the mileage of the fourth car?")
        assert f'#{rows[-1]["id"]}' in selected["text"]


def test_shortlist_and_seller_described_body_style(tmp_path):
    with TestClient(app_for(tmp_path)) as client:
        session, headers = start(client)
        results = turn(client, session, headers, "Show me family SUVs")
        assert 0 < results["total"] < 100 and results["filters"]["body_style"] == "suv"
        assert all(row["body_type"] == "suv" for row in results["listings"])
        turn(client, session, headers, "Save #12")
        saved = turn(client, session, headers, "Show my saved cars")
        assert saved["mode"] == "shortlist" and [row["id"] for row in saved["listings"]] == [12]
        comparison = turn(client, session, headers, "Compare #12 and #4")
        assert comparison["mode"] == "compare" and [row["id"] for row in comparison["listings"]] == [12, 4]
        named = turn(client, session, headers, "Compare the Mazda 3 with the Mercedes E-Class")
        assert named["mode"] == "compare" and [row["id"] for row in named["listings"]] == [12, 4]


def test_booking_boundaries_and_concurrency(tmp_path):
    with TestClient(app_for(tmp_path)) as client:
        session, headers = start(client)
        _, other = start(client)
        assert turn(client, session, headers, "Book a test drive for #12")["viewing_id"] == 12
        assert client.get("/inventory/15/slots?day=2026-11-24").status_code == 404
        assert client.get("/inventory/12/slots?day=2026-11-29").json()["slots"] == []
        assert client.get("/inventory/12/slots?day=2026-11-24").json()["slots"][-1].endswith("19:30:00+04:00")
        data = {"slot": "2026-11-24T19:30:00+04:00", "listing_id": 12, "request_id": str(uuid4())}
        bad = ["2026-11-29T10:00:00+04:00", "2026-11-24T20:00:00+04:00", "2026-11-23T08:30:00+04:00",
               "2026-11-24T19:35:00+04:00", "2026-11-24T19:30:00"]
        for slot in bad:
            assert client.post("/bookings", headers=headers, json={**data, "slot": slot}).status_code == 400
        with ThreadPoolExecutor(max_workers=2) as pool:
            results = list(pool.map(lambda auth: client.post("/bookings", headers=auth, json=data), (headers, other)))
        assert sorted(response.status_code for response in results) == [201, 409]
        index = next(i for i, response in enumerate(results) if response.status_code == 201)
        replay = client.post("/bookings", headers=(headers, other)[index], json=data)
        assert replay.json() == results[index].json()
        assert data["slot"] not in client.get("/inventory/12/slots?day=2026-11-24").json()["slots"]
        buyer_headers = (headers, other)[index]
        assert data["slot"] not in client.get("/inventory/4/slots?day=2026-11-24", headers=buyer_headers).json()["slots"]
        assert client.post("/bookings", headers=buyer_headers, json={
            **data, "listing_id": 4, "request_id": str(uuid4()),
        }).status_code == 409


def test_lead_qualification_across_two_chat_turns(tmp_path):
    with TestClient(app_for(tmp_path)) as client:
        session, headers = start(client)
        assert "maximum budget" in turn(client, session, headers, "I need room for my family.")["text"]
        result = turn(client, session, headers, "My budget is AED 50000")
        assert "AED 50,000" in result["text"] and "room for my family" in result["text"]
        with (tmp_path / "leads.csv").open(encoding="utf-8") as handle:
            [lead] = list(csv.DictReader(handle))
        assert lead["max_price"] == "50000" and lead["needs"] == "room for my family"
