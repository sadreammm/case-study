import json

import httpx
import pytest
from fastapi.testclient import TestClient

from test_api import app_for, start, turn


def gemini_response(*parts):
    return httpx.Response(200, json={"candidates": [{"finishReason": "STOP", "content": {"role": "model", "parts": parts}}]})


def test_feature_followup_uses_the_previous_three_cars_without_cards(tmp_path, monkeypatch):
    monkeypatch.setenv("AI_MODE", "local")
    monkeypatch.setenv("EMBEDDINGS", "off")
    with TestClient(app_for(tmp_path)) as client:
        session, headers = start(client)
        search = turn(client, session, headers, "Find me 3 cars under 50k")
        compare = turn(client, session, headers, "compare these 3")
        features = turn(client, session, headers, "give me a comparision of their features")
        assert search["presentation"] == "cards" and compare["presentation"] == "comparison"
        assert features["presentation"] == "text" and features["answer_provider"] == "inventory"
        assert [row["id"] for row in features["listings"]] == [12, 20, 60]
        assert all(term in features["text"].casefold() for term in ("cruise control", "dual exhaust", "#12", "#20", "#60"))
        assert "13,500" not in features["text"] and len(features["sources"]) == 3
        cameras = turn(client, session, headers, "Which ones have reversing cameras?")
        assert "description leaves these unstated" in cameras["text"]
        text_only = turn(client, session, headers, "Find me 3 cars under 50k, text only")
        assert text_only["presentation"] == "text"


@pytest.fixture
def provider_settings(monkeypatch):
    monkeypatch.setenv("AI_MODE", "auto")
    monkeypatch.setenv("EMBEDDINGS", "off")
    monkeypatch.setenv("ANTHROPIC_API_KEY", "")
    monkeypatch.setenv("GEMINI_API_KEY", "mock-gemini")


def test_provider_search_preserves_explicit_constraints(tmp_path, provider_settings):
    def interpreter(request):
        payload = json.loads(request.content)
        message = json.loads(payload["contents"][0]["parts"][0]["text"])["message"]
        filters = {"make": "Toyota"} if "Corolla" in message else {}
        return gemini_response({"text": json.dumps({"intent": "search", "filters": filters})})

    with TestClient(app_for(tmp_path, transport=httpx.MockTransport(interpreter))) as client:
        session, headers = start(client)
        missing = turn(client, session, headers, "Find a Toyota Corolla")
        assert missing["provider"] == "gemini" and not missing["listings"] and missing["filters"]["model"] == "corolla"
        turn(client, session, headers, "Show me Toyota cars")
        refined = turn(client, session, headers, "Show me the red ones")
        assert refined["provider"] == "gemini" and not refined["listings"]
        assert refined["filters"]["make"] == "toyota" and refined["filters"]["exterior_colour"] == "red"


def test_gemini_runs_evidence_tools_then_writes_the_answer(tmp_path, provider_settings):
    answer_calls = []
    generated = ("The Mazda and Mustang both list parking sensors.\n\n"
                 "- The Mazda (#12) also lists keyless entry.\n"
                 "- The Mustang (#20) is a soft-top convertible with dual exhaust.\n"
                 "- The Beetle (#60) seller gives engine details and 36,000 km, with little equipment detail.")

    def interpret(_):
        return gemini_response({"text": json.dumps({"intent": "evidence"})})

    def answer(request):
        body = json.loads(request.content)
        answer_calls.append(body)
        if len(answer_calls) == 1:
            assert body["toolConfig"]["functionCallingConfig"]["allowedFunctionNames"] == ["read_listing_evidence"]
            return gemini_response({"functionCall": {"name": "read_listing_evidence", "args": {"listing_ids": [12, 20, 60]}},
                                    "thoughtSignature": "sample-signature"})
        if len(answer_calls) == 2:
            assert body["contents"][-2]["parts"][0]["thoughtSignature"] == "sample-signature"
            source = body["contents"][-1]["parts"][0]["functionResponse"]["response"]["listings"]
            assert "Cruise Control" in source[0]["seller_description"] and "Dual Exhaust" in source[1]["seller_description"]
            assert "profile_token" not in request.content.decode()
            return gemini_response({"functionCall": {"name": "compare_listing_facts", "args": {"listing_ids": [12, 20, 60]}}})
        assert body["toolConfig"]["functionCallingConfig"]["mode"] == "NONE"
        data = body["contents"][-1]["parts"][0]["functionResponse"]["response"]
        assert data["mileage_km_spread"] == 128_000 and data["asking_price_aed_spread"] == 13_500
        return gemini_response({"text": generated})

    with TestClient(app_for(tmp_path, transport=httpx.MockTransport(interpret),
                            answer_transport=httpx.MockTransport(answer))) as client:
        session, headers = start(client)
        result = turn(client, session, headers, "Compare the features of #12, #20 and #60")
        assert result["text"] == generated and result["presentation"] == "text"
        assert result["answer_provider"] == "gemini"
        assert result["answer_tools"] == ["read_listing_evidence", "compare_listing_facts"]


@pytest.mark.parametrize("bad", ["out-of-scope", "write", "wrong-amount", "swapped-mileage", "unavailable",
                                  "unsupported-equipment", "swapped-equipment", "unsupported-warranty"])
def test_unsafe_or_failed_generation_falls_back_to_inventory(tmp_path, provider_settings, bad):
    def interpret(_):
        return gemini_response({"text": '{"intent":"evidence","listing_ids":[20]}'})

    def answer(request):
        parts = json.loads(request.content)["contents"]
        if len(parts) == 1:
            if bad == "unavailable":
                return httpx.Response(429, json={"error": {"code": 429}})
            return gemini_response({"functionCall": {
                "name": "book_viewing" if bad == "write" else "read_listing_evidence",
                "args": {"listing_ids": [99] if bad == "out-of-scope" else [12, 20]},
            }})
        value = {
            "wrong-amount": "The Mazda (#12) costs AED 10,000.",
            "swapped-mileage": "The Mazda (#12) has 164,000 km.",
            "unsupported-equipment": "The Mazda (#12) comes equipped with a factory night vision camera.",
            "swapped-equipment": "The Mazda (#12) lists dual exhaust.",
            "unsupported-warranty": "The Mazda (#12) includes an active warranty.",
        }[bad] + " The Mustang (#20) lists rear parking sensors."
        return gemini_response({"text": value})

    with TestClient(app_for(tmp_path, transport=httpx.MockTransport(interpret),
                            answer_transport=httpx.MockTransport(answer))) as client:
        session, headers = start(client)
        reply = turn(client, session, headers, "Compare the features of #12 and #20")
        assert reply["answer_provider"] == "inventory" and reply["presentation"] == "text"
        assert "#99" not in reply["text"] and "10,000" not in reply["text"]
        assert client.get("/bookings", headers=headers).json() == []
