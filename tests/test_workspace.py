import json
import sqlite3
from uuid import uuid4

import httpx
from fastapi.testclient import TestClient

from test_api import app_for, start, turn


def test_workspace_history_and_existing_session_schema(tmp_path, monkeypatch):
    monkeypatch.setenv("AI_MODE", "local")
    monkeypatch.setenv("EMBEDDINGS", "off")
    with sqlite3.connect(tmp_path / "cars.sqlite3") as db:
        db.execute("""
            CREATE TABLE sessions (
                id TEXT PRIMARY KEY, profile_id TEXT NOT NULL REFERENCES profiles(id),
                state TEXT NOT NULL, revision INTEGER NOT NULL DEFAULT 0
            )
        """)
    with TestClient(app_for(tmp_path)) as client:
        session, headers = start(client)
        assert turn(client, session, headers, "Hello")["chat_title"] == "Starting a used-car search"
        assert turn(client, session, headers, "Find a Mazda under AED 40,000")["chat_title"] == "Mazda cars under AED 40k"
        assert turn(client, session, headers, "What is its asking price?")["chat_title"] == "Mazda cars under AED 40k"
        second, _ = start(client, headers["X-Profile-Token"])
        turn(client, second, headers, "Show me Mercedes listings")
        start(client, headers["X-Profile-Token"])
        recent = client.get("/sessions", headers=headers).json()
        assert [chat["id"] for chat in recent] == [second, session]
        assert [chat["title"] for chat in recent] == ["Mercedes-Benz cars", "Mazda cars under AED 40k"]
        assert client.get("/sessions", params={"q": "under AED 40k"}, headers=headers).json() == [
            {"id": session, "title": "Mazda cars under AED 40k"},
        ]
        renamed = client.put(f"/sessions/{session}/title", headers=headers, json={"title": "Mazda research"}).json()
        assert renamed["title"] == "Mazda research"
        for query in ("MAZDA RESEARCH", "Mazda 3 (#12)", "as its asking price"):
            assert client.get("/sessions", params={"q": query}, headers=headers).json() == [
                {"id": session, "title": "Mazda research"},
            ]
        restored = client.get(f"/sessions/{session}", headers=headers).json()
        assert len(restored["turns"]) == 3
        followup = turn(client, session, headers, "What is its price?")
        assert "35,000" in followup["text"] and followup["chat_title"] == "Mazda research"
        _, stranger = start(client)
        assert client.get("/sessions", headers=stranger).json() == []
        assert client.get(f"/sessions/{session}", headers=stranger).status_code == 404
        assert client.put(f"/sessions/{session}/title", headers=stranger, json={"title": "Changed"}).status_code == 404
    with sqlite3.connect(tmp_path / "cars.sqlite3") as db:
        db.execute("UPDATE sessions SET state=json_set(state,'$.chat_title','A stale title','$.title_version',2) WHERE id IN (?,?)",
                   (session, second))
    with TestClient(app_for(tmp_path)) as client:
        assert client.get(f"/sessions/{second}", headers=headers).json()["title"] == "Mercedes-Benz cars"
        assert client.get(f"/sessions/{session}", headers=headers).json()["title"] == "Mazda research"


def test_recent_title_stays_with_the_opening_request(tmp_path, monkeypatch):
    monkeypatch.setenv("AI_MODE", "local")
    monkeypatch.setenv("EMBEDDINGS", "off")
    with TestClient(app_for(tmp_path)) as client:
        session, headers = start(client)
        search = turn(client, session, headers, "Find me 3 cars under 50k")
        assert search["chat_title"] == "3 used cars under AED 50k"
        compare = turn(client, session, headers, "Compare these 3")
        assert compare["chat_title"] == search["chat_title"]
        features = turn(client, session, headers, "Compare their features")
        assert features["chat_title"] == search["chat_title"]
        booking = turn(client, session, headers, "Book #12 tomorrow at 9am")
        assert booking["schedule"]["status"] == "confirmed" and booking["chat_title"] == search["chat_title"]
        assert client.get("/sessions", headers=headers).json() == [{"id": session, "title": search["chat_title"]}]
    with sqlite3.connect(tmp_path / "cars.sqlite3") as db:
        db.execute("UPDATE sessions SET state=json_set(state,'$.chat_title','Booked a viewing','$.title_version',2)")
    with TestClient(app_for(tmp_path)) as client:
        assert client.get(f"/sessions/{session}", headers=headers).json()["title"] == "3 used cars under AED 50k"


def test_gemini_titles_the_opening_request_during_intent_classification(tmp_path, monkeypatch):
    monkeypatch.setenv("AI_MODE", "auto")
    monkeypatch.setenv("EMBEDDINGS", "off")
    monkeypatch.setenv("ANTHROPIC_API_KEY", "")
    monkeypatch.setenv("GEMINI_API_KEY", "mock-gemini")
    calls = []

    def respond(request):
        body = json.loads(request.content)
        context = json.loads(body["contents"][0]["parts"][0]["text"])
        calls.append(context["needs_title"])
        decision = {"intent": "search", "filters": {"body_style": "suv", "max_price": 80_000},
                    "proposed_title": "White family SUVs under AED 80k"}
        if "Toyota" in context["message"]:
            decision = {"intent": "search", "filters": {"make": "toyota"}, "proposed_title": "Toyota cars for commuting"}
        return httpx.Response(200, json={"candidates": [{"content": {"parts": [{"text": json.dumps(decision)}]}}]})

    with TestClient(app_for(tmp_path, transport=httpx.MockTransport(respond))) as client:
        session, headers = start(client)
        result = turn(client, session, headers, "I need a white SUV for family trips under AED 80,000")
        assert result["chat_title"] == "White family SUVs under AED 80k"
        followup = turn(client, session, headers, "Find Toyota cars for commuting instead")
        assert followup["chat_title"] == result["chat_title"] and calls == [True, False]


def test_account_shortlist_and_bookings_are_scoped(tmp_path, monkeypatch):
    monkeypatch.setenv("AI_MODE", "local")
    monkeypatch.setenv("EMBEDDINGS", "off")
    with TestClient(app_for(tmp_path)) as client:
        _, headers = start(client)
        _, stranger = start(client)
        assert client.put("/profile/preferences", headers=headers, json={"display_name": "Demo Buyer"}).json()["display_name"] == "Demo Buyer"
        for _ in range(2):
            assert client.put("/profile/saved/12", headers=headers).json() == {"saved": True}
        assert [car["id"] for car in client.get("/profile/saved", headers=headers).json()] == [12]
        assert client.get("/profile/saved", headers=stranger).json() == []
        assert client.delete("/profile/saved/12", headers=headers).json() == {"saved": False}
        assert client.get("/profile/saved", headers=headers).json() == []
        booking = client.post("/bookings", headers=headers, json={
            "listing_id": 12, "slot": "2026-11-24T19:30:00+04:00", "request_id": str(uuid4()),
        }).json()
        [stored] = client.get("/bookings", headers=headers).json()
        assert stored["id"] == booking["id"] and stored["listing"]["id"] == 12 and stored["upcoming"]
        assert client.get("/bookings", headers=stranger).json() == []
