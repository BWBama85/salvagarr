# CLAUDE.md

Guidance for Claude Code (and any agent) working in this repo. The safety rules that bind every agent, the Deletion rule and Server disruptions, are in `AGENTS.md`, which this file imports at its end. If they are not in your context (a Claude Code session started in a subfolder can leave the import out), read `AGENTS.md` before you start.

## What this is

`unraid-cache-cleaner` is a small, **stdlib-only Python** companion service for Unraid. It polls the qBittorrent WebUI API and safely deletes leftover files from a mounted download path after a grace window, optionally removes torrents that have met their tracker's seeding obligation, and (in progress) reports Plex library duplicates so disk space can be reclaimed. It ships as a Docker image (`python:3.15-slim`) and an Unraid Community Applications template.

## Architecture

Single package: `src/unraid_cache_cleaner/`.

| Module | Responsibility |
| --- | --- |
| `cli.py` | `argparse` subcommands (`scan`, `service`) + `main()` dispatch and exit codes |
| `config.py` | `Config` frozen dataclass, `from_env()`, env parsing helpers |
| `models.py` | Frozen data records (`TorrentRecord`, `FileRecord`, …) + mutable `RunReport` |
| `http_client.py` | Shared `urllib` JSON-HTTP base (`JsonHttpClient`): fail-closed opener, request/JSON path, error taxonomy |
| `http_redirect.py` | Fail-closed `HostBoundRedirectHandler` the base installs on every opener |
| `qbittorrent.py` | Minimal `urllib` WebUI client + `QbittorrentClientError` |
| `scanner.py` | `os.walk` filesystem scan, symlink/glob skipping |
| `planner.py` | Protection plan, path normalization, orphan detection |
| `retention.py` | Opt-in seeding retention: rule parser, the pure per-torrent verdict, the pass that removes torrents |
| `service.py` | Orchestration: scan cycle, deletion, retention pass, JSON report, logging |
| `state.py` | SQLite candidate/action persistence + the `mode=ro` readers the web pages use |
| `health.py` | The pure health verdict over the web payloads, and its one line for the `healthcheck` subcommand |
| `fileio.py` | `atomic_write_text`: the temp-file + `os.replace` publish both report writers use |
| `logbuffer.py` | The in-memory log ring buffer behind the web `/logs` page |
| `web/` | Web GUI package: `server.py` (route table, gates, CSP), `security.py`, `viewer.py`, `layout.py` (shell + nav + tokens), `components.py`, `operations.py` (cleanup/extraction/logs payloads), `dashboard.py` (the overview payload), `pages/` (one module per page) |

Tests live in `tests/` and run with `unittest`.

## Conventions — follow these strictly

- **Stdlib only. No third-party runtime dependencies.** `pyproject.toml` has no `[project.dependencies]`; keep it that way. HTTP is `urllib`, not `requests`.
- **`Config` is a frozen dataclass with NO field defaults** (`config.py`), constructed field-by-field in tests. **Append new fields with defaults** so existing `Config(...)` calls and `from_env` keep working; wire each into `from_env()` and, if it's a persisted path, `ensure_directories()`.
- **New external services subclass `http_client.JsonHttpClient`:** the shared `urllib` base owns opener construction (fail-closed redirect guard + TLS-verify toggle), the request/read/JSON-decode path, and the `HTTPError`/`URLError`/`OSError` → `*ClientError` taxonomy. A new client sets `service_name` + `error_class` (a custom `SomethingClientError(RuntimeError)`), supplies its credential via `_auth_headers()` (never in a URL), and overrides an `_on_*_error` hook only for a status-specific message. qBittorrent additionally uses `_extra_handlers()` (cookie jar) and keeps its own `_request` for the form POSTs (login, torrent removal) + 403 reauth. No login secrets in logs.
- **`pathlib.Path` everywhere** (not string paths). Reuse `planner.normalize_path`.
- **Per-module loggers:** `LOGGER = logging.getLogger(__name__)`. One compact structured summary line per run.
- **Safety-first / fail-closed:** default to the safe mode (`DRY_RUN=true`; the Plex report is **read-only**). Missing credentials or mounts should stop with a clear message, not guess.
- **Sparse comments** — code is self-documenting; comment only subtle logic. Full type hints; `from __future__ import annotations`.

## Dev commands

```bash
# Test suite (this is the quality gate)
python3 -m unittest discover -s tests -v
# Fast syntax check
python3 -m compileall -q src tests
# Run locally
PYTHONPATH=src python3 -m unraid_cache_cleaner scan
```

There is **no** typecheck or lint tooling (stdlib-only, minimal). The baseline `Check:` line in `AGENTS.md` runs `compileall` + `unittest`.

## Testing patterns

- `unittest.TestCase`, `tempfile.TemporaryDirectory()` for filesystem isolation.
- Inject a **fake client** rather than mocking HTTP — see `FakeClient` in `tests/test_service.py`. New service layers should take their client via constructor so tests pass a fake.
- Tests add `src/` to `sys.path` at the top of the file.

## Git & PR workflow

- **Never commit to `main`.** Feature branch (`issue-<num>-<slug>`) + PR always. The **one** sanctioned exception is the `chore(release): vX.Y.Z` commit made by `/release` (see the release procedure below).
- **Semantic commits**, referencing the issue. End commit messages with:
  `Co-Authored-By: Claude Opus 4.8 (1M context) <noreply@anthropic.com>`
- **Never `--no-verify`; never destructive git** (`reset --hard`, `push --force`, `clean -fd`) unless the user explicitly asks.
- Docs ship with the change: any user/operator-facing change updates `README.md` (+ its Configuration table), `.env.example`, `contrib/unraid-cache-cleaner.xml`, and/or `docs/*` in the same PR.

## Agent workflow — baseline v4, hook and release procedure

Work runs on the installed baseline (v4), whose block is in `AGENTS.md`:

- **`/implement <issue>`** builds an issue end to end: branch, change + tests, the `Check:` line, review through `/peer-review` until every reviewer passes, PR, CI, merge.
- **`~/.claude/baseline/bin/baseline pr <n>`** waits for the pull request's own reviewer (`PR review:` in the block) and lists its findings as threads; **`baseline answer <thread-id> <file>`** answers a thread and resolves it.
- **`/plan`** files issues, each sized for one reviewable pull request.

Hook wired in `.claude/settings.json`:

- **`.claude/scripts/no-delete-guard.py`** (`PreToolUse`, `Bash`) — denies deletions that break the Deletion rule in `AGENTS.md`, and commands it cannot evaluate. Pi runs the same guard through `.pi/extensions/no-delete-guard.js`.

Release procedure:

- **`.claude/skills/release/SKILL.md`** — this project's release procedure, named by the block's `Release:` line and followed by the baseline's `/release [patch|minor|major] [--auto-changelog] | --version vX.Y.Z | --dry-run [bump]` (the personal `/release` skill takes precedence over this project one of the same name) — cut a versioned release: preflight (on `main`, clean, in-sync, CI green on HEAD) → release-goal gate → bump `pyproject.toml` + `__init__.py` → prepend `CHANGELOG.md` (authored by default; `--auto-changelog` drafts it from `git log` via `scripts/generate_changelog.py`) → `chore(release)` commit + annotated tag on `main` (the sole sanctioned exception to never-commit-`main`) → push (tag triggers `publish.yml`, which cosign-signs the versioned image) → `gh release create` → surface the tag's GHCR publish run → close the shipped version's milestone and move its open issues to the next one. First cut is `v1.0.0`. **Release checkpoint (enforced, #51):** the consequential writes are gated by tracked `permissions.ask` rules in `.claude/settings.json` — `Bash(git push:*)`, `Bash(gh release create:*)`, and every annotated-`git tag` spelling (`-a`/`--annotate`/`-m`/`--message`/`-am`/`-s`/`--sign`), guarded by `tests/test_release_permissions.py`. Since Claude Code precedence is deny→ask→allow and `ask`/`deny` apply in *every* mode (incl. `bypassPermissions`) and override any `allow` regardless of scope, each write prompts even when a broad `.claude/settings.local.json` grant or the skill's own bare-`Bash` `allowed-tools` would otherwise pre-approve it. `Bash(git push:*)` is repo-wide by design (other flows' pushes also prompt once). **Caveat:** `settings.json` keys load only from the cwd's `.claude/` (no parent-directory fallback), while skills load up the tree — so launching from a *subdirectory* discovers the skill but not these project ask rules; run `/release` from the repo root, and note the skill's `allowed-tools` tightening (#102) is what closes that subdir gap, not mere defense-in-depth.

## Release goals — milestones

Follow-up / planned work is milestoned:

- **A milestone named for a version** (`v1.2.0`, `v2.0.0`) — the work of that release. The current release goal is the open one with the lowest version above the last release tag; work for a later release goes in a later one. Add the **`release-blocker`** label when the goal is genuinely incomplete without the item.
- **`Backlog`** — tangential, speculative, or post-cut work.

Every filed issue gets exactly one milestone.

## Environment notes

Service endpoints, tokens, and LAN specifics are **not** stored in this repo — they come from env vars (`QBITTORRENT_*`, `PLEX_*`, `RADARR_*`, `SONARR_*`) and live in `.env` (gitignored). Secrets never go in tracked files.

@AGENTS.md
