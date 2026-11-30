from __future__ import annotations

import copy
import hashlib
import json
import uuid
from contextlib import closing, nullcontext
from itertools import islice
from pathlib import Path
from typing import Any, Dict, Optional, Sequence

from .embeddings import Embedder
from .config import Config
from .indexer import SymbraidIndexer, VectorStore, canonical_project, repo_identity, validate_metadata
from .lancedb_store import LanceDBStore
from .qdrant import QdrantStore
from .locking import watcher_status
from .paths import app_paths
from .registry import INDEX_RECIPE_KEYS, PROJECT_OVERRIDE_KEYS, Registry, normalize_project_path
from .secrets import SecretUpdate, get_secret


def _verify_source(
    metadata: Dict[str, Any] | None, repo_id: str, config: Config, actual: int,
) -> Dict[str, Any]:
    if not metadata or not metadata.get("indexing_complete"):
        raise RuntimeError("Source index has no complete metadata record")
    validate_metadata(metadata, repo_id, config)
    if actual != metadata.get("chunk_count"):
        raise RuntimeError(f"Source chunk count mismatch: recorded {metadata.get('chunk_count')}, found {actual}")
    return metadata


def _bind_qdrant_secret(
    source: Dict[str, Any], overrides: Dict[str, Any], update: SecretUpdate | None,
) -> SecretUpdate | None:
    if update is None or source["backend"] != "qdrant":
        return update
    location = source["location"]
    if not location.get("secret_ref"):
        return None
    reference = f"qdrant:source:{source['id']}"
    location["secret_ref"] = reference
    overrides["qdrant_secret_ref"] = reference
    return SecretUpdate(reference, update.value)


class SymbraidService:
    def __init__(self, registry: Optional[Registry] = None):
        self.registry = registry or Registry()

    def _profile(self, source: Dict[str, Any]) -> Dict[str, Any]:
        data = self.registry.load()
        profile_id = source.get("embedding_profile") or data["defaults"]["embedding_profile"]
        profile = data["profiles"].get(profile_id)
        if profile is None:
            raise ValueError(f"Embedding profile does not exist: {profile_id}")
        return profile

    def _config(
        self, project: Dict[str, Any], source: Dict[str, Any], resolve_secrets: bool = True,
    ):
        profile = self._profile(source)
        location = source.get("location") or {}
        return self.registry.resolved_config(
            project,
            source,
            embedding_secret=get_secret(profile.get("secret_ref", "")) if resolve_secrets else "",
            qdrant_secret=get_secret(location.get("secret_ref", "")) if resolve_secrets else "",
        )

    @staticmethod
    def _store(config):
        return QdrantStore(config) if config.backend == "qdrant" else LanceDBStore(config)

    def _active(self, project_path: str):
        project, source = self.registry.active_source(project_path)
        config = self._config(project, source)
        store = self._store(config)
        return project, source, config, SymbraidIndexer(config, store, Embedder(config))

    def index(self, project_path: str, force: bool = False) -> Dict[str, Any]:
        with self.registry.project_lock(project_path):
            project, source, _, indexer = self._active(project_path)
            result = indexer.index_project(project["path"], force)
        return {**result, "source_id": source["id"]}

    def refresh(self, project_path: str, files: Sequence[str]) -> Dict[str, Any]:
        with self.registry.project_lock(project_path):
            project, source, _, indexer = self._active(project_path)
            result = indexer.refresh_files(project["path"], files)
        return {**result, "source_id": source["id"], "backend": source["backend"]}

    def status(self, project_path: str) -> Dict[str, Any]:
        project, source, _, indexer = self._active(project_path)
        result = indexer.index_status(project["path"])
        return {
            **result, "source_id": source["id"], "backend": source["backend"],
            "auto_watch": bool(project.get("auto_watch")),
            "watcher": watcher_status(app_paths().locks, project["project_id"]),
        }

    def search(
        self, query: str, project_path: str, top_k: int = 10, path_filter: Optional[str] = None,
    ) -> Dict[str, Any]:
        if not query.strip():
            raise ValueError("query cannot be empty")
        project, source, _, indexer = self._active(project_path)
        results = indexer.semantic_search(query, project["path"], top_k, path_filter)["results"]
        if self.registry.project(project_path)["active_source_id"] != source["id"]:
            raise RuntimeError("The active source changed during search. Retry the query.")
        for item in results:
            item.update({"source_id": source["id"], "backend": source["backend"]})
        return {
            "status": "ok", "project": project["path"], "source_id": source["id"],
            "backend": source["backend"], "query": query, "results": results,
        }

    def list_sources(self, project_path: str) -> Dict[str, Any]:
        project = self.registry.project(project_path)
        return {
            "status": "ok", "project": project["path"],
            "active_source_id": project["active_source_id"],
            "auto_watch": bool(project.get("auto_watch")),
            "watcher": watcher_status(app_paths().locks, project["project_id"]),
            "overrides": project.get("overrides") or {},
            "sources": [self._public_source(source) for source in project["sources"].values()],
        }

    def use_source(self, project_path: str, source_id: str) -> Dict[str, Any]:
        with self.registry.project_lock(project_path):
            project = self.registry.project(project_path)
            if source_id not in project["sources"]:
                raise KeyError(f"Source does not exist: {source_id}")
            source = project["sources"][source_id]
            config = self._config(project, source)
            repo_id = repo_identity(canonical_project(project["path"]))
            status = SymbraidIndexer(config, self._store(config), Embedder(config)).index_status(project["path"])
            _verify_source(status.get("metadata"), repo_id, config, status["chunks"])
            project["active_source_id"] = source_id
            self.registry.update_project(project_path, project)
        return self.list_sources(project_path)

    @staticmethod
    def _public_profile(profile: Dict[str, Any]) -> Dict[str, Any]:
        return {
            key: value for key, value in profile.items() if key != "secret_ref"
        } | {"api_key_configured": bool(profile.get("secret_ref"))}

    @staticmethod
    def _public_source(source: Dict[str, Any]) -> Dict[str, Any]:
        result = copy.deepcopy(source)
        location = result.get("location") or {}
        reference = location.pop("secret_ref", "")
        if result.get("backend") == "qdrant":
            location["qdrant_api_key_configured"] = bool(reference)
        return result

    @staticmethod
    def _public_settings(settings: Dict[str, Any]) -> Dict[str, Any]:
        result = {key: value for key, value in settings.items() if key != "qdrant_secret_ref"}
        result["qdrant_api_key_configured"] = bool(settings.get("qdrant_secret_ref"))
        return result

    def settings_state(self, project_path: Optional[str] = None) -> Dict[str, Any]:
        data = self.registry.load()
        result: Dict[str, Any] = {
            "status": "ok", "schema_version": data["schema_version"],
            "defaults": self._public_settings(data["defaults"]),
            "profiles": {key: self._public_profile(value) for key, value in data["profiles"].items()},
        }
        if project_path:
            project = data["projects"].get(normalize_project_path(project_path))
            registered = project is not None
            if not registered:
                project = self.registry.preview_project(project_path)
                source = None
            else:
                project, source = self.registry.active_source(project_path)
            result["profiles"] = {
                key: self._public_profile(value)
                for key, value in data["profiles"].items()
                if value.get("scope", "global") == "global" or value.get("project_id") == project["project_id"]
            }
            effective = self.registry.resolved_settings(project)
            result["project"] = {
                "path": project["path"], "project_id": project["project_id"],
                "registered": registered,
                "auto_watch": bool(project.get("auto_watch")),
                "watcher": watcher_status(app_paths().locks, project["project_id"]) if registered else {"running": False, "owner": None},
                "overrides": self._public_settings(project.get("overrides") or {}),
                "effective": self._public_settings(effective),
                "active_source_id": project["active_source_id"] if registered else None,
                "active_source": self._public_source(source) if registered else None,
                "sources": [self._public_source(item) for item in project["sources"].values()] if registered else [],
            }
            if not registered:
                result["project"]["index_status"] = {"status": "not_registered", "indexed": False}
                return result
            try:
                result["project"]["index_status"] = self.status(project_path)
            except Exception as exc:
                result["project"]["index_status"] = {"status": "error", "error": str(exc)}
        return result

    def _desired(self, project: Dict[str, Any], payload: Dict[str, Any]) -> Dict[str, Any]:
        desired = self.registry.resolved_settings(project)
        defaults = self.registry.load()["defaults"]
        for key in payload.get("clear_overrides", []):
            if key in defaults:
                desired[key] = defaults[key]
        for key in PROJECT_OVERRIDE_KEYS:
            if key in payload and payload[key] is not None:
                desired[key] = payload[key]
        if desired["backend"] not in {"lancedb", "qdrant"}:
            raise ValueError("backend must be qdrant or lancedb")
        data = self.registry.load()
        if desired["embedding_profile"] not in data["profiles"]:
            raise KeyError(f"Profile does not exist: {desired['embedding_profile']}")
        profile = data["profiles"][desired["embedding_profile"]]
        if profile.get("scope") == "project" and profile.get("project_id") != project["project_id"]:
            raise ValueError("Embedding profile belongs to another project")
        if int(desired["debounce_ms"]) < 100:
            raise ValueError("debounce_ms must be at least 100")
        if int(desired["bulk_change_threshold"]) < 1 or int(desired["batch_size"]) < 1:
            raise ValueError("bulk_change_threshold and batch_size must be positive")
        if int(desired["max_file_bytes"]) < 1024:
            raise ValueError("max_file_bytes must be at least 1024")
        if int(desired["chunk_chars"]) < 400:
            raise ValueError("chunk_chars must be at least 400")
        if not 0 <= int(desired["chunk_overlap_chars"]) < int(desired["chunk_chars"]):
            raise ValueError("chunk_overlap_chars must be smaller than chunk_chars")
        if desired["backend"] == "qdrant" and not str(desired["qdrant_url"]).startswith(("http://", "https://")):
            raise ValueError("qdrant_url must be an HTTP(S) URL")
        return desired

    def plan_settings(self, project_path: str, payload: Dict[str, Any]) -> Dict[str, Any]:
        try:
            project = self.registry.project(project_path)
            registering = False
        except KeyError:
            # A valid project override can replace an overlong global root.
            project = self.registry.prepare_project(
                project_path, {key: value for key, value in payload.items() if value is not None},
            )
            registering = True
        source = project["sources"][project["active_source_id"]]
        desired = self._desired(project, payload)
        location = source.get("location") or {}
        current_root = str(Path(location.get("directory", ".")).parent) if source["backend"] == "lancedb" else ""
        structural = []
        if source.get("embedding_profile") != desired["embedding_profile"]:
            structural.append("embedding_profile")
        for key in INDEX_RECIPE_KEYS:
            if (source.get("recipe") or {}).get(key) != desired[key]:
                structural.append(key)
        connection = []
        if source["backend"] != desired["backend"]:
            connection.append("backend")
        elif desired["backend"] == "qdrant" and location.get("url") != desired["qdrant_url"]:
            connection.append("qdrant_url")
        elif desired["backend"] == "lancedb" and (
            Path(current_root).expanduser().resolve() != Path(desired["lancedb_root"]).expanduser().resolve()
        ):
            connection.append("lancedb_root")
        impact = "reindex" if structural else "transfer" if connection else "configuration-only"
        if registering:
            impact = "register"
            candidate = self.registry.prepare_project(project_path, desired)
            self._config(candidate, candidate["sources"][candidate["active_source_id"]], resolve_secrets=False)
        normalized = {
            "project": project["path"], "desired": desired, "impact": impact,
            "active_source_id": None if registering else source["id"],
            "structural_changes": structural, "connection_changes": connection,
            "replace_qdrant_key": bool(payload.get("_replace_qdrant_key", payload.get("qdrant_api_key"))),
            "clear_qdrant_key": bool(payload.get("clear_qdrant_api_key")),
        }
        profile = self.registry.load()["profiles"][desired["embedding_profile"]]
        identity = {key: profile.get(key, "") for key in ("provider", "model", "dimension", "base_url", "secret_ref")}
        normalized["embedding_profile_fingerprint"] = hashlib.sha256(
            json.dumps(identity, sort_keys=True, ensure_ascii=False).encode("utf-8")
        ).hexdigest()
        if registering:
            normalized["auto_watch"] = bool(payload.get("auto_watch", False))
            normalized["embedding"] = {key: value for key, value in identity.items() if key != "secret_ref"}
        digest = hashlib.sha256(json.dumps(normalized, sort_keys=True, ensure_ascii=False).encode("utf-8")).hexdigest()
        public = {**normalized, "desired": self._public_settings(desired)}
        return {"status": "ok", **public, "plan_hash": digest}

    def _transfer(
        self, project: Dict[str, Any], source: Dict[str, Any], target_config: Config, target_store: VectorStore,
    ) -> int:
        source_config = self._config(project, source)
        source_store = self._store(source_config)
        repo_id = repo_identity(canonical_project(project["path"]))
        metadata = source_store.get_metadata(repo_id)
        expected = source_store.count_chunks(repo_id) if metadata else 0
        metadata = _verify_source(metadata, repo_id, source_config, expected)
        validate_metadata(metadata, repo_id, target_config)
        transferred = 0
        with closing(source_store.iter_chunks(repo_id)) as chunks:
            while batch := list(islice(chunks, 64)):
                transferred += len(batch)
                if transferred > expected:
                    raise RuntimeError("Source exported more chunks than its verified count")
                if any(
                    point["payload"].get("repo_id") != repo_id
                    or len(point["vector"]) != target_config.embedding_dimension
                    for point in batch
                ):
                    raise RuntimeError("Source export contains a different project or vector dimension")
                target_store.upsert(batch)
        if transferred != expected:
            raise RuntimeError(f"Source export chunk count mismatch: expected {expected}, found {transferred}")
        if source_store.get_metadata(repo_id) != metadata:
            raise RuntimeError("Source changed during migration. Retry the transfer.")
        actual = target_store.count_chunks(repo_id)
        if actual != expected:
            raise RuntimeError(f"Source transfer verification failed: expected {expected}, got {actual}")
        target_store.upsert([{
            "id": str(uuid.uuid5(uuid.NAMESPACE_URL, f"{repo_id}:metadata")),
            "vector": [0.0] * target_config.embedding_dimension,
            "payload": metadata,
        }])
        _verify_source(target_store.get_metadata(repo_id), repo_id, target_config, actual)
        return actual

    def apply_project_settings(
        self,
        project_path: str,
        payload: Dict[str, Any],
        secret_update: Optional[SecretUpdate] = None,
    ) -> Dict[str, Any]:
        with self.registry.project_lock(project_path):
            return self._apply_project_settings(project_path, payload, secret_update)

    def _apply_project_settings(
        self, project_path: str, payload: Dict[str, Any], secret_update: Optional[SecretUpdate],
    ) -> Dict[str, Any]:
        def verify_plan() -> Dict[str, Any]:
            plan = self.plan_settings(project_path, payload)
            if payload.get("plan_hash") != plan["plan_hash"]:
                raise ValueError("Settings changed after planning; request a new plan")
            return plan

        plan = verify_plan()
        if plan["impact"] == "register":
            defaults = self.registry.load()["defaults"]
            overrides = {
                key: payload[key] for key in PROJECT_OVERRIDE_KEYS
                if payload.get(key) is not None and payload[key] != defaults[key]
            }
            auto_watch = bool(payload.get("auto_watch", False))
            project = self.registry.prepare_project(project_path, overrides, auto_watch)
            source = project["sources"][project["active_source_id"]]
            self._config(project, source, resolve_secrets=False)
            transaction = secret_update if secret_update is not None else nullcontext()
            with transaction:
                registered = self.registry.register_project(project_path, overrides, auto_watch, verify=verify_plan)
            return {"status": "ok", "impact": "register", "active_source_id": registered["active_source_id"]}
        project, source = self.registry.active_source(project_path)
        desired = self._desired(project, payload)
        updated = copy.deepcopy(project)
        overrides = updated.setdefault("overrides", {})
        for key in payload.get("clear_overrides", []):
            if key in PROJECT_OVERRIDE_KEYS:
                overrides.pop(key, None)
        for key in PROJECT_OVERRIDE_KEYS:
            if key in payload and payload[key] is not None:
                overrides[key] = payload[key]
        watch_value = payload.get("auto_watch", payload.get("watch_enabled"))
        if watch_value is not None:
            updated["auto_watch"] = bool(watch_value)
        if plan["impact"] == "configuration-only":
            current = updated["sources"][source["id"]]
            if desired["backend"] == "qdrant" and "qdrant_secret_ref" in desired:
                current.setdefault("location", {})["secret_ref"] = desired["qdrant_secret_ref"]
            secret_update = _bind_qdrant_secret(current, overrides, secret_update)
            self._config(updated, current, resolve_secrets=False)
            transaction = secret_update if secret_update is not None else nullcontext()
            with transaction:
                self.registry.update_project(project_path, updated, verify=verify_plan)
            return {"status": "ok", "impact": plan["impact"], "active_source_id": source["id"]}

        source_id = f"managed-{desired['backend']}-{uuid.uuid4().hex}"
        target = self.registry._managed_source(
            self.registry.load(), project["project_id"],
            desired["backend"], source_id=source_id, settings=desired,
        )
        secret_update = _bind_qdrant_secret(target, overrides, secret_update)
        self._config(updated, target, resolve_secrets=False)
        if plan["impact"] == "transfer":
            self._config(updated, source, resolve_secrets=False)
        transaction = secret_update if secret_update is not None else nullcontext()
        with transaction:
            target_store = None
            owns_target = False
            repo_id = repo_identity(canonical_project(project["path"]))
            try:
                target_config = self._config(updated, target)
                target_store = self._store(target_config)
                target_store.ensure_collection()
                if target_store.get_metadata(repo_id) is not None or target_store.count_chunks(repo_id) != 0:
                    raise RuntimeError("The newly allocated managed source is already in use")
                owns_target = True
                if plan["impact"] == "transfer":
                    chunks = self._transfer(updated, source, target_config, target_store)
                else:
                    indexer = SymbraidIndexer(target_config, target_store, Embedder(target_config))
                    result = indexer.index_project(project["path"], force=True)
                    chunks = int(result.get("chunks_total", result.get("chunks", result.get("chunk_count", 0))))
                    status = indexer.index_status(project["path"])
                    _verify_source(status.get("metadata"), repo_id, target_config, status["chunks"])
                    if status["chunks"] != chunks:
                        raise RuntimeError("New source chunk count differs from the indexing result")
                updated["sources"][target["id"]] = target
                updated["active_source_id"] = target["id"]
                self.registry.update_project(project_path, updated, verify=verify_plan)
            except BaseException:
                if owns_target and target_store is not None:
                    try:
                        target_store.delete_repo(repo_id)
                    except Exception:
                        pass
                raise
        return {
            "status": "ok", "impact": plan["impact"], "from": source["id"],
            "to": target["id"], "chunks": chunks, "source_retained": True,
        }

    def migrate_backend(self, project_path: str, backend: str) -> Dict[str, Any]:
        project, source = self.registry.active_source(project_path)
        if source["backend"] == backend:
            return {"status": "ok", "changed": False, "active_source_id": source["id"]}
        payload = {"backend": backend}
        plan = self.plan_settings(project_path, payload)
        result = self.apply_project_settings(project_path, {**payload, "plan_hash": plan["plan_hash"]})
        return {**result, "changed": True}
