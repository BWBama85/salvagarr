"""End-to-end tests for the diagnostic scripts in ``scripts/``.

Each script runs against a fake ``docker`` on PATH: ``docker exec ... python3 -``
runs the embedded Python with this checkout's package, so the scripts' own code
is exercised against a temporary state database and directory tree and a stub
qBittorrent WebUI.
"""

from __future__ import annotations

import contextlib
import json
import re
import os
import shutil
import signal
import sqlite3
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from salvagarr.models import ActionRecord
from salvagarr.state import StateStore

REPO = Path(__file__).resolve().parents[1]
SCRIPTS = REPO / "scripts"
# The read-only reports: every one makes the same promises (read-only, no secret
# or unrequested path shown, a deadline), checked by the shared tests below.
READERS = ("why-not-eligible.sh", "disk-space-audit.sh")
# The cleaner's package in an image from before the rename to Salvagarr, and in one from after it.
PACKAGE_NAMES = ("unraid_cache_cleaner", "salvagarr")

FAKE_DOCKER = """#!{python}
import os, re, subprocess, sys
args = sys.argv[1:]
cmd = args.pop(0)
if cmd == "inspect":
    if os.environ.get("FAKE_STATE_FAIL") and any("RestartCount" in a for a in args):
        sys.exit(1)
    replaced = os.environ.get("FAKE_REPLACED_MARK")
    if replaced and os.path.exists(replaced) and len(args[-1]) == 64:
        sys.exit(1)  # the old ID is gone
    if replaced and os.environ.get("FAKE_REPLACE_ON_STATE") and any("RestartCount" in a for a in args):
        open(replaced, "w").close()  # recreated right after this state line
    if "{{{{.Id}}}}" in args:
        print("c" * 64)
    if "{{{{.State.Running}}}}" in args:
        print("true")
    sys.exit(0)
if cmd != "exec":
    sys.exit(f"fake docker: unsupported {{cmd}}")
env = dict(os.environ)
# The scripts run "python3 [-I] [-B] - [arguments]" in the container and pass it
# nothing through docker exec's own options, so those are not interpreted here.
at = args.index("python3")
target = args[at - 1]  # container name or ID
replaced = os.environ.get("FAKE_REPLACED_MARK")
if replaced and os.path.exists(replaced) and len(target) == 64:
    # The container was recreated under its name: its old ID is gone.
    sys.exit("Error: No such container")
command = args[at:]
# python3 with -I and -B, alone or clustered (-IB), reading its script from "-".
dash = command.index("-")
options = command[1:dash]
if not all(re.fullmatch("-[IB]+", a) for a in options):
    sys.exit(f"fake docker: unsupported command {{command}}")
letters = "".join(a[1:] for a in options)
script = sys.stdin.read()
if "I" in letters:
    # Isolated mode, as far as these tests allow: the package and the test hooks
    # still come from PYTHONPATH, but the working directory is never searched.
    script = "import sys as _s; _s.path[:] = [p for p in _s.path if p not in ('', '.')]; del _s\\n" + script
args = ["python3"] + (["-B"] if "B" in letters else []) + ["-"] + command[dash + 1:]
if "run_once" not in script and "dry_run" in script and os.environ.get("FAKE_GUARD_FAIL"):
    sys.exit(1)
args[0] = sys.executable
rc = subprocess.run(args, env=env, input=script, text=True).returncode
if replaced and "run_once" not in script:
    open(replaced, "w").close()  # recreated right after the dry-run guard
sys.exit(rc)
"""


# A docker with one container, called salvagarr and without mounts, and an image of every name, as after
# `docker build -t`: a plain `docker inspect <name>` finds either.
ONE_CONTAINER_DOCKER = """#!/bin/sh
for last; do :; done
[ "$1 $2" != "inspect --type" ] || [ "$last" = salvagarr ]
"""


# Loaded by the embedded Python through PYTHONPATH: every SQLite connection a
# script opens tries a write as soon as it is open, and logs whether SQLite refused
# it as read-only.
SQLITE_PROBE = """import os, sqlite3
_connect = sqlite3.connect


def connect(*args, **kwargs):
    conn = _connect(*args, **kwargs)
    try:
        conn.execute("CREATE TABLE diag_probe (x)")
        outcome = "accepted"
    except sqlite3.OperationalError as exc:
        outcome = "rejected" if "readonly" in str(exc) else "failed"
    with open(os.environ["SQLITE_PROBE_LOG"], "a") as fh:
        fh.write(outcome + "\\n")
    return conn


sqlite3.connect = connect
"""


# Loaded by the embedded Python through PYTHONPATH: right after a script's BEGIN
# (before its first read fixes the snapshot), another connection commits a new
# candidate first seen "now", as a running cleaner could.
SQLITE_LATE_WRITER = """import os, sqlite3, time
_connect = sqlite3.connect


class _LateWriter(sqlite3.Connection):
    def execute(self, sql, *args):
        result = super().execute(sql, *args)
        if sql.strip() == "BEGIN":
            other = _connect(os.environ["STATE_DB_PATH"])
            now = time.time()
            other.execute("INSERT INTO candidates (path, size, mtime, first_seen, last_seen) VALUES (?, 1, ?, ?, ?)",
                          (os.environ["LATE_PATH"], now - 10**6, now, now))
            other.commit()
            other.close()
        return result


def connect(*args, **kwargs):
    kwargs.setdefault("factory", _LateWriter)
    return _connect(*args, **kwargs)


sqlite3.connect = connect
"""


class _QbitHandler(BaseHTTPRequestHandler):
    torrents: list = []
    default_save_path = ""
    fail = False
    agents: set = set()

    def log_message(self, *args) -> None:  # noqa: D401 - silence the test server
        return

    def _send(self, body: str, status: int = 200) -> None:
        data = body.encode()
        self.send_response(status)
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def do_POST(self) -> None:
        self.rfile.read(int(self.headers.get("Content-Length") or 0))
        self._send("Ok.")

    def do_GET(self) -> None:
        self.agents.add(self.headers["User-Agent"])
        if self.fail:
            self._send("down", 500)
        elif self.path.startswith("/api/v2/app/defaultSavePath"):
            self._send(self.default_save_path)
        elif self.path.startswith("/api/v2/torrents/info"):
            self._send(json.dumps(self.torrents))
        else:
            self._send("", 404)


class DiagnosticScriptTests(unittest.TestCase):
    def setUp(self) -> None:
        if shutil.which("bash") is None:
            self.skipTest("bash is required")
        self._tmp = tempfile.TemporaryDirectory()
        self.tmp = Path(self._tmp.name).resolve()
        self.addCleanup(self._tmp.cleanup)
        bindir = self.tmp / "bin"
        bindir.mkdir()
        docker = bindir / "docker"
        docker.write_text(FAKE_DOCKER.format(python=sys.executable))
        docker.chmod(0o755)
        self.data = self.tmp / "data"
        self.data.mkdir()
        self.config = self.tmp / "conf#ig"
        self.config.mkdir()
        self.state = self.config / "state.sqlite3"

        handler = type(
            "Handler", (_QbitHandler,), {"torrents": [], "default_save_path": str(self.data), "agents": set()}
        )
        self.handler = handler
        self.server = ThreadingHTTPServer(("127.0.0.1", 0), handler)
        threading.Thread(target=self.server.serve_forever, daemon=True).start()
        self.addCleanup(self.server.server_close)
        self.addCleanup(self.server.shutdown)

        self.env = {
            "PATH": f"{bindir}{os.pathsep}{os.environ.get('PATH', '')}",
            "PYTHONPATH": str(REPO / "src"),
            "HOME": str(self.tmp),
            "TMPDIR": str(self.tmp),
            "QBITTORRENT_URL": f"http://127.0.0.1:{self.server.server_address[1]}",
            "PLEX_URL": "http://plexuser:hunter2@plex.local:32400/path?X-Plex-Token=tok-secret",
            "QBITTORRENT_USERNAME": "qbit-login-name",
            "QBITTORRENT_PASSWORD": "line-one\nline-two-secret",
            "DISCORD_WEBHOOK_URL": "https://discord.example/api/webhooks/1/hook-secret",
            "STATE_DB_PATH": str(self.state),
            "REPORT_PATH": str(self.config / "last-run.json"),
            "PLEX_DUPLICATE_REPORT_PATH": str(self.config / "plex-duplicates.json"),
            "HASH_CACHE_PATH": str(self.config / "hash-cache.sqlite3"),
            "SHOW_PATHS": "1",
        }

    def run_script(self, name: str, cwd: Path | None = None, **extra: str) -> subprocess.CompletedProcess:
        env = dict(self.env, **extra)
        # Its own process group, so a timeout also stops the fake docker and the Python
        # it started, which would otherwise hold the output pipes open.
        proc = subprocess.Popen(
            ["bash", str(SCRIPTS / name)],
            env=env,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            cwd=cwd,
            start_new_session=True,
        )
        try:
            stdout, stderr = proc.communicate(timeout=120)
        except BaseException:
            with contextlib.suppress(ProcessLookupError):
                os.killpg(proc.pid, signal.SIGKILL)
            proc.communicate()
            raise
        return subprocess.CompletedProcess(proc.args, proc.returncode, stdout, stderr)

    def test_fake_docker_reads_python_flags_and_arguments(self) -> None:
        docker = str(self.tmp / "bin" / "docker")
        probe = "import sys; print(sys.argv[1:], sys.flags.dont_write_bytecode, '' in sys.path)"
        for python_flags in (["-I", "-B"], ["-IB"], ["-BI"]):
            with self.subTest(python_flags=python_flags):
                result = subprocess.run(
                    [docker, "exec", "-i", "c", "python3", *python_flags, "-", "x"],
                    input=probe, env=self.env, capture_output=True, text=True, timeout=60,
                )

                self.assertEqual(result.stdout.split(), ["['x']", "1", "False"], result.stderr)

    def seed_candidate(self, path: Path, *, size: int, mtime: float, first_seen: float) -> None:
        conn = sqlite3.connect(self.state)
        with conn:
            conn.execute(
                "INSERT INTO candidates (path, size, mtime, first_seen, last_seen) VALUES (?, ?, ?, ?, ?)",
                (str(path), size, mtime, first_seen, first_seen),
            )
        conn.close()

    # -- which container a script asks ----------------------------------------

    def test_every_script_looks_for_the_old_name_and_says_how_to_name_another_container(self) -> None:
        (self.tmp / "bin" / "docker").write_text(ONE_CONTAINER_DOCKER)
        for script in (*READERS, "fresh-check.sh", "diagnose-unraid.sh", "inspect-mounts.sh"):
            with self.subTest(script=script):
                result = self.run_script(script)

                variable = "CLEANER" if script == "inspect-mounts.sh" else "CONTAINER"
                self.assertIn("container 'unraid-cache-cleaner'", result.stdout)
                self.assertIn(f"{variable}=<name> bash {script}", result.stdout)
                self.assertNotIn("NO /data mount", result.stdout)

    def test_inspect_mounts_reports_a_container_without_a_data_mount(self) -> None:
        (self.tmp / "bin" / "docker").write_text(ONE_CONTAINER_DOCKER)

        result = self.run_script("inspect-mounts.sh", CLEANER="salvagarr")

        self.assertIn("=== qbittorrent ===\n  (container not found)", result.stdout)
        self.assertIn("cleaner has NO /data mount configured.", result.stdout)
        self.assertNotIn("CLEANER=<name>", result.stdout)

    def test_diagnose_asks_qbittorrent_under_the_projects_name(self) -> None:
        Path(self.env["REPORT_PATH"]).write_text(json.dumps({"watch_roots": [str(self.data)], "actions": []}))

        result = self.run_script("diagnose-unraid.sh")

        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertEqual(self.handler.agents, {"salvagarr-diagnose/1.0"})

    # -- why-not-eligible.sh and the checks every read-only report shares ----

    def test_why_not_eligible_evaluates_each_candidate_by_full_path(self) -> None:
        now = time.time()
        old = now - 999999
        StateStore(self.state)._connection.close()
        cases = {
            "eligible": (old, old),  # (stored mtime, first_seen)
            "age": (now, old),
            "grace": (old, now),
        }
        for name, (mtime, first_seen) in cases.items():
            path = self.data / name / "movie.mkv"
            path.parent.mkdir()
            path.write_text("x")
            # The live file is 100 seconds newer than the stored mtime.
            os.utime(path, (mtime + 100, mtime + 100))
            self.seed_candidate(path, size=10, mtime=mtime, first_seen=first_seen)
        store = StateStore(self.state)
        store.record_actions([ActionRecord(path=self.data / "x", action="delete", status="would_delete", size=5, message="dry-run mode")], now)
        store._connection.close()

        result = self.run_script("why-not-eligible.sh")

        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        out = result.stdout
        for name, verdict in (("eligible", "[ELIGIBLE]"), ("age", "[blocked]"), ("grace", "[blocked]")):
            line = next(line for line in out.splitlines() if line.endswith(str(self.data / name / "movie.mkv")))
            self.assertTrue(line.startswith(verdict), line)
        lines = out.splitlines()
        # Each candidate's own block names the check that holds it back.
        for name, grace_ok, age_ok in (("eligible", "YES", "YES"), ("age", "YES", "NO"), ("grace", "NO", "YES")):
            at = next(i for i, line in enumerate(lines) if line.endswith(str(self.data / name / "movie.mkv")))
            grace_line, age_line = lines[at + 2], lines[at + 4]
            self.assertTrue(grace_line.lstrip().startswith("(now-first_seen)"), grace_line)
            self.assertTrue(grace_line.endswith(f"? {grace_ok}"), grace_line)
            self.assertTrue(age_line.lstrip().startswith("(now-mtime)"), age_line)
            self.assertTrue(age_line.endswith(f"? {age_ok}"), age_line)
        self.assertEqual(out.count("delta_vs_db=100.0s (differs)"), 3)
        self.assertIn("blocked by grace window:    1", out)
        self.assertIn("blocked by min-file-age:    1", out)
        self.assertIn("passing BOTH (eligible):    1", out)
        self.assertIn("service's own SQL returns:  1", out)
        self.assertIn("no cleanup performed", out)

    def test_why_not_eligible_reports_a_first_run_without_creating_the_database(self) -> None:
        result = self.run_script("why-not-eligible.sh")

        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn(f"no state database at {self.state}, so no candidate is tracked there", result.stdout)
        self.assertFalse(self.state.exists())

    def test_state_database_path_that_cannot_be_looked_up_is_a_failure(self) -> None:
        loop = self.config / "loop.sqlite3"
        loop.symlink_to(loop)
        for script in READERS:
            with self.subTest(script=script):
                result = self.run_script(script, STATE_DB_PATH=str(loop))

                self.assertNotEqual(result.returncode, 0)
                self.assertIn("cannot look up the state database", result.stdout + result.stderr)
                self.assertNotIn("no state database at", result.stdout)

    def test_database_readers_cannot_write(self) -> None:
        StateStore(self.state)._connection.close()
        probe = self.tmp / "probe"
        probe.mkdir()
        (probe / "sitecustomize.py").write_text(SQLITE_PROBE)
        for script in READERS:
            with self.subTest(script=script):
                log = self.tmp / f"{script}.log"
                result = self.run_script(
                    script, PYTHONPATH=f"{probe}{os.pathsep}{REPO / 'src'}", SQLITE_PROBE_LOG=str(log)
                )

                self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
                outcomes = log.read_text().splitlines()
                self.assertTrue(outcomes)
                self.assertEqual(set(outcomes), {"rejected"})
        conn = sqlite3.connect(self.state)
        tables = {row[0] for row in conn.execute("SELECT name FROM sqlite_master WHERE type = 'table'")}
        conn.close()
        self.assertNotIn("diag_probe", tables)

    def test_readers_hide_ordinary_configured_paths_without_show_paths(self) -> None:
        present = self.config / "cfgplain-zq-present"
        present.mkdir()
        StateStore(present / "state.sqlite3")._connection.close()
        missing = self.config / "cfgplain-zq-missing" / "state.sqlite3"
        for script in READERS:
            for db in (present / "state.sqlite3", missing):
                with self.subTest(script=script, db=db.parent.name):
                    result = self.run_script(
                        script, STATE_DB_PATH=str(db), REPORT_PATH=str(self.config / "cfgplain-zq-report.json"),
                        SHOW_PATHS="",
                    )

                    self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
                    self.assertNotIn("cfgplain-zq", result.stdout + result.stderr)
                    self.assertIn("<path not shown; SHOW_PATHS=1 shows it>", result.stdout)

    def test_readers_never_print_a_configured_credential(self) -> None:
        now = time.time()
        StateStore(self.state)._connection.close()
        self.seed_candidate(self.data / "a.mkv", size=1, mtime=now, first_seen=now)
        markers = ("hunter2", "tok-secret", "plexuser", "line-one", "line-two-secret", "hook-secret",
                   "discord.example", "qbit-login-name", "qbuser", "qb-url-secret")
        for script in READERS:
            for show_paths in ("", "1"):
                with self.subTest(script=script, show_paths=show_paths):
                    result = self.run_script(
                        script, SHOW_PATHS=show_paths, QBITTORRENT_URL="http://qbuser:qb-url-secret@qbit.local:8080"
                    )

                    self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
                    for marker in markers:
                        self.assertNotIn(marker, result.stdout + result.stderr)

    def test_action_row_text_is_never_printed(self) -> None:
        now = time.time()
        store = StateStore(self.state)
        store.record_actions([
            ActionRecord(path=self.data / "x", action="delete", status="http://u:label-secret@host", size=1, message=""),
            ActionRecord(path=self.data / "y", action="delete", status="deleted", size=7, message="msg-secret"),
            ActionRecord(path=self.data / "z", action="rmdir", status="deleted", size=0, message=""),
        ], now)
        store._connection.execute("UPDATE actions SET occurred_at = 'ts-secret' WHERE status = 'deleted'")
        store._connection.commit()
        store._connection.close()
        for script in READERS:
            with self.subTest(script=script):
                result = self.run_script(script)

                self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
                for secret in ("label-secret", "msg-secret", "ts-secret"):
                    self.assertNotIn(secret, result.stdout + result.stderr)
                if script == "disk-space-audit.sh":
                    # Counted by the audit's own fixed labels.
                    self.assertRegex(result.stdout, r"orphan files deleted\s+1\s+7\.00 B")
                    self.assertRegex(result.stdout, r"empty directories removed\s+1")

    def test_non_numeric_candidate_fields_are_failures_without_their_value(self) -> None:
        now = time.time()
        StateStore(self.state)._connection.close()
        for i in range(12):  # push the malformed rows out of the audit's top-ten lists
            self.seed_candidate(self.data / f"big{i}.mkv", size=10**9, mtime=now - 10**6, first_seen=now - 10**6)
        conn = sqlite3.connect(self.state)
        with conn:
            conn.execute(
                "INSERT INTO candidates (path, size, mtime, first_seen, last_seen) VALUES (?, ?, ?, ?, ?)",
                (str(self.data / "odd.mkv"), 5, "mtime-secret", now - 10**6, now),
            )
        conn.close()
        for script in READERS:
            with self.subTest(script=script):
                result = self.run_script(script)

                self.assertNotEqual(result.returncode, 0)
                self.assertNotIn("mtime-secret", result.stdout + result.stderr)
                self.assertRegex(result.stdout, "malformed")
                self.assertIn(str(self.data / "odd.mkv"), result.stdout)

    def test_readers_never_show_or_inspect_an_invalid_stored_path(self) -> None:
        now = time.time()
        StateStore(self.state)._connection.close()
        self.seed_candidate(Path("creds-secret/file.mkv"), size=1, mtime=now, first_seen=now)
        for script in READERS:
            with self.subTest(script=script):
                result = self.run_script(script)

                self.assertNotEqual(result.returncode, 0)
                self.assertNotIn("creds-secret", result.stdout + result.stderr)
                self.assertIn("not shown", result.stdout)

    def test_why_not_eligible_treats_a_parent_replaced_by_a_file_as_gone(self) -> None:
        now = time.time()
        StateStore(self.state)._connection.close()
        (self.data / "release").write_text("now a file")
        self.seed_candidate(self.data / "release" / "movie.mkv", size=1, mtime=now, first_seen=now)

        result = self.run_script("why-not-eligible.sh")

        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn("file no longer exists", result.stdout)

    def test_readers_refuse_a_negative_candidate_size(self) -> None:
        now = time.time()
        StateStore(self.state)._connection.close()
        self.seed_candidate(self.data / "neg.mkv", size=-100, mtime=now, first_seen=now)
        for script in READERS:
            with self.subTest(script=script):
                result = self.run_script(script)

                self.assertNotEqual(result.returncode, 0)
                self.assertIn(str(self.data / "neg.mkv"), result.stdout)

    def test_disk_space_audit_refuses_a_negative_action_size(self) -> None:
        store = StateStore(self.state)
        store.record_actions([ActionRecord(path=self.data / "a", action="delete", status="deleted", size=-5, message="")],
                             time.time())
        store._connection.close()

        result = self.run_script("disk-space-audit.sh")

        self.assertNotEqual(result.returncode, 0)
        self.assertIn(f"action for {self.data / 'a'}", result.stdout)

    def test_readers_refuse_a_fractional_candidate_size(self) -> None:
        now = time.time()
        StateStore(self.state)._connection.close()
        self.seed_candidate(self.data / "half.mkv", size=1.5, mtime=now, first_seen=now)
        for script in READERS:
            with self.subTest(script=script):
                result = self.run_script(script)

                self.assertNotEqual(result.returncode, 0)
                self.assertIn(str(self.data / "half.mkv"), result.stdout)

    def test_an_in_memory_or_uri_state_database_is_refused(self) -> None:
        StateStore(self.state)._connection.close()
        cases = [
            (value, text, script)
            for value, text in ((":memory:", "STATE_DB_PATH is :memory:"),
                                (f"file:{self.state}?mode=rwc&token=uri-secret", "STATE_DB_PATH is a SQLite URI"))
            for script in READERS
        ]
        for value, text, script in cases:
            with self.subTest(script=script, value=value):
                result = self.run_script(script, STATE_DB_PATH=value)

                self.assertNotEqual(result.returncode, 0)
                self.assertIn(text, result.stdout + result.stderr)
                self.assertNotIn("uri-secret", result.stdout + result.stderr)
                self.assertNotIn("no state database at", result.stdout)

    def test_state_database_that_is_not_a_regular_file_is_a_failure(self) -> None:
        fifo = self.config / "state-fifo"
        os.mkfifo(fifo)
        for script in READERS:
            with self.subTest(script=script):
                result = self.run_script(script, STATE_DB_PATH=str(fifo))

                self.assertNotEqual(result.returncode, 0)
                self.assertIn("is not a regular file", result.stdout + result.stderr)

    def test_why_not_eligible_withholds_the_sql_count_with_malformed_rows(self) -> None:
        now = time.time()
        StateStore(self.state)._connection.close()
        conn = sqlite3.connect(self.state)
        with conn:
            conn.execute(
                "INSERT INTO candidates (path, size, mtime, first_seen, last_seen) VALUES (?, ?, ?, ?, ?)",
                (str(self.data / "odd.mkv"), 1, "text", now - 10**6, now),
            )
        conn.close()

        result = self.run_script("why-not-eligible.sh")

        self.assertNotEqual(result.returncode, 0)
        self.assertIn("service's own SQL count:    withheld", result.stdout)
        self.assertNotIn("service's own SQL returns", result.stdout)

    def test_why_not_eligible_notes_a_candidate_replaced_by_a_directory(self) -> None:
        now = time.time()
        StateStore(self.state)._connection.close()
        (self.data / "was-a-file.mkv").mkdir()
        self.seed_candidate(self.data / "was-a-file.mkv", size=1, mtime=now, first_seen=now)

        result = self.run_script("why-not-eligible.sh")

        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn("now a directory, not a file", result.stdout)
        self.assertNotIn("delta_vs_db", result.stdout)

    def test_why_not_eligible_notes_a_candidate_replaced_by_a_symlink(self) -> None:
        now = time.time()
        StateStore(self.state)._connection.close()
        link = self.data / "was-a-file.mkv"
        link.symlink_to(self.tmp / "nowhere")
        self.seed_candidate(link, size=1, mtime=now, first_seen=now)

        result = self.run_script("why-not-eligible.sh")

        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn("now a symlink, which the scanner skips", result.stdout)
        self.assertNotIn("delta_vs_db", result.stdout)

    def test_a_dangling_parent_directory_link_is_a_failure(self) -> None:
        current = self.config / "current"
        current.symlink_to(self.tmp / "missing-dir")
        cases = [(script, {"STATE_DB_PATH": str(current / "state.sqlite3")}) for script in READERS]
        cases.append(("disk-space-audit.sh", {"REPORT_PATH": str(current / "last-run.json")}))
        for script, extra in cases:
            with self.subTest(script=script, extra=extra):
                result = self.run_script(script, **extra)

                self.assertNotEqual(result.returncode, 0)
                self.assertIn("runs through a symlink to a missing file", result.stdout + result.stderr)

    def test_why_not_eligible_shows_subsecond_drift(self) -> None:
        now = time.time()
        StateStore(self.state)._connection.close()
        path = self.data / "drift.mkv"
        path.write_text("x")
        os.utime(path, (now - 1000 + 0.02, now - 1000 + 0.02))
        self.seed_candidate(path, size=1, mtime=now - 1000, first_seen=now)

        result = self.run_script("why-not-eligible.sh")

        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertRegex(result.stdout, r"delta_vs_db=0\.0[12]\d*s \(differs\)")

    def test_invalid_utf8_text_marks_one_row_and_spares_the_others(self) -> None:
        now = time.time()
        StateStore(self.state)._connection.close()
        healthy = self.data / "healthy.mkv"
        self.seed_candidate(healthy, size=1, mtime=now, first_seen=now)
        conn = sqlite3.connect(self.state)
        with conn:
            conn.execute(
                "INSERT INTO candidates (path, size, mtime, first_seen, last_seen) "
                "VALUES (?, 1, CAST(x'ff' AS TEXT), ?, ?)", (str(self.data / "bad.mkv"), now, now))
        conn.close()

        result = self.run_script("why-not-eligible.sh")
        self.assertNotEqual(result.returncode, 0)
        self.assertIn(f"{self.data / 'bad.mkv'}: malformed mtime", result.stdout)
        self.assertRegex(result.stdout, rf"\[blocked\]\s+1\.00 B  {re.escape(str(healthy))}")

        result = self.run_script("disk-space-audit.sh")
        self.assertNotEqual(result.returncode, 0)
        self.assertIn(f"candidate {self.data / 'bad.mkv'}", result.stdout)
        self.assertNotIn("Traceback", result.stderr)

    def test_a_threshold_beyond_sqlite_integers_is_reported_not_fatal(self) -> None:
        now = time.time()
        store = StateStore(self.state)
        store.record_actions([ActionRecord(path=self.data / "x", action="delete", status="deleted", size=4,
                                           message="")], now)
        store._connection.close()
        self.seed_candidate(self.data / "a.mkv", size=1, mtime=now, first_seen=now)
        for value in (str(2**63), "9" * 400):
            for script in READERS:
                with self.subTest(script=script, digits=len(value)):
                    result = self.run_script(script, ORPHAN_GRACE_SECONDS=value)

                    self.assertNotEqual(result.returncode, 0)
                    self.assertNotIn("Traceback", result.stderr)
                    self.assertIn("outside SQLite's integer range", result.stdout)
                    if script == "disk-space-audit.sh":
                        # The lifetime counts need no threshold.
                        self.assertRegex(result.stdout, r"orphan files deleted\s+1\s+4\.00 B")

    def test_why_not_eligible_gives_no_verdict_the_service_cannot_reach(self) -> None:
        StateStore(self.state)._connection.close()
        self.seed_candidate(self.data / "old.mkv", size=1, mtime=1, first_seen=1)

        result = self.run_script("why-not-eligible.sh", ORPHAN_GRACE_SECONDS=str(-(2**63) - 1))

        self.assertNotEqual(result.returncode, 0)
        self.assertNotIn("ELIGIBLE", result.stdout)
        self.assertNotIn("passing BOTH", result.stdout)
        self.assertIn("[undetermined]", result.stdout)
        self.assertIn("eligibility:                undetermined", result.stdout)
        self.assertIn("first_seen = 1", result.stdout)

    def test_why_not_eligible_says_its_counts_skip_malformed_rows(self) -> None:
        StateStore(self.state)._connection.close()
        self.seed_candidate(self.data / "neg.mkv", size=-1, mtime=1, first_seen=1)

        result = self.run_script("why-not-eligible.sh")

        self.assertNotEqual(result.returncode, 0)
        self.assertIn("malformed (not evaluated):  1", result.stdout)
        self.assertIn("(the counts below cover only the 0 well-formed rows)", result.stdout)
        self.assertIn("service's own SQL count:    withheld", result.stdout)

        self.seed_candidate(self.data / "ok.mkv", size=1, mtime=1, first_seen=1)
        result = self.run_script("why-not-eligible.sh", ORPHAN_GRACE_SECONDS=str(2**63))
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("malformed (not evaluated):  1", result.stdout)
        self.assertIn("undetermined for every row", result.stdout)
        self.assertNotIn("well-formed rows)", result.stdout)
        self.assertNotIn("passing BOTH", result.stdout)

    def test_why_not_eligible_fails_on_a_non_numeric_last_seen(self) -> None:
        now = time.time()
        StateStore(self.state)._connection.close()
        conn = sqlite3.connect(self.state)
        with conn:
            conn.execute(
                "INSERT INTO candidates (path, size, mtime, first_seen, last_seen) VALUES (?, ?, ?, ?, ?)",
                (str(self.data / "seen.mkv"), 1, now - 10**6, now - 10**6, "seen-secret"),
            )
        conn.close()

        result = self.run_script("why-not-eligible.sh")

        self.assertNotEqual(result.returncode, 0)
        self.assertNotIn("seen-secret", result.stdout + result.stderr)
        self.assertIn(f"{self.data / 'seen.mkv'}: malformed last_seen", result.stdout)

    def test_paths_under_a_uri_shaped_watch_path_are_never_shown(self) -> None:
        root = self.tmp / "https:" / "host" / "downloads?token=wr-secret"
        root.mkdir(parents=True)
        now = time.time()
        StateStore(self.state)._connection.close()
        self.seed_candidate(root / "a.mkv", size=1, mtime=now, first_seen=now)
        (self.config / "last-run.json").write_text(json.dumps({
            "started_at": 1.5, "finished_at": 2.5, "dry_run": True, "watch_roots": [str(root)],
            "torrent_count": 0, "protected_dir_count": 0, "tracked_file_count": 0, "scanned_file_count": 0,
            "orphan_candidate_count": 1, "eligible_count": 0, "actions": [], "warnings": [], "errors": [],
        }))
        for script in READERS:
            with self.subTest(script=script):
                # The configuration was corrected since; the stored paths still carry it.
                result = self.run_script(script, cwd=self.tmp, WATCH_PATHS=str(self.data))

                self.assertNotIn("wr-secret", result.stdout + result.stderr)
                self.assertIn("a path with a URI-shaped part, not shown", result.stdout)

    def test_stored_paths_are_shown_only_with_show_paths(self) -> None:
        # A comma in a pasted URL left "/data/frag-secret-tail" as a saved root; the
        # operator has since corrected WATCH_PATHS to its parent.
        tail = self.data / "frag-secret-tail"
        tail.mkdir()
        now = time.time()
        StateStore(self.state)._connection.close()
        self.seed_candidate(tail / "a.mkv", size=1, mtime=now, first_seen=now)
        (self.config / "last-run.json").write_text(json.dumps({
            "started_at": 1.5, "finished_at": 2.5, "dry_run": True, "watch_roots": [str(tail)],
            "torrent_count": 0, "protected_dir_count": 0, "tracked_file_count": 0, "scanned_file_count": 1,
            "orphan_candidate_count": 1, "eligible_count": 0, "actions": [], "warnings": [], "errors": [],
        }))
        for script in READERS:
            with self.subTest(script=script):
                result = self.run_script(script, WATCH_PATHS=str(self.data), SHOW_PATHS="")

                self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
                self.assertNotIn("frag-secret", result.stdout + result.stderr)
                self.assertIn("<path not shown; SHOW_PATHS=1 shows it>", result.stdout)
                shown = self.run_script(script, WATCH_PATHS=str(self.data))
                self.assertIn(str(tail / "a.mkv"), shown.stdout)

    def test_no_label_derived_from_a_hidden_configured_path_shows_part_of_it(self) -> None:
        parent = self.config / "cfg-secret-dir"
        parent.mkdir()
        dangling = self.config / "dangle-secret"
        dangling.symlink_to(self.tmp / "nowhere")
        for db in (parent / "state?key=x", dangling / "state?key=x"):
            with self.subTest(db=db.name, parent=db.parent.name):
                for script in READERS:
                    result = self.run_script(script, STATE_DB_PATH=str(db))

                    self.assertNotIn("secret", result.stdout + result.stderr)

    def test_infinite_timestamps_are_malformed_in_the_readers(self) -> None:
        StateStore(self.state)._connection.close()
        self.seed_candidate(self.data / "inf.mkv", size=1, mtime=1, first_seen=float("-inf"))
        for script in READERS:
            with self.subTest(script=script):
                result = self.run_script(script)

                self.assertNotEqual(result.returncode, 0, result.stdout)
                self.assertIn("malformed", result.stdout)
                self.assertNotIn("ELIGIBLE", result.stdout)

    def test_readers_judge_the_thresholds_without_a_database(self) -> None:
        for script in READERS:
            with self.subTest(script=script):
                result = self.run_script(script, ORPHAN_GRACE_SECONDS=str(2**63))

                self.assertNotEqual(result.returncode, 0, result.stdout)
                self.assertIn("no state database at", result.stdout)
                self.assertIn("outside SQLite's integer range", result.stdout)
                self.assertFalse(self.state.exists())

    def test_a_url_inside_a_folder_name_is_never_shown(self) -> None:
        now = time.time()
        StateStore(self.state)._connection.close()
        odd = self.data / "source=https:" / "tracker" / "dl?token=pf-secret" / "a.mkv"
        self.seed_candidate(odd, size=1, mtime=now, first_seen=now)
        self.seed_candidate(Path("//tracker.example/dl?token=pf-secret/b.mkv"), size=1, mtime=now, first_seen=now)
        for script in READERS:
            with self.subTest(script=script):
                result = self.run_script(script)

                self.assertNotIn("pf-secret", result.stdout + result.stderr)

    def test_an_invalid_container_name_is_refused_without_echo(self) -> None:
        for value in ("--help", "http://u:cn-secret@host", ""):
            for script in READERS + ("fresh-check.sh",):
                with self.subTest(script=script, value=value):
                    result = self.run_script(script, CONTAINER=value)

                    self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
                    self.assertIn("not a valid container name or ID", result.stdout)
                    self.assertNotIn("cn-secret", result.stdout + result.stderr)

    # From the moment its hook hangs, a report must stop within its 2 s deadline (which
    # started earlier, with the report), the watchdog's one second for its notice, and
    # one second for the processes to exit. Start-up has its own, generous bound.
    HANG_TO_EXIT_SECONDS = 4.0
    def run_hung(self, script: str, hook: Path, **extra: str) -> subprocess.CompletedProcess:
        mark = self.tmp / f"hung-{time.monotonic_ns()}"
        started = time.monotonic()
        result = self.run_script(
            script, PYTHONPATH=f"{hook}{os.pathsep}{REPO / 'src'}", DIAG_DB_DEADLINE_SECONDS="2",
            HANG_MARK=str(mark), **extra,
        )
        exited = time.time()

        self.assertTrue(mark.exists(), "the simulated hang was never reached")
        hung = exited - float(mark.read_text())
        self.assertLess(hung, self.HANG_TO_EXIT_SECONDS, result.stdout + result.stderr)
        self.assertLess(time.monotonic() - started, 60, result.stdout + result.stderr)
        self.assertNotEqual(result.returncode, 0, result.stdout + result.stderr)
        return result

    def test_readers_stop_when_the_database_turns_into_a_fifo_before_the_open(self) -> None:
        hook = self.tmp / "hook"
        hook.mkdir()
        # The regular-file check has passed; the name is swapped for a FIFO before
        # SQLite opens it, so the open blocks.
        (hook / "sitecustomize.py").write_text(
            "import os, sqlite3\n"
            "_connect = sqlite3.connect\n"
            "def connect(database, *args, **kwargs):\n"
            "    target = os.environ['STATE_DB_PATH']\n"
            "    if 'mode=ro' in str(database) and os.path.isfile(target):\n"
            "        os.mkfifo(target + '.fifo')\n"
            "        os.replace(target + '.fifo', target)\n"
            "        with open(os.environ['HANG_MARK'], 'w') as fh: fh.write(repr(__import__('time').time()))\n"
            "    return _connect(database, *args, **kwargs)\n"
            "sqlite3.connect = connect\n"
        )
        for script in READERS:
            with self.subTest(script=script):
                db = self.config / f"{script}.sqlite3"
                StateStore(db)._connection.close()

                result = self.run_hung(script, hook, STATE_DB_PATH=str(db))

                self.assertIn("did not finish within 2s", result.stdout)

    def test_readers_stop_when_a_database_lookup_hangs(self) -> None:
        StateStore(self.state)._connection.close()
        hook = self.tmp / "hook"
        hook.mkdir()
        # The first stat of the database never returns, as on a hung mount.
        (hook / "sitecustomize.py").write_text(
            "import os, time\n"
            "_stat = os.stat\n"
            "def stat(path, *args, **kwargs):\n"
            "    if os.fspath(path) == os.environ['STATE_DB_PATH']:\n"
            "        with open(os.environ['HANG_MARK'], 'w') as fh: fh.write(repr(__import__('time').time()))\n"
            "        time.sleep(3600)\n"
            "    return _stat(path, *args, **kwargs)\n"
            "os.stat = stat\n"
        )
        for script in READERS:
            with self.subTest(script=script):
                result = self.run_hung(script, hook)

                self.assertIn("did not finish within 2s", result.stdout)

    def test_readers_stop_on_time_when_their_output_is_full_or_closed(self) -> None:
        StateStore(self.state)._connection.close()
        hook = self.tmp / "hook"
        hook.mkdir()
        # The database lookup hangs after the output pipe was filled or closed.
        (hook / "sitecustomize.py").write_text(
            "import os, time\n"
            "_stat = os.stat\n"
            "_keep = []\n"
            "def stat(path, *args, **kwargs):\n"
            "    if os.fspath(path) == os.environ['STATE_DB_PATH']:\n"
            "        r, w = os.pipe()\n"
            "        if os.environ['PIPE_MODE'] == 'closed':\n"
            "            os.close(r)\n"
            "        else:\n"
            "            _keep.append(r)\n"
            "            os.set_blocking(w, False)\n"
            "            try:\n"
            "                while True:\n"
            "                    os.write(w, b'x' * 4096)\n"
            "            except BlockingIOError:\n"
            "                pass\n"
            "            os.set_blocking(w, True)\n"
            "        os.dup2(w, 1)\n"
            "        with open(os.environ['HANG_MARK'], 'w') as fh: fh.write(repr(__import__('time').time()))\n"
            "        time.sleep(3600)\n"
            "    return _stat(path, *args, **kwargs)\n"
            "os.stat = stat\n"
        )
        for mode in ("full", "closed"):
            for script in READERS:
                with self.subTest(script=script, mode=mode):
                    self.run_hung(script, hook, PIPE_MODE=mode)

    def test_readers_stop_on_time_when_the_timeout_notice_cannot_start(self) -> None:
        StateStore(self.state)._connection.close()
        hook = self.tmp / "hook"
        hook.mkdir()
        # The database lookup hangs, and no thread can start for the timeout notice.
        (hook / "sitecustomize.py").write_text(
            "import os, threading, time\n"
            "_start = threading.Thread.start\n"
            "def start(self):\n"
            "    if getattr(getattr(self, '_target', None), '__name__', '') == '_say_timed_out':\n"
            "        raise RuntimeError(\"can't start new thread\")\n"
            "    return _start(self)\n"
            "threading.Thread.start = start\n"
            "_stat = os.stat\n"
            "def stat(path, *args, **kwargs):\n"
            "    if os.fspath(path) == os.environ['STATE_DB_PATH']:\n"
            "        with open(os.environ['HANG_MARK'], 'w') as fh: fh.write(repr(__import__('time').time()))\n"
            "        time.sleep(3600)\n"
            "    return _stat(path, *args, **kwargs)\n"
            "os.stat = stat\n"
        )
        for script in READERS:
            with self.subTest(script=script):
                self.run_hung(script, hook)

    def test_scripts_never_import_from_the_containers_working_directory(self) -> None:
        workdir = self.tmp / "workdir-zq"
        workdir.mkdir()
        marker = self.tmp / "shadow-loaded"
        for name in PACKAGE_NAMES:
            (workdir / f"{name}.py").write_text(
                f"open({str(marker)!r}, 'w').close()\nraise ImportError('shadow module')\n"
            )
        cases = [(script, {}) for script in READERS] + [("fresh-check.sh", {"WATCH_PATHS": str(self.data)})]
        for script, extra in cases:
            with self.subTest(script=script):
                result = self.run_script(script, cwd=workdir, **extra)

                self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
                self.assertFalse(marker.exists(), result.stdout + result.stderr)
                self.assertNotIn("shadow module", result.stdout + result.stderr)

    def image(self, package: str | None, *, without: str = "") -> Path:
        """A site directory that has the cleaner's package under this name only, or has none."""
        site = Path(tempfile.mkdtemp(prefix="image-", dir=self.tmp))
        if package:
            shutil.copytree(
                REPO / "src" / "salvagarr", site / package,
                ignore=shutil.ignore_patterns("__pycache__", without),
            )
        # CI installs this checkout into its interpreter, so it is taken off the path here. The
        # clock and the free space stand still, so that two runs can print the same.
        (site / "sitecustomize.py").write_text(
            "import os, sys, time\n"
            f"sys.path[:] = [p for p in sys.path if p == {str(site)!r} or not any(\n"
            f"    os.path.isdir(os.path.join(p, name)) for name in {PACKAGE_NAMES!r})]\n"
            "time.time = lambda: 1_800_000_000.0\n"
            "os.fstatvfs = lambda fd: os.statvfs_result((4096, 4096, 9000, 5000, 4000, 0, 0, 0, 0, 255))\n"
        )
        found = subprocess.run(
            [sys.executable, "-c", "import sys; from importlib.util import find_spec\n"
                                   "print(*(name for name in sys.argv[1:] if find_spec(name)))", *PACKAGE_NAMES],
            env={"PYTHONPATH": str(site)}, cwd=self.tmp, capture_output=True, text=True, check=True,
        ).stdout.split()
        self.assertEqual(found, [package] if package else [], "the image does not have the packages it should")
        return site

    def test_scripts_print_the_same_for_an_image_from_before_and_after_the_rename(self) -> None:
        date = self.tmp / "bin" / "date"
        date.write_text("#!/bin/sh\necho today\n")
        date.chmod(0o755)
        orphan = self.data / "rel" / "a.mkv"
        orphan.parent.mkdir()
        orphan.write_bytes(b"x" * 5)
        os.utime(orphan, (1, 1))
        StateStore(self.state)._connection.close()
        self.seed_candidate(orphan, size=5, mtime=1, first_seen=1)
        (self.config / "last-run.json").write_text(json.dumps({
            "started_at": 1, "finished_at": 1, "dry_run": True, "watch_roots": [str(self.data)],
            "torrent_count": 0, "protected_dir_count": 0, "tracked_file_count": 0, "scanned_file_count": 1,
            "orphan_candidate_count": 1, "eligible_count": 1, "actions": [], "warnings": [], "errors": [],
        }))
        images = [self.image(name) for name in PACKAGE_NAMES]
        cases = {
            "fresh-check.sh": "would delete: 1 files, 5 bytes",
            "disk-space-audit.sh": "eligible right now:        1  totalling 5.00 B",
            "why-not-eligible.sh": "passing BOTH (eligible):    1",
        }
        for script, line in cases.items():
            with self.subTest(script=script):
                before, after = (
                    self.run_script(script, PYTHONPATH=str(image), WATCH_PATHS=str(self.data)) for image in images
                )

                self.assertEqual(before.returncode, 0, before.stdout + before.stderr)
                self.assertIn(line, before.stdout)
                self.assertEqual(
                    (after.returncode, after.stdout, after.stderr), (before.returncode, before.stdout, before.stderr)
                )

    def test_scripts_name_both_packages_when_a_container_has_neither(self) -> None:
        image = self.image(None)
        for script in (*READERS, "fresh-check.sh"):
            with self.subTest(script=script):
                result = self.run_script(script, PYTHONPATH=str(image), WATCH_PATHS=str(self.data))

                output = result.stdout + result.stderr
                self.assertNotEqual(result.returncode, 0, output)
                named = [line for line in output.splitlines() if "unraid_cache_cleaner" in line]
                self.assertEqual(len(named), 1, output)
                self.assertIn("neither salvagarr nor", named[0])
                self.assertNotIn("Traceback", output)

    def test_scripts_do_not_deny_a_package_that_is_there_but_does_not_match(self) -> None:
        for name in PACKAGE_NAMES:
            image = self.image(name, without="config.py")
            for script in (*READERS, "fresh-check.sh"):
                with self.subTest(package=name, script=script):
                    result = self.run_script(script, PYTHONPATH=str(image), WATCH_PATHS=str(self.data))

                    output = result.stdout + result.stderr
                    self.assertNotEqual(result.returncode, 0, output)
                    self.assertRegex(output, r"package does not (match the script|load) \(ModuleNotFoundError\)")
                    self.assertNotIn("no cleaner package", output)
                    self.assertNotIn("Traceback", output)

    def test_readers_write_no_bytecode(self) -> None:
        site = self.tmp / "site"
        shutil.copytree(
            REPO / "src" / "salvagarr",
            site / "salvagarr",
            ignore=shutil.ignore_patterns("__pycache__"),
        )

        def bytecode() -> list[Path]:
            return sorted(site.rglob("*.pyc"))

        for script in READERS:
            with self.subTest(script=script):
                result = self.run_script(script, PYTHONPATH=str(site))

                self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
                self.assertEqual(bytecode(), [], result.stdout + result.stderr)

        # The same import without -B does write bytecode here, so the check above can see one.
        subprocess.run(
            [sys.executable, "-c", "import salvagarr.config"],
            env={"PYTHONPATH": str(site)},
            check=True,
        )
        self.assertNotEqual(bytecode(), [])

    def test_readers_refuse_an_invalid_deadline_without_echo(self) -> None:
        for value in ("http://u:dl-secret@host", "inf", "nan", "0", "301", ""):
            for script in READERS:
                with self.subTest(script=script, value=value):
                    result = self.run_script(script, DIAG_DB_DEADLINE_SECONDS=value)

                    self.assertNotEqual(result.returncode, 0)
                    self.assertIn("DIAG_DB_DEADLINE_SECONDS must be", result.stdout + result.stderr)
                    self.assertNotIn("dl-secret", result.stdout + result.stderr)
                    self.assertNotIn("Traceback", result.stderr)

    def test_dangling_report_or_database_links_are_failures(self) -> None:
        missing = self.tmp / "missing-target"
        report_link = self.config / "report-link.json"
        report_link.symlink_to(missing)
        db_link = self.config / "db-link.sqlite3"
        db_link.symlink_to(missing)
        cases = [(script, {"STATE_DB_PATH": str(db_link)}, "state database path") for script in READERS]
        cases.append(("disk-space-audit.sh", {"REPORT_PATH": str(report_link)}, "report path"))
        for script, extra, what in cases:
            with self.subTest(script=script, what=what):
                result = self.run_script(script, **extra)

                self.assertNotEqual(result.returncode, 0)
                self.assertIn(f"{what}", result.stdout + result.stderr)
                self.assertIn("symlink to a missing file", result.stdout + result.stderr)

    def test_why_not_eligible_shows_a_newline_path_escaped_on_one_line(self) -> None:
        now = time.time()
        StateStore(self.state)._connection.close()
        odd = self.data / "two\nlines.mkv"
        self.seed_candidate(odd, size=1, mtime=now, first_seen=now)

        result = self.run_script("why-not-eligible.sh")

        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        verdict = next(line for line in result.stdout.splitlines() if line.startswith("[blocked]"))
        self.assertTrue(verdict.endswith(repr(str(odd))), verdict)

    def test_eligibility_is_judged_at_the_database_snapshot(self) -> None:
        StateStore(self.state)._connection.close()
        late = self.tmp / "late"
        late.mkdir()
        (late / "sitecustomize.py").write_text(SQLITE_LATE_WRITER)
        env = {"PYTHONPATH": f"{late}{os.pathsep}{REPO / 'src'}", "ORPHAN_GRACE_SECONDS": "0",
               "MIN_FILE_AGE_SECONDS": "0"}
        result = self.run_script("why-not-eligible.sh", LATE_PATH=str(self.data / "late-a.mkv"), **env)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn(f"[ELIGIBLE]", result.stdout)
        self.assertIn("passing BOTH (eligible):    1", result.stdout)

        result = self.run_script("disk-space-audit.sh", LATE_PATH=str(self.data / "late-b.mkv"), **env)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn("eligible right now:        2", result.stdout)

    def test_why_not_eligible_fails_on_an_unreadable_database(self) -> None:
        self.state.write_text("not a database")

        result = self.run_script("why-not-eligible.sh")

        self.assertNotEqual(result.returncode, 0)
        self.assertIn("could not read the state database", result.stderr)
        self.assertNotIn("no cleanup performed", result.stdout)

    @unittest.skipIf(hasattr(os, "geteuid") and os.geteuid() == 0, "root reads unreadable directories")
    def test_why_not_eligible_fails_when_a_live_mtime_cannot_be_read(self) -> None:
        now = time.time()
        StateStore(self.state)._connection.close()
        locked = self.data / "locked"
        locked.mkdir()
        (locked / "movie.mkv").write_text("x")
        self.seed_candidate(locked / "movie.mkv", size=1, mtime=now, first_seen=now)
        self.seed_candidate(self.data / "gone.mkv", size=1, mtime=now, first_seen=now)
        locked.chmod(0)
        self.addCleanup(locked.chmod, 0o755)

        result = self.run_script("why-not-eligible.sh")

        self.assertNotEqual(result.returncode, 0)
        self.assertIn("!! live stat failed: PermissionError", result.stdout)
        self.assertIn("file no longer exists", result.stdout)
        self.assertIn(str(locked / "movie.mkv"), result.stdout)
        self.assertNotIn("no cleanup performed", result.stdout)

    def test_readers_hide_a_configured_path_written_with_three_slashes(self) -> None:
        StateStore(self.state)._connection.close()
        db = f"//{self.state}"  # "///..." as written; the effective path has one slash
        for script in READERS:
            for show_paths in ("", "1"):
                with self.subTest(script=script, show_paths=show_paths):
                    result = self.run_script(
                        script, STATE_DB_PATH=db, REPORT_PATH=f"//{self.config / 'last-run.json'}",
                        SHOW_PATHS=show_paths,
                    )

                    self.assertNotIn(str(self.config), result.stdout + result.stderr)

    # -- disk-space-audit.sh ---------------------------------------------------

    def test_disk_space_audit_withholds_totals_on_a_malformed_action_size(self) -> None:
        store = StateStore(self.state)
        store.record_actions([ActionRecord(path=self.data / "x", action="delete", status="deleted", size=1, message="")],
                             time.time())
        store._connection.execute("UPDATE actions SET size = 'size-secret'")
        store._connection.commit()
        store._connection.close()

        result = self.run_script("disk-space-audit.sh")

        self.assertNotEqual(result.returncode, 0)
        self.assertNotIn("size-secret", result.stdout + result.stderr)
        self.assertIn("totals withheld", result.stdout)
        self.assertIn(f"action for {self.data / 'x'}", result.stdout)
        self.assertNotIn("orphan files deleted", result.stdout)

    def test_disk_space_audit_refuses_a_negative_candidate_timestamp(self) -> None:
        now = time.time()
        for column in ("mtime", "first_seen", "last_seen"):
            with self.subTest(column=column):
                db = self.config / f"negative-{column}.sqlite3"
                StateStore(db)._connection.close()
                values = {"mtime": now, "first_seen": now, "last_seen": now, column: -1}
                conn = sqlite3.connect(db)
                with conn:
                    conn.execute(
                        "INSERT INTO candidates (path, size, mtime, first_seen, last_seen) VALUES (?, 5, ?, ?, ?)",
                        (str(self.data / f"{column}.mkv"), values["mtime"], values["first_seen"], values["last_seen"]),
                    )
                conn.close()

                result = self.run_script("disk-space-audit.sh", STATE_DB_PATH=str(db))

                self.assertNotEqual(result.returncode, 0, result.stdout + result.stderr)
                self.assertIn(f"candidate {self.data / f'{column}.mkv'}: a malformed field", result.stdout)
                self.assertIn("totals withheld", result.stdout)
                self.assertNotIn("orphan candidates tracked:", result.stdout)

    def test_disk_space_audit_fails_on_a_query_error(self) -> None:
        StateStore(self.state)._connection.close()
        conn = sqlite3.connect(self.state)
        with conn:
            conn.execute("DROP TABLE actions")
        conn.close()

        result = self.run_script("disk-space-audit.sh")

        self.assertNotEqual(result.returncode, 0)
        self.assertIn("could not read the state database", result.stdout)
        self.assertNotIn("audit complete", result.stdout)

    def test_disk_space_audit_withholds_totals_on_an_invalid_action_path(self) -> None:
        store = StateStore(self.state)
        store.record_actions([ActionRecord(path=Path("relative-secret/x"), action="delete", status="deleted",
                                           size=1, message="")], time.time())
        store._connection.close()

        result = self.run_script("disk-space-audit.sh")

        self.assertNotEqual(result.returncode, 0)
        self.assertNotIn("relative-secret", result.stdout + result.stderr)
        self.assertIn("totals withheld", result.stdout)

    def test_disk_space_audit_survives_deep_nesting(self) -> None:
        StateStore(self.state)._connection.close()
        base = ('{"started_at": 1, "finished_at": 1, "dry_run": true, "watch_roots": ["/x-root"], '
                '"torrent_count": 0, "protected_dir_count": 0, "tracked_file_count": 0, "scanned_file_count": 0, '
                '"orphan_candidate_count": 0, "eligible_count": 0, "warnings": [], "errors": [], ')
        cases = {
            "deep nesting": base + '"actions": [], "extra": ' + "[" * 100000 + "]" * 100000 + "}",
        }
        for name, text in cases.items():
            with self.subTest(name=name):
                (self.config / "last-run.json").write_text(text)

                result = self.run_script("disk-space-audit.sh")

                self.assertNotIn("Traceback", result.stderr)
                self.assertIn("orphan candidates tracked: 0", result.stdout)
                # Whether deep nesting raises RecursionError depends on the Python
                # version's JSON decoder; either way the database section still runs.

    def test_disk_space_audit_survives_an_oversized_report_number(self) -> None:
        StateStore(self.state)._connection.close()
        (self.config / "last-run.json").write_text(
            '{"started_at": ' + "9" * 400 + ', "finished_at": 1, "dry_run": true, "watch_roots": ["/x"], '
            '"torrent_count": 0, "protected_dir_count": 0, "tracked_file_count": 0, "scanned_file_count": 0, '
            '"orphan_candidate_count": 0, "eligible_count": 0, "actions": [], "warnings": [], "errors": []}'
        )

        result = self.run_script("disk-space-audit.sh")

        self.assertNotEqual(result.returncode, 0)
        self.assertNotIn("Traceback", result.stderr)
        self.assertIn("could not read the existing report", result.stdout)
        self.assertIn("orphan candidates tracked: 0", result.stdout)

    def test_disk_space_audit_refuses_a_report_that_is_not_a_regular_file(self) -> None:
        fifo = self.config / "report-fifo.json"
        os.mkfifo(fifo)

        result = self.run_script("disk-space-audit.sh", REPORT_PATH=str(fifo))

        self.assertNotEqual(result.returncode, 0)
        self.assertIn("could not read the existing report", result.stdout)
        self.assertNotIn("audit complete", result.stdout)

    def test_disk_space_audit_lifetime_totals_do_not_overflow(self) -> None:
        store = StateStore(self.state)
        big = 2**62
        store.record_actions([
            ActionRecord(path=self.data / f"f{i}", action="delete", status="would_delete", size=big, message="")
            for i in range(3)
        ], time.time())
        store._connection.close()

        result = self.run_script("disk-space-audit.sh")

        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertRegex(result.stdout, r"dry-run previews \(one per eligible file per scan\)\s+3\s")

    def test_disk_space_audit_refuses_an_oversized_report_and_carries_on(self) -> None:
        StateStore(self.state)._connection.close()
        self.seed_candidate(self.data / "a.mkv", size=3, mtime=1, first_seen=1)
        with open(self.config / "last-run.json", "wb") as fh:
            fh.truncate(65 * 1024 * 1024)  # sparse

        result = self.run_script("disk-space-audit.sh")

        self.assertNotEqual(result.returncode, 0)
        self.assertIn("could not read the existing report", result.stdout)
        self.assertIn("orphan candidates tracked: 1  totalling 3.00 B", result.stdout)

    def test_disk_space_audit_prints_the_database_before_a_report_that_kills_it(self) -> None:
        StateStore(self.state)._connection.close()
        self.seed_candidate(self.data / "a.mkv", size=3, mtime=1, first_seen=1)
        (self.config / "last-run.json").write_text("[" + "{}," * 1000 + "{}]")
        hook = self.tmp / "hook"
        hook.mkdir()
        # Parsing the report exhausts the container's memory: the kernel kills the process.
        (hook / "sitecustomize.py").write_text(
            "import json, os, signal\n"
            "_loads = json.loads\n"
            "def loads(*args, **kwargs):\n"
            "    if 'parse_constant' in kwargs:\n"
            "        os.kill(os.getpid(), signal.SIGKILL)\n"
            "    return _loads(*args, **kwargs)\n"
            "json.loads = loads\n"
        )

        result = self.run_script("disk-space-audit.sh", PYTHONPATH=f"{hook}{os.pathsep}{REPO / 'src'}")

        self.assertNotEqual(result.returncode, 0)
        self.assertIn("orphan candidates tracked: 1  totalling 3.00 B", result.stdout)
        self.assertIn("audit INCOMPLETE", result.stdout)

    def test_disk_space_audit_never_reads_past_the_limit_when_a_report_grows(self) -> None:
        StateStore(self.state)._connection.close()
        self.seed_candidate(self.data / "a.mkv", size=3, mtime=1, first_seen=1)
        with open(self.config / "last-run.json", "wb") as fh:
            fh.truncate(65 * 1024 * 1024)  # sparse
        hook = self.tmp / "hook"
        hook.mkdir()
        reads = self.tmp / "reads.log"
        # fstat reports the size the file had before it grew; after every read, the
        # descriptor's offset (how far the file has really been read) is logged.
        (hook / "sitecustomize.py").write_text(
            "import os, stat\n"
            "_fdopen = os.fdopen\n"
            "class _Logged:\n"
            "    def __init__(self, fh):\n"
            "        self._fh = fh\n"
            "    def __getattr__(self, name):\n"
            "        return getattr(self._fh, name)\n"
            "    def __enter__(self):\n"
            "        return self\n"
            "    def __exit__(self, *exc):\n"
            "        return self._fh.__exit__(*exc)\n"
            "    def read(self, size=-1):\n"
            "        data = self._fh.read(size)\n"
            "        with open(os.environ['READ_LOG'], 'a') as log:\n"
            "            log.write(f'{os.lseek(self._fh.fileno(), 0, os.SEEK_CUR)}\\n')\n"
            "        return data\n"
            "def fdopen(*args, **kwargs):\n"
            "    return _Logged(_fdopen(*args, **kwargs))\n"
            "os.fdopen = fdopen\n"
            "_fstat = os.fstat\n"
            "def fstat(fd):\n"
            "    st = _fstat(fd)\n"
            "    if stat.S_ISREG(st.st_mode) and st.st_size > 1024 * 1024:\n"
            "        fields = list(st)\n"
            "        fields[6] = 2\n"
            "        return os.stat_result(fields)\n"
            "    return st\n"
            "os.fstat = fstat\n"
        )

        result = self.run_script(
            "disk-space-audit.sh", PYTHONPATH=f"{hook}{os.pathsep}{REPO / 'src'}", READ_LOG=str(reads)
        )

        self.assertNotEqual(result.returncode, 0)
        self.assertIn("could not read the existing report", result.stdout)
        self.assertIn("orphan candidates tracked: 1  totalling 3.00 B", result.stdout)
        offsets = [int(line) for line in reads.read_text().split()]
        self.assertTrue(offsets)
        self.assertLessEqual(max(offsets), 64 * 1024 * 1024 + 1, offsets)

    def test_disk_space_audit_reports_a_doubly_malformed_row_once(self) -> None:
        StateStore(self.state)._connection.close()
        conn = sqlite3.connect(self.state)
        with conn:
            conn.execute("INSERT INTO candidates VALUES ('relative/x.mkv', 'text', 1, 1, 1)")
            conn.execute("INSERT INTO candidates VALUES (CAST(x'2fff' AS TEXT), 'text', 1, 1, 1)")
        conn.close()

        result = self.run_script("disk-space-audit.sh")

        self.assertNotEqual(result.returncode, 0)
        self.assertEqual(result.stdout.count("!! candidate"), 2, result.stdout)

    def test_a_dangling_uri_shaped_report_path_is_not_shown(self) -> None:
        (self.tmp / "file:report?token=dl-secret").symlink_to(self.tmp / "missing")

        result = self.run_script("disk-space-audit.sh", cwd=self.tmp, REPORT_PATH="file:report?token=dl-secret")

        self.assertNotEqual(result.returncode, 0)
        self.assertIn("a symlink to a missing file", result.stdout)
        self.assertNotIn("dl-secret", result.stdout + result.stderr)

    def test_disk_space_audit_reports_settings_report_and_candidates(self) -> None:
        now = time.time()
        StateStore(self.state)._connection.close()
        self.seed_candidate(self.data / "old.mkv", size=300, mtime=now - 999999, first_seen=now - 999999)
        self.seed_candidate(self.data / "new.mkv", size=7, mtime=now, first_seen=now)
        (self.config / "last-run.json").write_text(json.dumps({
            "started_at": now, "finished_at": now, "dry_run": True, "watch_roots": [str(self.data)],
            "torrent_count": 0, "protected_dir_count": 0, "tracked_file_count": 0, "scanned_file_count": 2,
            "orphan_candidate_count": 2, "eligible_count": 1,
            "actions": [{"path": str(self.data / "old.mkv"), "action": "delete", "status": "would_delete",
                         "size": 300, "message": "report-msg-secret"}],
            "warnings": ["warn http://u:warn-secret@host"], "errors": ["err http://u:err-secret@host"],
        }))

        result = self.run_script(
            "disk-space-audit.sh",
            WEB_ALLOWED_ORIGINS="http://origin-user:origin-secret@host",
            WEB_ACTION_TOKEN="web-token-secret",
            EXCLUDED_GLOBS="*.part,http://u:glob-secret@host/x,*https://h/dl?keys=public,glob-secret-token",
            WATCH_PATHS="//tracker.example/dl?token=wp2-secret,https://h/dl?key=first,wp3-tail",
        )

        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        out = result.stdout
        for secret in ("hunter2", "tok-secret", "plexuser", "line-two-secret", "line-one", "hook-secret",
                       "discord.example", "qbit-login-name", "origin-secret", "web-token-secret",
                       "report-msg-secret", "warn-secret", "err-secret", "glob-secret", "wp2-secret", "wp3-tail"):
            self.assertNotIn(secret, out)
        self.assertIn("orphan_grace_seconds", out)
        self.assertRegex(out, r"excluded_globs\s+\d+ patterns \(not shown\)")
        self.assertIn("orphan candidates tracked: 2  totalling 307.00 B", out)
        self.assertIn("eligible right now:        1  totalling 300.00 B", out)
        self.assertIn(str(self.data / "old.mkv"), out)
        self.assertRegex(out, r"actions\s+1  \(details: the report file itself\)")
        self.assertIn("warnings                 1", out)
        free = out.split("### 4b. FREE SPACE", 1)[1].split("###", 1)[0]
        self.assertRegex(free, rf"  {re.escape(str(self.data))}\s+total")
        self.assertNotIn("state database", free)
        self.assertIn("audit complete -- no cleanup performed", out)

    def test_disk_space_audit_first_run_without_report_or_database(self) -> None:
        result = self.run_script("disk-space-audit.sh")

        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn(f"no report at {self.config / 'last-run.json'}\n", result.stdout)
        self.assertIn(f"no state database at {self.state}\n", result.stdout)
        self.assertFalse(self.state.exists())
        self.assertIn("audit complete", result.stdout)

    def test_disk_space_audit_is_incomplete_when_a_host_check_fails(self) -> None:
        cases = {"container state": {"FAKE_STATE_FAIL": "1"}}
        for name, extra in cases.items():
            with self.subTest(name=name):
                result = self.run_script("disk-space-audit.sh", **extra)

                self.assertNotEqual(result.returncode, 0)
                self.assertIn("audit INCOMPLETE", result.stdout)
                self.assertNotIn("audit complete", result.stdout)

    def test_disk_space_audit_does_not_measure_a_root_that_is_no_longer_a_directory(self) -> None:
        root = self.data / "was-a-root"
        root.write_text("now a file")
        (self.config / "last-run.json").write_text(json.dumps({
            "started_at": 1.5, "finished_at": 2.5, "dry_run": True, "watch_roots": [str(root)],
            "torrent_count": 0, "protected_dir_count": 0, "tracked_file_count": 0, "scanned_file_count": 0,
            "orphan_candidate_count": 0, "eligible_count": 0, "actions": [], "warnings": [], "errors": [],
        }))

        result = self.run_script("disk-space-audit.sh")

        self.assertNotEqual(result.returncode, 0)
        self.assertIn(f"watch root {root} is not a directory now", result.stdout)

    def test_disk_space_audit_checks_a_former_root_that_is_now_the_database(self) -> None:
        StateStore(self.state)._connection.close()
        (self.config / "last-run.json").write_text(json.dumps({
            "started_at": 1.5, "finished_at": 2.5, "dry_run": True, "watch_roots": [str(self.state)],
            "torrent_count": 0, "protected_dir_count": 0, "tracked_file_count": 0, "scanned_file_count": 0,
            "orphan_candidate_count": 0, "eligible_count": 0, "actions": [], "warnings": [], "errors": [],
        }))

        result = self.run_script("disk-space-audit.sh")

        self.assertNotEqual(result.returncode, 0)
        self.assertIn(f"watch root {self.state} is not a directory now", result.stdout)

    @unittest.skipIf(hasattr(os, "geteuid") and os.geteuid() == 0, "root reads unreadable directories")
    def test_disk_space_audit_names_a_root_it_cannot_open(self) -> None:
        root = self.data / "locked-root"
        root.mkdir()
        root.chmod(0)
        self.addCleanup(root.chmod, 0o755)
        (self.config / "last-run.json").write_text(json.dumps({
            "started_at": 1.5, "finished_at": 2.5, "dry_run": True, "watch_roots": [str(root)],
            "torrent_count": 0, "protected_dir_count": 0, "tracked_file_count": 0, "scanned_file_count": 0,
            "orphan_candidate_count": 0, "eligible_count": 0, "actions": [], "warnings": [], "errors": [],
        }))

        result = self.run_script("disk-space-audit.sh")

        self.assertNotEqual(result.returncode, 0)
        self.assertIn(f"cannot open {root} to measure its free space: PermissionError", result.stdout)

    def test_disk_space_audit_accepts_a_root_with_a_newline(self) -> None:
        root = self.data / "two\nlines"
        root.mkdir()
        (self.config / "last-run.json").write_text(json.dumps({
            "started_at": 1.5, "finished_at": 2.5, "dry_run": True, "watch_roots": [str(root)],
            "torrent_count": 0, "protected_dir_count": 0, "tracked_file_count": 0, "scanned_file_count": 0,
            "orphan_candidate_count": 0, "eligible_count": 0, "actions": [], "warnings": [], "errors": [],
        }))

        result = self.run_script("disk-space-audit.sh")

        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        free = result.stdout.split("### 4b. FREE SPACE", 1)[1].split("###", 1)[0]
        self.assertIn(repr(str(root)), free)

    def test_disk_space_audit_refuses_a_json_object_that_is_not_the_report(self) -> None:
        good = {
            "started_at": 1.5, "finished_at": 2.5, "dry_run": True, "watch_roots": [str(self.data)],
            "torrent_count": 0, "protected_dir_count": 0, "tracked_file_count": 0, "scanned_file_count": 0,
            "orphan_candidate_count": 0, "eligible_count": 0, "actions": [], "warnings": [], "errors": [],
        }
        action = {"path": "/data/a", "action": "delete", "status": "would_delete", "size": 1, "message": ""}
        cases = {
            "empty object": {},
            "non-object action": dict(good, actions=["http://u:status-secret@host"]),
            "bool timestamp": dict(good, started_at=True),
            "object root": dict(good, watch_roots=[{"secret": "x"}]),
            "number warning": dict(good, warnings=[1]),
            "no roots": dict(good, watch_roots=[]),
            "empty root": dict(good, watch_roots=[""]),
            "relative root": dict(good, watch_roots=["data"]),
            "url root": dict(good, watch_roots=["http://u:status-secret@host"]),
            "negative count": dict(good, eligible_count=-1),
        }
        cases["nan timestamp"] = json.dumps(good).replace('"started_at": 1.5', '"started_at": NaN')
        (self.config / "last-run.json").write_text(json.dumps(dict(good, started_at=-5.0, finished_at=-4.0)))
        result = self.run_script("disk-space-audit.sh")
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        for name, report in cases.items():
            with self.subTest(name=name):
                (self.config / "last-run.json").write_text(report if isinstance(report, str) else json.dumps(report))

                result = self.run_script("disk-space-audit.sh")

                self.assertNotEqual(result.returncode, 0)
                self.assertIn("could not read the existing report", result.stdout)
                self.assertNotIn("status-secret", result.stdout + result.stderr)
                self.assertNotIn("relative-secret", result.stdout + result.stderr)
        (self.config / "last-run.json").write_text(json.dumps(dict(good, actions=[action])))
        result = self.run_script("disk-space-audit.sh")
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertRegex(result.stdout, r"actions\s+1  \(details: the report file itself\)")
        self.assertNotIn("would_delete", result.stdout)

    def test_disk_space_audit_is_incomplete_when_an_opened_report_reads_as_missing(self) -> None:
        StateStore(self.state)._connection.close()
        (self.config / "last-run.json").write_text("{}")
        hook = self.tmp / "hook"
        hook.mkdir()
        # The report opens, then its filesystem answers the read with ENOENT.
        (hook / "sitecustomize.py").write_text(
            "import os\n"
            "_fdopen = os.fdopen\n"
            "class _Gone:\n"
            "    def __init__(self, fh):\n"
            "        self._fh = fh\n"
            "    def __getattr__(self, name):\n"
            "        return getattr(self._fh, name)\n"
            "    def __enter__(self):\n"
            "        return self\n"
            "    def __exit__(self, *exc):\n"
            "        return self._fh.__exit__(*exc)\n"
            "    def read(self, size=-1):\n"
            "        raise FileNotFoundError(2, 'gone')\n"
            "def fdopen(*args, **kwargs):\n"
            "    return _Gone(_fdopen(*args, **kwargs))\n"
            "os.fdopen = fdopen\n"
        )

        result = self.run_script("disk-space-audit.sh", PYTHONPATH=f"{hook}{os.pathsep}{REPO / 'src'}")

        self.assertNotEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn("could not read the existing report", result.stdout)
        self.assertNotIn("no report at", result.stdout)
        self.assertIn("audit INCOMPLETE", result.stdout)

    def test_disk_space_audit_is_incomplete_when_a_report_read_would_block(self) -> None:
        StateStore(self.state)._connection.close()
        (self.config / "last-run.json").write_text(json.dumps({
            "started_at": 1.5, "finished_at": 2.5, "dry_run": True, "watch_roots": [str(self.data)],
            "torrent_count": 0, "protected_dir_count": 0, "tracked_file_count": 0, "scanned_file_count": 0,
            "orphan_candidate_count": 0, "eligible_count": 0, "actions": [], "warnings": [], "errors": [],
        }))
        hook = self.tmp / "hook"
        hook.mkdir()
        # The first read returns the whole, valid report; the next would block (None).
        (hook / "sitecustomize.py").write_text(
            "import os\n"
            "_fdopen = os.fdopen\n"
            "class _Stalls:\n"
            "    def __init__(self, fh):\n"
            "        self._fh = fh\n"
            "        self._reads = 0\n"
            "    def __getattr__(self, name):\n"
            "        return getattr(self._fh, name)\n"
            "    def __enter__(self):\n"
            "        return self\n"
            "    def __exit__(self, *exc):\n"
            "        return self._fh.__exit__(*exc)\n"
            "    def read(self, size=-1):\n"
            "        self._reads += 1\n"
            "        return self._fh.read(size) if self._reads == 1 else None\n"
            "def fdopen(*args, **kwargs):\n"
            "    return _Stalls(_fdopen(*args, **kwargs))\n"
            "os.fdopen = fdopen\n"
        )

        result = self.run_script("disk-space-audit.sh", PYTHONPATH=f"{hook}{os.pathsep}{REPO / 'src'}")

        self.assertNotEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn("could not read the existing report", result.stdout)
        self.assertIn("audit INCOMPLETE", result.stdout)

    def test_disk_space_audit_looks_up_nothing_for_a_refused_database_uri(self) -> None:
        (self.config / "last-run.json").write_text(json.dumps({
            "started_at": 1.5, "finished_at": 2.5, "dry_run": True, "watch_roots": [str(self.data)],
            "torrent_count": 0, "protected_dir_count": 0, "tracked_file_count": 0, "scanned_file_count": 0,
            "orphan_candidate_count": 0, "eligible_count": 0, "actions": [], "warnings": [], "errors": [],
        }))
        hook = self.tmp / "hook"
        hook.mkdir()
        # Any lookup under the URI-shaped path hangs, as on a stalled mount.
        (hook / "sitecustomize.py").write_text(
            "import os, time\n"
            "_stat = os.stat\n"
            "def stat(path, *args, **kwargs):\n"
            "    if 'zq-stall' in os.fspath(path):\n"
            "        time.sleep(3600)\n"
            "    return _stat(path, *args, **kwargs)\n"
            "os.stat = stat\n"
        )

        result = self.run_script(
            "disk-space-audit.sh", cwd=self.tmp, PYTHONPATH=f"{hook}{os.pathsep}{REPO / 'src'}",
            STATE_DB_PATH="file:zq-stall/state.sqlite3", DIAG_DB_DEADLINE_SECONDS="20",
        )

        self.assertNotEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn("STATE_DB_PATH is a SQLite URI", result.stdout)
        self.assertNotIn("did not finish", result.stdout)
        free = result.stdout.split("### 4b. FREE SPACE", 1)[1]
        self.assertRegex(free, rf"  {re.escape(str(self.data))}\s+total")

    def test_disk_space_audit_ages_a_report_published_after_its_database_snapshot(self) -> None:
        StateStore(self.state)._connection.close()
        hook = self.tmp / "hook"
        hook.mkdir()
        # The clock reads an hour early until the database section closes; the cleaner
        # then publishes a report that has just finished.
        (hook / "sitecustomize.py").write_text(
            "import json, os, sqlite3, time\n"
            "_real = time.time\n"
            "_late = []\n"
            "time.time = lambda: _real() if _late else _real() - 3600\n"
            "_connect = sqlite3.connect\n"
            "class _C(sqlite3.Connection):\n"
            "    def close(self):\n"
            "        super().close()\n"
            "        if not _late:\n"
            "            _late.append(1)\n"
            "            report = json.loads(os.environ['LATE_REPORT'])\n"
            "            report['started_at'] = report['finished_at'] = _real()\n"
            "            with open(os.environ['REPORT_PATH'], 'w') as fh:\n"
            "                json.dump(report, fh)\n"
            "def connect(*args, **kwargs):\n"
            "    kwargs.setdefault('factory', _C)\n"
            "    return _connect(*args, **kwargs)\n"
            "sqlite3.connect = connect\n"
        )
        report = {
            "dry_run": True, "watch_roots": [str(self.data)],
            "torrent_count": 0, "protected_dir_count": 0, "tracked_file_count": 0, "scanned_file_count": 0,
            "orphan_candidate_count": 0, "eligible_count": 0, "actions": [], "warnings": [], "errors": [],
        }

        result = self.run_script(
            "disk-space-audit.sh", PYTHONPATH=f"{hook}{os.pathsep}{REPO / 'src'}", LATE_REPORT=json.dumps(report)
        )

        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertRegex(result.stdout, r"finished_at\s+\S+ \S+ \(0\.0 hours ago\)")
        self.assertNotIn("-1.0 hours ago", result.stdout)

    def test_disk_space_audit_is_incomplete_on_an_unreadable_report(self) -> None:
        StateStore(self.state)._connection.close()
        (self.config / "last-run.json").write_text("{truncated")

        result = self.run_script("disk-space-audit.sh")

        self.assertNotEqual(result.returncode, 0)
        self.assertIn("could not read the existing report", result.stdout)
        self.assertIn("audit INCOMPLETE", result.stdout)

    def test_disk_space_audit_is_incomplete_on_an_unreadable_database(self) -> None:
        self.state.write_text("not a database")

        result = self.run_script("disk-space-audit.sh")

        self.assertNotEqual(result.returncode, 0)
        self.assertIn("could not read the state database", result.stdout)
        self.assertIn("audit INCOMPLETE", result.stdout)

    def test_disk_space_audit_never_mixes_a_recreated_container_into_its_report(self) -> None:
        mark = self.tmp / "replaced"

        result = self.run_script("disk-space-audit.sh", FAKE_REPLACED_MARK=str(mark), FAKE_REPLACE_ON_STATE="1")

        self.assertTrue(mark.exists())
        self.assertNotEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertNotIn("### 2.", result.stdout)
        self.assertIn("audit INCOMPLETE", result.stdout)

    # -- fresh-check.sh --------------------------------------------------------

    def test_fresh_check_summarizes_its_own_scan(self) -> None:
        orphan = self.data / "rel" / "a.mkv"
        orphan.parent.mkdir()
        orphan.write_bytes(b"x" * 5)
        os.utime(orphan, (1, 1))
        (self.config / "last-run.json").write_text(json.dumps({"actions": [], "watch_roots": ["/old"]}))

        result = self.run_script(
            "fresh-check.sh", WATCH_PATHS=str(self.data), ORPHAN_GRACE_SECONDS="0",
            MIN_FILE_AGE_SECONDS="0",
        )

        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        out = result.stdout
        self.assertIn("would delete: 1 files", out)
        self.assertIn(f"   1  {self.data / 'rel'}", out)
        self.assertRegex(out, rf"\s1 links\s+5 bytes\s+{orphan}")
        self.assertNotIn("/old", out)
        self.assertTrue(orphan.exists())
        self.assertIn("dry run only, nothing deleted", out)

    def test_fresh_check_fails_when_the_scan_skipped_a_watch_root(self) -> None:
        result = self.run_script("fresh-check.sh", WATCH_PATHS=f"{self.data},{self.tmp / 'unmounted'}")

        self.assertEqual(result.returncode, 4, result.stdout + result.stderr)
        self.assertIn("scan finished", result.stdout)
        self.assertIn(f"the scan skipped watch root {self.tmp / 'unmounted'}:", result.stdout)
        self.assertIn("any candidates previously tracked under that root were removed", result.stdout)
        self.assertNotIn("run it yourself", result.stdout)

    # Appended to a test's sitecustomize: the scan fails after its candidate sync.
    FAIL_AFTER_SYNC = (
        "from salvagarr.service import CleanerService as _CS\n"
        "def _fail(self, report):\n"
        "    raise OSError('simulated failure after the sync')\n"
        "_CS.log_report = _fail\n"
    )

    def test_fresh_check_reports_a_skipped_root_when_the_scan_then_fails(self) -> None:
        hook = self.tmp / "hook"
        hook.mkdir()
        (hook / "sitecustomize.py").write_text(self.FAIL_AFTER_SYNC)

        result = self.run_script(
            "fresh-check.sh", WATCH_PATHS=f"{self.data},{self.tmp / 'unmounted'}",
            PYTHONPATH=f"{hook}{os.pathsep}{REPO / 'src'}",
        )

        self.assertEqual(result.returncode, 3, result.stdout + result.stderr)
        self.assertIn(f"the scan skipped watch root {self.tmp / 'unmounted'}:", result.stdout)
        self.assertIn("any candidates previously tracked under that root were removed", result.stdout)
        self.assertIn("ERROR: the scan failed", result.stdout)
        self.assertIn("run it yourself", result.stdout)

    def test_fresh_check_treats_a_configuration_the_scan_cannot_start_with_as_a_scan_failure(self) -> None:
        blocker = self.tmp / "not-a-dir"
        blocker.write_text("x")

        result = self.run_script(
            "fresh-check.sh", WATCH_PATHS=str(self.data), REPORT_PATH=str(blocker / "last-run.json")
        )

        self.assertEqual(result.returncode, 3, result.stdout + result.stderr)
        self.assertIn("ERROR: the scan failed", result.stdout)
        self.assertIn("run it yourself", result.stdout)
        self.assertNotIn("not-a-dir", result.stdout + result.stderr)

    def test_fresh_check_treats_a_log_level_the_scan_cannot_use_as_a_scan_failure(self) -> None:
        result = self.run_script("fresh-check.sh", WATCH_PATHS=str(self.data), LOG_LEVEL="BASIC_FORMAT")

        self.assertEqual(result.returncode, 3, result.stdout + result.stderr)
        self.assertIn("run it yourself", result.stdout)
        self.assertFalse(self.state.exists())

    def test_fresh_check_names_a_skipped_root_before_a_root_lookup_error(self) -> None:
        # Root may look everywhere, so a folder without permissions would not do as the failing root.
        # pathlib is imported first: up to Python 3.10 it takes over os.stat as a method of its own.
        hook = self.tmp / "hook"
        hook.mkdir()
        (hook / "sitecustomize.py").write_text(
            "import os, pathlib\n"
            "_stat = os.stat\n"
            "def stat(path, *args, **kwargs):\n"
            "    if str(path).endswith('/boom'):\n"
            "        raise PermissionError(13, 'Permission denied', str(path))\n"
            "    return _stat(path, *args, **kwargs)\n"
            "os.stat = stat\n"
        )

        result = self.run_script(
            # The service orders roots by depth, so the deeper failing root comes second.
            "fresh-check.sh", WATCH_PATHS=f"{self.tmp / 'unmounted'},{self.tmp / 'deeper' / 'boom'}",
            PYTHONPATH=f"{hook}{os.pathsep}{REPO / 'src'}",
        )

        self.assertEqual(result.returncode, 3, result.stdout + result.stderr)
        self.assertIn(f"the scan skipped watch root {self.tmp / 'unmounted'}:", result.stdout)
        self.assertIn("The scan stopped before its candidate sync", result.stdout)
        self.assertIn("run it yourself", result.stdout)

    def _vanish_hook(self, gone: Path, *, after: bool) -> Path:
        # Moves the root away after the service's filter accepted it (before the
        # traversal), or after the scanner traversed it.
        hook = self.tmp / "hook"
        hook.mkdir(exist_ok=True)
        moved = str(gone) + "-moved"
        if after:
            body = (
                "import salvagarr.service as service\n"
                "_scan = service.scan_filesystem\n"
                "def scan(roots, *args, **kwargs):\n"
                "    result = _scan(roots, *args, **kwargs)\n"
                f"    if {str(gone)!r} in [str(r) for r in roots]:\n"
                f"        os.rename({str(gone)!r}, {moved!r})\n"
                "    return result\n"
                "service.scan_filesystem = scan\n"
            )
        else:
            body = (
                "from salvagarr.service import CleanerService\n"
                "_filter = CleanerService._filter_existing_roots\n"
                "def filt(self, roots):\n"
                "    kept = _filter(self, roots)\n"
                f"    if {str(gone)!r} in [str(r) for r in kept]:\n"
                f"        os.rename({str(gone)!r}, {moved!r})\n"
                "    return kept\n"
                "CleanerService._filter_existing_roots = filt\n"
            )
        (hook / "sitecustomize.py").write_text("import os\n" + body)
        return hook

    def test_fresh_check_reports_a_root_that_vanished_before_traversal(self) -> None:
        gone = self.tmp / "gone-root"
        gone.mkdir()
        hook = self._vanish_hook(gone, after=False)

        result = self.run_script(
            "fresh-check.sh", WATCH_PATHS=f"{self.data},{gone}", PYTHONPATH=f"{hook}{os.pathsep}{REPO / 'src'}"
        )
        self.assertEqual(result.returncode, 4, result.stdout + result.stderr)
        self.assertIn(f"the scan skipped watch root {gone}:", result.stdout)
        self.assertIn("any candidates previously tracked under that root were removed", result.stdout)

    def test_fresh_check_does_not_blame_a_root_that_vanished_after_traversal(self) -> None:
        gone = self.tmp / "gone-root"
        gone.mkdir()
        hook = self._vanish_hook(gone, after=True)

        result = self.run_script(
            "fresh-check.sh", WATCH_PATHS=f"{self.data},{gone}", PYTHONPATH=f"{hook}{os.pathsep}{REPO / 'src'}"
        )
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertNotIn("skipped watch root", result.stdout)

    def test_fresh_check_reports_a_vanished_root_when_the_scan_then_fails(self) -> None:
        gone = self.tmp / "gone-root"
        gone.mkdir()
        hook = self._vanish_hook(gone, after=False)
        site = hook / "sitecustomize.py"
        site.write_text(site.read_text() + self.FAIL_AFTER_SYNC)

        result = self.run_script(
            "fresh-check.sh", WATCH_PATHS=f"{self.data},{gone}",
            PYTHONPATH=f"{hook}{os.pathsep}{REPO / 'src'}",
        )
        self.assertEqual(result.returncode, 3, result.stdout + result.stderr)
        self.assertIn(f"the scan skipped watch root {gone}:", result.stdout)
        self.assertIn("any candidates previously tracked under that root were removed", result.stdout)
        self.assertIn("run it yourself", result.stdout)

    @unittest.skipIf(hasattr(os, "geteuid") and os.geteuid() == 0, "root reads unreadable directories")
    def test_fresh_check_reports_a_root_it_cannot_list(self) -> None:
        locked = self.tmp / "locked-root"
        locked.mkdir()
        locked.chmod(0)
        self.addCleanup(locked.chmod, 0o755)

        result = self.run_script("fresh-check.sh", WATCH_PATHS=f"{self.data},{locked}")

        self.assertEqual(result.returncode, 4, result.stdout + result.stderr)
        self.assertIn(f"the scan skipped watch root {locked}:", result.stdout)
        self.assertIn("cannot be listed", result.stdout)
        self.assertIn("Check the root's mount and its permissions", result.stdout)

    def test_fresh_check_reports_a_root_skipped_by_archive_discovery(self) -> None:
        flaky = self.tmp / "flaky-root"
        flaky.mkdir()
        hook = self.tmp / "hook"
        hook.mkdir()
        # The root is away only while archive discovery traverses it.
        (hook / "sitecustomize.py").write_text(
            "import os\n"
            "import salvagarr.extractor as extractor\n"
            "_scan = extractor.scan_filesystem\n"
            "def scan(roots, *args, **kwargs):\n"
            f"    os.rename({str(flaky)!r}, {str(flaky) + '-away'!r})\n"
            "    try:\n"
            "        return _scan(roots, *args, **kwargs)\n"
            "    finally:\n"
            f"        os.rename({str(flaky) + '-away'!r}, {str(flaky)!r})\n"
            "extractor.scan_filesystem = scan\n"
        )

        result = self.run_script(
            "fresh-check.sh", WATCH_PATHS=f"{self.data},{flaky}", EXTRACT_ENABLED="true", EXTRACT_TOOL="true",
            PYTHONPATH=f"{hook}{os.pathsep}{REPO / 'src'}",
        )

        self.assertEqual(result.returncode, 4, result.stdout + result.stderr)
        self.assertIn(f"archive discovery skipped watch root {flaky}:", result.stdout)
        self.assertNotIn("the scan skipped watch root", result.stdout)
        self.assertNotIn("candidate sync completed", result.stdout)

    def test_fresh_check_survives_an_ascii_output_stream(self) -> None:
        accented = self.data / "Am\u00e9lie"
        accented.mkdir()

        result = self.run_script(
            "fresh-check.sh", WATCH_PATHS=f"{accented},{self.tmp / 'unmounted'}", PYTHONIOENCODING="ascii"
        )

        self.assertEqual(result.returncode, 4, result.stdout + result.stderr)
        self.assertIn("Am\\xe9lie", result.stdout)
        self.assertIn(f"the scan skipped watch root {self.tmp / 'unmounted'}:", result.stdout)
        self.assertNotIn("Traceback", result.stderr)

    def test_fresh_check_names_the_only_watch_root_when_it_is_not_mounted(self) -> None:
        now = time.time()
        StateStore(self.state)._connection.close()
        kept = self.tmp / "unmounted" / "old.mkv"
        self.seed_candidate(kept, size=1, mtime=now, first_seen=now)

        result = self.run_script("fresh-check.sh", WATCH_PATHS=str(self.tmp / "unmounted"))

        self.assertEqual(result.returncode, 4, result.stdout + result.stderr)
        self.assertIn(f"the scan skipped watch root {self.tmp / 'unmounted'}:", result.stdout)
        self.assertIn("no candidates were changed", result.stdout)
        self.assertNotIn("run it yourself", result.stdout)
        conn = sqlite3.connect(self.state)
        paths = [row[0] for row in conn.execute("SELECT path FROM candidates")]
        conn.close()
        self.assertEqual(paths, [str(kept)])

    def test_fresh_check_groups_files_by_top_level_folder(self) -> None:
        for name in ("a.mkv", "b.mkv", "show/e1.mkv"):
            path = self.data / name
            path.parent.mkdir(exist_ok=True)
            path.write_text("x")
            os.utime(path, (1, 1))

        result = self.run_script(
            "fresh-check.sh", WATCH_PATHS=str(self.data), ORPHAN_GRACE_SECONDS="0", MIN_FILE_AGE_SECONDS="0"
        )

        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn("would delete: 3 files,", result.stdout)
        self.assertIn("in 2 top-level folders", result.stdout)
        self.assertIn(f"   2  {self.data}\n", result.stdout)
        self.assertIn(f"   1  {self.data / 'show'}\n", result.stdout)

    def test_fresh_check_skips_a_sample_that_is_not_a_regular_file(self) -> None:
        os.mkfifo(self.data / "pipe")
        os.utime(self.data / "pipe", (1, 1))

        result = self.run_script(
            "fresh-check.sh", WATCH_PATHS=str(self.data), ORPHAN_GRACE_SECONDS="0", MIN_FILE_AGE_SECONDS="0"
        )

        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn(f"(not a regular file now; not checked)  {self.data / 'pipe'}", result.stdout)

    def test_fresh_check_counts_eligible_files_outside_its_roots(self) -> None:
        StateStore(self.state)._connection.close()
        elsewhere = self.tmp / "elsewhere" / "old.mkv"
        self.seed_candidate(elsewhere, size=3, mtime=1, first_seen=1)
        hook = self.tmp / "hook"
        hook.mkdir()
        # The running service re-adds a candidate under another root right after
        # this scan's sync, before its eligibility query.
        (hook / "sitecustomize.py").write_text(
            "import os, sqlite3, time\n"
            "from salvagarr.state import StateStore\n"
            "_sync = StateStore.sync_candidates\n"
            f"paths = [({str(elsewhere)!r}, 3), ('relative-secret/x', 5 * 10**9), ('/data/nul\\x00secret', 3),\n"
            f"         ({str(self.data) + '/./dot.mkv'!r}, 3), ({str(self.data / 'frac.mkv')!r}, 1.5),\n"
            f"         ({str(self.data / 'neg.mkv')!r}, -5)]\n"
            "def sync(self, *args, **kwargs):\n"
            "    _sync(self, *args, **kwargs)\n"
            "    with self._connection:\n"
            "        for path, size in paths:\n"
            "            self._connection.execute('INSERT OR REPLACE INTO candidates VALUES (?, ?, 1, 1, 1)', (path, size))\n"
            "StateStore.sync_candidates = sync\n"
        )

        result = self.run_script(
            "fresh-check.sh", WATCH_PATHS=str(self.data), PYTHONPATH=f"{hook}{os.pathsep}{REPO / 'src'}",
            FRESH_CHECK_LIST="1",
        )

        self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
        self.assertIn("would delete: 1 files,", result.stdout)
        self.assertIn("in 0 top-level folders", result.stdout)
        self.assertIn("eligible in the state database: 6 rows, byte total withheld", result.stdout)
        self.assertIn("1  outside this scan's watch roots", result.stdout)
        self.assertIn("5  withheld from the preview: an invalid stored path, size or time", result.stdout)
        self.assertNotIn("frac.mkv", result.stdout)
        self.assertNotIn("neg.mkv", result.stdout)
        self.assertNotIn("dot.mkv", result.stdout)
        self.assertNotRegex(result.stdout, r"\b1 bytes|-5 bytes")
        # Only the valid row reached the actions history.
        conn = sqlite3.connect(self.state)
        rows = conn.execute("SELECT path, size FROM actions").fetchall()
        conn.execute("DELETE FROM candidates")
        conn.commit()
        conn.close()
        self.assertEqual(rows, [(str(elsewhere), 3)])
        audit = self.run_script("disk-space-audit.sh")
        self.assertEqual(audit.returncode, 0, audit.stdout + audit.stderr)
        self.assertRegex(audit.stdout, r"dry-run previews \(one per eligible file per scan\)\s+1\s")
        self.assertNotIn("secret", result.stdout + result.stderr)

    def test_fresh_check_refuses_a_watch_path_that_is_not_absolute(self) -> None:
        for value in ("file:downloads?token=wp-secret", f"{self.data.parent}/./data",
                      f"{self.data},/data/source?token=first,/wp-secret-tail"):
            with self.subTest(value=value):
                result = self.run_script("fresh-check.sh", WATCH_PATHS=value)

                self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
                self.assertIn("must be a normalized absolute path", result.stderr)
                self.assertNotIn("wp-secret", result.stdout + result.stderr)
                self.assertFalse(self.state.exists())

    def test_fresh_check_leaves_the_report_alone_and_can_list_every_file(self) -> None:
        report = self.config / "last-run.json"
        report.write_text("previous report")
        orphan = self.data / "rel" / "a.mkv"
        orphan.parent.mkdir()
        orphan.write_text("x")
        os.utime(orphan, (1, 1))

        result = self.run_script(
            "fresh-check.sh", WATCH_PATHS=str(self.data), ORPHAN_GRACE_SECONDS="0", MIN_FILE_AGE_SECONDS="0",
            REPORT_PATH="/dev/stdout", FRESH_CHECK_LIST="1",
        )

        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertNotIn('"actions"', result.stdout)
        self.assertIn(f"every would-delete file (FRESH_CHECK_LIST=1)", result.stdout)
        self.assertIn(f"1 bytes  {orphan}", result.stdout)
        self.assertEqual(report.read_text(), "previous report")

        # The configured REPORT_PATH itself, a regular file, keeps its bytes too.
        result = self.run_script(
            "fresh-check.sh", WATCH_PATHS=str(self.data), ORPHAN_GRACE_SECONDS="0", MIN_FILE_AGE_SECONDS="0",
            REPORT_PATH=str(report),
        )
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn("would delete: 1 files", result.stdout)
        self.assertEqual(report.read_text(), "previous report")

    def test_fresh_check_never_shows_a_path_with_a_uri_shaped_part(self) -> None:
        odd = self.data / "file:a?token=fc-secret.mkv"
        odd.write_text("x")
        os.utime(odd, (1, 1))

        result = self.run_script(
            "fresh-check.sh", WATCH_PATHS=str(self.data),
            ORPHAN_GRACE_SECONDS="0", MIN_FILE_AGE_SECONDS="0", FRESH_CHECK_LIST="1",
        )

        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertNotIn("fc-secret", result.stdout + result.stderr)
        self.assertIn("a path with a URI-shaped part, not shown", result.stdout)

    def test_fresh_check_never_scans_a_container_recreated_after_its_guard(self) -> None:
        mark = self.tmp / "replaced"

        result = self.run_script("fresh-check.sh", WATCH_PATHS=str(self.data), FAKE_REPLACED_MARK=str(mark))

        self.assertTrue(mark.exists())
        self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
        self.assertIn("DRY_RUN is effectively TRUE", result.stdout)
        self.assertNotIn("scan finished", result.stdout)

    def test_fresh_check_shows_no_stored_path_by_default(self) -> None:
        folder = self.data / "plainfolder-zq"
        folder.mkdir()
        orphan = folder / "plainfile-zq.mkv"
        orphan.write_text("x")
        os.utime(orphan, (1, 1))

        result = self.run_script(
            "fresh-check.sh", WATCH_PATHS=f"{self.data},{self.tmp / 'unmounted-zq'}",
            ORPHAN_GRACE_SECONDS="0", MIN_FILE_AGE_SECONDS="0", FRESH_CHECK_LIST="1", SHOW_PATHS="",
        )

        self.assertEqual(result.returncode, 4, result.stdout + result.stderr)
        self.assertIn("would delete: 1 files", result.stdout)
        self.assertIn("every would-delete file (FRESH_CHECK_LIST=1)", result.stdout)
        self.assertIn("the scan skipped watch root <path not shown; SHOW_PATHS=1 shows it>", result.stdout)
        for name in ("plainfolder-zq", "plainfile-zq", "unmounted-zq", str(self.data)):
            self.assertNotIn(name, result.stdout + result.stderr)

    def test_fresh_check_forces_dry_run_on_its_scan(self) -> None:
        hook = self.tmp / "hook"
        hook.mkdir()
        log = self.tmp / "dry-run.log"
        # Logs the DRY_RUN each configuration load sees.
        (hook / "sitecustomize.py").write_text(
            "import os\n"
            "from salvagarr.config import Config\n"
            "_from_env = Config.from_env.__func__\n"
            "def from_env(cls):\n"
            "    with open(os.environ['DRY_RUN_LOG'], 'a') as fh:\n"
            "        fh.write(repr(os.environ.get('DRY_RUN')) + '\\n')\n"
            "    return _from_env(cls)\n"
            "Config.from_env = classmethod(from_env)\n"
        )

        result = self.run_script(
            "fresh-check.sh", WATCH_PATHS=str(self.data), DRY_RUN="on",
            PYTHONPATH=f"{hook}{os.pathsep}{REPO / 'src'}", DRY_RUN_LOG=str(log),
        )

        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn("scan finished", result.stdout)
        # The guard reads the container's own value; the scan runs with DRY_RUN=true.
        self.assertEqual(log.read_text().split(), ["'on'", "'true'"])

    def test_fresh_check_stops_when_the_scan_fails_without_echoing_it(self) -> None:
        self.handler.fail = True

        result = self.run_script(
            "fresh-check.sh", WATCH_PATHS=str(self.data), QBITTORRENT_URL="http://u:pw-secret@127.0.0.1:1"
        )

        self.assertNotEqual(result.returncode, 0)
        self.assertIn("ERROR: the scan failed (QbittorrentClientError)", result.stdout)
        self.assertNotIn("pw-secret", result.stdout + result.stderr)
        self.assertNotIn("hardlink count", result.stdout)

    def test_fresh_check_reports_a_logging_failure_before_the_watch_paths_refusal(self) -> None:
        result = self.run_script("fresh-check.sh", LOG_LEVEL="BASIC_FORMAT")

        self.assertEqual(result.returncode, 3, result.stdout + result.stderr)
        self.assertIn("run it yourself", result.stdout)
        # The command has its old name here: an image from before the rename has no other.
        self.assertIn("docker exec -e DRY_RUN=true unraid-cache-cleaner unraid-cache-cleaner scan", result.stdout)

    def test_fresh_check_creates_no_directory_for_a_refused_configuration(self) -> None:
        result = self.run_script(
            "fresh-check.sh", cwd=self.tmp, WATCH_PATHS=str(self.data), STATE_DB_PATH="file:diagnostic-zq/state.sqlite3"
        )

        self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
        self.assertIn("STATE_DB_PATH must be the service's database file", result.stderr)
        self.assertFalse((self.tmp / "file:diagnostic-zq").exists())

    def test_fresh_check_refuses_an_in_memory_or_uri_state_database(self) -> None:
        for value in (":memory:", "file:state.sqlite3?mode=rwc"):
            with self.subTest(value=value):
                result = self.run_script("fresh-check.sh", WATCH_PATHS=str(self.data), STATE_DB_PATH=value)

                self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
                self.assertIn("STATE_DB_PATH must be the service's database file", result.stderr)
                self.assertNotIn("would delete", result.stdout)

    def test_fresh_check_accepts_a_relative_database_name_with_a_colon(self) -> None:
        for name in ("2026:state.sqlite3", "cache:state.sqlite3"):
            with self.subTest(name=name):
                result = self.run_script(
                    "fresh-check.sh", cwd=self.config, WATCH_PATHS=str(self.data), STATE_DB_PATH=name
                )

                self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
                # The file the service itself opens for that setting.
                conn = sqlite3.connect(self.config / name)
                tables = {row[0] for row in conn.execute("SELECT name FROM sqlite_master WHERE type = 'table'")}
                conn.close()
                self.assertIn("candidates", tables)

    def test_fresh_check_names_no_package_file_when_the_package_does_not_match(self) -> None:
        cases = (
            # The installed package lacks a name the scan imports; the error's text names
            # the module's file.
            ("ImportError", "import salvagarr.state as state\ndel state.StateExtractionLedger\n"),
            # An older Config without the method the scan disables and restores.
            ("AttributeError", "from salvagarr.config import Config\ndel Config.ensure_directories\n"),
            # A service without the root filter the skipped-root recording wraps.
            ("AttributeError", "from salvagarr.service import CleanerService\n"
                               "del CleanerService._filter_existing_roots\n"),
            # A scan module that does not even compile.
            ("SyntaxError", (
                "import sys\n"
                "class _Broken:\n"
                "    def find_spec(self, name, path=None, target=None):\n"
                "        if name == 'salvagarr.extractor':\n"
                "            raise SyntaxError('invalid syntax', ('/pkg-zq/extractor.py', 1, 1, 'x'))\n"
                "sys.meta_path.insert(0, _Broken())\n"
            )),
        )
        for index, (kind, body) in enumerate(cases):
            with self.subTest(case=index, kind=kind):
                hook = self.tmp / f"hook-{index}"
                hook.mkdir()
                (hook / "sitecustomize.py").write_text(body)

                result = self.run_script(
                    "fresh-check.sh", WATCH_PATHS=str(self.data), PYTHONPATH=f"{hook}{os.pathsep}{REPO / 'src'}"
                )

                self.assertNotEqual(result.returncode, 0, result.stdout + result.stderr)
                self.assertIn(f"package does not match the script ({kind})", result.stdout + result.stderr)
                self.assertNotIn("Traceback", result.stderr)
                for path in (str(REPO / "src"), "pkg-zq"):
                    self.assertNotIn(path, result.stdout + result.stderr)

    def test_readers_name_no_package_file_when_the_package_does_not_match(self) -> None:
        cases = (
            # The installed package lacks a name that its configuration imports; the error's
            # text names the module's file.
            ("ImportError", "import salvagarr.retention as retention\ndel retention.parse_rules\n"),
            # It lacks the name the readers take.
            ("AttributeError", "import salvagarr.config as config\ndel config.Config\n"),
            # An older Config without the constructor the readers call.
            ("AttributeError", "from salvagarr.config import Config\ndel Config.from_env\n"),
        )
        for index, (kind, body) in enumerate(cases):
            hook = self.tmp / f"hook-{index}"
            hook.mkdir()
            (hook / "sitecustomize.py").write_text(body)
            for script in READERS:
                for show_paths in ("", "1"):
                    with self.subTest(script=script, kind=kind, show_paths=show_paths):
                        result = self.run_script(
                            script, SHOW_PATHS=show_paths, PYTHONPATH=f"{hook}{os.pathsep}{REPO / 'src'}"
                        )

                        output = result.stdout + result.stderr
                        self.assertNotEqual(result.returncode, 0, output)
                        self.assertIn(f"package does not match the script ({kind})", output)
                        self.assertNotIn("Traceback", result.stderr)
                        for path in (str(REPO / "src"), "salvagarr/config.py", str(hook)):
                            self.assertNotIn(path, output)

    def test_fresh_check_hides_a_scheme_relative_root(self) -> None:
        result = self.run_script("fresh-check.sh", WATCH_PATHS=f"{self.data},//tracker.example/dl?token=sr-secret")

        self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
        self.assertIn("must be a normalized absolute path", result.stderr)
        self.assertNotIn("sr-secret", result.stdout + result.stderr)

    def test_fresh_check_totals_sizes_when_only_a_path_is_malformed(self) -> None:
        hook = self.tmp / "hook"
        hook.mkdir()
        (hook / "sitecustomize.py").write_text(
            "from salvagarr.state import StateStore\n"
            "_sync = StateStore.sync_candidates\n"
            "def sync(self, *args, **kwargs):\n"
            "    _sync(self, *args, **kwargs)\n"
            "    with self._connection:\n"
            "        self._connection.execute(\"INSERT OR REPLACE INTO candidates VALUES ('relative/x', 5, 1, 1, 1)\")\n"
            "StateStore.sync_candidates = sync\n"
        )

        result = self.run_script(
            "fresh-check.sh", WATCH_PATHS=str(self.data), PYTHONPATH=f"{hook}{os.pathsep}{REPO / 'src'}"
        )

        self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
        self.assertIn("would delete: 0 files,", result.stdout)
        self.assertIn("in 0 top-level folders", result.stdout)
        self.assertIn("eligible in the state database: 1 rows, 5 bytes (0.00 GB)", result.stdout)
        self.assertNotIn("byte total withheld", result.stdout)
        self.assertIn("1  withheld from the preview", result.stdout)
        self.assertNotIn("relative/x", result.stdout)

    def test_fresh_check_withholds_a_text_size_and_keeps_the_healthy_rows(self) -> None:
        hook = self.tmp / "hook"
        hook.mkdir()
        healthy = self.data / "healthy.mkv"
        (hook / "sitecustomize.py").write_text(
            "from salvagarr.state import StateStore\n"
            "_sync = StateStore.sync_candidates\n"
            "def sync(self, *args, **kwargs):\n"
            "    _sync(self, *args, **kwargs)\n"
            "    with self._connection:\n"
            "        self._connection.execute(\"INSERT OR REPLACE INTO candidates VALUES (?, 'size-secret', 1, 1, 1)\",\n"
            f"                                 ({str(self.data / 'text.mkv')!r},))\n"
            "        self._connection.execute(\"INSERT OR REPLACE INTO candidates VALUES (?, 7, 1, 1, 1)\",\n"
            f"                                 ({str(healthy)!r},))\n"
            "        self._connection.execute(\"INSERT OR REPLACE INTO candidates VALUES (?, 2, 'when', 1, 1)\",\n"
            f"                                 ({str(self.data / 'textmtime.mkv')!r},))\n"
            "        self._connection.execute(\"INSERT OR REPLACE INTO candidates VALUES (?, 2, 1, CAST(X'FF31' AS TEXT), 1)\",\n"
            f"                                 ({str(self.data / 'badutf8.mkv')!r},))\n"
            "StateStore.sync_candidates = sync\n"
        )

        result = self.run_script(
            "fresh-check.sh", WATCH_PATHS=str(self.data), PYTHONPATH=f"{hook}{os.pathsep}{REPO / 'src'}"
        )

        self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
        self.assertIn("would delete: 1 files,", result.stdout)
        self.assertIn("in 1 top-level folders", result.stdout)
        self.assertIn("eligible in the state database: 4 rows, byte total withheld", result.stdout)
        self.assertIn("3  withheld from the preview", result.stdout)
        self.assertNotIn("size-secret", result.stdout + result.stderr)
        conn = sqlite3.connect(self.state)
        rows = conn.execute("SELECT path, status FROM actions").fetchall()
        conn.close()
        self.assertEqual(rows, [(str(healthy), "would_delete")])

    def test_fresh_check_withholds_an_infinite_first_seen(self) -> None:
        target = self.data / "old.mkv"
        target.write_bytes(b"x")
        os.utime(target, (1, 1))
        StateStore(self.state)._connection.close()
        # Damaged before this scan; the candidate sync keeps first_seen.
        self.seed_candidate(target, size=1, mtime=1, first_seen=float("-inf"))

        result = self.run_script("fresh-check.sh", WATCH_PATHS=str(self.data))

        self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
        self.assertIn("would delete: 0 files", result.stdout)
        self.assertIn("1  withheld from the preview", result.stdout)
        conn = sqlite3.connect(self.state)
        self.assertEqual(conn.execute("SELECT COUNT(*) FROM actions").fetchone()[0], 0)
        conn.close()

    def test_fresh_check_refuses_inferred_roots(self) -> None:
        result = self.run_script("fresh-check.sh")

        self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
        self.assertIn("set WATCH_PATHS", result.stderr)
        self.assertFalse(self.state.exists())

    def test_fresh_check_refuses_when_dry_run_cannot_be_read(self) -> None:
        result = self.run_script("fresh-check.sh", FAKE_GUARD_FAIL="1")

        self.assertNotEqual(result.returncode, 0)
        self.assertIn("the dry-run check did not pass", result.stdout)
        self.assertNotIn("running a fresh scan", result.stdout)

    def test_fresh_check_with_another_invalid_setting(self) -> None:
        result = self.run_script("fresh-check.sh", DRY_RUN="true", MIN_FILE_AGE_SECONDS="abc")
        self.assertEqual(result.returncode, 3, result.stdout + result.stderr)
        self.assertIn("run it yourself", result.stdout)

        result = self.run_script("fresh-check.sh", DRY_RUN="maybe", MIN_FILE_AGE_SECONDS="abc")
        self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
        self.assertIn("REFUSING TO RUN", result.stdout)
        self.assertNotIn("running a fresh scan", result.stdout)

    def test_fresh_check_refuses_an_empty_or_malformed_dry_run(self) -> None:
        for value in ("", "\n", " maybe ", "http://u:dry-secret@host"):
            with self.subTest(value=value):
                result = self.run_script("fresh-check.sh", DRY_RUN=value)

                self.assertNotEqual(result.returncode, 0)
                self.assertIn("REFUSING TO RUN", result.stdout)
                self.assertNotIn("running a fresh scan", result.stdout)
                self.assertNotIn("dry-secret", result.stdout + result.stderr)

    def test_fresh_check_refuses_live_mode(self) -> None:
        result = self.run_script("fresh-check.sh", DRY_RUN="false")

        self.assertNotEqual(result.returncode, 0)
        self.assertIn("REFUSING TO RUN", result.stdout)
        self.assertNotIn("running a fresh scan", result.stdout)


if __name__ == "__main__":
    unittest.main()
