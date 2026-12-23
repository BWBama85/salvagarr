"""The dashboard (#120): one overview of what the other pages serve, gathered from the same sources."""

from __future__ import annotations

import json
import random
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
sys.path.insert(0, str(Path(__file__).resolve().parent))

from unraid_cache_cleaner.models import ActionRecord, FileRecord  # noqa: E402
from unraid_cache_cleaner.state import (  # noqa: E402
    CleanupStateReader,
    ExtractionLedgerReader,
    WebActionHistoryReader,
)
from unraid_cache_cleaner.web import (  # noqa: E402
    DuplicateReportViewer,
    OperationsViewer,
    default_operations,
    file_report_provider,
)
from unraid_cache_cleaner.web.dashboard import _ledger, dashboard_payload  # noqa: E402
from unraid_cache_cleaner.web.operations import RunReportReader  # noqa: E402

import test_web_actions as wa  # noqa: E402
import test_web_operations as wo  # noqa: E402

NOW, GRACE, MIN_AGE = wo.NOW, wo.GRACE, wo.MIN_AGE
GiB = 1024 ** 3
AUTH = {"X-Action-Token": "tok"}


def _action(path: str, action: str, status: str, size: int = 0) -> ActionRecord:
    return ActionRecord(Path(path), action, status, size)


def _orphans(**files: tuple) -> dict:
    return {
        Path(f"/data/{name}"): FileRecord(Path(f"/data/{name}"), size, NOW - age) for name, (size, age) in files.items()
    }


class _Dashboard(wo._Tmp):
    """The overview over real files and a real state database."""

    def setUp(self) -> None:
        super().setUp()
        self.last_run = self.dir / "last-run.json"
        self.plex = self.dir / "plex-duplicates.json"

    def write_run(self, actions: list = [], **changes: object) -> None:
        self.last_run.write_text(json.dumps({**wo.CleanupTests.REPORT, **changes, "actions": [
            {"path": str(a.path), "action": a.action, "status": a.status, "size": a.size, "message": ""} for a in actions
        ]}))

    def extracted(self, archive: str) -> None:
        """A row in the extraction ledger, and nothing else: what the one-shot ``extract`` command leaves."""

        with self.store()._connection as connection:
            connection.execute(
                "INSERT INTO extractions (archive_path, status, claimed_at) VALUES (?, 'extracted', 1)", (archive,)
            )

    def seed(self) -> None:
        """Every source, with no two figures alike: one eligible orphan, one too young and one in
        grace; a last cycle that extracted one archive and deferred three, and an archive deferred
        long ago that is gone since; reclaimable duplicates; and one action more than the overview can list."""

        store = self.store()
        first = _orphans(ready=(2 * GiB, MIN_AGE), young=(1 * GiB, MIN_AGE - 1))
        store.sync_candidates(first, NOW - GRACE)
        store.sync_candidates({**first, **_orphans(new=(5 * GiB, 9 * MIN_AGE))}, NOW - 1)
        last_cycle = [_action("/data/one.rar", "extract", "extracted")]
        last_cycle += [_action(f"/data/{n}.rar", "extract", "deferred_incomplete") for n in range(3)]
        last_cycle += [_action(f"/data/f{n}.rar", "extract", "failed") for n in range(2)]
        for age, actions in (
            (9000, [_action("/data/gone.rar", "extract", "deferred_incomplete")]),
            (50, [_action("/data/old", "delete", "deleted", 1)]),
            (40, [_action("/m/40", "web-reclaim:filesystem", "deleted", 1)]),
            (30, [_action("/data/empty", "rmdir", "deleted")]),
            (20, [_action("/m/20", "web-reclaim:radarr", "deleted", 1)]),
            (10, last_cycle),
            (5, [_action("/data/torrent", "retention-remove", "refused")]),  # listed by neither history
        ):
            store.record_actions(actions, NOW - age)
        self.extracted("/data/one.rar")
        self.write_run(last_cycle)
        self.plex.write_text(json.dumps({
            "generated_at": NOW - 60, "errors": [], "groups": [], "totals": {"reclaimable_bytes": 8 * GiB},
        }))

    def sources(self, **settings: object) -> dict:
        """The two viewers the server hangs its pages on, over this test's files."""

        ledger = ExtractionLedgerReader(self.db)
        operations = OperationsViewer(**{
            "report": RunReportReader(self.last_run), "cleanup_state": CleanupStateReader(self.db),
            "extraction_ledger": ledger, "extraction_has_rows": ledger.has_ledger_rows,
            "failed_extractions": ledger.failed_count, "orphan_grace_seconds": GRACE, "min_file_age_seconds": MIN_AGE,
            "extract_enabled": True, "poll_interval_seconds": 300, "clock": lambda: NOW, **settings,
        })
        viewer = DuplicateReportViewer(
            file_report_provider(self.plex), action_history=WebActionHistoryReader(self.db),
        )
        return {"operations": operations, "viewer": viewer}

    def payload(self, **sources: object) -> dict:
        return dashboard_payload(**{**self.sources(), **sources}, web_actions_dry_run=None, history_authorized=True)

    def serve(self, **settings: object):
        return wo._serve(**self.sources(), **settings)

    def get(self, base: str, path: str, headers: dict = {}) -> dict:
        status, _, body = wo._fetch(base + path, headers)
        self.assertEqual(status, 200, path)
        return json.loads(body, parse_constant=lambda name: self.fail(f"non-standard JSON {name}"))


class DashboardApiTests(_Dashboard):
    def test_a_fresh_install_is_a_first_run_with_every_panel_unavailable(self) -> None:
        with self.serve() as base:
            payload = self.get(base, "/api/dashboard")
        self.assertTrue(payload["first_run"])
        for panel in ("duplicates", "cleanup", "extraction", "activity"):
            self.assertFalse(payload[panel]["available"], panel)
        figures = {**payload["duplicates"], **payload["cleanup"], **payload["extraction"]}
        self.assertEqual({key for key, value in figures.items() if value is not None}, {"available", "enabled"})
        self.assertEqual(payload["ledger"], {"empty": True, "total_bytes": 0, "segments": []})
        self.assertEqual((payload["activity"]["rows"], payload["health"]["status"]), ([], "unknown"))
        self.assertEqual((payload["dry_run"], payload["web_actions_dry_run"]), (None, None))
        self.assertEqual(list(self.dir.iterdir()), [], "the dashboard must not create the state database")

    def test_a_first_run_lasts_until_something_is_on_record(self) -> None:
        for name, record, first_run in (
            ("the database, created before the first cycle ends", self.store, True),
            ("a cycle that found nothing", self.write_run, False),
            ("a last run that cannot be used", lambda: self.last_run.write_text("{torn"), False),
            ("a last run that cannot be read", lambda: self.last_run.mkdir(), False),
            ("a duplicate report", lambda: self.plex.write_text("{}"), False),
            ("an orphan", lambda: self.store().sync_candidates(_orphans(a=(1, 1)), NOW), False),
            ("an action", lambda: self.store().record_actions([_action("/d/a", "delete", "deleted")], NOW), False),
            ("an archive extracted by hand", lambda: self.extracted("/d/a.rar"), False),
        ):
            with self.subTest(name):
                self.setUp()  # a folder of its own for each
                record()
                self.assertEqual(self.payload()["first_run"], first_run)

    def test_every_figure_is_the_one_its_own_api_gives(self) -> None:
        self.seed()
        with self.serve() as base:
            payload = self.get(base, "/api/dashboard")
            report, cleanup, extraction, health = (
                self.get(base, f"/api/{name}") for name in ("report", "cleanup", "extraction", "health")
            )
        eligible = [row["size"] for row in cleanup["candidates"] if row["eligible"]]
        waiting = [row["size"] for row in cleanup["candidates"] if not row["eligible"]]
        deferred = [row["path"] for row in cleanup["report"]["actions"] if row["status"] == "deferred_incomplete"]
        self.assertFalse(payload["first_run"])
        self.assertEqual(payload["now"], cleanup["now"])
        self.assertEqual(payload["duplicates"]["reclaimable_bytes"], report["report"]["totals"]["reclaimable_bytes"])
        self.assertEqual(payload["cleanup"], {
            "available": True, "eligible_count": len(eligible), "eligible_bytes": sum(eligible),
            "waiting_count": len(waiting), "waiting_bytes": sum(waiting),
        })
        self.assertEqual(payload["extraction"], {"available": True, "enabled": True, "pending_count": len(deferred)})
        self.assertEqual({**payload["health"], "web": {"status": "ok"}}, health)
        # And they are the seeded ones, so that two wrong answers cannot agree.
        self.assertEqual((eligible, sorted(waiting), len(deferred)), ([2 * GiB], [1 * GiB, 5 * GiB], 3))
        self.assertEqual(extraction["counts"]["deferred"], 4, "the page still counts the one that is gone")

    def test_one_overview_describes_one_run_at_one_moment(self) -> None:
        self.write_run()
        # A cycle publishes the first report while the overview is being gathered.
        published = iter([("missing", None), RunReportReader(self.last_run)()])
        moments = iter([NOW, NOW + 10**6])
        payload = self.payload(**self.sources(report=lambda: next(published), clock=lambda: next(moments)))
        self.assertEqual((payload["now"], payload["first_run"], payload["dry_run"]), (NOW, True, None))
        self.assertEqual(payload["health"]["cleanup"]["status"], "unknown")
        moments = iter([NOW, NOW + 10**6])  # the run is there from the start, and the gathering takes long
        self.assertEqual(self.payload(**self.sources(clock=lambda: next(moments)))["health"]["cleanup"]["status"], "ok")

    def test_a_figure_of_zero_is_not_a_missing_one(self) -> None:
        self.store()
        self.write_run()
        self.plex.write_text('{"totals": {"reclaimable_bytes": 0}}')
        payload = self.payload()
        self.assertEqual(payload["duplicates"], {"available": True, "reclaimable_bytes": 0})
        self.assertEqual(payload["extraction"], {"available": True, "enabled": True, "pending_count": 0})
        self.assertEqual((payload["cleanup"]["available"], payload["cleanup"]["eligible_count"]), (True, 0))
        self.assertTrue(payload["ledger"]["empty"])

    def test_the_operations_built_from_a_config_give_the_same_overview(self) -> None:
        self.seed()
        for enabled in (False, True):
            operations = default_operations(wa._config(
                state_db_path=self.db, report_path=self.last_run, orphan_grace_seconds=GRACE,
                min_file_age_seconds=MIN_AGE, extract_enabled=enabled,
            ))
            operations._clock = lambda: NOW
            self.assertTrue(operations.extraction_recorded())
            payload = self.payload(operations=operations)
            self.assertEqual(payload, self.payload(**self.sources(extract_enabled=enabled)))
            self.assertEqual(payload["extraction"], {"available": True, "enabled": enabled, "pending_count": 3})

    def test_the_ledger_splits_what_the_figures_add_up_to(self) -> None:
        self.seed()
        self.assertEqual(self.payload()["ledger"], {
            "empty": False, "total_bytes": 16 * GiB,
            "segments": [
                {"key": "waiting", "bytes": 6 * GiB, "percent": 37.5},
                {"key": "eligible", "bytes": 2 * GiB, "percent": 12.5},
                {"key": "reclaimable", "bytes": 8 * GiB, "percent": 50.0},
            ],
        })

    def test_the_ledger_leaves_out_what_could_not_be_read(self) -> None:
        self.seed()
        self.plex.write_text('{"totals": {}}')
        segments = self.payload()["ledger"]["segments"]
        self.assertEqual([(s["key"], s["percent"]) for s in segments], [("waiting", 75.0), ("eligible", 25.0)])
        self.plex.write_text('{"totals": {"reclaimable_bytes": 5}}')
        segments = self.payload(operations=OperationsViewer())["ledger"]["segments"]
        self.assertEqual(segments, [{"key": "reclaimable", "bytes": 5, "percent": 100.0}])

    def test_the_ledgers_shares_always_add_up_to_100(self) -> None:
        rng = random.Random(168)
        cases = [[1, 1, 1], [1, 0, 0], [10**30, 1, 0], [2, 1, 10**9]]
        cases += [[rng.randrange(10 ** rng.randrange(1, 16)) for _ in range(3)] for _ in range(500)]
        for sizes in cases:
            segments = _ledger([(str(i), size) for i, size in enumerate(sizes)])["segments"]
            tenths = [round(segment["percent"] * 10) for segment in segments]
            if sum(sizes):
                self.assertEqual(sum(tenths), 1000, sizes)
            for size, share in zip(sizes, tenths):
                self.assertLess(abs(share - size * 1000 / (sum(sizes) or 1)), 1, sizes)
                self.assertFalse(size == 0 and share, sizes)

    def test_a_damaged_plex_report_is_unavailable_and_costs_nothing_else(self) -> None:
        self.seed()
        numbers = ('"8"', "-1", "true", "1e400", "9" * 4300)
        for totals in ("null", "[]", "{}", *('{"reclaimable_bytes": %s}' % number for number in numbers)):
            with self.subTest(totals=totals):
                self.plex.write_text(f'{{"generated_at": {NOW}, "totals": {totals}}}')
                payload = self.payload()
                self.assertEqual(payload["duplicates"], {"available": False, "reclaimable_bytes": None})
                self.assertEqual(payload["cleanup"]["eligible_bytes"], 2 * GiB)

    def test_a_damaged_row_in_the_database_costs_only_its_own_size(self) -> None:
        self.seed()
        with self.store()._connection as connection:
            connection.execute("INSERT INTO candidates (path, size, mtime, first_seen, last_seen) VALUES ('/data/x', 9e999, 1, 1, 1)")
        self.assertEqual((self.payload()["cleanup"]["eligible_count"], self.payload()["cleanup"]["eligible_bytes"]), (2, 2 * GiB))

    def test_an_extraction_ledger_that_fails_costs_nothing_else(self) -> None:
        self.write_run()
        with self.assertLogs("unraid_cache_cleaner.web.operations", "WARNING"):
            self.assertFalse(self.payload(**self.sources(failed_extractions=lambda: 1 // 0))["first_run"])
        with self.assertLogs("unraid_cache_cleaner.web.operations", "WARNING"):
            self.assertTrue(self.payload(operations=OperationsViewer(extraction_has_rows=lambda: 1 // 0))["first_run"])

    def test_recent_activity_is_the_ten_newest_of_both_histories(self) -> None:
        self.seed()
        rows = self.payload()["activity"]["rows"]
        self.assertEqual([row["path"] for row in rows], [
            # One cycle's rows carry one time, and stay in the order the cleanup page lists them in.
            "/data/f1.rar", "/data/f0.rar", "/data/2.rar", "/data/1.rar", "/data/0.rar", "/data/one.rar",
            "/m/20", "/data/empty", "/m/40", "/data/old",
        ])

    def test_the_history_gate_leaves_only_the_reclaim_rows_out(self) -> None:
        self.seed()
        service = wa._service(wa._untracked_payload())
        with self.serve(reclaim_service=service, history_auth=True) as base:
            locked = self.get(base, "/api/dashboard")["activity"]
            unlocked = self.get(base, "/api/dashboard", AUTH)["activity"]
        self.assertEqual((locked["available"], locked["history_locked"]), (True, True))
        self.assertEqual([row["path"] for row in locked["rows"][5:]], ["/data/one.rar", "/data/empty", "/data/old", "/data/gone.rar"])
        self.assertFalse(unlocked["history_locked"])
        self.assertIn("/m/20", [row["path"] for row in unlocked["rows"]])

    def test_a_locked_history_is_not_even_read(self) -> None:
        reads = []
        viewer = DuplicateReportViewer(lambda: None, action_history=lambda: reads.append(1) or [])
        with wo._serve(OperationsViewer(), viewer=viewer, history_auth=True) as base:
            activity = self.get(base, "/api/dashboard")["activity"]
        self.assertEqual(activity, {"available": False, "history_locked": True, "rows": []})
        self.assertEqual(reads, [])

    def test_both_dry_run_switches_are_reported(self) -> None:
        for dry_run, web, expected in (
            (True, {"web_actions_dry_run": False}, False), (False, {"web_actions_dry_run": True}, True),
            (False, {"web_actions_enabled": False}, None),
        ):
            self.write_run(dry_run=dry_run)
            service = wa._service(wa._untracked_payload(), config=wa._config(**web))
            with self.subTest(web), self.serve(reclaim_service=service) as base:
                payload = self.get(base, "/api/dashboard")
                self.assertEqual((payload["dry_run"], payload["web_actions_dry_run"]), (dry_run, expected))

    def test_the_report_gate_refuses_it_as_it_refuses_the_report(self) -> None:
        self.seed()
        service = wa._service(wa._untracked_payload())
        with self.serve(reclaim_service=service, report_auth=True) as base:
            refused = {path: wo._fetch(base + path) for path in ("/api/report", "/api/dashboard")}
            self.get(base, "/api/dashboard", AUTH)
        for path, (status, headers, body) in refused.items():
            self.assertEqual((status, headers["Content-Type"]), (403, "application/json; charset=utf-8"), path)
            self.assertIn("requires authentication", json.loads(body)["message"])


if __name__ == "__main__":
    unittest.main()
