# Changelog

All notable changes to Symbraid are documented here. The project is still in
active development; entries describe repository changes, not a promise that a
release has been published.

## [Unreleased]

### Fixed

- Recover incomplete indexes, validate the active revision during search,
  and apply path filters before ranking.
- Preserve pending watcher updates after transient Qdrant failures. Serialize
  source changes with indexing and retain the prior source for rollback.
- Use UTF-8 for CLI JSON and report the installed CLI and Codex transport
  configuration during verification.

### Performance

- Check only the affected paths and their stored chunks for ordinary file
  updates. Recount project files when indexed paths are added or removed.
- Reuse a loaded FastEmbed model in the process and transfer vectors between
  stores in bounded batches.

## [0.5.0] - 2026-12-01

### Changed

- Python 3.11 or newer is required. The installer selects a compatible
  interpreter for the core, including the default FastEmbed provider.

### Security

- Upgrade Pillow, filelock and certifi in the Python runtime, and MSAL,
  minimatch and qs in the VSIX build. Python and npm audits report independently.
- Raise the published MCP, PyJWT, and urllib3 dependency floors and update both
  lockfiles to address the 32 open Dependabot alerts recorded on 2026-10-20.
  Replace the VSIX build dependency tree with vsce 4; building the optional
  extension now requires Node.js 22.12.0 or newer. The VS Code runtime minimum is unchanged.
- Audit the complete Python lockfile across platform variants and extras, and
  all npm development dependencies, on every security workflow run.

## [0.4.1] - 2026-10-20

### Fixed

- New directories stay unregistered when opened in VS Code or viewed in Manage.
  The status icon explicitly enables a project with global defaults; Manage
  previews those defaults and confirms registration with global or custom
  storage and model settings before starting the watcher. Project loading
  failures preserve global settings and model profiles in Manage.
- Re-registering a removed project creates a unique managed source and preserves
  retained indexes. Registration plans reject changes to the selected embedding
  profile after planning, including provider, model, dimension, endpoint, and
  credential reference.
- Global defaults reject project-scoped embedding profiles, and new project
  registration validates profile ownership before saving its configuration.
- New LanceDB sources use compact directories with the full source UUID. Windows
  registration rejects oversized storage paths before saving or opening a store,
  reserving room for Lance transaction and data files; existing locations stay intact.
- Manage previews global settings even when their LanceDB root cannot be used,
  allowing a shorter project root without losing model or numeric settings.
  Equivalent LanceDB roots, including `~`, do not cause unnecessary index transfers.

## [0.4.0] - 2026-09-22

### Added

- Cross-platform Symbraid core with standalone CLI, watcher, and read-only MCP
  server.
- Explicit `--allow-all-projects` mode for a bearer-protected, loopback-only HTTP MCP
  server, plus an idempotent Windows Codex setup/status/remove helper with
  optional per-user logon startup.
- Watcher changes are accumulated by unique path and indexed once after five
  seconds of complete inactivity, so rapid edits do not trigger one embedding
  request per file event.
- Temporary embedding failures, including HTTP 429 responses, preserve the
  pending batch and retry with backoff while honoring `Retry-After`; repeated
  failures stop the watcher after the bounded recovery window.
- Locale-first English and Russian documentation trees with parity and
  translation-staleness checks.
- Build-only GitHub Actions, issue forms, pull-request guidance, and dependency
  update configuration.

### Verification status

- Release automation creates local build artifacts only; publication remains a
  deliberate maintainer action outside these workflows.

