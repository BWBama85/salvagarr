"""CLI dispatch tests for the plex-duplicates subcommand."""

from __future__ import annotations

import calendar
import contextlib
import errno
import io
import json
import logging
import os
import subprocess
import sys
import tempfile
import time
import tomllib
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
sys.path.insert(0, str(Path(__file__).resolve().parent))  # for a run by module name

from _failing_lookup import failing_lookup
from salvagarr import cli
from salvagarr.arr import ArrClientError
from salvagarr.models import ActionRecord, PlexSection
from salvagarr.plex import PlexClientError
from salvagarr.state import StateStore
from salvagarr.web_actions import StagingSweepReport

GiB = 1024 ** 3

_MOVIE = {
    "ratingKey": "100",
    "type": "movie",
    "title": "Big Movie",
    "year": 2020,
    "Media": [
        {"id": 1, "videoResolution": "4k", "bitrate": 20000,
         "Part": [{"id": 11, "file": "/movies/big.4k.mkv", "size": 20 * GiB}]},
        {"id": 2, "videoResolution": "1080", "bitrate": 9000,
         "Part": [{"id": 12, "file": "/movies/big.1080.mkv", "size": 8 * GiB}]},
    ],
}


class FakePlexClient:
    def __init__(self, *, sections=None, duplicates=None, error=None) -> None:
        self._sections = sections or [PlexSection(key="1", type="movie", title="Movies")]
        self._duplicates = duplicates or {("1", 1): [_MOVIE]}
        self._error = error

    def fetch_sections(self):
        if self._error is not None:
            raise self._error
        return list(self._sections)

    def fetch_duplicates(self, section_id, item_type, *, page_size=200):
        return list(self._duplicates.get((section_id, item_type), []))


@contextlib.contextmanager
def _env(tmp: Path):
    overrides = {
        "PLEX_URL": "http://plex:32400",
        "PLEX_TOKEN": "TOKEN",
        "PLEX_SECTIONS": "",
        "STATE_DB_PATH": str(tmp / "state.sqlite3"),
        "REPORT_PATH": str(tmp / "last-run.json"),
        "PLEX_DUPLICATE_REPORT_PATH": str(tmp / "plex-duplicates.json"),
    }
    with mock.patch.dict(os.environ, overrides, clear=False):
        yield


def _run(argv, fake):
    """Run cli.main(argv) with PlexClient/Qbittorrent/StateStore patched."""

    out = io.StringIO()
    with mock.patch.object(cli, "PlexClient", return_value=fake), \
            mock.patch.object(cli, "QbittorrentClient") as qbt, \
            mock.patch.object(cli, "StateStore") as store, \
            contextlib.redirect_stdout(out):
        code = cli.main(argv)
    return code, out.getvalue(), qbt, store


class PlexDuplicatesCliTests(unittest.TestCase):
    def test_success_writes_report_and_prints_table(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir, _env(Path(tmpdir)):
            tmp = Path(tmpdir)
            code, stdout, qbt, store = _run(["plex-duplicates"], FakePlexClient())

            self.assertEqual(code, 0)
            self.assertIn("Reclaimable (safe)", stdout)
            payload = json.loads((tmp / "plex-duplicates.json").read_text())
            self.assertEqual(payload["totals"]["reclaimable_bytes"], 8 * GiB)
            # a Plex report must not touch the qBittorrent client or state DB
            qbt.assert_not_called()
            store.assert_not_called()

    def test_json_only_suppresses_table(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir, _env(Path(tmpdir)):
            tmp = Path(tmpdir)
            code, stdout, _, _ = _run(["plex-duplicates", "--json-only"], FakePlexClient())

            self.assertEqual(code, 0)
            self.assertEqual(stdout, "")
            self.assertTrue((tmp / "plex-duplicates.json").exists())

    def test_plex_client_error_returns_2(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir, _env(Path(tmpdir)):
            fake = FakePlexClient(error=PlexClientError("boom", status_code=401))
            code, _, _, _ = _run(["plex-duplicates"], fake)
            self.assertEqual(code, 2)

    def test_generic_runtime_error_returns_3(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir, _env(Path(tmpdir)):
            fake = FakePlexClient(error=RuntimeError("unexpected"))
            code, _, _, _ = _run(["plex-duplicates"], fake)
            self.assertEqual(code, 3)

    def test_generate_and_publish_skips_write_when_generate_fails(self) -> None:
        # Failure-retention (#77): the report is written only AFTER a successful generate,
        # so a generate failure never reaches write_report — the prior report survives.
        reporter = mock.Mock()
        reporter.generate.side_effect = RuntimeError("plex down")
        with self.assertRaises(RuntimeError):
            cli._generate_and_publish(reporter)
        reporter.write_report.assert_not_called()

    def test_plex_duplicates_skips_when_regeneration_lock_busy(self) -> None:
        # Cross-process single-flight (#77): a manual run whose regeneration lock is held
        # (by a concurrent web rescan or another CLI run) skips with exit 0 and writes no
        # report, rather than fanning out to Plex a second time.
        from salvagarr.web_rescan import (
            report_generation_lock,
            report_generation_lock_path,
        )

        with tempfile.TemporaryDirectory() as tmpdir, _env(Path(tmpdir)):
            tmp = Path(tmpdir)
            lock = report_generation_lock_path(tmp / "plex-duplicates.json")
            with report_generation_lock(lock) as acquired:
                self.assertTrue(acquired)  # the "other process" holds the lock
                code, _, _, _ = _run(["plex-duplicates"], FakePlexClient())
            self.assertEqual(code, 0)
            self.assertFalse((tmp / "plex-duplicates.json").exists())  # nothing written


class _FakeArr:
    def __init__(self, index, *, raises=None) -> None:
        self._index = index
        self._raises = raises

    def fetch_tracked_index(self):
        if self._raises is not None:
            raise self._raises
        return type(self._index)(self._index)


class ArrCliTests(unittest.TestCase):
    def test_radarr_configured_enables_association(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir, _env(Path(tmpdir)):
            tmp = Path(tmpdir)
            arr_env = {"RADARR_URL": "http://radarr:7878", "RADARR_API_KEY": "rkey"}
            out = io.StringIO()
            with mock.patch.dict(os.environ, arr_env, clear=False), \
                    mock.patch.object(cli, "PlexClient", return_value=FakePlexClient()), \
                    mock.patch.object(cli, "RadarrClient", return_value=_FakeArr({"1": {"x"}})) as radarr, \
                    mock.patch.object(cli, "QbittorrentClient"), \
                    mock.patch.object(cli, "StateStore"), \
                    contextlib.redirect_stdout(out):
                code = cli.main(["plex-duplicates", "--json-only"])

            self.assertEqual(code, 0)
            # client built from config (url, key, and the per-service knobs)
            radarr.assert_called_once()
            payload = json.loads((tmp / "plex-duplicates.json").read_text())
            self.assertTrue(payload["arr_enabled"])

    def test_arr_outage_degrades_gracefully(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir, _env(Path(tmpdir)):
            tmp = Path(tmpdir)
            arr_env = {"SONARR_URL": "http://sonarr:8989", "SONARR_API_KEY": "skey"}
            fake = _FakeArr(set(), raises=ArrClientError("down", status_code=500))
            with mock.patch.dict(os.environ, arr_env, clear=False), \
                    mock.patch.object(cli, "PlexClient", return_value=FakePlexClient()), \
                    mock.patch.object(cli, "SonarrClient", return_value=fake), \
                    mock.patch.object(cli, "QbittorrentClient"), \
                    mock.patch.object(cli, "StateStore"), \
                    contextlib.redirect_stdout(io.StringIO()):
                code = cli.main(["plex-duplicates", "--json-only"])

            # a *arr outage never fails the read-only report
            self.assertEqual(code, 0)
            payload = json.loads((tmp / "plex-duplicates.json").read_text())
            self.assertTrue(payload["arr_enabled"])
            self.assertTrue(any("Sonarr association skipped" in w for w in payload["warnings"]))


@contextlib.contextmanager
def _extract_env(tmp: Path, **overrides):
    env = {
        "WATCH_PATHS": str(tmp / "data"),
        "STATE_DB_PATH": str(tmp / "state.sqlite3"),
        "REPORT_PATH": str(tmp / "last-run.json"),
        "PLEX_DUPLICATE_REPORT_PATH": str(tmp / "plex-duplicates.json"),
    }
    env.update(overrides)
    (tmp / "data").mkdir(exist_ok=True)
    with mock.patch.dict(os.environ, env, clear=True):
        yield


class ExtractCliTests(unittest.TestCase):
    def test_disabled_is_noop_and_touches_nothing(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir, _extract_env(Path(tmpdir)):
            with mock.patch.object(cli, "Extractor") as extractor, \
                    mock.patch.object(cli, "QbittorrentClient") as qbt, \
                    mock.patch.object(cli, "StateStore") as store:
                code = cli.main(["extract"])

            self.assertEqual(code, 0)
            extractor.assert_not_called()
            qbt.assert_not_called()
            store.assert_not_called()

    def test_enabled_runs_and_shares_ledger_not_qbittorrent(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir, \
                _extract_env(Path(tmpdir), EXTRACT_ENABLED="true", DRY_RUN="false"):
            fake = mock.Mock()
            fake.extract_all.return_value = []
            with mock.patch.object(cli, "Extractor", return_value=fake) as extractor, \
                    mock.patch.object(cli, "QbittorrentClient") as qbt, \
                    mock.patch.object(cli, "StateStore") as store:
                code = cli.main(["extract"])

            self.assertEqual(code, 0)
            extractor.assert_called_once()
            _, kwargs = fake.extract_all.call_args
            self.assertFalse(kwargs["dry_run"])
            # the extract command must not build the qBittorrent client, but it
            # shares the SQLite ledger (claim-before-extract, cross-run idempotency)
            qbt.assert_not_called()
            store.assert_called_once()

    def test_honors_dry_run(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir, \
                _extract_env(Path(tmpdir), EXTRACT_ENABLED="true", DRY_RUN="true"):
            fake = mock.Mock()
            fake.extract_all.return_value = []
            with mock.patch.object(cli, "Extractor", return_value=fake), \
                    mock.patch.object(cli, "QbittorrentClient"), \
                    mock.patch.object(cli, "StateStore"):
                code = cli.main(["extract"])

            self.assertEqual(code, 0)
            _, kwargs = fake.extract_all.call_args
            self.assertTrue(kwargs["dry_run"])

    def test_missing_watch_paths_returns_3(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir, \
                _extract_env(Path(tmpdir), EXTRACT_ENABLED="true", WATCH_PATHS=""):
            with mock.patch.object(cli, "Extractor") as extractor, \
                    mock.patch.object(cli, "QbittorrentClient"), \
                    mock.patch.object(cli, "StateStore"):
                code = cli.main(["extract"])

            self.assertEqual(code, 3)
            extractor.assert_not_called()

    def test_a_watch_root_that_cannot_be_looked_up_ends_the_run_before_any_extraction(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            failing = Path(tmpdir) / "failing"
            failing.mkdir()
            roots = f"{Path(tmpdir) / 'data'},{failing}"
            with _extract_env(Path(tmpdir), EXTRACT_ENABLED="true", WATCH_PATHS=roots), failing_lookup(failing), \
                    mock.patch.object(cli, "Extractor") as extractor, \
                    mock.patch.object(cli, "StateStore"):
                with self.assertRaises(OSError) as raised:
                    cli.main(["extract"])

            self.assertEqual(raised.exception.errno, errno.EIO)
            extractor.assert_not_called()


class HealthcheckCliTests(unittest.TestCase):
    """#165: one line and an exit status, from the files alone."""

    SRC = str(Path(__file__).resolve().parents[1] / "src")

    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.dir = Path(tmp.name)
        # The command sets the root logger to CRITICAL, which must not outlive the test.
        root = logging.getLogger()
        handlers, level = list(root.handlers), root.level
        self.addCleanup(lambda: (root.handlers.__setitem__(slice(None), handlers), root.setLevel(level)))

    def _ran(self, finished_at: float, **changes) -> str:
        report = {
            "started_at": finished_at - 5, "finished_at": finished_at, "dry_run": True, "watch_roots": ["/data"],
            "torrent_count": 1, "protected_dir_count": 0, "tracked_file_count": 1, "scanned_file_count": 1,
            "orphan_candidate_count": 0, "eligible_count": 0, "actions": [], "warnings": [], "errors": [],
        }
        text = json.dumps(dict(report, **changes))
        (self.dir / "last-run.json").write_text(text)
        return text

    def _check(self, **env):
        """``(exit status, printed text)`` of the subcommand, run in this process."""

        out = io.StringIO()
        with _env(self.dir), mock.patch.dict(os.environ, env), contextlib.redirect_stdout(out), \
                mock.patch.object(cli, "QbittorrentClient") as qbt, mock.patch.object(cli, "PlexClient") as plex, \
                mock.patch.object(cli, "StateStore") as store:
            code = cli.main(["healthcheck"])
        for service in (qbt, plex, store):
            service.assert_not_called()
        return code, out.getvalue()

    def test_a_fresh_install_is_unknown_and_exits_0(self) -> None:
        self.assertEqual(self._check(), (0, "unknown: no cleanup cycle recorded yet\n"))
        self.assertEqual(list(self.dir.iterdir()), [], "a health check must not create the state database")

    def test_a_recent_cycle_is_healthy_and_exits_0(self) -> None:
        self._ran(time.time() - 5)
        code, text = self._check()
        self.assertEqual(code, 0)
        self.assertTrue(text.startswith("healthy: last cleanup cycle finished "), text)

    def test_the_configured_poll_interval_decides_what_is_stale(self) -> None:
        self._ran(calendar.timegm((2026, 7, 30, 2, 11, 4)))
        line = (
            "unhealthy: last cleanup cycle finished 2026-07-30T02:11:04Z, "
            "older than 3x POLL_INTERVAL_SECONDS\n"
        )
        self.assertEqual(self._check(), (1, line))
        self.assertEqual(self._check(POLL_INTERVAL_SECONDS=str(10**10))[0], 0)

    def test_every_fault_exits_1(self) -> None:
        whole = self._ran(time.time())
        self._ran(time.time(), errors=["boom"])
        self.assertEqual(self._check()[0], 1)
        self._ran(time.time() + 3600)
        code, text = self._check()
        self.assertEqual((code, "clock-skew" in text), (1, True))
        for bad in (whole[:-20], "not json", "{}"):
            (self.dir / "last-run.json").write_text(bad)
            self.assertEqual(self._check()[0], 1, bad[-20:])

    def test_it_reads_the_plex_report_and_the_failed_extractions(self) -> None:
        plex = self.dir / "plex-duplicates.json"
        plex.write_text(json.dumps({"generated_at": time.time(), "errors": ["x"]}))
        self.assertEqual(self._check(), (1, "unhealthy: the Plex duplicate report holds 1 error(s)\n"))
        plex.write_text(json.dumps({"generated_at": time.time(), "errors": []}))
        store = StateStore(self.dir / "state.sqlite3")
        self.addCleanup(store._connection.close)
        store.record_actions([ActionRecord(Path("/d/a.rar"), "extract", "failed", 0, "x")], time.time())
        code, text = self._check(EXTRACT_ENABLED="true")
        self.assertEqual((code, text.split("; ")[0]), (0, "healthy: no cleanup cycle recorded yet"))
        self.assertTrue(text.endswith("; 1 failed extraction(s)\n"), text)

    def test_the_process_prints_one_line_whatever_it_finds(self) -> None:
        # The report provider logs a bad Plex report; that log line must not join the verdict's.
        (self.dir / "plex-duplicates.json").write_text("{torn")
        for name, body, code in (("nothing", None, 0), ("truncated", "{torn", 1), ("not a report", "{}", 1)):
            with self.subTest(last_run=name):
                if body is not None:
                    (self.dir / "last-run.json").write_text(body)
                with _env(self.dir), mock.patch.dict(os.environ, {"PYTHONPATH": self.SRC, "LOG_LEVEL": "DEBUG"}):
                    done = subprocess.run(
                        [sys.executable, "-m", "salvagarr", "healthcheck"],
                        capture_output=True, text=True, timeout=60,
                    )
                self.assertEqual((done.returncode, done.stderr), (code, ""))
                self.assertEqual(len(done.stdout.splitlines()), 1, done.stdout)


class ConsoleScriptTests(unittest.TestCase):
    def test_the_old_command_name_runs_the_same_program(self) -> None:
        pyproject = Path(__file__).resolve().parents[1] / "pyproject.toml"
        project = tomllib.loads(pyproject.read_text(encoding="utf-8"))["project"]
        self.assertEqual(project["name"], "salvagarr")
        self.assertEqual(
            project["scripts"], {"salvagarr": "salvagarr.cli:main", "unraid-cache-cleaner": "salvagarr.cli:main"}
        )


class HelpTests(unittest.TestCase):
    def test_help_names_salvagarr_and_what_it_does(self) -> None:
        # From Python 3.14 on argparse colours its help, into a pipe as well where FORCE_COLOR is set.
        with mock.patch.dict(os.environ, PYTHON_COLORS="0"), \
                contextlib.redirect_stdout(io.StringIO()) as out, self.assertRaises(SystemExit):
            cli.main(["--help"])
        text = " ".join(out.getvalue().split())
        self.assertTrue(text.startswith("usage: salvagarr "), text)
        about = text.partition(" positional arguments:")[0]
        for feature in ("qBittorrent", "seeding rule", "RAR", "Plex duplicates"):
            self.assertIn(feature, about)
        self.assertNotIn("Unraid cache", about)

    def test_both_help_texts_say_what_the_web_command_serves(self) -> None:
        for args in (["--help"], ["web", "--help"]):
            with self.subTest(args):
                with contextlib.redirect_stdout(io.StringIO()) as out, self.assertRaises(SystemExit):
                    cli.main(args)
                self.assertIn("Serve the web UI: a dashboard,", " ".join(out.getvalue().split()))


class LoggingTests(unittest.TestCase):
    def test_an_error_is_logged_with_its_reason_when_the_library_cannot_be_read(self) -> None:
        # The disk with the image has failed as well. This runs in a process of its own: the tests have long
        # formatted a traceback in this one, so what that needs is loaded here.
        code = """
import errno, importlib.machinery, logging, os, sys
sys.path.insert(0, sys.argv[1])
from salvagarr import cli

def unreadable(self, path):
    raise OSError(errno.EIO, os.strerror(errno.EIO), path)

cli.configure_logging("INFO")
importlib.machinery.SourceFileLoader.get_data = unreadable
try:
    unreadable(None, "/data/torrents")
except OSError:
    logging.getLogger("cleaner").exception("Scan cycle failed")
"""
        source = str(Path(__file__).resolve().parents[1] / "src")
        done = subprocess.run([sys.executable, "-c", code, source], capture_output=True, text=True, timeout=60)
        self.assertIn("ERROR cleaner: Scan cycle failed\n", done.stderr)
        self.assertIn(f"{os.strerror(errno.EIO)}: '/data/torrents'", done.stderr)


class SafePrintTests(unittest.TestCase):
    class _AsciiStdout(io.StringIO):
        """Stand-in for a non-UTF-8 terminal: rejects non-ASCII on write."""

        encoding = "ascii"

        def write(self, s):  # type: ignore[override]
            s.encode("ascii")  # raises UnicodeEncodeError on non-ASCII
            return super().write(s)

    def test_non_ascii_output_does_not_raise(self) -> None:
        out = self._AsciiStdout()
        with mock.patch("sys.stdout", out):
            cli._safe_print("Amélie duplicate report")  # must not raise
        printed = out.getvalue()
        self.assertIn("Am", printed)
        self.assertIn("?", printed)  # é replaced, not crashed


class ReconcileWebStagingTests(unittest.TestCase):
    """#72: the web-startup staging sweep is gated on an enabled action layer + a
    configured media-path map, and is fail-soft (a sweep error never blocks startup)."""

    class _FakeReclaim:
        def __init__(self, *, report=None, exc=None):
            self.calls = 0
            self._report = report if report is not None else StagingSweepReport()
            self._exc = exc

        def reconcile_staging(self):
            self.calls += 1
            if self._exc is not None:
                raise self._exc
            return self._report

    class _Cfg:
        def __init__(self, *, mapped):
            self.web_media_path_map = (
                ((Path("/plex"), Path("/media")),) if mapped else ()
            )

    def test_runs_when_service_present_and_mapped(self) -> None:
        svc = self._FakeReclaim(report=StagingSweepReport(restored=1))
        cli._reconcile_web_staging(svc, self._Cfg(mapped=True))
        self.assertEqual(svc.calls, 1)

    def test_skips_when_actions_disabled(self) -> None:
        # No reclaim service (actions off) — nothing to sweep, and no crash.
        cli._reconcile_web_staging(None, self._Cfg(mapped=True))

    def test_skips_when_no_path_map(self) -> None:
        svc = self._FakeReclaim()
        cli._reconcile_web_staging(svc, self._Cfg(mapped=False))
        self.assertEqual(svc.calls, 0)  # no roots to sweep → never invoked

    def test_sweep_failure_is_swallowed(self) -> None:
        svc = self._FakeReclaim(exc=OSError("boom"))
        # A sweep failure must be logged and swallowed, never propagate to block the
        # read-only viewer from starting.
        cli._reconcile_web_staging(svc, self._Cfg(mapped=True))
        self.assertEqual(svc.calls, 1)

    def test_build_web_server_binds_before_reconciling(self) -> None:
        # #72 / bot review: the socket must bind before the sweep runs, so the two
        # happen in order build → sweep (never sweep → build).
        order = []
        with mock.patch.object(cli.web, "file_report_provider", return_value=lambda: None), \
                mock.patch.object(cli, "_build_reclaim_service", return_value=mock.Mock()), \
                mock.patch.object(cli, "_build_rescan_service", return_value=None), \
                mock.patch.object(
                    cli.web, "build_server",
                    side_effect=lambda *a, **k: order.append("build") or mock.Mock(),
                ), \
                mock.patch.object(
                    cli, "_reconcile_web_staging",
                    side_effect=lambda *a: order.append("sweep"),
                ):
            cli._build_web_server(mock.Mock())
        self.assertEqual(order, ["build", "sweep"])

    def test_bind_failure_skips_the_sweep(self) -> None:
        # A failed bind (bad address / port in use) must abort startup WITHOUT the
        # staging sweep having mutated the media tree.
        swept = []
        with mock.patch.object(cli.web, "file_report_provider", return_value=lambda: None), \
                mock.patch.object(cli, "_build_reclaim_service", return_value=mock.Mock()), \
                mock.patch.object(cli, "_build_rescan_service", return_value=None), \
                mock.patch.object(
                    cli.web, "build_server", side_effect=OSError("port in use")
                ), \
                mock.patch.object(
                    cli, "_reconcile_web_staging",
                    side_effect=lambda *a: swept.append("swept"),
                ):
            with self.assertRaises(OSError):
                cli._build_web_server(mock.Mock())
        self.assertEqual(swept, [])  # sweep never ran


if __name__ == "__main__":
    unittest.main()
