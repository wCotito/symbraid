from __future__ import annotations

import argparse
import json
import sys
import urllib.request
from pathlib import Path
from typing import Any, Dict

from . import __version__
from .config import Config
from .embeddings import Embedder
from .locking import ProjectLock
from .paths import app_paths
from .redaction import error_payload, write_json
from .registry import PROJECT_OVERRIDE_KEYS, Registry, normalize_project_path, profile_projects, project_id
from .secrets import SecretUpdate, env_reference, get_secret
from .service import SymbraidService


def emit(value: Any) -> None:
    write_json(value, indent=2)


def stdin_json() -> Dict[str, Any]:
    raw = getattr(sys.stdin, "buffer", None)
    text = raw.read().decode("utf-8-sig") if raw is not None else sys.stdin.read()
    value = json.loads(text or "{}")
    if not isinstance(value, dict):
        raise ValueError("stdin JSON must be an object")
    return value


def save_registry(registry: Registry, data: Dict[str, Any], pending_secret=None) -> None:
    if pending_secret is None:
        registry.save(data)
        return
    with SecretUpdate(*pending_secret):
        registry.save(data)


def profile_set(registry: Registry, args, values: Dict[str, Any] | None = None) -> Dict[str, Any]:
    values = values or {}
    profile_id = values.get("profile_id") or args.profile_id
    api_key = values.get("api_key")
    api_key_env = values.get("api_key_env", getattr(args, "api_key_env", None))
    if getattr(args, "api_key_stdin", False):
        if api_key_env:
            raise ValueError("--api-key-stdin and --api-key-env are mutually exclusive")
        api_key = sys.stdin.read().rstrip("\r\n")

    identity = ("scope", "project_id", "provider", "model", "dimension", "base_url")
    with registry.write_lock():
        data = registry.load()
        previous = data["profiles"].get(profile_id) or {}
        profile = dict(previous)
        for name in ("display_name", *identity):
            value = values.get(name, getattr(args, name, None))
            if value is not None:
                profile[name] = value
        profile.setdefault("display_name", profile_id)
        profile.setdefault("scope", "global")
        profile.setdefault("provider", "fastembed")
        profile.setdefault("model", "jinaai/jina-embeddings-v2-base-code")
        profile.setdefault("dimension", 768)
        profile.setdefault("base_url", "")
        profile.setdefault("secret_ref", "")
        if profile["scope"] == "project" and not profile.get("project_id"):
            raise ValueError("project-scoped profile requires project_id")
        if profile["provider"] not in {"fastembed", "openai-compatible"}:
            raise ValueError("Unsupported embedding provider")
        profile["dimension"] = int(profile["dimension"])
        if profile["dimension"] <= 0:
            raise ValueError("dimension must be positive")
        if profile["provider"] == "openai-compatible" and not profile.get("base_url"):
            raise ValueError("base_url is required for openai-compatible profiles")
        defaults = {"scope": "global", "base_url": ""}
        if profile_projects(data, profile_id) and any(
            str(profile.get(name, defaults.get(name))) != str(previous.get(name, defaults.get(name)))
            for name in identity
        ):
            raise ValueError("Create a new embedding profile and use settings plan/apply to build a new source")

        pending_secret = None
        if api_key_env:
            profile["secret_ref"] = env_reference(str(api_key_env))
        elif api_key is not None:
            reference = f"embedding:{profile_id}"
            profile["secret_ref"] = reference if api_key else ""
            pending_secret = (reference, str(api_key))
        data["profiles"][profile_id] = profile
        save_registry(registry, data, pending_secret)

    public = {key: value for key, value in profile.items() if key != "secret_ref"}
    public["api_key_configured"] = bool(profile.get("secret_ref"))
    return {"status": "ok", "profile_id": profile_id, "profile": public}


def prepare_project_payload(registry: Registry, path: str, payload: Dict[str, Any]) -> Dict[str, Any]:
    """Return a secret-free payload; persistence happens after validation."""
    value = dict(payload)
    if value.get("qdrant_api_key_env"):
        if "qdrant_api_key" in value:
            raise ValueError("qdrant_api_key and qdrant_api_key_env are mutually exclusive")
        value["qdrant_secret_ref"] = env_reference(str(value["qdrant_api_key_env"]))
    elif "qdrant_api_key" in value or value.get("clear_qdrant_api_key"):
        reference = f"qdrant:project:{project_id(path)}"
        value["qdrant_secret_ref"] = "" if value.get("clear_qdrant_api_key") else reference
        value["_replace_qdrant_key"] = bool(value.get("qdrant_api_key"))
    value.pop("qdrant_api_key", None)
    value.pop("qdrant_api_key_env", None)
    return value


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="symbraid", description="Independent semantic code index")
    parser.add_argument("--version", action="version", version=f"%(prog)s {__version__}")
    commands = parser.add_subparsers(dest="command", required=True)

    commands.add_parser("paths")

    project = commands.add_parser("project")
    project_commands = project.add_subparsers(dest="project_command", required=True)
    register = project_commands.add_parser("register"); register.add_argument("path")
    project_commands.add_parser("list")
    remove = project_commands.add_parser("remove"); remove.add_argument("path")
    autowatch = project_commands.add_parser("autowatch"); autowatch.add_argument("path"); autowatch.add_argument("enabled", choices=("on", "off"))
    override = project_commands.add_parser("override"); override.add_argument("path")
    for key in PROJECT_OVERRIDE_KEYS:
        option = "--" + key.replace("_", "-")
        if key in {"debounce_ms", "bulk_change_threshold", "max_file_bytes", "chunk_chars", "chunk_overlap_chars", "batch_size"}:
            override.add_argument(option, type=int)
        elif key != "qdrant_secret_ref":
            override.add_argument(option)
    override.add_argument("--clear", action="append", choices=PROJECT_OVERRIDE_KEYS, default=[])
    override.add_argument("--clear-embedding-profile", action="store_true")

    source = commands.add_parser("source")
    source_commands = source.add_subparsers(dest="source_command", required=True)
    listing = source_commands.add_parser("list"); listing.add_argument("project")
    use = source_commands.add_parser("use"); use.add_argument("project"); use.add_argument("source_id")

    profile = commands.add_parser("profile")
    profile_commands = profile.add_subparsers(dest="profile_command", required=True)
    profile_commands.add_parser("list")
    set_profile = profile_commands.add_parser("set"); set_profile.add_argument("profile_id")
    set_profile.add_argument("--display-name"); set_profile.add_argument("--scope", choices=("global", "project")); set_profile.add_argument("--project-id")
    set_profile.add_argument("--provider", choices=("fastembed", "openai-compatible")); set_profile.add_argument("--model")
    set_profile.add_argument("--dimension", type=int); set_profile.add_argument("--base-url")
    set_profile.add_argument("--api-key-stdin", action="store_true"); set_profile.add_argument("--api-key-env")
    test_profile = profile_commands.add_parser("test"); test_profile.add_argument("profile_id")
    profile_commands.add_parser("test-config")
    delete_profile = profile_commands.add_parser("delete"); delete_profile.add_argument("profile_id")

    defaults = commands.add_parser("defaults")
    defaults_commands = defaults.add_subparsers(dest="defaults_command", required=True)
    defaults_commands.add_parser("show")
    set_defaults = defaults_commands.add_parser("set")
    set_defaults.add_argument("--backend", choices=("lancedb", "qdrant")); set_defaults.add_argument("--qdrant-url")
    set_defaults.add_argument("--qdrant-api-key-stdin", action="store_true"); set_defaults.add_argument("--qdrant-api-key-env"); set_defaults.add_argument("--lancedb-root")
    set_defaults.add_argument("--embedding-profile"); set_defaults.add_argument("--debounce-ms", type=int)
    set_defaults.add_argument("--bulk-change-threshold", type=int); set_defaults.add_argument("--max-file-bytes", type=int)
    set_defaults.add_argument("--chunk-chars", type=int); set_defaults.add_argument("--chunk-overlap-chars", type=int)
    set_defaults.add_argument("--batch-size", type=int); set_defaults.add_argument("--rg-path")

    settings = commands.add_parser("settings")
    settings_commands = settings.add_subparsers(dest="settings_command", required=True)
    show = settings_commands.add_parser("show"); show.add_argument("--project")
    plan = settings_commands.add_parser("plan"); plan.add_argument("project")
    apply_project = settings_commands.add_parser("apply-project"); apply_project.add_argument("project")
    settings_commands.add_parser("apply-defaults")
    settings_commands.add_parser("test-backend")

    index = commands.add_parser("index"); index.add_argument("project"); index.add_argument("--force", action="store_true")
    refresh = commands.add_parser("refresh"); refresh.add_argument("project"); refresh.add_argument("files", nargs="+")
    status = commands.add_parser("status"); status.add_argument("project")
    search = commands.add_parser("search"); search.add_argument("project"); search.add_argument("query")
    search.add_argument("--top-k", type=int, default=10); search.add_argument("--path-filter")
    migrate = commands.add_parser("migrate-backend"); migrate.add_argument("project"); migrate.add_argument("backend", choices=("lancedb", "qdrant"))
    watch = commands.add_parser("watch"); watch.add_argument("project")
    mcp_command = commands.add_parser("mcp")
    mcp_command.add_argument("--transport", choices=("stdio", "streamable-http"), default="stdio")
    mcp_command.add_argument("--project")
    mcp_command.add_argument("--host", default="127.0.0.1")
    mcp_command.add_argument("--port", type=int, default=8765)
    mcp_command.add_argument("--token-env", "--auth-token-env", dest="token_env")
    mcp_command.add_argument(
        "--allow-all-projects",
        action="store_true",
        help="For streamable-http, allow requests for all registered projects",
    )
    return parser


def test_profile_config(payload: Dict[str, Any]) -> Dict[str, Any]:
    config = Config.from_mapping({
        "backend": "lancedb", "lancedb_path": app_paths().cache / ".profile-test",
        "embedding_provider": payload.get("provider", "fastembed"),
        "embedding_model": payload.get("model", "jinaai/jina-embeddings-v2-base-code"),
        "embedding_dimension": int(payload.get("dimension", 768)),
        "embedding_base_url": payload.get("base_url", ""),
        "embedding_api_key": payload.get("api_key", ""),
    })
    config.validate()
    vector = Embedder(config).embed_query("Code Index profile connectivity test")
    return {"status": "ok", "dimension": len(vector)}


def validate_defaults(data: Dict[str, Any], candidate: Dict[str, Any]) -> None:
    profile = data["profiles"].get(candidate.get("embedding_profile"))
    if profile is None:
        raise KeyError(f"Profile does not exist: {candidate.get('embedding_profile')}")
    if profile.get("scope", "global") != "global":
        raise ValueError("Global defaults require a global embedding profile")
    config = Config.from_mapping({
        **candidate,
        "collection": "settings-validation",
        "lancedb_path": Path(candidate["lancedb_root"]) / "settings-validation",
        "embedding_provider": profile["provider"], "embedding_model": profile["model"],
        "embedding_dimension": profile["dimension"], "embedding_base_url": profile.get("base_url", ""),
    })
    config.validate()
    if int(candidate["debounce_ms"]) < 100:
        raise ValueError("debounce_ms must be at least 100")
    if int(candidate["bulk_change_threshold"]) < 1 or int(candidate["batch_size"]) < 1:
        raise ValueError("bulk_change_threshold and batch_size must be positive")


def apply_defaults(registry: Registry, changes: Dict[str, Any], pending_secret=None) -> None:
    with registry.write_lock():
        data = registry.load()
        defaults = data["defaults"]
        candidate = {**defaults, **{
            key: value for key, value in changes.items() if key in defaults and value is not None
        }}
        validate_defaults(data, candidate)
        data["defaults"] = candidate
        save_registry(registry, data, pending_secret)


def run(args) -> Any:
    registry = Registry()
    service = SymbraidService(registry)
    if args.command == "paths":
        paths = app_paths()
        return {
            "status": "ok",
            "config": str(paths.config),
            "data": str(paths.data),
            "cache": str(paths.cache),
            "state": str(paths.state),
        }
    if args.command == "project":
        if args.project_command == "list":
            return {"status": "ok", "projects": list(registry.load()["projects"].values())}
        if args.project_command == "register":
            return {"status": "ok", "project": registry.register_project(args.path)}
        with registry.project_lock(args.path):
            if args.project_command == "remove":
                with registry.write_lock():
                    data = registry.load()
                    removed = data["projects"].pop(normalize_project_path(args.path), None) is not None
                    registry.save(data)
                return {"status": "ok", "removed": removed, "index_retained": True}
            project = registry.project(args.path)
            if args.project_command == "autowatch":
                project["auto_watch"] = args.enabled == "on"
                registry.update_project(args.path, project)
                return {"status": "ok", "auto_watch": project["auto_watch"]}
            overrides = project.setdefault("overrides", {})
            clears = set(args.clear)
            if args.clear_embedding_profile:
                clears.add("embedding_profile")
            for name in clears:
                overrides.pop(name, None)
            for name in PROJECT_OVERRIDE_KEYS:
                value = getattr(args, name, None)
                if value is not None:
                    overrides[name] = value
            registry.update_project(args.path, project)
            return {"status": "ok", "overrides": overrides}

    if args.command == "source":
        return service.list_sources(args.project) if args.source_command == "list" else service.use_source(args.project, args.source_id)

    if args.command == "profile":
        data = registry.load()
        if args.profile_command == "list":
            return {"status": "ok", "profiles": service.settings_state()["profiles"]}
        if args.profile_command == "set":
            return profile_set(registry, args)
        if args.profile_command == "test-config":
            return test_profile_config(stdin_json())
        if args.profile_command == "delete":
            with registry.write_lock():
                data = registry.load()
                if args.profile_id == data["defaults"]["embedding_profile"]:
                    raise ValueError("Cannot delete the default profile")
                used = profile_projects(data, args.profile_id)
                if used:
                    raise ValueError(f"Profile is used by projects: {used}")
                removed = data["profiles"].pop(args.profile_id, None) is not None
                registry.save(data)
            return {"status": "ok", "removed": removed}
        profile = data["profiles"].get(args.profile_id)
        if profile is None:
            raise KeyError(f"Profile does not exist: {args.profile_id}")
        return test_profile_config({**profile, "api_key": get_secret(profile.get("secret_ref", ""))})

    if args.command == "defaults":
        if args.defaults_command == "show":
            return {"status": "ok", "defaults": service.settings_state()["defaults"]}
        mapping = {name: getattr(args, name) for name in (
            "backend", "qdrant_url", "lancedb_root", "embedding_profile", "debounce_ms",
            "bulk_change_threshold", "max_file_bytes", "chunk_chars", "chunk_overlap_chars", "batch_size", "rg_path",
        )}
        if args.qdrant_api_key_stdin and args.qdrant_api_key_env:
            raise ValueError("--qdrant-api-key-stdin and --qdrant-api-key-env are mutually exclusive")
        pending_secret = None
        if args.qdrant_api_key_stdin:
            reference = "qdrant:default"
            pending_secret = (reference, sys.stdin.read().rstrip("\r\n"))
            mapping["qdrant_secret_ref"] = reference
        elif args.qdrant_api_key_env:
            mapping["qdrant_secret_ref"] = env_reference(args.qdrant_api_key_env)
        apply_defaults(registry, mapping, pending_secret)
        return {"status": "ok", "defaults": service.settings_state()["defaults"]}

    if args.command == "settings":
        if args.settings_command == "show":
            return service.settings_state(args.project)
        payload = stdin_json()
        if args.settings_command == "plan":
            return service.plan_settings(args.project, prepare_project_payload(registry, args.project, payload))
        if args.settings_command == "apply-project":
            prepared = prepare_project_payload(registry, args.project, payload)
            pending_secret = None
            if "qdrant_api_key" in payload and not payload.get("qdrant_api_key_env"):
                pending_secret = (
                    f"qdrant:project:{project_id(args.project)}", str(payload["qdrant_api_key"])
                )
            secret_update = SecretUpdate(*pending_secret) if pending_secret is not None else None
            return service.apply_project_settings(args.project, prepared, secret_update=secret_update)
        if args.settings_command == "apply-defaults":
            pending_secret = None
            if payload.get("qdrant_api_key_env"):
                if "qdrant_api_key" in payload:
                    raise ValueError("qdrant_api_key and qdrant_api_key_env are mutually exclusive")
                payload["qdrant_secret_ref"] = env_reference(str(payload.pop("qdrant_api_key_env")))
            elif "qdrant_api_key" in payload:
                reference = "qdrant:default"
                pending_secret = (reference, str(payload.pop("qdrant_api_key")))
                payload["qdrant_secret_ref"] = reference
            if payload.pop("clear_qdrant_api_key", False):
                payload["qdrant_secret_ref"] = ""
            apply_defaults(registry, payload, pending_secret)
            return {"status": "ok", "defaults": service.settings_state()["defaults"]}
        backend = payload.get("backend", "lancedb")
        if backend == "lancedb":
            root = Path(payload.get("lancedb_root", app_paths().data / "lancedb")).expanduser()
            parent = root if root.exists() else root.parent
            if not parent.exists():
                raise ValueError(f"LanceDB parent directory does not exist: {parent}")
            return {"status": "ok", "backend": backend, "path": str(root.resolve())}
        url = str(payload.get("qdrant_url", "")).rstrip("/")
        request = urllib.request.Request(url + "/collections")
        if payload.get("qdrant_api_key"):
            request.add_header("api-key", str(payload["qdrant_api_key"]))
        with urllib.request.urlopen(request, timeout=10) as response:
            return {"status": "ok", "backend": backend, "http_status": response.status}

    if args.command == "index": return service.index(args.project, args.force)
    if args.command == "refresh": return service.refresh(args.project, args.files)
    if args.command == "status": return service.status(args.project)
    if args.command == "search": return service.search(args.query, args.project, args.top_k, args.path_filter)
    if args.command == "migrate-backend": return service.migrate_backend(args.project, args.backend)
    if args.command == "watch":
        from .watcher import watch_project
        watch_project(args.project, registry=registry, reporter=emit)
        return None
    if args.command == "mcp":
        from .mcp_server import run_mcp
        run_mcp(
            args.transport, args.project, args.host, args.port, args.token_env,
            args.allow_all_projects,
        )
        return None
    raise RuntimeError("Unknown command")


def main() -> int:
    args = build_parser().parse_args()
    try:
        lock_key = None; lock_path = None
        if args.command == "project" and args.project_command != "list": lock_path = args.path
        elif args.command == "source" and args.source_command == "use": lock_path = args.project
        elif args.command == "migrate-backend": lock_path = args.project
        elif args.command == "settings" and args.settings_command in {"apply-project"}: lock_path = args.project
        elif args.command == "profile" and args.profile_command in {"set", "delete"}: lock_key = "global-profile-config"
        elif args.command == "defaults" and args.defaults_command == "set": lock_key = "global-default-config"
        elif args.command == "settings" and args.settings_command == "apply-defaults": lock_key = "global-default-config"
        lock_key = lock_key or (project_id(lock_path) if lock_path else None)
        if lock_key:
            with ProjectLock(app_paths().locks, lock_key, 120): result = run(args)
        else: result = run(args)
        if result is not None: emit(result)
        return 0
    except Exception as exc:
        write_json(error_payload(exc), stream=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
