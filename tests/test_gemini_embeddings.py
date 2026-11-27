import json

import httpx
import numpy as np
from fastapi.testclient import TestClient

from main import create_app


def test_google_index_is_batched_persisted_and_cached(tmp_path, monkeypatch):
    monkeypatch.setenv("AI_MODE", "local")
    monkeypatch.setenv("EMBEDDINGS", "gemini")
    monkeypatch.setenv("GEMINI_API_KEY", "mock-key")
    monkeypatch.setenv("DEMO_MANAGED_IDS", "4,12,80")
    batches = []
    queries = []
    vector = {"values": [2.0] + [0.0] * 767}

    def respond(request):
        assert request.headers["x-goog-api-key"] == "mock-key"
        assert "mock-key" not in str(request.url)
        data = json.loads(request.content)
        if request.url.path.endswith(":batchEmbedContents"):
            batches.append(len(data["requests"]))
            for document in data["requests"]:
                assert document["outputDimensionality"] == 768
                assert document["content"]["parts"][0]["text"].startswith("title: none | text: ")
            return httpx.Response(200, json={"embeddings": [vector] * len(data["requests"])})
        queries.append(data["content"]["parts"][0]["text"])
        assert queries[-1].startswith("task: search result | query: ")
        if "timeout" in queries[-1]:
            raise httpx.ReadTimeout("Mock timeout")
        return httpx.Response(200, json={"embedding": vector})

    def test_app():
        return create_app(runtime=tmp_path, transport=httpx.MockTransport(respond))

    app = test_app()
    with TestClient(app) as client:
        assert client.get("/health").json()["embedding_model"] == "gemini-embedding-2"
        assert len(app.state.search.vectors) == 100
        assert np.linalg.norm(app.state.search.vectors[12]) == 1
        filters = {"preference": "parking sensors", "max_price": 40_000}
        assert client.post("/inventory/search", json=filters).json()["cache"] == "miss"
        assert client.post("/inventory/search", json=filters).json()["cache"] == "exact"
        assert len(queries) == 1
        fallback = client.post("/inventory/search", json={**filters, "preference": "timeout"}).json()
        assert fallback["listings"] and all(row["asking_price_aed"] <= 40_000 for row in fallback["listings"])
    assert batches == [25] * 4
    with TestClient(test_app()) as client:
        assert client.get("/health").json()["semantic"]
    assert batches == [25] * 4


def test_google_index_unavailable_still_allows_search(tmp_path, monkeypatch):
    monkeypatch.setenv("AI_MODE", "local")
    monkeypatch.setenv("EMBEDDINGS", "gemini")
    monkeypatch.setenv("GEMINI_API_KEY", "mock-key")
    app = create_app(runtime=tmp_path, transport=httpx.MockTransport(lambda request: httpx.Response(429)))
    with TestClient(app) as client:
        assert client.get("/health").json()["semantic"] is False
        result = client.post("/inventory/search", json={"make": "mazda", "max_price": 40_000}).json()
        assert [car["id"] for car in result["listings"]] == [12]
