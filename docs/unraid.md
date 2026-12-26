# Unraid Deployment

## Recommended Model

Run Salvagarr as its own container and mount the same download path qBittorrent uses at the same internal path.

Published image:

```text
ghcr.io/bwbama85/salvagarr:latest
```

## Fastest Install

If this server already runs the project under its old name, `unraid-cache-cleaner`, do not install a second container beside it: both would work on the same `/config` folder. [Change the **Repository**](../README.md#move-an-installed-container) of the one you have to `ghcr.io/bwbama85/salvagarr:latest` instead; it keeps its settings.

Run this on your Unraid server over SSH:

```bash
curl -fsSL https://raw.githubusercontent.com/BWBama85/salvagarr/main/scripts/install-unraid-template.sh | bash
```

That installs the XML template into Unraid's user template folder. After that:

1. Open the Docker tab.
2. Click Add Container.
3. Select `salvagarr`.
4. Set your qBittorrent URL, username, password, and host download path.
5. Start with `DRY_RUN=true`.

If you prefer to inspect the script first, it lives at [scripts/install-unraid-template.sh](../scripts/install-unraid-template.sh).

Example:

- qBittorrent writes to `/data`
- host path is `/mnt/cache/downloads`
- this container also mounts `/mnt/cache/downloads` at `/data`

That is the cleanest way to avoid path translation bugs.

## Required Mounts

### `/config`

Persistent state and the latest JSON report.

Suggested host path:

```text
/mnt/user/appdata/unraid-cache-cleaner
```

That is the template's default. The folder keeps the project's old name, so that an earlier install finds its state there. Two cleaners must never share it: if an earlier one is installed, [change that one](../README.md#move-an-installed-container) instead of adding another. A fresh install can use any other folder.

### Download roots

Mount the qBittorrent save path, ideally at the same internal path qBittorrent sees.

Suggested example:

```text
Host: /mnt/cache/downloads
Container: /data
```

## Required Environment

```text
QBITTORRENT_URL=http://qbittorrent:8080
QBITTORRENT_USERNAME=admin
QBITTORRENT_PASSWORD=change-me
WATCH_PATHS=/data
EXCLUDED_GLOBS=/data/logs/*,/data/orphaned-files/*,find_duplicates.sh,rar_extractor.sh,video_folders.log
DRY_RUN=true
```

If your mounted download root also contains non-torrent files you want to keep, exclude them explicitly. This matters when you keep helper scripts or log folders directly under `/data`.

`EXCLUDED_GLOBS` is **added to** a built-in default list (`.DS_Store`, `Thumbs.db`, `*.part`, `*.!qB`, and other junk/temp patterns), so you only need to list your own extras — the defaults stay in effect either way.

Patterns without a slash match by basename. Patterns with a slash match the full in-container path.

> **RAR extraction is now first-party.** If you previously ran `rar_extractor.sh`
> on a cron to unpack scene releases, set `EXTRACT_ENABLED=true` and remove that
> cron — the service now detects and extracts RAR archives every cycle and
> protects the extracted media from cleanup (see the README's [RAR
> extraction](../README.md#rar-extraction) section). The `rar_extractor.sh` entry
> in `EXCLUDED_GLOBS` above is now optional; it excludes a script you no longer
> need and can be dropped.

> **Finished torrents can be removed too.** With `RETENTION_ENABLED=true`, one rule
> per tracker in `RETENTION_RULES`, and `DRY_RUN=false`, the service removes a
> torrent and its data once it has met that rule by qBittorrent's figures. It is off
> by default, and a container installed earlier needs the new variables added by
> hand. Read the README's [Seeding Retention](../README.md#seeding-retention) section
> first.

## Recommended First Run

Use these safety settings first:

```text
DRY_RUN=true
ORPHAN_GRACE_SECONDS=21600
MIN_FILE_AGE_SECONDS=1800
DELETE_EMPTY_DIRS=true
PROTECT_SINGLE_FILE_PARENT_DIRS=true
```

For a qB root that also contains helper files, add:

```text
EXCLUDED_GLOBS=/data/logs/*,/data/orphaned-files/*,find_duplicates.sh,rar_extractor.sh,video_folders.log
```

Let it run in dry-run mode for a while. Review `/config/last-run.json`. Once the results are clean, switch `DRY_RUN=false`. If seeding retention is enabled, that also starts removing torrents with their data, so review the report's `retention-remove` rows as well.

## Community Applications Template

A starter XML template is included at [contrib/salvagarr.xml](../contrib/salvagarr.xml). It already points at the published GHCR image and repo URLs. The install script above copies this file into Unraid's standard user-template location for you. You will still need to set:

- qBittorrent URL
- credentials
- the correct host paths
- any `EXCLUDED_GLOBS` needed to keep non-torrent files under the watch root

<a id="web-gui-plex-duplicate-report"></a>

## Web GUI

The container can serve a web UI: a dashboard, the Plex duplicate report, and pages for
cleanup, extraction and logs (see the README's
[Web GUI](../README.md#web-gui-for-the-duplicate-report) section). By default it is
a **read-only** viewer — it displays what the other commands wrote and never scans or deletes.
An opt-in action layer (below) can additionally reclaim duplicates from the browser.

To reach it from this Unraid container:

1. For the duplicate report, generate one first (the web UI only *displays* it): run the `plex-duplicates`
   subcommand — e.g. as a User Scripts cron, or by temporarily setting the
   container's command to `plex-duplicates` — with `PLEX_URL` + `PLEX_TOKEN` set.
   The report is written to `PLEX_DUPLICATE_REPORT_PATH` (default
   `/config/plex-duplicates.json`).
2. Light up the viewer one of two ways:
   - **Same container:** set `WEB_ENABLED=true`. The long-running `service` then
     also serves the viewer on `WEB_PORT` (default `8080`). The template's
     **WebUI** link points at the mapped port.
   - **Separate container:** add a second copy of this image with its
     **Post Arguments** / command set to `web`, under a **Name** of its own, such
     as `salvagarr-web`: Unraid replaces a container that already has the name, and
     its saved settings. Mount the same `/config` so it
     reads the report the first container wrote, and give it the same
     `POLL_INTERVAL_SECONDS`, `ORPHAN_GRACE_SECONDS`, `MIN_FILE_AGE_SECONDS`,
     `EXTRACT_ENABLED` and `EXTRACT_PROTECT_SECONDS`: it judges the first container's
     last cycle, orphaned files and extractions by its own settings.
3. The template maps host port → container `8080` (**WebUI Port**). Open the
   container's WebUI, or `http://<unraid-ip>:<mapped-port>/`. It opens on the
   dashboard; the report is at `/duplicates`.

The viewer has no user accounts — like qBittorrent/Plex/`*arr`, it assumes a
trusted LAN. By default it is read-only, so there is no delete button to misfire.

### Reclaiming duplicates from the browser (opt-in)

Setting `WEB_ENABLE_ACTIONS=true` adds a reclaim path so you can delete redundant
copies from the web UI. This deletes real library media, so it is fail-closed —
see the README's [action-layer](../README.md#reclaiming-duplicates-from-the-browser-phase-2)
section for the full contract. On Unraid specifically:

1. **Set a token.** `WEB_ACTION_TOKEN` is required; with actions enabled but no
   token, every reclaim is refused. The template masks this field.
2. **Keep the dry run first.** `WEB_ACTIONS_DRY_RUN=true` (default) shows what a
   reclaim *would* delete and touches nothing. Flip it to `false` only after you
   trust the output.
3. **Tracked copies need no extra mounts.** A copy Radarr/Sonarr tracks is deleted
   through the `*arr` (so it doesn't re-download); wire `RADARR_*`/`SONARR_*` as for
   the report.
4. **Filesystem (untracked) deletes need the media mounted + mapped.** This
   container mounts only `/config` and `/data` — not your Plex library. To let it
   delete an *untracked* copy on disk, add a **read-write Path** mapping for the
   media share (e.g. host `/mnt/user/Media` → container `/media`) and set
   `WEB_MEDIA_PATH_MAP=/mnt/user/Media:/media` so the container can translate the
   Plex-reported path. An unmapped path is refused, never guessed.
5. **Audit trail + history page.** Every real delete is recorded in the SQLite
   state DB under `/config`; the read-only **`/actions`** page (linked from the
   report) lists what the UI removed, newest first. It is LAN-readable by default;
   set `WEB_ACTION_HISTORY_AUTH=true` to require your reclaim token/unlock session to
   view it (and `/api/actions`), since it exposes previously-deleted paths. To put the
   **report** itself (`/duplicates` + `/api/report`), the dashboard and the cleanup,
   extraction and logs pages behind the same credential, set
   `WEB_ACTION_REPORT_AUTH=true` — with actions enabled and a token set, each gated page
   shows a token box to unlock in place; without them it is refused to everyone. Enable both
   to gate the entire read surface except `/healthz` and `/api/health`, which hold states,
   times and counts, but no path.
6. **Reverse proxy? Set the allowed origin.** The template binds `0.0.0.0`, so the
   reclaim *form* requires a same-origin request (a cross-site form POST is refused
   even without an `Origin` header) — direct LAN access to `http://<tower>:8080`
   works out of the box. If you front the UI with a TLS-terminating reverse proxy,
   set `WEB_ALLOWED_ORIGINS` to its external origin (e.g. `https://media.example.com`)
   so the browser's `https` origin is accepted. The JSON API stays token-only.

## Common Misconfiguration

### qBittorrent uses `/data`, cleaner uses `/downloads`

Avoid this unless you also add a path-mapping layer. This project intentionally assumes same-path mounting because it is the least error-prone setup on Unraid.

### Flat watch root full of single-file torrents

The cleaner can still work, but it has less context for protecting extracted output next to active single-file torrents. Dedicated per-job subdirectories are better.

### Credentials left empty

The service will not use container-local unauthenticated access. Configure WebUI credentials.

## Troubleshooting

Five scripts in [`scripts/`](../scripts) help diagnose a cleaner that connects to qBittorrent but flags the wrong files (or nothing). Run them on the Unraid server, each with your container's name: `CONTAINER=<name>`, or `CLEANER=<name>` for `inspect-mounts.sh`. Without it, they look for `unraid-cache-cleaner`, the project's old name. None of them delete anything. `fresh-check.sh` runs a dry-run scan, which updates the cleaner's candidate state like any scan but does not write `last-run.json`. `why-not-eligible.sh` and `disk-space-audit.sh` perform no cleanup and open the state database read-only, though SQLite may create its `-wal`/`-shm` sidecar files beside it. `fresh-check.sh`, `why-not-eligible.sh` and `disk-space-audit.sh` run the cleaner's own code inside its container, so use them with an image from the same release.

| Script | What it checks |
| --- | --- |
| `inspect-mounts.sh` | Both containers' networks and `/data` host paths side by side. Run as `CLEANER=<name> QBIT=<name> bash inspect-mounts.sh` if your container names differ. |
| `diagnose-unraid.sh` | Queries the qBittorrent API from inside the cleaner container and reports whether any flagged orphan is actually a live torrent. It does not look at `retention-remove` rows, which name live torrents by design. |
| `fresh-check.sh` | Needs explicit `WATCH_PATHS` (it refuses inferred roots, whose names come from qBittorrent). Forces a fresh dry-run and prints, from that scan's result, the would-delete count and size, the count and byte total of every eligible row in the state database, the files per top-level folder (up to 25 folders; files directly in a watch root count under the root), and the hardlink counts of up to ten sample files; `FRESH_CHECK_LIST=1` prints the full list (paths only with `SHOW_PATHS=1`); the check does not write `last-run.json`. Forces `DRY_RUN=true` on its own scan; refuses to run unless the container's `DRY_RUN` resolves to true as the service parses it (unset counts as true; another invalid setting fails the scan step instead), stops if the scan fails, and fails when the scan skipped a watch root (missing, not a directory, or not listable): once the scan's candidate sync commits, any candidates previously tracked under that root have been removed from tracking, as in every service cycle, while if the service's first root check finds none available it stops before the sync and candidates stay tracked; it says which. Check the root's mount and permissions, then run it again. With seeding retention enabled its scan includes a dry retention pass, but the script neither summarizes it nor says when it stopped, and that pass is in neither the run report nor the log: for a preview, read those of the service's own cycles. |
| `why-not-eligible.sh` | For candidates that never become eligible: evaluates the grace-window and file-age predicates separately per candidate from the state database, and compares the stored mtime with the file's live mtime. Stored and configured paths (`STATE_DB_PATH`, `REPORT_PATH`) are shown only with `SHOW_PATHS=1`. |
| `disk-space-audit.sh` | Accounts for the download pool's space: free space under each watch root of the saved last-run report, the cleaner's effective cleanup settings (no credentials or URLs), the last-run report's counts, and from its state database the orphan candidates it tracks and lifetime counts of deleted orphan files, removed empty directories and dry-run previews (not of torrents removed by seeding retention). Stored and configured paths (`STATE_DB_PATH`, `REPORT_PATH`) are shown only with `SHOW_PATHS=1`. A last-run report larger than 64 MiB is reported as unreadable instead of being read. |

If the Docker page shows the container as **unhealthy**, look at what its last checks printed, or whether they timed out, and then at the verdict as it is now:

```bash
docker inspect --format '{{json .State.Health}}' salvagarr
docker exec salvagarr salvagarr healthcheck
```

The README's [Health check](../README.md#health-check) section lists the reasons and what the check cannot see.

Common real-world causes of a broken or misleading run:

- **`Name or service not known`** — `QBITTORRENT_URL` uses a Docker container name (e.g. `http://qbittorrent:8080`) but the cleaner is on the plain `bridge` network, where container-name DNS does not resolve, or the qBittorrent container has a different name. Use the Unraid host IP and the published WebUI port instead, e.g. `http://192.168.1.10:8080`, or put both containers on the same user-defined Docker network.
- **Every torrent looks like an orphan / `/data` appears empty** — the cleaner's `/data` mount points at a different host path than qBittorrent's. On Unraid this often means one container mounts a cache-only path (`/mnt/cache/...`) while the other mounts the user share (`/mnt/user/...`), or simply a different folder. Mount the cleaner's `/data` at the exact same host path qBittorrent uses.
- **`qBittorrent login failed:` with an empty message** — qBittorrent is bypassing authentication for the cleaner's subnet/localhost and returns an empty `204` from `/api/v2/auth/login`. Update to a build that accepts the bypass response (handled since the auth-bypass fix).
