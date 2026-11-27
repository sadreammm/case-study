import asyncio
import json
from uuid import uuid4

from fastapi.testclient import TestClient

from cars.sse import parse_sse
from test_api import app_for, start, turn


def frames(text):
    result = []
    for frame in text.split("\n\n"):
        if not frame.strip() or frame.startswith(":"):
            continue
        kind, body = frame.split("\n", 1)
        result.append((kind.removeprefix("event: "), json.loads(body.removeprefix("data: "))))
    return result


def test_local_stream_event_order_and_persistence(tmp_path, monkeypatch):
    monkeypatch.setenv("AI_MODE", "local")
    monkeypatch.setenv("EMBEDDINGS", "off")
    with TestClient(app_for(tmp_path)) as client:
        session, headers = start(client)
        response = client.post(f"/sessions/{session}/chat", headers=headers, json={
            "request_id": str(uuid4()), "message": "Show me Mazda cars",
        })
        events = frames(response.text)
        kinds = [kind for kind, _ in events]
        assert kinds[0] == "status"
        assert kinds.index("status") < kinds.index("text")
        assert kinds[-1] == "done"
        done = events[-1][1]
        assert done["listings"] and "".join(data["delta"] for kind, data in events if kind == "text") == done["text"]
        assert client.get(f"/sessions/{session}", headers=headers).json()["turns"]


def test_replay_returns_the_stored_turn_without_calling_the_model(tmp_path, monkeypatch):
    monkeypatch.setenv("AI_MODE", "local")
    monkeypatch.setenv("EMBEDDINGS", "off")
    with TestClient(app_for(tmp_path)) as client:
        session, headers = start(client)
        request = str(uuid4())
        first = turn(client, session, headers, "Show me Mazda cars", request)
        original = client.app.state.agent.chat.process

        async def must_not_run(*args, **kwargs):
            raise AssertionError("the model path ran during replay")

        client.app.state.agent.chat.process = must_not_run
        response = client.post(f"/sessions/{session}/chat", headers=headers, json={
            "request_id": request, "message": "Show me Mazda cars",
        })
        events = frames(response.text)
        assert events[-1][0] == "done" and events[-1][1] == first
        assert not any(kind == "error" for kind, _ in events)
        client.app.state.agent.chat.process = original


def test_heartbeat_is_sent_while_the_agent_works(tmp_path, monkeypatch):
    monkeypatch.setenv("AI_MODE", "local")
    monkeypatch.setenv("EMBEDDINGS", "off")

    class SlowAgent:
        async def stream(self, token, session, request_id, message):
            yield {"type": "status", "message": "Working slowly…"}
            await asyncio.sleep(5.3)
            yield {"type": "text", "text": "Finished."}
            yield {"type": "done", "turn": {"text": "Finished.", "request_id": request_id, "listings": [],
                                            "mode": "chat", "presentation": "none", "chat_title": "Slow"}}

    with TestClient(app_for(tmp_path)) as client:
        session, headers = start(client)
        client.app.state.agent = SlowAgent()
        response = client.post(f"/sessions/{session}/chat", headers=headers, json={
            "request_id": str(uuid4()), "message": "Wait",
        })
        assert ": keep-alive" in response.text
        events = frames(response.text)
        assert events[0][0] == "status" and events[-1][0] == "done"


def test_sse_parser_handles_every_event_type():
    stream = (
        ": keep-alive\n\n"
        'event: status\ndata: {"message": "Searching…"}\n\n'
        'event: tool\ndata: {"name": "search_listings", "phase": "start", "duration_ms": null}\n\n'
        'event: text\ndata: {"delta": "Hello"}\n\n'
        'event: text_reset\ndata: {}\n\n'
        'event: listings\ndata: {"listings": [], "layout": "none"}\n\n'
        'event: choices\ndata: {"choices": [{"label": "Yes", "message": "Yes"}]}\n\n'
        'event: error\ndata: {"message": "Nope", "status": 503}\n\n'
        'event: done\ndata: {"text": "Hello"}\n\n'
    ).splitlines()
    parsed = list(parse_sse(stream))
    assert [kind for kind, _ in parsed] == ["status", "tool", "text", "text_reset", "listings", "choices",
                                            "error", "done"]
    assert parsed[2][1]["delta"] == "Hello"
    assert parsed[7][1]["text"] == "Hello"


def test_error_event_leaves_no_partial_turn(tmp_path, monkeypatch):
    monkeypatch.setenv("AI_MODE", "local")
    monkeypatch.setenv("EMBEDDINGS", "off")

    class BrokenAgent:
        async def stream(self, token, session, request_id, message):
            yield {"type": "status", "message": "Working…"}
            yield {"type": "error", "message": "Both providers are down.", "status": 503, "code": "down"}

    with TestClient(app_for(tmp_path)) as client:
        session, headers = start(client)
        client.app.state.agent = BrokenAgent()
        request = str(uuid4())
        response = client.post(f"/sessions/{session}/chat", headers=headers, json={
            "request_id": request, "message": "Anything",
        })
        events = frames(response.text)
        assert events[-1][0] == "error" and not any(kind == "done" for kind, _ in events)
        assert client.get(f"/sessions/{session}/turns/{request}", headers=headers).status_code == 404
