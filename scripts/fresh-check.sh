#!/usr/bin/env bash
#
# Force a fresh dry-run of Salvagarr against the CURRENT qBittorrent
# torrent list, show what it would delete, and show the hardlink counts of a
# sample, so you can see whether another name holds the same data.
#
# It refuses to run unless DRY_RUN is true in the container, and forces DRY_RUN=true
# on its own scan as well. Nothing is deleted; like any scan it updates the
# cleaner's state database, but it does not write the last-run report (its summary
# comes from the scan's own result). FRESH_CHECK_LIST=1 also prints every
# would-delete path. The scan runs the cleaner's own code inside the container,
# so use an image from the same release as this script.
#
# Usage (on the Unraid server):
#   bash fresh-check.sh
#   FRESH_CHECK_LIST=1 bash fresh-check.sh   # also list every would-delete file
#   SHOW_PATHS=1 bash fresh-check.sh         # show paths (see the README)
#
# Override the container name if yours differs:
#   CONTAINER=<name> bash fresh-check.sh

# Only an unset CONTAINER selects the default; an empty one is refused below.
CONTAINER="${CONTAINER-unraid-cache-cleaner}"
# Docker's own name syntax (an ID fits it too); anything else, an option-shaped value
# or a pasted URL, is refused without being echoed.
if ! [[ "${CONTAINER}" =~ ^[A-Za-z0-9][A-Za-z0-9_.-]*$ ]]; then
  echo "ERROR: CONTAINER is not a valid container name or ID (value not shown)."
  exit 1
fi

echo "== fresh dry-run check =="
echo "container: ${CONTAINER}"
echo

# Resolve the container once: the dry-run guard and the scan then reach the same
# container, even if another is created under this name in between (it has a new ID).
cid="$(docker inspect -f '{{.Id}}' "${CONTAINER}" 2>/dev/null)"
state=missing
if [[ "${cid}" =~ ^[0-9a-f]{64}$ ]]; then
  state="$(docker inspect -f '{{.State.Running}}' "${cid}" 2>/dev/null || echo missing)"
fi
if [ "${state}" != "true" ]; then
  echo "ERROR: container '${CONTAINER}' is not running (state: ${state})."
  echo "If yours has another name ('docker ps -a' lists them):  CONTAINER=<name> bash ${0##*/}"
  echo "Otherwise start it on the Docker tab, then re-run this script."
  exit 1
fi

# --- safety guard: only proceed in dry-run mode ----------------------------
# Ask the container's own configuration, as the service parses it: unset means
# true, and an empty or malformed value is refused just as the service refuses
# to start with it. Any failure to get an answer refuses too.
# python3 -I: isolated mode, so the container's working directory (which an operator
# can point at a download folder) and PYTHON* variables never decide what is imported.
docker exec -i "${cid}" python3 -I - <<'PY'
import os, sys
from importlib import import_module
from importlib.util import find_spec
# Characters the output stream cannot encode are escaped, never fatal.
sys.stdout.reconfigure(errors="backslashreplace")
sys.stderr.reconfigure(errors="backslashreplace")
try:
    # In an image from before the rename to Salvagarr the package has its old name.
    package = next((name for name in ("salvagarr", "unraid_cache_cleaner") if find_spec(name)), None)
    if package is None:
        print("REFUSING TO RUN: no cleaner package in this container, neither salvagarr nor unraid_cache_cleaner.")
        sys.exit(1)
    config_module = import_module(f"{package}.config")
    Config = config_module.Config
except Exception as exc:
    print(f"REFUSING TO RUN: the cleaner package does not load ({type(exc).__name__}).")
    sys.exit(1)
try:
    Config.ensure_directories = lambda self: None
    dry_run = Config.from_env().dry_run
except Exception:
    # Another setting is invalid. DRY_RUN alone decides here, parsed as the service
    # parses it; the scan step then fails on the same configuration as the scan
    # command would. Raw values are never shown.
    try:
        dry_run = config_module._parse_bool(os.environ.get("DRY_RUN"), True)
    except Exception as exc:
        print(f"REFUSING TO RUN: the container's DRY_RUN is not a valid boolean ({type(exc).__name__}).")
        sys.exit(1)
if not dry_run:
    print("REFUSING TO RUN: the container's DRY_RUN means deletions are enabled.")
    print("Set DRY_RUN=true on the container first, then re-run this check.")
    sys.exit(1)
print("DRY_RUN is effectively TRUE -- no deletions.")
PY
guard_rc=$?
if [ "${guard_rc}" -ne 0 ]; then
  echo "REFUSING TO RUN: the dry-run check did not pass (exit ${guard_rc})."
  exit 1
fi

echo
echo "== running a fresh scan (dry-run forced) =="
# One in-container process runs the scan exactly as `salvagarr scan`
# builds it and summarizes the RunReport that scan returns, so the summary can
# never come from an older or another process's last-run.json. The scan's log
# output and exception text are not shown: they can carry the configured
# qBittorrent URL (credentials included) or a server response. A watch root the
# scan skipped as not mounted (recorded from the service's own root filter, not
# from log text) is reported and fails the check (exit 4).
# The host's FRESH_CHECK_LIST and SHOW_PATHS reach it as its two arguments, not
# through docker exec's environment options.
docker exec -i "${cid}" python3 -I - "${FRESH_CHECK_LIST:-}" "${SHOW_PATHS:-}" <<'PY'
import logging, math, os, re, stat, sys
# This run is a dry run whatever the container's own setting says.
os.environ["DRY_RUN"] = "true"
# Characters the output stream cannot encode are escaped, never fatal.
sys.stdout.reconfigure(errors="backslashreplace")
sys.stderr.reconfigure(errors="backslashreplace")
from collections import Counter
from importlib import import_module
from importlib.util import find_spec
from pathlib import Path

# Log records are not shown: they can carry the qBittorrent URL.
logging.disable(logging.CRITICAL)
try:
    # The package that the check above took, chosen in the same way.
    package = "salvagarr" if find_spec("salvagarr") else "unraid_cache_cleaner"
    configure_logging = import_module(f"{package}.cli").configure_logging
    Config = import_module(f"{package}.config").Config
    extractor_module = import_module(f"{package}.extractor")
    service_module = import_module(f"{package}.service")
    state_module = import_module(f"{package}.state")
    Extractor = extractor_module.Extractor
    CandidateRecord = import_module(f"{package}.models").CandidateRecord
    QbittorrentClient = import_module(f"{package}.qbittorrent").QbittorrentClient
    CleanerService = service_module.CleanerService
    StateExtractionLedger, StateStore = state_module.StateExtractionLedger, state_module.StateStore
    create_directories = Config.ensure_directories
    # The service functions the skipped-root recording below wraps.
    _filter = CleanerService._filter_existing_roots
    _sync = StateStore.sync_candidates
    _scan = service_module.scan_filesystem
    _extract_scan = extractor_module.scan_filesystem
except Exception as exc:
    # Any failure here means the package does not match. Only the class is shown:
    # the message can name the package's files.
    sys.exit(f"ERROR: this container's cleaner package does not match the script ({type(exc).__name__}).")

# A path that could hold a URL, and so a credential (":", "?", "@" or "=" in it, or
# a leading "//"), is never shown; a real name with those characters is hidden too.
def display(path):
    # A path with a newline or other control character is shown escaped.
    text = str(path)
    if (":" in text or text.startswith("//") or any(c in text for c in "?@=")):
        return "<a path with a URI-shaped part, not shown>"
    return text if text.isprintable() else repr(text)


# A path read from the report, the database or the scan is shown only when the
# operator asks (SHOW_PATHS=1): a URL pasted into WATCH_PATHS can leave a credential
# fragment that the service saved as a root, and nothing in the stored text tells it
# apart from a real folder.
SHOW_PATHS = sys.argv[2:3] == ["1"]

def show(path):
    return display(path) if SHOW_PATHS else "<path not shown; SHOW_PATHS=1 shows it>"


def path_ok(value):
    # What the service stores: a normalized absolute path a filesystem can hold.
    text = str(value)
    if "\x00" in text or not os.path.isabs(text) or os.path.normpath(text) != text:
        return False
    try:
        os.fsencode(text)
    except UnicodeError:
        return False
    return True

# Record, as data, the watch roots this very scan drops as not mounted: wrap the
# service's own filter so the roots it is given and the roots it keeps are compared.
skipped = []
kept_any = False
filter_done = False


def _recording_filter(self, roots):
    # One root at a time through the service's own filter (it judges each root on
    # its own), so a root skipped before a later lookup error is still recorded.
    global kept_any, filter_done
    kept = []
    for root in roots:
        result = _filter(self, (root,))
        if result:
            kept.extend(result)
        else:
            skipped.append(root)
    kept_any = bool(kept)
    filter_done = True
    return tuple(kept)


CleanerService._filter_existing_roots = _recording_filter
synced = False


def _recording_sync(self, *args, **kwargs):
    global synced
    result = _sync(self, *args, **kwargs)
    synced = True  # the candidate sync committed
    return result


StateStore.sync_candidates = _recording_sync

# The preview does not write the last-run report: its summary comes from the
# RunReport the scan returns. (It opens the state database exactly as the service
# does, so a REPORT_PATH configured to alias that database or its SQLite files is
# the service's own misconfiguration, not something the preview guards.)
CleanerService.write_report = lambda self, report: None

# The eligible rows, read with the service's own eligibility query and converted
# exactly as StateStore.get_eligible_candidates converts them, but only for a row
# whose stored values are what the service writes: a normalized absolute path, a
# non-negative integer size and numeric times. The service's own conversion would
# fail on a text value (int("x")), and Path() and int() would silently turn
# "/data/./x" into "/data/x" and 1.5 into 1. Any other row is withheld from the
# preview, so its run_once never records it in the actions history; it is counted,
# never shown.
eligible_text = []
eligible_withheld = 0


class Undecodable:
    """A TEXT value that is not valid UTF-8: never a path or a number."""


def decode_text(raw):
    try:
        return raw.decode("utf-8")
    except UnicodeDecodeError:
        return Undecodable()


def row_ok(row):
    path, size, kinds = row[0], row[1], row[5:]
    return (isinstance(path, str) and path_ok(path) and kinds[0] == "integer" and size >= 0
            and all(kind in ("integer", "real") for kind in kinds[1:])
            and all(math.isfinite(value) for value in row[2:5]))


def _recording_eligible(self, now, *, orphan_grace_seconds, min_file_age_seconds):
    global eligible_withheld
    # TEXT that is not valid UTF-8 becomes a marker, so it invalidates its own row
    # instead of aborting the read (sqlite3 would raise for the whole query).
    conn = self._connection
    factory = conn.text_factory
    conn.text_factory = decode_text
    try:
        rows = conn.execute(
            """
        SELECT path, size, mtime, first_seen, last_seen,
               typeof(size), typeof(mtime), typeof(first_seen), typeof(last_seen)
        FROM candidates
        WHERE (? - first_seen) >= ?
          AND (? - mtime) >= ?
        ORDER BY first_seen ASC, path ASC
        """,
            (now, orphan_grace_seconds, now, min_file_age_seconds),
        ).fetchall()
    finally:
        conn.text_factory = factory
    eligible_text[:] = [(row[0], row[5], row[1]) for row in rows]
    keep = [CandidateRecord(path=Path(row[0]), size=int(row[1]), mtime=float(row[2]),
                            first_seen=float(row[3]), last_seen=float(row[4]))
            for row in rows if row_ok(row)]
    eligible_withheld = len(rows) - len(keep)
    return keep


StateStore.get_eligible_candidates = _recording_eligible

# A root can also vanish after the filter accepted it. The scanner records each
# root it skips (missing, not a directory, or unlistable) at the moment it skips it.


def _recording_scan(watch_roots, *args, **kwargs):
    kwargs["skipped_roots"] = skipped
    return _scan(watch_roots, *args, **kwargs)


service_module.scan_filesystem = _recording_scan

# Archive discovery (EXTRACT_ENABLED) runs its own traversal first; a root it skips
# is recorded apart, since its skip affects extraction, not the candidate sync.
extract_skipped = []


def _recording_extract_scan(watch_roots, *args, **kwargs):
    kwargs["skipped_roots"] = extract_skipped
    return _extract_scan(watch_roots, *args, **kwargs)


extractor_module.scan_filesystem = _recording_extract_scan

def report_skipped():
    for root in extract_skipped:
        print(f"WARNING: archive discovery skipped watch root {show(root)}: it is missing, not a directory,")
        print("         or cannot be listed; its archives were not considered this scan.")
    if not skipped:
        print("Check the root's mount and its permissions, then run fresh-check.sh again.")
        return
    for root in skipped:
        print(f"WARNING: the scan skipped watch root {show(root)}: it is missing, not a directory, or")
        print("         cannot be listed in this container.")
    if synced:
        print("This scan's candidate sync completed, so, as in every service cycle that skips a root,")
        print("any candidates previously tracked under that root were removed from tracking.")
    elif filter_done and not kept_any:
        print("With no watch root available the service scans nothing, so no candidates were changed.")
    else:
        print("The scan stopped before its candidate sync, so no candidates were changed.")
    print("Check the root's mount and its permissions, then run fresh-check.sh again.")

try:
    # Loaded as the scan command loads it, so a configuration that stops the scan
    # command is a scan failure here too; its directories are created only once the
    # refusals below have passed.
    Config.ensure_directories = lambda self: None
    config = Config.from_env()
    if not config.dry_run:
        sys.exit("REFUSING TO RUN: the scan would not be a dry run.")
    # The scan command's own startup step: a LOG_LEVEL it cannot use stops it.
    configure_logging(config.log_level)
    logging.disable(logging.CRITICAL)
    text_db = str(config.state_db_path)
    if text_db == ":memory:" or text_db.startswith("file:"):
        # A private in-memory database (or a SQLite URI) is not the service's state:
        # the preview would start from nothing and lose its updates on exit. Any other
        # name with a colon (cache:state.sqlite3) is a file, as the service opens it.
        sys.exit("REFUSING TO RUN: STATE_DB_PATH must be the service's database file, not :memory: or a URI.")
    if not config.watch_paths:
        # Inferred roots come from qBittorrent's replies, which this check would then
        # print; the README recommends explicit WATCH_PATHS on Unraid anyway.
        sys.exit("REFUSING TO RUN: set WATCH_PATHS on the container; this check does not use inferred roots.")
    # The tokens as written (Config's Path conversion would already have dropped a
    # "/./" or "//"), split as Config splits them.
    raw_watch = os.environ.get("WATCH_PATHS", "")
    tokens = [item.strip() for item in raw_watch.split(",") if item.strip()]
    # A value that could hold a URL anywhere (":", "?", "@", "=", "//") is refused as a
    # whole: split on commas, its credential could land in an entry that looks harmless.
    if (not all(path_ok(token) for token in tokens) or "//" in raw_watch
            or any(c in raw_watch for c in ":?@=")):
        # A relative or URI-shaped entry (its query could hold a credential) would be
        # resolved against the working directory and printed; the value is not shown.
        sys.exit("REFUSING TO RUN: every WATCH_PATHS entry must be a normalized absolute path.")
    create_directories(config)
    client = QbittorrentClient(
        config.qbittorrent_url,
        config.qbittorrent_username,
        config.qbittorrent_password,
        timeout_seconds=config.qbittorrent_timeout_seconds,
        verify_tls=config.qbittorrent_verify_tls,
        max_attempts=config.http_max_attempts,
    )
    state_store = StateStore(config.state_db_path)
    extractor = Extractor(config, ledger=StateExtractionLedger(state_store))
    report = CleanerService(config, client, state_store, extractor=extractor).run_once()
except Exception as exc:
    if skipped or extract_skipped:
        report_skipped()
        if skipped and filter_done and not kept_any:
            sys.exit(4)  # the service refuses to scan when no watch root is mounted
    status = getattr(exc, "status_code", None)
    print(f"ERROR: the scan failed ({type(exc).__name__}{f', HTTP {status}' if status else ''}).")
    sys.exit(3)

print("scan finished.")
print()
print(f"dry_run:         {report.dry_run}")
print(f"torrent_count:   {report.torrent_count}")
print(f"scanned_files:   {report.scanned_file_count}")
print(f"orphan_cands:    {report.orphan_candidate_count}")
print(f"eligible(delete):{report.eligible_count}")
print(f"watch_roots:     {[show(r) for r in report.watch_roots]}")

dels = [a for a in report.actions if a.action == "delete" and a.status == "would_delete"]
# Withheld rows (an invalid stored value) are counted. The byte total covers every
# eligible row, and is withheld only when a stored size is invalid.
invalid = eligible_withheld
sizes_ok = all(kind == "integer" and size >= 0 for _t, kind, size in eligible_text)
total = sum(size for _text, _kind, size in eligible_text) if sizes_ok else None
folders = Counter()
outside = 0
for a in dels:
    for root in report.watch_roots:
        try:
            rel = a.path.relative_to(root)
        except ValueError:
            continue
        # A file directly in the root counts under the root itself.
        folders[root / rel.parts[0] if len(rel.parts) > 1 else root] += 1
        break
    else:
        # Eligible but not under this scan's roots: tracked by another scan (the
        # running service may have synced it in between).
        outside += 1
total_text = "byte total withheld" if total is None else f"{total} bytes ({total / 1e9:.2f} GB)"
preview_bytes = sum(a.size for a in dels)
print(f"\nwould delete: {len(dels)} files, {preview_bytes} bytes ({preview_bytes / 1e9:.2f} GB)")
print(f"  of them inside this scan's roots: {len(dels) - outside} files in {len(folders)} top-level folders "
      "(a watch root counts for files directly in it)")
print(f"eligible in the state database: {len(eligible_text)} rows, {total_text}")
for folder, n in folders.most_common(25):
    print(f"  {n:4d}  {show(folder)}")
if outside:
    print(f"  {outside:4d}  outside this scan's watch roots (tracked by another scan; summary incomplete)")
if invalid:
    print(f"  {invalid:4d}  withheld from the preview: an invalid stored path, size or time (not shown; summary incomplete)")
if total is None:
    print("        a stored size is not a non-negative integer (summary incomplete)")

print()
print("== hardlink count on a sample ==")
print("(links: the number of hard links to the file's inode. Above 1, another name for")
print(" the same data exists on the same filesystem, for example a library import made")
print(" by hardlink; the count does not say where.)")
print()
failed = 0
if sys.argv[1:2] == ["1"]:
    print("== every would-delete file (FRESH_CHECK_LIST=1) ==")
    for a in dels:
        print(f"  {a.size:>14} bytes  {show(a.path)}")
    print()
for a in dels[:10]:
    try:
        st = os.lstat(a.path)
    except (FileNotFoundError, NotADirectoryError):
        print(f"  (missing)        {show(a.path)}")
        continue
    except OSError as exc:
        failed += 1
        print(f"  !! stat failed ({type(exc).__name__})  {show(a.path)}")
        continue
    if not stat.S_ISREG(st.st_mode):
        print(f"  (not a regular file now; not checked)  {show(a.path)}")
        continue
    print(f"  {st.st_nlink:3d} links  {st.st_size:>14} bytes  {show(a.path)}")
if failed:
    print(f"ERROR: {failed} sample file(s) could not be inspected.")
if skipped or extract_skipped:
    print()
    report_skipped()
    sys.exit(4)
if failed or outside or invalid or total is None:
    sys.exit(1)
PY
rc=$?
if [ "${rc}" -ne 0 ]; then
  echo
  echo "== FAILED (exit ${rc}); see the message above =="
  if [ "${rc}" -eq 3 ]; then
    echo "To see the scan's own error, run it yourself (its output can include the qBittorrent URL):"
    # The command's old name: the only one in an image from before the rename, an alias in a later one.
    echo "  docker exec -e DRY_RUN=true ${CONTAINER} unraid-cache-cleaner scan"
  fi
  exit "${rc}"
fi
echo
echo "== done -- dry run only, nothing deleted =="
