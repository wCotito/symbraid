from __future__ import annotations

import hashlib
import contextlib
import io
import json
import os
import subprocess
import tempfile
import unittest
import urllib.error
import uuid
from dataclasses import replace
from pathlib import Path
from unittest import mock

from symbraid import __version__
from symbraid.cli import build_parser
from symbraid.config import Config
from symbraid.embeddings import Embedder, EmbeddingError
from symbraid.indexer import SymbraidIndexer, repo_identity
from symbraid.lancedb_store import LanceDBStore
from symbraid.locking import ProjectLock
from symbraid.qdrant import QdrantStore
from symbraid.registry import Registry, default_registry, project_id
from symbraid.service import SymbraidService


def config(backend, location, *, qdrant_url="http://127.0.0.1:18133"):
    return Config.from_mapping({
        "backend": backend, "lancedb_path": location,
        "qdrant_url": qdrant_url, "collection": location,
        "embedding_dimension": 3, "lock_dir": Path(location).parent / "locks" if backend == "lancedb" else Path(tempfile.gettempdir()) / "symbraid-tests",
    })


def points(repo="fixture"):
    return [
        {"id": str(uuid.uuid4()), "vector": [0.0, 0.0, 0.0], "payload": {"type": "metadata", "repo_id": repo, "indexing_complete": True, "schema_version": 1, "embedding_provider": "fixture", "embedding_model": "fixture", "embedding_dimension": 3}},
        {"id": str(uuid.uuid4()), "vector": [1.0, 0.0, 0.0], "payload": {"type": "chunk", "repo_id": repo, "path": "src/auth.py", "language": "python", "symbol": "refresh", "kind": "function", "start_line": 1, "end_line": 2, "file_hash": "f1", "content_hash": "c1", "text": "refresh access token"}},
        {"id": str(uuid.uuid4()), "vector": [0.0, 1.0, 0.0], "payload": {"type": "chunk", "repo_id": repo, "path": "src/cache.py", "language": "python", "symbol": "cache", "kind": "function", "start_line": 1, "end_line": 2, "file_hash": "f2", "content_hash": "c2", "text": "cache data"}},
    ]


class StoreContract:
    store = None

    def exercise(self):
        self.store.ensure_collection(); self.store.upsert(points())
        self.assertEqual(self.store.count_chunks("fixture"), 2)
        self.assertEqual(self.store.query([1.0, 0.0, 0.0], "fixture", 1)[0]["payload"]["path"], "src/auth.py")
        filtered = self.store.query([1.0, 0.0, 0.0], "fixture", 1, paths=["src/cache.py"])
        self.assertEqual(filtered[0]["payload"]["path"], "src/cache.py")
        scoped = self.store.scroll_repo("fixture", ["path"], paths=["src/cache.py"])
        self.assertEqual([point["payload"]["path"] for point in scoped], ["src/cache.py"])
        self.assertEqual(
            {point["payload"]["path"] for point in self.store.iter_chunks("fixture")},
            {"src/auth.py", "src/cache.py"},
        )
        self.store.delete_paths("fixture", ["src/cache.py"])
        self.assertEqual(self.store.count_chunks("fixture"), 1)
        exported = self.store.export_points("fixture")
        self.assertTrue(any((p.get("payload") or {}).get("type") == "metadata" for p in exported))
        self.store.delete_repo("fixture"); self.assertEqual(self.store.count_chunks("fixture"), 0)


class LanceDBContractTests(unittest.TestCase, StoreContract):
    def test_contract(self):
        with tempfile.TemporaryDirectory() as directory:
            self.store = LanceDBStore(config("lancedb", directory)); self.exercise()

    @unittest.skipUnless(os.name == "nt", "Windows LanceDB transaction path regression")
    def test_registered_source_with_long_project_and_storage_paths(self):
        for legacy_length in (158, 166, 174):
            with self.subTest(legacy_length=legacy_length), tempfile.TemporaryDirectory() as directory:
                root = Path(directory).resolve()
                project_root = root / ("project-" + "p" * 25)
                project_root.mkdir()
                legacy_name = f"{project_root.name}-{project_id(str(project_root))}"
                padding = legacy_length - len(str(root)) - len(legacy_name) - 2
                self.assertGreater(padding, 0)
                storage_root = root / ("d" * padding)
                legacy_directory = storage_root / legacy_name
                self.assertEqual(len(str(legacy_directory)), legacy_length)
                # Control: the pre-PR layout works with the same project/root.
                self.store = LanceDBStore(config("lancedb", legacy_directory))
                self.exercise()

                registry = Registry(root / "config.json")
                data = default_registry()
                data["defaults"]["lancedb_root"] = str(storage_root)
                data["profiles"]["default-code"]["dimension"] = 3
                registry.save(data)
                project = registry.register_project(str(project_root))
                source = project["sources"][project["active_source_id"]]
                self.assertEqual(Path(source["location"]["directory"]).parent, storage_root)
                self.store = LanceDBStore(registry.resolved_config(project, source))
                # Real table creation, vector/metadata writes, query, and deletes.
                self.exercise()

    @unittest.skipUnless(os.name == "nt", "Windows LanceDB path budget")
    def test_registered_source_at_windows_path_budget(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory).resolve()
            project_root = root / "repo"
            project_root.mkdir()
            storage_root = root / ("d" * (160 - len(str(root)) - 34))
            registry = Registry(root / "config.json")
            data = default_registry()
            data["defaults"]["lancedb_root"] = str(storage_root)
            data["profiles"]["default-code"]["dimension"] = 3
            registry.save(data)
            project = registry.register_project(str(project_root))
            source = project["sources"][project["active_source_id"]]
            self.assertEqual(len(source["location"]["directory"].encode("utf-16-le")) // 2, 160)
            self.store = LanceDBStore(registry.resolved_config(project, source))
            self.exercise()


class QdrantContractTests(unittest.TestCase, StoreContract):
    def test_contract(self):
        endpoint = os.environ.get("SYMBRAID_QDRANT_URL")
        if not endpoint:
            self.skipTest("set SYMBRAID_QDRANT_URL to a disposable Qdrant")
        name = "symbraid-test-" + uuid.uuid4().hex[:12]
        self.store = QdrantStore(config("qdrant", name, qdrant_url=endpoint))
        try: self.exercise()
        finally: self.store._request("DELETE", f"/collections/{name}", allow_404=True)

    def test_backend_transfer_validates_and_retains_source(self):
        endpoint = os.environ.get("SYMBRAID_QDRANT_URL")
        if not endpoint:
            self.skipTest("set SYMBRAID_QDRANT_URL to a disposable Qdrant")
        with tempfile.TemporaryDirectory() as directory:
            base = Path(directory).resolve()
            root = base / "проект"
            root.mkdir()
            (root / "пример.md").write_text("Проверка переноса", encoding="utf-8")
            for number in range(64):
                (root / f"fixture-{number}.md").write_text(f"Transfer fixture {number}", encoding="utf-8")
            expected_chunks = 65
            with mock.patch.dict(os.environ, {"SYMBRAID_HOME": str(base / "app")}):
                registry = Registry()
                settings = default_registry()
                settings["defaults"]["qdrant_url"] = endpoint
                settings["profiles"]["default-code"]["dimension"] = 3
                registry.save(settings)
                project = registry.register_project(str(root))
                original = project["active_source_id"]
                service = SymbraidService(registry)
                with mock.patch("symbraid.service.Embedder") as embedder:
                    embedder.return_value.embed_documents.side_effect = lambda texts: [[1.0, 0.0, 0.0] for _ in texts]
                    service.index(str(root))
                    embedder.reset_mock()
                    with mock.patch.object(LanceDBStore, "export_points", side_effect=AssertionError("full export")):
                        result = service.migrate_backend(str(root), "qdrant")
                    embedder.return_value.embed_documents.assert_not_called()
                project, target = registry.active_source(str(root))
                store = QdrantStore(registry.resolved_config(project, target))
                try:
                    self.assertEqual(result["chunks"], expected_chunks)
                    self.assertEqual(service.status(str(root))["chunks"], expected_chunks)
                    self.assertEqual(project["active_source_id"], result["to"])
                    with mock.patch.object(QdrantStore, "export_points", side_effect=AssertionError("full export")):
                        reverse = service.migrate_backend(str(root), "lancedb")
                    self.assertEqual(reverse["chunks"], expected_chunks)
                    self.assertEqual(service.status(str(root))["source_id"], reverse["to"])
                    self.assertEqual(service.use_source(str(root), original)["active_source_id"], original)
                    self.assertEqual(service.status(str(root))["chunks"], expected_chunks)
                finally:
                    store._request("DELETE", f"/collections/{store.collection}", allow_404=True)


class IndexConsistencyTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        base = Path(temporary.name).resolve()
        self.root = base / "project"
        self.root.mkdir()
        self.config = replace(config("lancedb", base / "db"), chunk_chars=400)
        self.store = LanceDBStore(self.config)
        self.embedder = mock.Mock()
        self.embedder.embed_documents.side_effect = lambda texts: [[1.0, 0.0, 0.0] for _ in texts]
        self.embedder.embed_query.return_value = [1.0, 0.0, 0.0]
        self.indexer = SymbraidIndexer(self.config, self.store, self.embedder)

    def test_partial_file_write_is_not_searchable_and_is_fully_reconciled(self):
        source = self.root / "example.md"
        source.write_text("\n".join(f"{line} " + "x" * 80 for line in range(25)), encoding="utf-8")
        chunks = self.indexer.chunks_for_file(self.root, source, repo_identity(self.root))
        expected = len({self.indexer._point_id(chunk) for chunk in chunks})
        self.assertGreater(expected, 1)
        upsert = self.store.upsert

        def partial_write(points):
            upsert(points[:1])
            if len(points) > 1:
                raise TimeoutError("interrupted chunk write")

        with mock.patch.object(self.store, "upsert", side_effect=partial_write):
            with self.assertRaises(TimeoutError):
                self.indexer.index_project(str(self.root))

        with self.assertRaisesRegex(RuntimeError, "incomplete"):
            self.indexer.semantic_search("example", str(self.root))
        self.embedder.embed_query.assert_not_called()
        self.indexer.refresh_files(str(self.root), ["unrelated.py"])
        status = self.indexer.index_status(str(self.root))
        self.assertTrue(status["metadata"]["indexing_complete"])
        self.assertEqual(status["metadata"]["chunk_count"], expected)
        self.assertEqual(status["chunks"], expected)

    def test_status_and_search_do_not_create_lancedb(self):
        self.assertFalse(self.indexer.index_status(str(self.root))["indexed"])
        with self.assertRaisesRegex(RuntimeError, "index"):
            self.indexer.semantic_search("example", str(self.root))
        self.assertFalse(self.config.lancedb_path.exists())

    def test_search_rejects_mismatched_embedding_profile(self):
        (self.root / "example.md").write_text("a file", encoding="utf-8")
        self.indexer.index_project(str(self.root))
        mismatched = replace(self.config, embedding_model="another-model")
        indexer = SymbraidIndexer(mismatched, LanceDBStore(mismatched), self.embedder)
        with self.assertRaisesRegex(RuntimeError, "embedding_model"):
            indexer.semantic_search("example", str(self.root))
        self.embedder.embed_query.assert_not_called()

    def test_search_rejects_a_revision_changed_by_another_store_instance(self):
        (self.root / "example.md").write_text("a file", encoding="utf-8")
        self.indexer.index_project(str(self.root))
        writer = LanceDBStore(self.config)
        query = self.store.query

        def mutate_after_query(*args, **kwargs):
            results = query(*args, **kwargs)
            writer.upsert([self.indexer._metadata_point(
                self.root, repo_identity(self.root), True, 1, 1, "new-revision"
            )])
            return results

        with mock.patch.object(self.store, "query", side_effect=mutate_after_query):
            with self.assertRaisesRegex(RuntimeError, "changed during"):
                self.indexer.semantic_search("example", str(self.root))

    def test_path_filter_finds_candidates_after_the_global_limit(self):
        repo_id = repo_identity(self.root)
        rows = points(repo_id)
        rows[0]["payload"].update(
            embedding_provider=self.config.embedding_provider,
            embedding_model=self.config.embedding_model,
            chunk_count=111,
        )
        rows[2]["payload"]["path"] = "docs/cache.py"
        for index in range(109):
            rows.append({
                **rows[1], "id": str(uuid.uuid4()),
                "payload": {**rows[1]["payload"], "path": f"src/file-{index}.py"},
            })
        self.store.ensure_collection()
        self.store.upsert(rows)
        result = self.indexer.semantic_search("cache", str(self.root), 1, "DOCS/*")
        self.assertEqual([item["path"] for item in result["results"]], ["docs/cache.py"])

    def test_empty_project_can_be_indexed(self):
        result = self.indexer.index_project(str(self.root))
        self.assertEqual(result["chunks_total"], 0)
        self.assertTrue(self.indexer.index_status(str(self.root))["metadata"]["indexing_complete"])

    def test_disappearing_file_is_treated_as_missing(self):
        self.assertIsNone(self.indexer._read_text(self.root / "deleted.py"))

    def test_existing_file_refresh_checks_only_the_requested_path(self):
        edited = self.root / "edited.md"
        edited.write_text("before", encoding="utf-8")
        (self.root / "unrelated.md").write_text("unchanged", encoding="utf-8")
        self.indexer.index_project(str(self.root))
        edited.write_text("after", encoding="utf-8")

        with mock.patch.object(self.indexer, "_list_files", wraps=self.indexer._list_files) as list_files:
            result = self.indexer.refresh_files(str(self.root), ["edited.md"])
        list_files.assert_called_once_with(self.root, paths={"edited.md"})
        self.assertEqual(result["chunks_written"], 1)
        self.assertEqual(result["chunks_total"], 2)
        self.assertEqual(self.indexer.index_status(str(self.root))["metadata"]["file_count"], 2)

    def test_file_additions_and_deletions_refresh_the_file_total(self):
        original = self.root / "original.md"
        original.write_text("before", encoding="utf-8")
        self.indexer.index_project(str(self.root))
        other = self.root / "other.md"
        other.write_text("new file", encoding="utf-8")
        self.indexer.refresh_files(str(self.root), [other.name])
        self.assertEqual(self.indexer.index_status(str(self.root))["metadata"]["file_count"], 2)
        original.unlink()
        self.indexer.refresh_files(str(self.root), [original.name])
        status = self.indexer.index_status(str(self.root))
        self.assertEqual(status["metadata"]["file_count"], 1)
        self.assertEqual(status["chunks"], 1)

    def test_status_reads_only_metadata_and_exact_count_from_qdrant(self):
        repo_id = repo_identity(self.root)
        store = QdrantStore(config("qdrant", "fixture"))
        with mock.patch.object(store, "_request", side_effect=[
            {"result": {"points": [{"payload": {"type": "metadata", "repo_id": repo_id}}]}},
            {"result": {"count": 100_000}},
        ]) as request:
            status = SymbraidIndexer(store.config, store, self.embedder).index_status(str(self.root))
        self.assertEqual(status["chunks"], 100_000)
        self.assertEqual(request.call_count, 2)
        self.assertIn({"key": "type", "match": {"value": "metadata"}}, request.call_args_list[0].args[2]["filter"]["must"])


class SafetyTests(unittest.TestCase):
    def test_cli_metadata_commands(self):
        self.assertEqual(build_parser().parse_args(["paths"]).command, "paths")
        output = io.StringIO()
        with contextlib.redirect_stdout(output), self.assertRaises(SystemExit) as raised:
            build_parser().parse_args(["--version"])
        self.assertEqual(raised.exception.code, 0)
        self.assertEqual(output.getvalue().strip(), f"symbraid {__version__}")

    def test_project_id_and_lock(self):
        with tempfile.TemporaryDirectory() as directory:
            first = ProjectLock(Path(directory), "repo", 1); second = ProjectLock(Path(directory), "repo", .1)
            first.acquire()
            try:
                with self.assertRaises(TimeoutError): second.acquire()
            finally: first.release()

    def test_recursive_ignored_directories(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory); (root / "src").mkdir(); (root / "nested" / "node_modules").mkdir(parents=True)
            (root / "src" / "ok.py").write_text("def ok(): pass\n", encoding="utf-8")
            (root / "nested" / "node_modules" / "bad.js").write_text("bad()", encoding="utf-8")
            cfg = Config.from_mapping({"backend": "lancedb", "lancedb_path": root / "db", "embedding_dimension": 3, "rg_path": "rg"})
            files = SymbraidIndexer(cfg, None, None)._list_files(root)
            self.assertEqual([p.relative_to(root).as_posix() for p in files], ["src/ok.py"])

    def test_transient_embedding_failure_is_retried(self):
        cfg = Config.from_mapping({
            "embedding_provider": "openai-compatible",
            "embedding_model": "fixture",
            "embedding_dimension": 3,
            "embedding_base_url": "http://127.0.0.1:1/v1",
        })
        response = io.BytesIO(b'{"data":[{"index":0,"embedding":[1.0,0.0,0.0]}]}')
        opener = mock.Mock()
        opener.open.side_effect = [urllib.error.URLError("temporary"), response]
        with mock.patch("symbraid.embeddings.urllib.request.build_opener", return_value=opener), mock.patch(
            "symbraid.embeddings.time.sleep"
        ) as sleep:
            self.assertEqual(Embedder(cfg).embed_query("query"), [1.0, 0.0, 0.0])
        self.assertEqual(opener.open.call_count, 2)
        sleep.assert_called_once()

    def test_fastembed_reuses_a_loaded_model_between_embedder_instances(self):
        with tempfile.TemporaryDirectory() as directory:
            cfg = Config.from_mapping({
                "model_cache": directory, "embedding_model": "local-fixture", "embedding_dimension": 3,
            })
            vector = mock.Mock()
            vector.tolist.return_value = [1.0, 0.0, 0.0]
            with mock.patch("fastembed.TextEmbedding") as loader:
                loader.return_value.embed.return_value = [vector]
                self.assertEqual(Embedder(cfg).embed_query("one"), [1.0, 0.0, 0.0])
                self.assertEqual(Embedder(cfg).embed_query("two"), [1.0, 0.0, 0.0])
            loader.assert_called_once()

    def test_permanent_embedding_http_error_is_not_retried_or_leaked(self):
        cfg = Config.from_mapping({
            "embedding_provider": "openai-compatible",
            "embedding_model": "fixture",
            "embedding_dimension": 3,
            "embedding_base_url": "https://embedding.invalid/v1",
            "embedding_api_key": "never-print-this-secret",
        })
        opener = mock.Mock()
        opener.open.side_effect = urllib.error.HTTPError(
            cfg.embedding_base_url, 401, "Unauthorized", {}, None
        )
        with mock.patch("symbraid.embeddings.urllib.request.build_opener", return_value=opener), mock.patch(
            "symbraid.embeddings.time.sleep"
        ) as sleep, self.assertRaises(EmbeddingError) as raised:
            Embedder(cfg).embed_query("query")
        self.assertEqual(opener.open.call_count, 1)
        sleep.assert_not_called()
        self.assertNotIn(cfg.embedding_api_key, str(raised.exception))
        self.assertIn("HTTP 401", str(raised.exception))

    def test_transient_embedding_failure_stops_after_three_attempts(self):
        cfg = Config.from_mapping({
            "embedding_provider": "openai-compatible",
            "embedding_model": "fixture",
            "embedding_dimension": 3,
            "embedding_base_url": "http://127.0.0.1:1/v1",
        })
        opener = mock.Mock()
        opener.open.side_effect = urllib.error.URLError("temporary")
        with mock.patch("symbraid.embeddings.urllib.request.build_opener", return_value=opener), mock.patch(
            "symbraid.embeddings.time.sleep"
        ) as sleep, self.assertRaisesRegex(EmbeddingError, "after 3 attempts"):
            Embedder(cfg).embed_query("query")
        self.assertEqual(opener.open.call_count, 3)
        self.assertEqual(sleep.call_count, 2)

    def test_alias_paths_are_canonicalized_for_containment(self):
        with tempfile.TemporaryDirectory() as directory:
            base = Path(directory)
            alias_root = base / "RUNNER~1"
            canonical_root = base / "runner"
            canonical_file = canonical_root / "src" / "ok.py"
            canonical_file.parent.mkdir(parents=True)
            canonical_file.write_text("def ok(): pass\n", encoding="utf-8")
            alias_file = alias_root / "src" / "ok.py"
            original_resolve = Path.resolve

            def resolve(value, *args, **kwargs):
                if value == alias_root:
                    return canonical_root
                if value == alias_file:
                    return canonical_file
                return original_resolve(value, *args, **kwargs)

            cfg = Config.from_mapping({
                "backend": "lancedb", "lancedb_path": base / "db",
                "embedding_dimension": 3, "rg_path": "rg",
            })
            listed = mock.Mock(stdout="src/ok.py\0")
            with mock.patch("symbraid.indexer.subprocess.run", return_value=listed), mock.patch.object(
                Path, "resolve", resolve
            ):
                files = SymbraidIndexer(cfg, None, None)._list_files(alias_root)
            self.assertEqual(files, [alias_file])
    def test_mcp_exposes_read_only_tools(self):
        source_path = Path(__file__).parents[1] / "src/symbraid/mcp_server.py"
        source = source_path.read_text(encoding="utf-8")
        self.assertEqual(source.count("@server.tool()"), 3)
        for forbidden in ("index_project", "refresh_files", "remove_project"):
            self.assertNotIn(f"def {forbidden}", source)


if __name__ == "__main__": unittest.main()
