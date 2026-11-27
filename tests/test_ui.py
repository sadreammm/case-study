import json
import socket
import threading
import time
from contextlib import contextmanager
from datetime import timedelta
from pathlib import Path
from types import SimpleNamespace

import httpx
import pytest
import streamlit as st
import uvicorn
from streamlit.testing.v1 import AppTest

from main import create_app


@pytest.fixture
def local_backend(tmp_path, monkeypatch):
    monkeypatch.setenv("AI_MODE", "local")
    monkeypatch.setenv("EMBEDDINGS", "off")
    browser = SimpleNamespace(token="", compact=False)

    def mount_session(*, data, **_kwargs):
        if data["token"]:
            browser.token = data["token"]
        return browser

    monkeypatch.setattr(st.components.v2, "component", lambda *_args, **_kwargs: mount_session)
    with socket.socket() as listener:
        listener.bind(("127.0.0.1", 0))
        url = f"http://127.0.0.1:{listener.getsockname()[1]}"
        monkeypatch.setenv("API_URL", url)
        server = uvicorn.Server(uvicorn.Config(create_app(runtime=tmp_path), log_level="warning"))
        thread = threading.Thread(target=server.run, kwargs={"sockets": [listener]}, daemon=True)
        thread.start()
        try:
            for _ in range(80):
                try:
                    if httpx.get(url + "/health", timeout=1).is_success:
                        break
                except httpx.HTTPError:
                    time.sleep(0.05)
            else:
                pytest.fail("Test backend failed to start")
            yield
        finally:
            server.should_exit = True
            thread.join(8)


def click(app, caption):
    next(button for button in app.button if button.label == caption).click().run()
    assert not app.exception


def chat(app, message):
    app.chat_input[0].set_value(message).run()
    assert not app.exception


def test_streamlit_renders_streamed_comparison_with_missing_facts(local_backend, monkeypatch):
    @contextmanager
    def stream(client, method, url, **kwargs):
        request_id = kwargs["json"]["request_id"]
        rows = [
            {"id": 12, "year": 2019, "make": "mazda", "model": "3", "trim": "", "managed": True},
            {"id": 21, "year": 2011, "make": "lincoln", "model": "mkx", "trim": "", "managed": False},
        ]
        events = [
            ("tool", {"phase": "end", "name": "compare_listings", "duration_ms": 3}),
            ("text", {"delta": "Partial reply."}),
            ("text_reset", {}),
            ("text", {"delta": "Here are the two cars."}),
            ("done", {"text": "Here are the two cars.", "mode": "compare", "presentation": "comparison",
                      "request_id": request_id, "listings": rows, "filters": None, "viewing_id": None}),
        ]
        payload = "".join(f"event: {kind}\ndata: {json.dumps(data)}\n\n" for kind, data in events)
        yield httpx.Response(200, text=payload)

    monkeypatch.setattr(httpx.Client, "stream", stream)
    app = AppTest.from_file(Path(__file__).resolve().parents[1] / "app.py", default_timeout=20).run()
    chat(app, "Compare #12 and #21")
    assert any(item.value.count('class="comparison-card"') == 2 and "Not stated" in item.value
               for item in app.get("html"))
    assert any(item.value == "Here are the two cars." for item in app.markdown)


@pytest.mark.parametrize("events", [
    'event: error\ndata: {"message": "The assistant could not finish that request.", "status": 503}\n\n',
    'event: status\ndata: {"message": "Working"}\n\n',
])
def test_streamlit_recovers_from_a_failed_or_empty_stream(local_backend, monkeypatch, events):
    @contextmanager
    def stream(client, method, url, **kwargs):
        yield httpx.Response(200, text=events)

    monkeypatch.setattr(httpx.Client, "stream", stream)
    app = AppTest.from_file(Path(__file__).resolve().parents[1] / "app.py", default_timeout=20).run()
    chat(app, "Show me Mazdas")
    assert app.warning
    assert any(button.label == "Retry message" for button in app.button)
    click(app, "Discard message")
    assert not app.session_state["pending"]


def test_streamlit_comparison_and_recovery_choices(local_backend):
    app = AppTest.from_file(Path(__file__).resolve().parents[1] / "app.py", default_timeout=20).run()
    chat(app, "Find the three cheapest cars under AED 50,000 and compare them")
    assert any(item.value.count('class="comparison-card"') == 3 for item in app.get("html"))
    chat(app, "Find a Mazda under AED 35,000")
    click(app, "Budget up to AED 35,000")
    reply = app.session_state["history"][-1]["reply"]
    assert [row["id"] for row in reply["listings"]] == [12]


def test_streamlit_feature_comparison_is_prose_with_optional_sources(local_backend):
    app = AppTest.from_file(Path(__file__).resolve().parents[1] / "app.py", default_timeout=20).run()
    chat(app, "Find me 3 cars under 50k")
    chat(app, "Compare these 3")
    assert any(item.label == "Show side-by-side comparison" for item in app.expander)
    cards = len([item for item in app.get("html") if "comparison-card" in item.value])
    chat(app, "Give me a comparison of their features")
    assert len([item for item in app.get("html") if "comparison-card" in item.value]) == cards
    assert any("dual exhaust" in item.value for item in app.markdown)
    assert any(item.label == "Seller descriptions" for item in app.expander)


def test_streamlit_search_followup_booking_and_fresh_profile(local_backend):
    app = AppTest.from_file(Path(__file__).resolve().parents[1] / "app.py", default_timeout=20).run()
    assert not app.exception
    chat(app, "Find a Mazda under AED 40,000")
    history = app.session_state["history"]
    assert history[0]["reply"]["listings"][0]["asking_price_aed"] == 35_000
    assert app.session_state["chat_title"] == "Mazda cars under AED 40k"
    assert any(button.label == "Mazda cars under AED 40k" for button in app.button)
    first_chat = app.session_state["session_id"]
    chat(app, "What is its price?")
    assert any("asking price" in item.value and "35,000" in item.value for item in app.markdown)
    click(app, "Save car")
    click(app, "Saved cars")
    assert app.session_state["page"] == "saved"
    assert any(button.label == "Remove saved car" for button in app.button)
    click(app, "Book viewing")
    assert not any(button.label == "Close" for button in app.button)
    tomorrow = app.date_input[0].value + timedelta(days=1)
    if tomorrow.weekday() == 6:
        tomorrow += timedelta(days=1)
    app.date_input[0].set_value(tomorrow).run()
    app.selectbox[0].select_index(0).run()
    click(app, "Confirm demo viewing")
    assert any("Viewing confirmed" in item.value for item in app.success)
    click(app, "See my bookings")
    assert app.session_state["page"] == "bookings"
    assert any("booking-card" in item.value and "2019 Mazda 3" in item.value for item in app.get("html"))
    assert len([button for button in app.button if button.label == "Book viewing"]) == 3
    click(app, "Buyer profile")
    next(field for field in app.text_input if field.label == "Display name").set_value("Demo Buyer")
    click(app, "Save preferences")
    assert app.session_state["profile"]["display_name"] == "Demo Buyer"
    click(app, "New chat")
    assert not app.session_state["history"]
    chat(app, "What was my budget?")
    assert any("Saved cars" in item.value and "#12" in item.value for item in app.markdown)
    app.button(key="toggle").click().run()
    assert app.session_state["compact"]
    app.button(key="search-chats").click().run()
    search = next(field for field in app.text_input if field.label == "Search chats")
    search.set_value("35,000").run()
    assert not any(button.label == "Saved buying preferences" for button in app.button if button.key and button.key.startswith("result-"))
    click(app, "Mazda cars under AED 40k")
    assert app.session_state["session_id"] == first_chat
    assert len(app.session_state["history"]) == 2
    app.button(key="toggle").click().run()
    assert not any(field.label == "Chat title" for field in app.text_input)
    token = app.session_state["profile_token"]
    fresh = AppTest.from_file(Path(__file__).resolve().parents[1] / "app.py", default_timeout=20).run()
    assert fresh.session_state["profile_token"] == token
    assert fresh.session_state["profile"]["display_name"] == "Demo Buyer"
    assert any(button.label == "Mazda cars under AED 40k" for button in fresh.button)

def test_switch_from_budget_to_catalog_make(local_backend):
    app = AppTest.from_file(Path(__file__).resolve().parents[1] / "app.py", default_timeout=20).run()
    chat(app, "Show me cars under AED 50,000")
    chat(app, "show me rolls royce listings")
    reply = app.session_state["history"][-1]["reply"]
    assert {row["make"] for row in reply["listings"]} == {"rolls-royce"}
    assert any(row["asking_price_aed"] == 1349999 for row in reply["listings"])
    assert "7" in reply["text"]
    chat(app, "show me nissan listings")
    assert {row["make"] for row in app.session_state["history"][-1]["reply"]["listings"]} == {"nissan"}


def test_calendar_retry_rebook_and_switch_buyer(local_backend, monkeypatch):
    app = AppTest.from_file(Path(__file__).resolve().parents[1] / "app.py", default_timeout=20).run()
    chat(app, "Find a Mazda under AED 40,000")
    click(app, "Book viewing")
    day = app.date_input[0].value + timedelta(days=1)
    if day.weekday() == 6:
        day += timedelta(days=1)
    app.date_input[0].set_value(day).run()
    app.selectbox[0].select_index(0).run()
    request = httpx.Client.request
    attempts = []

    def interrupt_once(client, method, url, **kwargs):
        response = request(client, method, url, **kwargs)
        if method == "POST" and url == "/bookings":
            attempts.append(kwargs["json"]["request_id"])
            if len(attempts) == 1:
                assert response.status_code == 201
                raise httpx.ReadTimeout("Simulate a lost confirmation")
        return response

    monkeypatch.setattr(httpx.Client, "request", interrupt_once)
    click(app, "Confirm demo viewing")
    click(app, "Retry confirmation")
    original = app.session_state["booking"]
    assert attempts[0] == attempts[1]
    next(field for field in app.number_input if field.label == "Maximum budget (AED)").set_value(40_000)
    next(field for field in app.text_area if field.label == "What do you need from the car?").set_value("Parking sensors")
    click(app, "Save buying preferences")
    assert app.session_state["profile"]["needs"] == "Parking sensors"
    click(app, "New chat")
    chat(app, f"Cancel booking {original['id']}")
    assert app.session_state["history"][-1]["reply"]["schedule"]["status"] == "cancelled"
    chat(app, "Show me Mazda cars")
    request_id = app.session_state["history"][-1]["reply"]["request_id"]
    app.button(key=f"view-{request_id}-12").click().run()
    app.date_input[0].set_value(day).run()
    app.selectbox[0].select_index(0).run()
    click(app, "Confirm demo viewing")
    current = app.session_state["booking"]
    assert current["slot"] == original["slot"] and current["id"] != original["id"]
    assert attempts[2] != attempts[0]
    click(app, "See my bookings")
    click(app, "Reschedule")
    app.selectbox[0].select_index(1).run()
    click(app, "Confirm new time")
    assert app.session_state["booking"]["id"] == current["id"]
    assert app.session_state["booking"]["slot"] != current["slot"]
    click(app, "See my bookings")
    click(app, "Cancel viewing")
    click(app, "Confirm cancellation")
    assert not any(button.label == "Reschedule" for button in app.button)
    old_token = app.session_state["profile_token"]
    click(app, "Buyer profile")
    click(app, "Start a separate buyer profile")
    assert app.session_state["profile_token"] != old_token
    assert not app.session_state["profile"]["needs"] and not app.session_state["history"]
