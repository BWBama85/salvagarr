#!/usr/bin/env bash
#
# Audit WHY the download drive is full and what unraid-cache-cleaner is (or is
# not) reclaiming.
#
# Answers, in order:
#   1. Is the container running?
#   2. What is the cleaner configured to do (DRY_RUN? grace? globs?)
#   3. Which orphan candidates does it track, how many are eligible now, and
#      what has it done (actions by status)?
#   4. What did its last run report, and how full is the filesystem under each
#      of that report's watch roots?
#
# Sections 2-4 read the cleaner's own configuration (Config.from_env, defaults
# included), last-run report and state database inside the container; the
# candidates are the service's own classification from its last scan, not a
# re-derivation. Run it against an image built from the same release as this
# script.
#
# READ-ONLY. Nothing is deleted and no config is changed. The state database is
# opened read-only (SQLite may create its usual -wal/-shm sidecar files beside
# it, as the web pages' readers do).
#
# Usage (on the Unraid server):
#   bash disk-space-audit.sh
#   SHOW_PATHS=1 bash disk-space-audit.sh   # also show stored paths (see the README)
#
# Override the container name if yours differs:
#   CONTAINER=<name> bash disk-space-audit.sh

set -uo pipefail

# Only an unset CONTAINER selects the default; an empty one is refused below.
CONTAINER="${CONTAINER-unraid-cache-cleaner}"
# Docker's own name syntax (an ID fits it too); anything else, an option-shaped value
# or a pasted URL, is refused without being echoed.
if ! [[ "${CONTAINER}" =~ ^[A-Za-z0-9][A-Za-z0-9_.-]*$ ]]; then
  echo "ERROR: CONTAINER is not a valid container name or ID (value not shown)."
  exit 1
fi

echo "=============================================="
echo " unraid-cache-cleaner :: disk space audit"
echo " container: ${CONTAINER}"
echo " date:      $(date)"
echo "=============================================="
echo

# Resolve the container once: the state line and the analysis then describe the same
# container, even if another is created under this name in between (it has a new ID).
cid="$(docker inspect -f '{{.Id}}' "${CONTAINER}" 2>/dev/null)"
if ! [[ "${cid}" =~ ^[0-9a-f]{64}$ ]]; then
  echo "ERROR: container '${CONTAINER}' not found."
  echo "Run 'docker ps --format \"{{.Names}}\"' to find it, then re-run as:"
  echo "  CONTAINER=<name> bash ${0##*/}"
  exit 1
fi

host_failures=0
echo "### 1. CONTAINER"
echo
echo "(mounts are not listed here; inspect-mounts.sh compares the cleaner's and qBittorrent's)"
echo "-- container state (context only) --"
docker inspect -f 'restarts={{.RestartCount}} started={{.State.StartedAt}} status={{.State.Status}}' "${cid}" \
  || { echo "!! could not read the state of ${CONTAINER}"; host_failures=$((host_failures + 1)); }
echo

# ---------------------------------------------------------------------------
# python3 -I: isolated mode, so the container's working directory (which an operator
# can point at a download folder) and PYTHON* variables never decide what is imported.
# -B: no bytecode is written beside the image's package, so this report writes nothing.
# The host's SHOW_PATHS reaches the analysis as its one argument, not through
# docker exec's environment options.
docker exec -i "${cid}" python3 -I -B - "${SHOW_PATHS:-}" <<'PY'
import json, math, os, re, sqlite3, stat, sys, threading, time

# Any filesystem call can block on a hung mount or a FIFO swapped in at a path this
# report reads, and SQLite's open has no timeout of its own. One watchdog covers the
# whole run: past the deadline the script exits with a failure instead of hanging.
# Best effort: a thread stuck in uninterruptible kernel I/O can delay that exit, and
# Docker itself is outside it.
def _run_deadline():
    raw = os.environ.get("DIAG_DB_DEADLINE_SECONDS")  # shorter, for the tests only
    if raw is None:
        return 300.0
    try:
        value = float(raw)
    except ValueError:
        value = math.nan
    if not (math.isfinite(value) and 0 < value <= 300):
        sys.exit("ABORT: DIAG_DB_DEADLINE_SECONDS must be a number of seconds above 0 and at most 300.")
    return value

RUN_DEADLINE = _run_deadline()

def _say_timed_out():
    try:
        print(f"!! this report did not finish within {RUN_DEADLINE:g}s "
              "(a hung mount, or a FIFO at a path it reads?); stopped", flush=True)
    except Exception:
        pass

def _timed_out():
    # The message must not decide whether the run stops: a full output pipe would block
    # it and a closed one would raise, so it is written by another thread, waited on
    # for one second at most. The exit comes even when that thread cannot start.
    try:
        note = threading.Thread(target=_say_timed_out, daemon=True)
        note.start()
        note.join(1)
    finally:
        os._exit(1)

_watchdog = threading.Timer(RUN_DEADLINE, _timed_out)
_watchdog.daemon = True
_watchdog.start()
# Characters the output stream cannot encode are escaped, never fatal. Each line is
# written out as it is printed, so a process killed later (out of memory) keeps it.
sys.stdout.reconfigure(errors="backslashreplace", line_buffering=True)
sys.stderr.reconfigure(errors="backslashreplace")
from importlib import import_module
from importlib.util import find_spec
from pathlib import Path

try:
    # In an image from before the rename to Salvagarr the package has its old name.
    package = next((name for name in ("salvagarr", "unraid_cache_cleaner") if find_spec(name)), None)
    if package is None:
        sys.exit("ABORT: no cleaner package in this container, neither salvagarr nor unraid_cache_cleaner.")
    Config = import_module(f"{package}.config").Config
    # from_env() would create the configured directories; a read-only report must not.
    Config.ensure_directories = lambda self: None
    config = Config.from_env()
except (ImportError, AttributeError, TypeError) as exc:
    # Only the class is shown: the message can name the package's files.
    sys.exit(f"ABORT: this container's cleaner package does not match the script ({type(exc).__name__}).")
except Exception as exc:
    sys.exit(f"ABORT: could not load the cleaner's configuration in this container: {type(exc).__name__}")

now = time.time()
failures = []

def fail(message):
    failures.append(message)
    print(f"!! {message}")

def human(n):
    n = float(n)
    for unit in ("B", "KB", "MB", "GB", "TB"):
        if abs(n) < 1000.0:
            return f"{n:.2f} {unit}"
        n /= 1000.0
    return f"{n:.2f} PB"

def ts(v):
    try:
        return time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(v))
    except (TypeError, ValueError, OSError, OverflowError):
        return f"<uninterpretable: {v!r}>"

def plain(value):
    if isinstance(value, Path):
        return str(value)
    if isinstance(value, tuple):
        return [plain(v) for v in value]
    return value

# A path that could hold a URL, and so a credential (a mistyped WATCH_PATHS entry
# the service made absolute, a URL pasted into a folder name): one containing ":",
# "?", "@" or "=", or starting with "//" (a scheme-relative URL). It is never shown,
# whatever the current configuration says; a real name with those characters is
# hidden too.
def under_hidden_prefix(text):
    return (":" in text or text.startswith("//") or any(c in text for c in "?@="))


def display(path):
    # A path with a newline or other control character is shown escaped.
    text = str(path)
    if under_hidden_prefix(text):
        return "<a path with a URI-shaped part, not shown>"
    return text if text.isprintable() else repr(text)

def dangling_component(path):
    """The first component of path that is a symlink to nothing, if any."""
    for node in (Path(path), *Path(path).parents):
        if os.path.islink(node) and not os.path.exists(node):
            return node
    return None

def cfg_path(path):
    """A configured path for display. A SQLite URI or other scheme-like value
    (file:..., http:...) can carry credentials in its query, so it is never shown.
    Any other is shown only with SHOW_PATHS=1, like a stored path, and then only when
    the setting as written passes the display rule too: Path() turns a leading "///"
    into "/", hiding the URL shape the effective path would otherwise reveal."""
    text = str(path)
    if text == ":memory:":
        return text
    if re.match(r"[A-Za-z][A-Za-z0-9+.-]*:", text):
        return "<a URI, not shown>"
    if not SHOW_PATHS:
        return "<path not shown; SHOW_PATHS=1 shows it>"
    for attr, env in (("state_db_path", "STATE_DB_PATH"), ("report_path", "REPORT_PATH")):
        written = os.environ.get(env)
        if written is not None and str(getattr(config, attr)) == text and under_hidden_prefix(written):
            return "<a path with a URI-shaped part, not shown>"
    return display(path)


def is_uri(path):
    return bool(re.match(r"[A-Za-z][A-Za-z0-9+.-]*:", str(path)))


def sqlite_int_ok(value):
    # SQLite binds integers as signed 64-bit; the service cannot bind anything else.
    return -2**63 <= value < 2**63


def path_ok(value):
    # What the service stores: a normalized absolute path (control characters are
    # possible in real filenames and are shown escaped). Anything else is never
    # shown or inspected.
    if not (isinstance(value, str) and "\x00" not in value and os.path.isabs(value)
            and os.path.normpath(value) == value):
        return False
    try:
        os.fsencode(value)  # a name the filesystem could hold (no lone surrogates)
    except UnicodeError:
        return False
    return True


# A path read from the report, the database or the scan is shown only when the
# operator asks (SHOW_PATHS=1): a URL pasted into WATCH_PATHS can leave a credential
# fragment that the service saved as a root, and nothing in the stored text tells it
# apart from a real folder.
SHOW_PATHS = sys.argv[1:] == ["1"]

def show(path):
    return display(path) if SHOW_PATHS else "<path not shown; SHOW_PATHS=1 shows it>"


class Undecodable:
    """A TEXT value that is not valid UTF-8: never a path or a number."""

    def __repr__(self):
        return "<undecodable text>"


def decode_text(raw):
    try:
        return raw.decode("utf-8")
    except UnicodeDecodeError:
        return Undecodable()

# --- 2. configuration ------------------------------------------------------
# Only these cleanup settings, as the service resolves them (defaults included).
# None of them holds a credential or a URL.
SHOWN = ("dry_run", "watch_paths", "orphan_grace_seconds", "min_file_age_seconds",
         "excluded_globs", "protect_single_file_parent_dirs", "delete_empty_dirs",
         "poll_interval_seconds", "extract_enabled", "extract_protect_seconds",
         "state_db_path", "report_path")
print("### 2. CLEANER CLEANUP SETTINGS (effective values)")
print()
for name in SHOWN:
    value = getattr(config, name)
    if name in ("state_db_path", "report_path"):
        shown_value = cfg_path(value)
    elif name == "watch_paths":
        # Counted, not shown, like the globs: the setting is split on commas, so a
        # pasted URL can span entries that each look harmless. The roots the
        # service actually scanned are in the report below.
        shown_value = f"{len(value)} entries (not shown)" if value else "none (roots are inferred from qBittorrent)"
    elif name == "excluded_globs":
        # Counted, not shown: the setting is free text split on commas, so a pasted
        # URL (credentials included) can span entries that each look harmless.
        shown_value = f"{len(value)} patterns (not shown)"
    else:
        shown_value = repr(plain(value))
    print(f"  {name:34} {shown_value}")
print()

# --- 3. state DB -----------------------------------------------------------
# Before the saved report: parsing a report can take far more memory than the file's
# size, and a container killed there has already printed these totals.
# The candidates table is the service's own classification from its last scan:
# every file it found unprotected by a live torrent and not excluded.
grace, min_age = config.orphan_grace_seconds, config.min_file_age_seconds
print("### 3. STATE DB: ORPHAN CANDIDATES AND ACTIONS")
print()
hours = f" ({grace/3600:.1f}h)" if sqlite_int_ok(grace) else ""
print(f"grace window: {grace}s{hours}   min_file_age: {min_age}s")
if not (sqlite_int_ok(grace) and sqlite_int_ok(min_age)):
    # The service binds both to SQLite in every eligibility query, database or not yet.
    fail("a threshold is outside SQLite's integer range, so the service itself cannot evaluate eligibility")
def lookup_state_db():
    """True for a regular file, False for nothing there, None for a recorded failure."""
    if str(config.state_db_path) == ":memory:":
        # SQLite's private in-memory database: only the service's own connection sees it.
        fail("STATE_DB_PATH is :memory:, which another process cannot inspect")
        return None
    if is_uri(config.state_db_path):
        fail("STATE_DB_PATH is a SQLite URI; set a plain file path to use this audit")
        return None
    try:
        if not stat.S_ISREG(os.stat(config.state_db_path).st_mode):
            # SQLite could block on a FIFO; only a regular file is opened.
            fail(f"the state database path {cfg_path(config.state_db_path)} is not a regular file")
            return None
        return True
    except FileNotFoundError:
        broken = dangling_component(config.state_db_path)
        if broken is not None:
            fail(f"the state database path {cfg_path(config.state_db_path)} runs through a symlink to a missing file")
            return None
        return False
    except OSError as exc:
        fail(f"cannot look up the state database {cfg_path(config.state_db_path)}: {type(exc).__name__}")
        return None


state_present = lookup_state_db()
if state_present is False:
    print(f"no state database at {cfg_path(config.state_db_path)}")
elif state_present:
    read_ok = False
    try:
        conn = sqlite3.connect(Path(config.state_db_path).absolute().as_uri() + "?mode=ro", uri=True)
        conn.row_factory = sqlite3.Row
        conn.text_factory = decode_text  # invalid UTF-8 marks one row, not the whole read
        with conn:
            conn.execute("BEGIN")  # one snapshot for every query below
            # A small first read fixes the snapshot; eligibility and ages are judged
            # as of the moment right after it, before any long query runs.
            conn.execute("SELECT 1 FROM candidates LIMIT 1").fetchall()
            now = time.time()
            # SQLite lets any column hold text, which arithmetic and SUM silently
            # read as 0. Any row of the wrong type makes every total untrustworthy.
            # One pass, one verdict per row: its types and its stored path together.
            bad_candidates = [r[0] for r in conn.execute(
                "SELECT path, typeof(size) != 'integer' OR size < 0 "
                "OR typeof(mtime) NOT IN ('integer', 'real') OR typeof(first_seen) NOT IN ('integer', 'real') "
                "OR typeof(last_seen) NOT IN ('integer', 'real') "
                "OR abs(mtime) > 1.7976931348623157e308 OR abs(first_seen) > 1.7976931348623157e308 "
                "OR abs(last_seen) > 1.7976931348623157e308 "
                "OR mtime < 0 OR first_seen < 0 OR last_seen < 0 FROM candidates")
                if r[1] or not path_ok(r[0])]
            counted = ("((action = 'delete' AND status IN ('deleted', 'would_delete')) "
                       "OR (action = 'rmdir' AND status = 'deleted'))")
            bad_actions = [r[0] for r in conn.execute(
                f"SELECT path, typeof(size), size FROM actions WHERE {counted}")
                if r[1] != "integer" or r[2] < 0 or not path_ok(r[0])]
            n, total = conn.execute(
                "SELECT COUNT(*), TOTAL(size) FROM candidates").fetchone()
            elig = None
            if sqlite_int_ok(grace) and sqlite_int_ok(min_age):
                elig = conn.execute(
                    "SELECT COUNT(*), TOTAL(size) FROM candidates "
                    "WHERE (?-first_seen) >= ? AND (?-mtime) >= ?",
                    (now, grace, now, min_age)).fetchone()
            lists = {
                title: conn.execute(
                    f"SELECT path, first_seen, size FROM candidates ORDER BY {order} LIMIT 10").fetchall()
                for title, order in (("oldest", "first_seen ASC, path"), ("largest", "size DESC, path"))
            }
            # Fixed labels only: nothing from the actions table but counts and sizes.
            done = {
                label: conn.execute(
                    "SELECT COUNT(*), TOTAL(size) FROM actions WHERE action = ? AND status = ?",
                    pair).fetchone()
                for label, pair in (
                    ("orphan files deleted", ("delete", "deleted")),
                    ("empty directories removed", ("rmdir", "deleted")),
                    ("dry-run previews (one per eligible file per scan)", ("delete", "would_delete")),
                )
            }
        conn.close()
        read_ok = True
    except sqlite3.Error as exc:
        fail(f"could not read the state database {cfg_path(config.state_db_path)}: {type(exc).__name__}")
    if read_ok and (bad_candidates or bad_actions):
        for path in bad_candidates:
            where = show(path) if path_ok(path) else "<invalid path, not shown>"
            fail(f"candidate {where}: a malformed field in the state database (value not shown)")
        for path in bad_actions:
            where = show(path) if path_ok(path) else "<invalid path, not shown>"
            fail(f"action for {where}: a malformed field in the state database (value not shown)")
        print("   (candidate and action totals withheld)")
    elif read_ok:
        print(f"orphan candidates tracked: {n}  totalling {human(total)} (logical size)")
        if elig is None:
            print("eligible right now:        withheld (a threshold is outside SQLite's integer range)")
        else:
            print(f"eligible right now:        {elig[0]}  totalling {human(elig[1])}")
        print(f"  (an eligible candidate is deleted only with DRY_RUN=false; this container has "
              f"DRY_RUN={'true' if config.dry_run else 'false'})")
        for title, rows in lists.items():
            if rows:
                print(f"\n  {title} candidates (hours since first seen, size, path):")
                for r in rows:
                    print(f"    {(now-r['first_seen'])/3600:8.1f}h  {human(r['size']):>10}  {show(r['path'])}")
        print("\ncleaner actions recorded (lifetime):")
        for label, (count, size) in done.items():
            print(f"    {label:52} {count:>7}  {human(size):>10}")
print()

# --- 4. last run report ----------------------------------------------------
print("### 4. LAST RUN REPORT")
print()
report_roots = None
REPORT_MAX_BYTES = 64 * 1024 * 1024
fd = None
try:
    # Non-blocking open plus fstat: a FIFO or device at REPORT_PATH is refused
    # instead of blocking or being consumed.
    fd = os.open(config.report_path, os.O_RDONLY | os.O_NONBLOCK)
except FileNotFoundError:
    if dangling_component(config.report_path) is not None:
        fail(f"the report path {cfg_path(config.report_path)} runs through a symlink to a missing file")
    else:
        print(f"no report at {cfg_path(config.report_path)}")
except OSError as exc:
    fail(f"could not read the existing report {cfg_path(config.report_path)}: {type(exc).__name__}")
if fd is not None:
    # The report exists: from here on any error at all makes the audit incomplete.
    try:
        # Unbuffered, so no read-ahead fetches past the limit below.
        with os.fdopen(fd, "rb", buffering=0) as fh:
            info = os.fstat(fh.fileno())
            if not stat.S_ISREG(info.st_mode):
                raise ValueError("not a regular file")
            if info.st_size > REPORT_MAX_BYTES:
                # Read whole, a file this large (a media file at REPORT_PATH, say) could
                # exhaust the container's memory.
                raise ValueError("larger than this audit reads")
            # The file can still grow after fstat: never read past the limit. A read can
            # return fewer bytes than asked, so the reads loop until the allowance is used
            # or the file ends (b""). None is a read that would block: a failure, not an end.
            chunks, allowance = [], REPORT_MAX_BYTES + 1
            while allowance:
                chunk = fh.read(allowance)
                if chunk is None:
                    raise BlockingIOError("the report read would block")
                if chunk == b"":
                    break
                chunks.append(chunk)
                allowance -= len(chunk)
            data = b"".join(chunks)
            if len(data) > REPORT_MAX_BYTES:
                raise ValueError("larger than this audit reads")
        def no_constant(name):
            raise ValueError(f"non-finite number {name}")  # NaN and Infinity are not report values
        rep = json.loads(data, parse_constant=no_constant)

        # The summary fields write_report emits; anything else is not the cleaner's report.
        def typed(value, kind):
            # bool is an int subclass; no report field may be a bool unless it says so.
            return isinstance(value, kind) and (kind is bool or not isinstance(value, bool))

        def list_of(value, check):
            return isinstance(value, list) and all(check(item) for item in value)

        shape = {"started_at": (int, float), "finished_at": (int, float), "dry_run": bool,
                 "torrent_count": int, "protected_dir_count": int, "tracked_file_count": int,
                 "scanned_file_count": int, "orphan_candidate_count": int, "eligible_count": int}
        # Actions, warnings and errors are only counted: what each action did is in the
        # state database section above, and the messages are free text that can carry
        # URLs or server replies.
        if not (isinstance(rep, dict)
                and all(typed(rep.get(k), kind) for k, kind in shape.items())
                and all(math.isfinite(rep[k]) for k in ("started_at", "finished_at"))
                and all(rep[k] >= 0 for k in shape if k not in ("dry_run", "started_at", "finished_at"))
                # The service writes normalized absolute roots, and never a report without one.
                and list_of(rep.get("watch_roots"), path_ok) and rep["watch_roots"]
                and list_of(rep.get("warnings"), lambda v: typed(v, str))
                and list_of(rep.get("errors"), lambda v: typed(v, str))
                and list_of(rep.get("actions"), lambda v: isinstance(v, dict))):
            raise ValueError("not the cleaner's last-run report")
        # The whole summary is formatted first; only a report that formats completely
        # is printed and lends its roots to the free-space section.
        lines = []
        # Ages as of now: the database snapshot's time can be minutes older than this report.
        read_at = time.time()
        for key in ("started_at", "finished_at"):
            lines.append(f"  {key:24} {ts(rep[key])} ({(read_at - rep[key]) / 3600.0:.1f} hours ago)")
        for key in ("dry_run", "watch_roots", "torrent_count", "protected_dir_count",
                    "tracked_file_count", "scanned_file_count", "orphan_candidate_count",
                    "eligible_count"):
            value = [show(r) for r in rep[key]] if key == "watch_roots" else rep[key]
            lines.append(f"  {key:24} {value}")
        for key in ("actions", "warnings", "errors"):
            lines.append(f"  {key:24} {len(rep[key])}  (details: the report file itself)")
        print("\n".join(lines))
        report_roots = rep["watch_roots"]
    except Exception as exc:
        fail(f"could not read the existing report {cfg_path(config.report_path)}: {type(exc).__name__}")
print()

# --- free space -------------------------------------------------------------
# For each watch root the last scan used (from the validated report): the filesystem
# as this container sees it. On Unraid a /mnt/user bind is the user share, which can
# span several disks and pools. The state database's own filesystem is not measured.
print("### 4b. FREE SPACE")
print()
print("  (watch roots from the saved last-run report above; the candidate database above can")
print("   reflect a later scan than that report)")
for root in (report_roots or []):
    label = show(root)
    # Open once as a directory and measure through that descriptor, so the check and
    # the figures describe the same object.
    try:
        fd = os.open(root, os.O_RDONLY | os.O_DIRECTORY | os.O_NONBLOCK)
    except NotADirectoryError:
        fail(f"watch root {label} is not a directory now; its free space is not measured")
        continue
    except OSError as exc:
        fail(f"cannot open {label} to measure its free space: {type(exc).__name__}")
        continue
    try:
        st = os.fstatvfs(fd)
    except OSError as exc:
        fail(f"cannot measure free space at {label}: {type(exc).__name__}")
        continue
    finally:
        os.close(fd)
    total, free = st.f_blocks * st.f_frsize, st.f_bavail * st.f_frsize
    used = (st.f_blocks - st.f_bfree) * st.f_frsize
    print(f"  {label:40} total {human(total):>10}  used {human(used):>10}  free {human(free):>10}")
if not report_roots:
    print("  (no valid last-run report, so none of its roots is measured)")
print()

sys.exit(1 if failures else 0)
PY
rc=$?

echo "Recent cleaner logs are not reprinted here (they can carry URLs and paths);"
echo "read them with: docker logs --tail 80 ${CONTAINER}"

echo
echo "=============================================="
if [ "${rc}" -ne 0 ] || [ "${host_failures}" -ne 0 ]; then
  echo " audit INCOMPLETE (in-container exit ${rc}, ${host_failures} host check(s) failed); see the messages above"
  echo "=============================================="
  exit 1
fi
echo " audit complete -- no cleanup performed"
echo "=============================================="
