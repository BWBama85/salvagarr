"""The health verdict (#119), judged from the files the cleaner writes and an injected clock."""

from __future__ import annotations

import json
import random
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from unraid_cache_cleaner.health import describe  # noqa: E402
from unraid_cache_cleaner.models import ActionRecord  # noqa: E402
from unraid_cache_cleaner.state import _FAILED_ARCHIVES, ExtractionLedgerReader, StateStore  # noqa: E402
from unraid_cache_cleaner.web import (  # noqa: E402
    DuplicateReportViewer,
    OperationsViewer,
    file_report_provider,
)
from unraid_cache_cleaner.web.operations import RunReportReader  # noqa: E402

NOW = 1_800_000_000.0  # 2027-01-15T08:00:00Z
POLL = 300
DAY = 86400


class HealthVerdictTests(unittest.TestCase):
    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.dir = Path(tmp.name)
        self.last_run = self.dir / "last-run.json"
        self.plex = self.dir / "plex-duplicates.json"
        self.db = self.dir / "state.sqlite3"

    def ran(self, finished_at: float, **changes: object) -> None:
        report = {
            "started_at": finished_at - 5, "finished_at": finished_at, "dry_run": True,
            "watch_roots": [str(self.dir)], "torrent_count": 1, "protected_dir_count": 0, "tracked_file_count": 1,
            "scanned_file_count": 1, "orphan_candidate_count": 0, "eligible_count": 0, "actions": [],
            "warnings": [], "errors": [],
        }
        self.last_run.write_text(json.dumps(dict(report, **changes)))

    def reported(self, generated_at: object, **changes: object) -> None:
        self.plex.write_text(json.dumps(dict({"generated_at": generated_at, "errors": [], "groups": []}, **changes)))

    def operations(self, **settings: object) -> OperationsViewer:
        ledger = ExtractionLedgerReader(self.db)
        return OperationsViewer(
            report=RunReportReader(self.last_run), extraction_ledger=ledger, failed_extractions=ledger.failed_count,
            poll_interval_seconds=POLL, clock=lambda: NOW, **settings,
        )

    def store(self) -> StateStore:
        store = StateStore(self.db)
        self.addCleanup(store._connection.close)
        return store

    def verdict(self, **settings: object) -> dict:
        viewer = DuplicateReportViewer(file_report_provider(self.plex))
        verdict = self.operations(**settings).health(viewer.report_api())
        # Every verdict must be standard JSON that names no file at all, whatever its state.
        text = json.dumps(verdict, allow_nan=False)
        self.assertNotIn("/", text)
        return verdict

    def assert_unhealthy(self, reasons: list, line: str) -> None:
        verdict = self.verdict()
        self.assertEqual((verdict["status"], verdict["cleanup"]["status"]), ("degraded", "degraded"))
        self.assertEqual(verdict["cleanup"]["reasons"], reasons)
        self.assertEqual(describe(verdict), "unhealthy: " + line)

    def test_a_fresh_install_is_unknown_and_nothing_is_created(self) -> None:
        verdict = self.verdict(extract_enabled=True)
        self.assertEqual(
            (verdict["status"], verdict["cleanup"]["status"], verdict["report"]["status"]), ("unknown",) * 3
        )
        self.assertEqual(verdict["extraction"], {"enabled": True, "failed_count": None})
        self.assertEqual(describe(verdict), "unknown: no cleanup cycle recorded yet")
        self.assertEqual(list(self.dir.iterdir()), [])

    def test_a_cycle_is_ok_for_three_poll_intervals_and_stale_after(self) -> None:
        self.ran(NOW - 3 * POLL)
        verdict = self.verdict()
        self.assertEqual((verdict["status"], verdict["cleanup"]["stale"]), ("ok", False))
        self.assertEqual(verdict["cleanup"]["last_finished_at"], NOW - 3 * POLL)
        self.assertEqual(describe(verdict), "healthy: last cleanup cycle finished 2027-01-15T07:45:00Z")
        self.ran(NOW - 3 * POLL - 1)
        self.assertTrue(self.verdict()["cleanup"]["stale"])
        self.assert_unhealthy(
            ["stale"],
            "last cleanup cycle finished 2027-01-15T07:44:59Z, older than 3x POLL_INTERVAL_SECONDS",
        )

    def test_recorded_errors_degrade_and_are_counted_but_not_quoted(self) -> None:
        self.ran(NOW - 10, errors=["retention stopped at Some.Release", f"cannot read {self.dir}"])
        self.assertEqual(self.verdict()["cleanup"]["error_count"], 2)
        self.assertNotIn("Some.Release", json.dumps(self.verdict()))
        self.assert_unhealthy(
            ["errors"], "last cleanup cycle finished 2027-01-15T07:59:50Z, with 2 error(s) in its report"
        )

    def test_a_cycle_can_be_both_stale_and_in_error(self) -> None:
        self.ran(NOW - DAY, errors=["x"])
        self.assert_unhealthy(
            ["stale", "errors"],
            "last cleanup cycle finished 2027-01-14T08:00:00Z, older than 3x POLL_INTERVAL_SECONDS, "
            "with 1 error(s) in its report",
        )

    def test_a_cycle_from_the_future_is_clock_skew_beyond_a_minute(self) -> None:
        self.ran(NOW + 60)
        self.assertEqual(self.verdict()["status"], "ok")
        self.ran(NOW + 61)
        self.assert_unhealthy(
            ["clock-skew"], "last cleanup cycle finished 2027-01-15T08:01:01Z, in the future (clock-skew)"
        )

    def test_a_year_no_calendar_can_print_is_still_one_line(self) -> None:
        self.ran(67767976233532800)  # gmtime accepts it, strftime does not
        self.assert_unhealthy(
            ["clock-skew"], "last cleanup cycle finished 67767976233532800, in the future (clock-skew)"
        )

    def test_a_file_that_is_not_a_run_report_degrades(self) -> None:
        self.ran(NOW)
        whole = self.last_run.read_text()
        for bad in (whole[:-20], "not json", "", "{}", "[]", json.dumps({"finished_at": NOW, "errors": []})):
            with self.subTest(report=bad[-30:]):
                self.last_run.write_text(bad)
                self.assert_unhealthy(["malformed"], "the last-run report is not one the service writes")

    def test_a_last_run_that_cannot_be_read_degrades(self) -> None:
        self.last_run.mkdir()  # there, but not a file this process can read
        self.assert_unhealthy(["unreadable"], "the last-run report exists but this process cannot read it")

    def test_errors_in_the_plex_report_degrade(self) -> None:
        self.ran(NOW)
        self.reported(NOW, errors=[f"{self.dir} is gone", "y"])
        verdict = self.verdict()
        self.assertEqual((verdict["status"], verdict["cleanup"]["status"]), ("degraded", "ok"))
        self.assertEqual((verdict["report"]["reasons"], verdict["report"]["error_count"]), (["errors"], 2))
        self.assertEqual(describe(verdict), "unhealthy: the Plex duplicate report holds 2 error(s)")

    def test_warnings_in_the_plex_report_are_no_fault(self) -> None:
        self.reported(NOW, warnings=["Sonarr association skipped: refused"])
        self.assertEqual((self.verdict()["status"], self.verdict()["report"]["reasons"]), ("ok", []))

    def test_an_old_plex_report_is_stale_after_seven_days_but_ok(self) -> None:
        self.ran(NOW)
        self.reported(NOW - 7 * DAY)
        self.assertFalse(self.verdict()["report"]["stale"])
        self.reported(NOW - 7 * DAY - 1)
        verdict = self.verdict()
        self.assertEqual((verdict["status"], verdict["report"]["status"]), ("ok", "ok"))
        self.assertTrue(verdict["report"]["stale"])
        self.assertEqual(
            describe(verdict),
            "healthy: last cleanup cycle finished 2027-01-15T08:00:00Z; "
            "Plex duplicate report generated 2027-01-08T07:59:59Z, more than 7 days ago",
        )

    def test_a_plex_report_alone_is_ok_and_the_line_names_the_missing_cycle(self) -> None:
        self.reported(NOW)
        verdict = self.verdict()
        self.assertEqual((verdict["status"], verdict["cleanup"]["status"]), ("ok", "unknown"))
        self.assertEqual(
            describe(verdict),
            "healthy: no cleanup cycle recorded yet; Plex duplicate report generated 2027-01-15T08:00:00Z",
        )

    def test_a_plex_report_without_a_usable_date_is_unknown(self) -> None:
        for value in ("NaN", "1e18", "1e400", "1" + "0" * 400, "true", '"soon"', "null"):
            with self.subTest(generated_at=value[:10]):
                self.plex.write_text(f'{{"generated_at": {value}, "errors": "text"}}')
                block = self.verdict()["report"]
                self.assertEqual((block["status"], block["generated_at"], block["stale"]), ("unknown", None, False))
        with self.assertLogs("unraid_cache_cleaner.web.viewer", "WARNING"):  # the provider's own lines
            for body in (b"{}", b"[]", b'{"generated_at": 1', b"\xe9"):
                with self.subTest(report=body):
                    self.plex.write_bytes(body)
                    self.assertEqual(self.verdict()["report"]["status"], "unknown")

    def test_failed_extractions_are_counted_and_never_degrade(self) -> None:
        store = self.store()
        self.ran(NOW)
        line = "healthy: last cleanup cycle finished 2027-01-15T08:00:00Z"
        none_failed = self.verdict(extract_enabled=True)
        self.assertEqual(none_failed["extraction"], {"enabled": True, "failed_count": 0})
        self.assertEqual(describe(none_failed), line)
        store.record_actions(
            [ActionRecord(Path(f"/d/{name}.rar"), "extract", "failed", 0, "bad volume") for name in "ab"], NOW
        )
        verdict = self.verdict(extract_enabled=True)
        self.assertEqual((verdict["status"], verdict["extraction"]["failed_count"]), ("ok", 2))
        self.assertEqual(describe(verdict), line + "; 2 failed extraction(s)")

    def test_the_failed_count_is_the_extraction_pages_for_any_history(self) -> None:
        connection = self.store()._connection
        operations = self.operations(extract_enabled=True)
        rng = random.Random(165)
        seen = set()
        for _ in range(120):
            with connection:
                connection.execute("DELETE FROM actions")
                connection.execute("DELETE FROM extractions")
                connection.executemany(
                    "INSERT INTO actions (path, action, status, size, message, occurred_at) VALUES (?, ?, ?, 0, '', ?)",
                    [
                        (
                            f"/d/{rng.randrange(5)}.rar", rng.choice(("extract",) * 5 + ("delete",)),
                            rng.choice(("failed", "failed", "would_extract", "skipped_present", "deferred_incomplete")),
                            rng.randrange(6),  # few enough times that several rows share one
                        )
                        for _ in range(rng.randrange(20))
                    ],
                )
                connection.executemany(
                    "INSERT INTO extractions (archive_path, status, claimed_at) VALUES (?, ?, 1)",
                    [(f"/d/{n}.rar", rng.choice(("claimed", "extracted"))) for n in range(5) if rng.random() < 0.25],
                )
            page = operations.extraction_api()["counts"]["failed"]
            self.assertEqual(operations.health({})["extraction"]["failed_count"], page)
            seen.add(page)
        self.assertGreater(len(seen), 2, "the histories were all alike")

    def test_the_failed_count_does_not_read_the_whole_history(self) -> None:
        plan = [row[3] for row in self.store()._connection.execute("EXPLAIN QUERY PLAN " + _FAILED_ARCHIVES)]
        self.assertTrue(any("ix_actions_failed_extract" in step for step in plan), plan)

    def test_the_database_is_opened_for_the_failed_count_alone(self) -> None:
        opened = []

        def source(name: str):
            return lambda: opened.append(name)

        self.ran(NOW)
        for enabled in (False, True):
            verdict = OperationsViewer(
                report=RunReportReader(self.last_run), cleanup_state=source("candidates"),
                extraction_ledger=source("ledger"), extraction_has_rows=source("rows"),
                failed_extractions=source("failed"), extract_enabled=enabled, poll_interval_seconds=POLL,
                clock=lambda: NOW,
            ).health({})
            self.assertEqual((verdict["status"], verdict["extraction"]["enabled"]), ("ok", enabled))
            self.assertEqual(opened, ["failed"] if enabled else [])


if __name__ == "__main__":
    unittest.main()
