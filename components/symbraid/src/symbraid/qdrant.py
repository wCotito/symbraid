from __future__ import annotations

import json
import socket
import ssl
import urllib.error
import urllib.parse
import urllib.request
from typing import Any, Dict, Generator, Iterable, List, Optional, Sequence

from .config import Config
from .network import parse_retry_after


class QdrantError(RuntimeError):
    def __init__(
        self, message: str, *, status_code: int | None = None, retry_after_seconds: float | None = None,
    ):
        super().__init__(message)
        self.status_code = status_code
        self.retry_after_seconds = retry_after_seconds


class TransientQdrantError(QdrantError):
    pass


class QdrantStore:
    def __init__(self, config: Config):
        self.config = config
        self.base_url = config.qdrant_url.rstrip("/")
        self.collection = config.collection
        self.opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))

    def _request(
        self,
        method: str,
        path: str,
        body: Optional[Dict[str, Any]] = None,
        allow_404: bool = False,
    ) -> Optional[Dict[str, Any]]:
        data = None if body is None else json.dumps(body).encode("utf-8")
        headers = {"Content-Type": "application/json"}
        if self.config.qdrant_api_key:
            headers["api-key"] = self.config.qdrant_api_key
        request = urllib.request.Request(
            f"{self.base_url}{path}", data=data, headers=headers, method=method
        )
        try:
            read_only = method == "GET" or path.endswith(("/scroll", "/count", "/query", "/search"))
            with self.opener.open(request, timeout=30 if read_only else 120) as response:
                raw = response.read()
                return json.loads(raw.decode("utf-8")) if raw else {}
        except urllib.error.HTTPError as exc:
            with exc:
                if allow_404 and exc.code == 404:
                    return None
                retryable = exc.code in {408, 429, 500, 502, 503, 504}
                retry_after = exc.headers.get("Retry-After") if exc.headers else None
                error = TransientQdrantError if retryable else QdrantError
                raise error(
                    f"Qdrant HTTP {exc.code}", status_code=exc.code,
                    retry_after_seconds=parse_retry_after(retry_after),
                ) from exc
        except OSError as exc:
            reason = exc.reason if isinstance(exc, urllib.error.URLError) else exc
            permanent = isinstance(reason, ssl.SSLCertVerificationError) or (
                isinstance(reason, socket.gaierror) and reason.errno != socket.EAI_AGAIN
            )
            error = QdrantError if permanent else TransientQdrantError
            raise error(f"Qdrant request failed: {reason}") from exc
        except (UnicodeDecodeError, json.JSONDecodeError) as exc:
            raise QdrantError("Qdrant returned an invalid JSON response") from exc

    def health(self) -> Dict[str, Any]:
        result = self._request("GET", "/collections")
        return {"ok": True, "collections": len(result["result"]["collections"])}

    def ensure_collection(self) -> None:
        info = self._request("GET", f"/collections/{self.collection}", allow_404=True)
        if info is not None:
            vectors = info["result"]["config"]["params"]["vectors"]
            size = vectors.get("size") if isinstance(vectors, dict) else None
            distance = vectors.get("distance") if isinstance(vectors, dict) else None
            if size != self.config.embedding_dimension or str(distance).lower() != "cosine":
                raise QdrantError(
                    f"Collection {self.collection} has incompatible vectors: size={size}, distance={distance}"
                )
            return
        self._request(
            "PUT",
            f"/collections/{self.collection}",
            {
                "vectors": {
                    "size": self.config.embedding_dimension,
                    "distance": "Cosine",
                    "on_disk": True,
                }
            },
        )
        for field in ("repo_id", "path", "type", "language", "symbol"):
            self._request(
                "PUT",
                f"/collections/{self.collection}/index?wait=true",
                {"field_name": field, "field_schema": "keyword"},
            )

    def scroll_repo(
        self, repo_id: str, payload_fields: List[str], with_vector: bool = False,
        *, paths: Sequence[str] | None = None,
    ) -> List[Dict[str, Any]]:
        return list(self._scroll_points(repo_id, payload_fields, with_vector, paths=paths))

    def _scroll_points(
        self, repo_id: str, payload_fields: List[str], with_vector: bool,
        *, paths: Sequence[str] | None = None, chunks_only: bool = False,
    ) -> Generator[Dict[str, Any], None, None]:
        must: List[Dict[str, Any]] = [{"key": "repo_id", "match": {"value": repo_id}}]
        if chunks_only:
            must.append({"key": "type", "match": {"value": "chunk"}})
        if paths is not None:
            if not paths:
                return
            must.append({"key": "path", "match": {"any": list(paths)}})
        offset: Any = None
        while True:
            body: Dict[str, Any] = {
                "filter": {"must": must},
                "limit": 64 if with_vector else 256,
                "with_payload": True if with_vector and not payload_fields else payload_fields,
                "with_vector": with_vector,
            }
            if offset is not None:
                body["offset"] = offset
            result = self._request(
                "POST", f"/collections/{self.collection}/points/scroll", body
            )["result"]
            yield from result.get("points", [])
            offset = result.get("next_page_offset")
            if offset is None:
                break

    def iter_chunks(self, repo_id: str) -> Generator[Dict[str, Any], None, None]:
        yield from self._scroll_points(repo_id, [], True, chunks_only=True)

    def get_metadata(self, repo_id: str) -> Optional[Dict[str, Any]]:
        response = self._request(
            "POST",
            f"/collections/{self.collection}/points/scroll",
            {
                "filter": {"must": [
                    {"key": "repo_id", "match": {"value": repo_id}},
                    {"key": "type", "match": {"value": "metadata"}},
                ]},
                "limit": 1,
                "with_payload": True,
                "with_vector": False,
            },
            allow_404=True,
        )
        points = response["result"]["points"] if response is not None else []
        return points[0]["payload"] if points else None

    def list_paths(self, repo_id: str) -> set[str]:
        return {
            point["payload"]["path"]
            for point in self.scroll_repo(repo_id, ["path"])
            if (point.get("payload") or {}).get("path")
        }

    def delete_paths(self, repo_id: str, paths: Iterable[str]) -> int:
        unique = sorted(set(paths))
        deleted = 0
        for start in range(0, len(unique), 100):
            batch = unique[start : start + 100]
            self._request(
                "POST",
                f"/collections/{self.collection}/points/delete?wait=true",
                {
                    "filter": {
                        "must": [
                            {"key": "repo_id", "match": {"value": repo_id}},
                            {"key": "path", "match": {"any": batch}},
                        ]
                    }
                },
            )
            deleted += len(batch)
        return deleted

    def delete_repo(self, repo_id: str) -> None:
        self._request(
            "POST",
            f"/collections/{self.collection}/points/delete?wait=true",
            {"filter": {"must": [{"key": "repo_id", "match": {"value": repo_id}}]}},
        )

    def upsert(self, points: List[Dict[str, Any]]) -> None:
        for start in range(0, len(points), 64):
            self._request(
                "PUT",
                f"/collections/{self.collection}/points?wait=true",
                {"points": points[start : start + 64]},
            )

    def query(
        self,
        vector: List[float],
        repo_id: str,
        limit: int,
        *,
        paths: Sequence[str] | None = None,
    ) -> List[Dict[str, Any]]:
        must: List[Dict[str, Any]] = [
            {"key": "repo_id", "match": {"value": repo_id}},
            {"key": "type", "match": {"value": "chunk"}},
        ]
        if paths is not None:
            if not paths:
                return []
            must.append({"key": "path", "match": {"any": list(paths)}})
        body = {
            "query": vector,
            "filter": {"must": must},
            "limit": limit,
            "with_payload": True,
            "with_vector": False,
        }
        try:
            response = self._request(
                "POST", f"/collections/{self.collection}/points/query", body
            )
            return response["result"].get("points", [])
        except QdrantError as error:
            if error.status_code not in {404, 405}:
                raise
            if error.status_code == 404 and self._request(
                "GET", f"/collections/{self.collection}", allow_404=True,
            ) is None:
                raise
            fallback = dict(body)
            fallback["vector"] = fallback.pop("query")
            response = self._request(
                "POST", f"/collections/{self.collection}/points/search", fallback
            )
            return response.get("result", [])

    def count_chunks(self, repo_id: str) -> int:
        result = self._request(
            "POST",
            f"/collections/{self.collection}/points/count",
            {
                "filter": {
                    "must": [
                        {"key": "repo_id", "match": {"value": repo_id}},
                        {"key": "type", "match": {"value": "chunk"}},
                    ]
                },
                "exact": True,
            },
        )
        return int(result["result"]["count"])

    def export_points(self, repo_id: str) -> List[Dict[str, Any]]:
        return self.scroll_repo(repo_id, [], with_vector=True)
