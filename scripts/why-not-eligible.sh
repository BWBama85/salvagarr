#!/usr/bin/env bash
#
# The cleaner tracks orphan candidates but reports eligible=0 forever.
# This proves WHICH eligibility predicate is failing, using the stored values.
#
# Eligibility (state.py get_eligible_candidates) requires BOTH:
#   (now - first_seen) >= ORPHAN_GRACE_SECONDS
#   (now - mtime)      >= MIN_FILE_AGE_SECONDS
#
# The thresholds and paths come from the container's own configuration, loaded
# by the cleaner's installed package (Config.from_env), so its defaults apply.
# It also compares the DB's recorded mtime against the file's LIVE mtime, so a
# value that is being rewritten every scan shows up as drift.
#
# READ-ONLY. Nothing is deleted and no config is changed. The state database is
# opened read-only (SQLite may create its usual -wal/-shm sidecar files beside
# it, as the web pages' readers do), and every query reads one snapshot. Run it against an image built from the same release as
# this script: it imports the cleaner's own code inside the container.
#
# Usage (on the Unraid server):
#   bash why-not-eligible.sh
#   SHOW_PATHS=1 bash why-not-eligible.sh   # also show stored paths (see the README)
#
# Override the container name if yours differs:
#   CONTAINER=<name> bash why-not-eligible.sh

set -uo pipefail
# Only an unset CONTAINER selects the default; an empty one is refused below.
CONTAINER="${CONTAINER-unraid-cache-cleaner}"
# Docker's own name syntax (an ID fits it too); anything else, an option-shaped value
# or a pasted URL, is refused without being echoed.
if ! [[ "${CONTAINER}" =~ ^[A-Za-z0-9][A-Za-z0-9_.-]*$ ]]; then
  echo "ERROR: CONTAINER is not a valid container name or ID (value not shown)."
  exit 1
fi

echo "== why are candidates never eligible? =="
echo "container: ${CONTAINER}   date: $(date)"
echo

if ! docker inspect --type container "${CONTAINER}" >/dev/null 2>&1; then
  echo "ERROR: container '${CONTAINER}' not found."
  echo "Run 'docker ps' to find the name, then re-run as:"
  echo "  CONTAINER=<name> bash ${0##*/}"
  exit 1
fi

# python3 -I: isolated mode, so the container's working directory (which an operator
# can point at a download folder) and PYTHON* variables never decide what is imported.
# -B: no bytecode is written beside the image's package, so this report writes nothing.
# The host's SHOW_PATHS reaches the analysis as its one argument, not through
# docker exec's environment options.
docker exec -i "${CONTAINER}" python3 -I -B - "${SHOW_PATHS:-}" <<'PY'
import math, os, re, sqlite3, stat, sys, threading, time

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
from importlib import import_module
from importlib.util import find_spec
from pathlib import Path
# Characters the output stream cannot encode are escaped, never fatal.
sys.stdout.reconfigure(errors="backslashreplace", line_buffering=True)
sys.stderr.reconfigure(errors="backslashreplace")


class Undecodable:
    """A TEXT value that is not valid UTF-8: never a path or a number."""

    def __repr__(self):
        return "<undecodable text>"


def decode_text(raw):
    try:
        return raw.decode("utf-8")
    except UnicodeDecodeError:
        return Undecodable()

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

state_path = config.state_db_path
grace = config.orphan_grace_seconds
min_age = config.min_file_age_seconds
now = time.time()

def human(n):
    n = float(n)
    for u in ("B", "KB", "MB", "GB", "TB"):
        if abs(n) < 1000.0:
            return f"{n:.2f} {u}"
        n /= 1000.0
    return f"{n:.2f} PB"

# A path that could hold a URL, and so a credential (a mistyped WATCH_PATHS entry
# the service made absolute, a URL pasted into a folder name): one containing ":",
# "?", "@" or "=", or starting with "//" (a scheme-relative URL). It is never shown,
# whatever the current configuration says; a real name with those characters is
# hidden too.
def under_hidden_prefix(text):
    return (":" in text or text.startswith("//") or any(c in text for c in "?@="))


def display(path):
    # A path with a newline or other control character is shown escaped, so one
    # candidate always stays one line.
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

def ts(v):
    try:
        return time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(v))
    except (TypeError, ValueError, OSError, OverflowError):
        return f"<uninterpretable: {v!r}>"

print(f"ORPHAN_GRACE_SECONDS = {grace}   MIN_FILE_AGE_SECONDS = {min_age}")
print(f"state database: {cfg_path(state_path)}")
print()
# The service binds both thresholds to SQLite in every eligibility query.
thresholds_ok = sqlite_int_ok(grace) and sqlite_int_ok(min_age)
if not thresholds_ok:
    print("!! a threshold is outside SQLite's integer range, so the service itself cannot evaluate eligibility")
    print()

if str(state_path) == ":memory:":
    # SQLite's private in-memory database: only the service's own connection sees it.
    sys.exit("ABORT: STATE_DB_PATH is :memory:, which another process cannot inspect.")
if is_uri(state_path):
    sys.exit("ABORT: STATE_DB_PATH is a SQLite URI; set a plain file path to use this report.")
try:
    if not stat.S_ISREG(os.stat(state_path).st_mode):
        # SQLite could block on a FIFO; only a regular file is opened.
        sys.exit(f"ABORT: the state database path {cfg_path(state_path)} is not a regular file.")
except FileNotFoundError:
    broken = dangling_component(state_path)
    if broken is not None:
        sys.exit(f"ABORT: the state database path {cfg_path(state_path)} runs through a symlink to a missing file.")
    print(f"no state database at {cfg_path(state_path)}, so no candidate is tracked there")
    sys.exit(0 if thresholds_ok else 1)
except OSError as exc:
    sys.exit(f"ABORT: cannot look up the state database {cfg_path(state_path)}: {type(exc).__name__}: {exc.strerror}")
try:
    conn = sqlite3.connect(Path(state_path).absolute().as_uri() + "?mode=ro", uri=True)
    conn.row_factory = sqlite3.Row
    conn.text_factory = decode_text  # invalid UTF-8 marks one row, not the whole read
    with conn:
        conn.execute("BEGIN")  # one snapshot, so the SQL cross-check sees the same rows
        # A small first read fixes the snapshot; judge it as of right after that read,
        # before the long candidate query, so a row committed just before cannot look
        # newer than the evaluation time and none crosses a threshold mid-query.
        conn.execute("SELECT 1 FROM candidates LIMIT 1").fetchall()
        now = time.time()
        rows = conn.execute(
            "SELECT path, size, mtime, first_seen, last_seen FROM candidates "
            "ORDER BY size DESC, path").fetchall()
        # Exactly the query the service runs.
        service_count = None
        if sqlite_int_ok(grace) and sqlite_int_ok(min_age):
            service_count = conn.execute(
                "SELECT COUNT(*) FROM candidates WHERE (?-first_seen) >= ? AND (?-mtime) >= ?",
                (now, grace, now, min_age)).fetchone()[0]
        types = conn.execute(
            "SELECT typeof(mtime) tm, typeof(first_seen) tf, typeof(size) tsz, "
            "COUNT(*) n FROM candidates GROUP BY tm, tf, tsz").fetchall()
    conn.close()
except sqlite3.Error as exc:
    sys.exit(f"ABORT: could not read the state database {cfg_path(state_path)}: {type(exc).__name__}")

print(f"now = {now!r} ({ts(now)})  (taken at the database snapshot; times are exact floats)")
print()
print("=== PER-CANDIDATE PREDICATE EVALUATION ===")
print()
print(f"{len(rows)} candidates\n")

fail_grace = fail_age = both_ok = 0
stat_failures = 0
# The service binds both thresholds to SQLite; outside its integer range it makes no
# eligibility decision, so neither does this report.
evaluable = sqlite_int_ok(grace) and sqlite_int_ok(min_age)
def number(value):
    # SQLite lets any column hold text; only a finite real number is used or printed.
    return isinstance(value, (int, float)) and not isinstance(value, bool) and math.isfinite(value)

def judged(ok):
    if not evaluable:
        return "not evaluated (a threshold is outside SQLite's integer range)"
    return "YES" if ok else "NO"

bad_rows = 0
for index, r in enumerate(rows, 1):
    if not path_ok(r["path"]):
        bad_rows += 1
        print(f"!! candidate row {index}: its stored path is not a normalized absolute path (value not shown)")
        print()
        continue
    bad = [col for col in ("mtime", "first_seen", "last_seen") if not number(r[col])]
    if not (isinstance(r["size"], int) and not isinstance(r["size"], bool) and r["size"] >= 0):
        bad.insert(0, "size")  # a non-negative integer byte count
    if bad:
        bad_rows += 1
        print(f"!! {show(r['path'])}: malformed {', '.join(bad)} in the state database (value not shown)")
        print()
        continue
    fs, mt = r["first_seen"], r["mtime"]
    d_fs, d_mt = now - fs, now - mt
    ok_fs, ok_mt = d_fs >= grace, d_mt >= min_age
    if evaluable:
        both_ok += ok_fs and ok_mt
        fail_grace += not ok_fs
        fail_age += not ok_mt
    try:
        st = os.lstat(r["path"])
        if stat.S_ISLNK(st.st_mode):
            drift = "now a symlink, which the scanner skips"
        elif stat.S_ISDIR(st.st_mode):
            drift = "now a directory, not a file"
        else:
            live = st.st_mtime
            drift = (f"live_mtime={live!r} ({ts(live)}) delta_vs_db={live - mt!r}s"
                     f"{'' if live == mt else ' (differs)'}")
    except (FileNotFoundError, NotADirectoryError):
        drift = "file no longer exists"
    except OSError as exc:
        stat_failures += 1
        drift = f"!! live stat failed: {exc.__class__.__name__} {exc.strerror}"
    verdict = ("ELIGIBLE" if (ok_fs and ok_mt) else "blocked") if evaluable else "undetermined"
    print(f"[{verdict}] {human(r['size']):>10}  {show(r['path'])}")
    print(f"    first_seen = {fs!r} -> {ts(fs)}")
    print(f"      (now-first_seen) = {d_fs!r}s  >= {grace}? {judged(ok_fs)}")
    print(f"    db mtime   = {mt!r} -> {ts(mt)}")
    print(f"      (now-mtime)      = {d_mt!r}s  >= {min_age}? {judged(ok_mt)}")
    print(f"    {drift}")
    print()

print("=== SUMMARY ===")
print(f"  candidates:                 {len(rows)}")
if bad_rows:
    print(f"  malformed (not evaluated):  {bad_rows}")
if evaluable:
    if bad_rows:
        print(f"  (the counts below cover only the {len(rows) - bad_rows} well-formed rows)")
    print(f"  blocked by grace window:    {fail_grace}")
    print(f"  blocked by min-file-age:    {fail_age}")
    print(f"  passing BOTH (eligible):    {both_ok}")
else:
    print("  eligibility:                undetermined for every row (a threshold is outside SQLite's integer range)")
if stat_failures:
    print(f"  !! live mtime unreadable:   {stat_failures} (see the candidates marked !!)")
if bad_rows:
    print(f"  !! malformed rows:          {bad_rows} (see the rows marked !!)")
print()

if service_count is None:
    print("  service's own SQL count:    withheld (a threshold is outside SQLite's integer range,")
    print("                              so the service itself cannot evaluate eligibility)")
elif bad_rows:
    # SQLite arithmetic reads text as 0, so malformed rows can pass its predicates.
    print("  service's own SQL count:    withheld (malformed rows marked !! make it unreliable)")
else:
    print(f"  service's own SQL returns:  {service_count}")
print()

print("=== COLUMN TYPES ACTUALLY STORED (should all be 'real'/'integer') ===")
for r in types:
    print(f"  mtime={r['tm']:>8}  first_seen={r['tf']:>8}  size={r['tsz']:>8}  rows={r['n']}")
print()

sys.exit(1 if stat_failures or bad_rows or service_count is None else 0)
PY
rc=$?

echo
if [ "${rc}" -ne 0 ]; then
  echo "== FAILED (exit ${rc}); see the message above =="
  exit "${rc}"
fi
echo "== done -- no cleanup performed =="
