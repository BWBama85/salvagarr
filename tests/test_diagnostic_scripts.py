"""End-to-end tests for the diagnostic scripts in ``scripts/``.

Each script runs against a fake ``docker`` on PATH: ``docker exec ... python3 -``
runs the embedded Python with this checkout's package, so the scripts' own code
is exercised against a temporary state database and directory tree.
"""

from __future__ import annotations

import contextlib
import re
import os
import shutil
import signal
import sqlite3
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from unraid_cache_cleaner.models import ActionRecord
from unraid_cache_cleaner.state import StateStore

REPO = Path(__file__).resolve().parents[1]
SCRIPTS = REPO / "scripts"

FAKE_DOCKER = """#!{python}
import os, subprocess, sys
args = sys.argv[1:]
if args.pop(0) != "exec":
    sys.exit("fake docker: only exec is supported")
env = dict(os.environ)
while args and args[0].startswith("-"):
    flag = args.pop(0)
    if flag == "-e":
        key, _, value = args.pop(0).partition("=")
        env[key] = value
args.pop(0)  # container name or ID
if args[0] != "python3":
    sys.exit("fake docker: only python3 is supported")
script = sys.stdin.read()
if "-I" in args:
    # Isolated mode, as far as these tests allow: the package and the test hooks
    # still come from PYTHONPATH, but the working directory is never searched.
    args.remove("-I")
    script = "import sys as _s; _s.path[:] = [p for p in _s.path if p not in ('', '.')]; del _s\\n" + script
args[0] = sys.executable
sys.exit(subprocess.run(args, env=env, input=script, text=True).returncode)
"""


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

        self.env = {
            "PATH": f"{bindir}{os.pathsep}{os.environ.get('PATH', '')}",
            "PYTHONPATH": str(REPO / "src"),
            "HOME": str(self.tmp),
            "TMPDIR": str(self.tmp),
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

    def seed_candidate(self, path: Path, *, size: int, mtime: float, first_seen: float) -> None:
        conn = sqlite3.connect(self.state)
        with conn:
            conn.execute(
                "INSERT INTO candidates (path, size, mtime, first_seen, last_seen) VALUES (?, ?, ?, ?, ?)",
                (str(path), size, mtime, first_seen, first_seen),
            )
        conn.close()

    # -- why-not-eligible.sh --------------------------------------------------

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

    def test_why_not_eligible_treats_a_parent_replaced_by_a_file_as_gone(self) -> None:
        now = time.time()
        StateStore(self.state)._connection.close()
        (self.data / "release").write_text("now a file")
        self.seed_candidate(self.data / "release" / "movie.mkv", size=1, mtime=now, first_seen=now)

        result = self.run_script("why-not-eligible.sh")

        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn("file no longer exists", result.stdout)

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

    def test_why_not_eligible_shows_a_newline_path_escaped_on_one_line(self) -> None:
        now = time.time()
        StateStore(self.state)._connection.close()
        odd = self.data / "two\nlines.mkv"
        self.seed_candidate(odd, size=1, mtime=now, first_seen=now)

        result = self.run_script("why-not-eligible.sh")

        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        verdict = next(line for line in result.stdout.splitlines() if line.startswith("[blocked]"))
        self.assertTrue(verdict.endswith(repr(str(odd))), verdict)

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


if __name__ == "__main__":
    unittest.main()
