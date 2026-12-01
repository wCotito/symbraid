from __future__ import annotations

import json
import threading
import time
import urllib.error
import urllib.request
from functools import lru_cache
from pathlib import Path
from typing import Iterable, List

from .config import Config
from .network import parse_retry_after as _parse_retry_after


_FASTEMBED_LOCK = threading.Lock()


@lru_cache(maxsize=1)
def _load_fastembed_model(model_name: str, cache_dir: Path):
    from fastembed import TextEmbedding

    cache_dir.mkdir(parents=True, exist_ok=True)
    return TextEmbedding(model_name=model_name, cache_dir=str(cache_dir))


class EmbeddingError(RuntimeError):
    pass


class TransientEmbeddingError(EmbeddingError):
    def __init__(
        self,
        message: str,
        *,
        status_code: int | None = None,
        retry_after_seconds: float | None = None,
    ):
        super().__init__(message)
        self.status_code = status_code
        self.retry_after_seconds = retry_after_seconds


class Embedder:
    def __init__(self, config: Config):
        self.config = config

    @property
    def dimension(self) -> int:
        return self.config.embedding_dimension

    def _prefix(self, text: str, query: bool) -> str:
        if "e5" in self.config.embedding_model.lower():
            return ("query: " if query else "passage: ") + text
        return text

    def _fastembed(self, texts: List[str], query: bool) -> List[List[float]]:
        prepared = [self._prefix(text, query) for text in texts]
        with _FASTEMBED_LOCK:
            model = _load_fastembed_model(self.config.embedding_model, self.config.model_cache.resolve())
            vectors = [vector.tolist() for vector in model.embed(prepared, batch_size=self.config.batch_size)]
        self._validate_vectors(vectors)
        return vectors

    def _openai_compatible(self, texts: List[str], query: bool) -> List[List[float]]:
        endpoint = self.config.embedding_base_url
        if not endpoint.endswith("/embeddings"):
            endpoint += "/embeddings"
        payload = json.dumps(
            {
                "model": self.config.embedding_model,
                "input": [self._prefix(text, query) for text in texts],
            }
        ).encode("utf-8")
        headers = {"Content-Type": "application/json"}
        if self.config.embedding_api_key:
            headers["Authorization"] = f"Bearer {self.config.embedding_api_key}"
        request = urllib.request.Request(endpoint, data=payload, headers=headers, method="POST")
        opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
        last_error: Exception | None = None
        last_status: int | None = None
        for attempt in range(3):
            try:
                with opener.open(request, timeout=120) as response:
                    body = json.loads(response.read().decode("utf-8"))
                break
            except urllib.error.HTTPError as exc:
                if exc.code == 429:
                    retry_after = _parse_retry_after(
                        exc.headers.get("Retry-After") if exc.headers is not None else None
                    )
                    raise TransientEmbeddingError(
                        "Embedding endpoint rate limited: HTTP 429",
                        status_code=429,
                        retry_after_seconds=retry_after,
                    ) from exc
                if exc.code not in {408, 500, 502, 503, 504}:
                    raise EmbeddingError(f"Embedding endpoint failed: HTTP {exc.code}") from exc
                last_error = exc
                last_status = exc.code
            except (urllib.error.URLError, TimeoutError, json.JSONDecodeError) as exc:
                last_error = exc
            if attempt < 2:
                time.sleep(0.25 * (2**attempt))
        else:
            detail = f"HTTP {last_status}" if last_status is not None else str(last_error)
            raise TransientEmbeddingError(
                f"Embedding endpoint failed after 3 attempts: {detail}",
                status_code=last_status,
            ) from last_error
        data = sorted(body.get("data", []), key=lambda item: item.get("index", 0))
        vectors = [item["embedding"] for item in data]
        if len(vectors) != len(texts):
            raise EmbeddingError(f"Embedding endpoint returned {len(vectors)} vectors for {len(texts)} texts")
        self._validate_vectors(vectors)
        return vectors

    def _validate_vectors(self, vectors: Iterable[List[float]]) -> None:
        for vector in vectors:
            if len(vector) != self.dimension:
                raise EmbeddingError(
                    f"Embedding dimension mismatch: expected {self.dimension}, got {len(vector)}"
                )

    def embed_documents(self, texts: List[str]) -> List[List[float]]:
        if not texts:
            return []
        if self.config.embedding_provider == "fastembed":
            return self._fastembed(texts, query=False)
        return self._openai_compatible(texts, query=False)

    def embed_query(self, text: str) -> List[float]:
        if self.config.embedding_provider == "fastembed":
            return self._fastembed([text], query=True)[0]
        return self._openai_compatible([text], query=True)[0]
