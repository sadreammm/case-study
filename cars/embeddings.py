import httpx
import numpy as np

from cars.inventory import public_text

GEMINI_EMBEDDING_MODEL = "gemini-embedding-2"


class GeminiEmbedder:
    dimensions = 768
    batch_size = 25

    def __init__(self, key, *, transport=None):
        if not key:
            raise ValueError("GEMINI_API_KEY is required for Google embeddings")
        self.key = key
        self.name = GEMINI_EMBEDDING_MODEL
        self.version = f"{self.name}:{self.dimensions}:search-prefix-v1"
        self.transport = transport

    def __call__(self, texts, *, query=False):
        prefix = "task: search result | query: " if query else "title: none | text: "
        model = f"models/{self.name}"
        url = f"https://generativelanguage.googleapis.com/v1beta/{model}"
        requests = [{
            "model": model,
            "content": {"parts": [{"text": prefix + public_text(text)}]},
            "outputDimensionality": self.dimensions,
        } for text in texts]
        values = []
        with httpx.Client(headers={"x-goog-api-key": self.key},
                          timeout=httpx.Timeout(12, connect=4), transport=self.transport) as client:
            for start in range(0, len(requests), self.batch_size):
                batch = requests[start:start + self.batch_size]
                if len(batch) == 1:
                    response = client.post(url + ":embedContent", json=batch[0])
                    response.raise_for_status()
                    embeddings = [response.json().get("embedding", {})]
                else:
                    response = client.post(url + ":batchEmbedContents", json={"requests": batch})
                    response.raise_for_status()
                    embeddings = response.json().get("embeddings", [])
                if len(embeddings) != len(batch):
                    raise ValueError("Google returned an unexpected number of embeddings")
                values.extend(embedding.get("values", []) for embedding in embeddings)

        vectors = np.asarray(values, dtype=np.float32)
        if vectors.shape != (len(requests), self.dimensions) or not np.isfinite(vectors).all():
            raise ValueError("Google returned invalid embedding vectors")
        norms = np.linalg.norm(vectors, axis=1, keepdims=True)
        if np.any(norms <= 1e-9):
            raise ValueError("Google returned a zero embedding vector")
        return vectors / norms
