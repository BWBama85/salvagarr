"""The dashboard (#120): one overview of what the other pages serve, gathered from the same sources."""

from __future__ import annotations

import json
import random
import re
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
from unraid_cache_cleaner.web.components import _fmt_bytes  # noqa: E402
from unraid_cache_cleaner.web.dashboard import ACTIVITY_ROWS, _ledger, dashboard_payload  # noqa: E402
from unraid_cache_cleaner.web.operations import RunReportReader  # noqa: E402
from unraid_cache_cleaner.web.pages.dashboard import render_dashboard_html  # noqa: E402

import test_web_actions as wa  # noqa: E402
import test_web_operations as wo  # noqa: E402
import test_web_shell as ws  # noqa: E402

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

    def test_a_first_run_lasts_until_there_is_something_to_show(self) -> None:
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

    def test_a_deletion_stays_listed_while_later_cycles_skip_more_archives_than_the_list_has_rows(self) -> None:
        archives = [_action(f"/data/{n}.rar", "extract", "skipped_present") for n in range(ACTIVITY_ROWS + 1)]
        for age, actions in ((900, [_action("/data/old", "delete", "deleted", 1)]), (600, archives), (300, archives)):
            self.store().record_actions(actions, NOW - age)
        with self.serve() as base:
            rows = self.get(base, "/api/dashboard")["activity"]["rows"]
        self.assertEqual([row["path"] for row in rows], ["/data/old"])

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


class DashboardPageTests(_Dashboard):
    """#170: the page draws the payload, and says so where the payload has nothing."""

    def page(self, base: str, headers: dict = {}) -> str:
        status, _, body = wo._fetch(base + "/", headers)
        self.assertEqual(status, 200)
        return body.decode("utf-8")

    def drawn(self, **changes: object) -> str:
        """The page over this test's sources, with the given blocks of the payload changed."""

        payload = self.payload()
        for key, value in changes.items():
            payload[key] = {**payload[key], **value} if isinstance(value, dict) else value
        return render_dashboard_html(payload)

    def duplicates(self, size: int) -> None:
        """A duplicate report with this total, and without a date."""

        self.plex.write_text(json.dumps({"totals": {"reclaimable_bytes": size}}))

    @staticmethod
    def tiles(html: str) -> list:
        return re.findall(r'<a class="tile[^"]*" href="([^"]*)"><div class="n">([^<]*)</div><div class="l">([^<]*)</div></a>', html)

    @staticmethod
    def facts(html: str) -> dict:
        """The health line: what it says, tags included, for each page it links to."""

        facts = re.findall(r'<li><a href="(\S+)">\w+</a> (.*?)</li>', html)
        return {href: re.sub("<[^>]+>", "", text) for href, text in facts}

    def test_a_fresh_install_is_shown_the_way_and_not_a_wall_of_zeros(self) -> None:
        with self.serve() as base:
            html = self.page(base)
        self.assertIn('"https://github.com/BWBama85/unraid-cache-cleaner#quick-start">Quick Start</a>', html)
        self.assertEqual(self.tiles(html), [])
        for absent in ("0 B", "Space ledger", "Recent activity", 'class="err"'):
            self.assertNotIn(absent, html)

    def test_a_page_with_nothing_to_show_does_not_say_that_nothing_is_recorded(self) -> None:
        # One skipped extraction and no more: another run held the archive, failed on it and gave its claim back.
        self.store().record_actions([_action("/data/a.rar", "extract", "skipped_present")], NOW)
        html = self.drawn()
        self.assertIn('<div class="empty">There is nothing to show yet. This page fills in once', html)
        self.assertNotIn("recorded", html)

    def test_the_three_figures_are_the_apis(self) -> None:
        self.seed()
        with self.serve() as base:
            payload, html = self.get(base, "/api/dashboard"), self.page(base)
        self.assertEqual(self.tiles(html), [
            ("/duplicates", _fmt_bytes(payload["duplicates"]["reclaimable_bytes"]), "Reclaimable in the duplicate report"),
            ("/cleanup", _fmt_bytes(payload["cleanup"]["eligible_bytes"]), "Eligible in 1 orphaned file(s)"),
            ("/extraction", str(payload["extraction"]["pending_count"]), "Archive(s) deferred by the last cycle"),
        ])
        self.assertEqual([value for _, value, _ in self.tiles(html)], ["8.0 GiB", "2.0 GiB", "3"])

    def test_a_figure_of_zero_is_shown_as_zero(self) -> None:
        self.store()
        self.write_run()
        self.duplicates(0)
        self.assertEqual([value for _, value, _ in self.tiles(self.drawn())], ["0 B", "0 B", "0"])

    def test_the_ledger_draws_the_apis_shares_and_names_each_part(self) -> None:
        self.seed()
        with self.serve() as base:
            segments, html = self.get(base, "/api/dashboard")["ledger"]["segments"], self.page(base)
        bar = re.findall(r'<div class="(\w+)" style="width:([\d.]+)%"', html)
        self.assertEqual([(key, float(share)) for key, share in bar], [(s["key"], s["percent"]) for s in segments])
        legend = re.findall(
            r'class="key (\w+)"></span><a href="([^"]+)">(\w+)</a><br><span class="sub">([^<]+)</span></td><td class="num">([^<]+)</td><td class="num">([^<]+)<', html
        )
        self.assertEqual(legend, [
            ("waiting", "/cleanup", "Waiting", "Orphaned files whose grace period or minimum age has not passed", "6.0 GiB", "37.5%"),
            ("eligible", "/cleanup", "Eligible", "Orphaned files that the next live cycle can delete", "2.0 GiB", "12.5%"),
            ("reclaimable", "/duplicates", "Reclaimable", "Redundant copies in the duplicate report, never deleted on their own", "8.0 GiB", "50.0%"),
        ])
        self.assertNotIn("<script", html)
        self.assertNotIn("<canvas", html)

    def test_every_class_on_the_page_has_a_style(self) -> None:
        self.seed()
        html = self.drawn(dry_run=True, web_actions_dry_run=False)
        style, main = html.split("<main>", 1)
        used = {name for names in re.findall(r'class="([^"]+)"', main) for name in names.split()}
        self.assertLess({"facts", "ledger", "key", "waiting", "eligible", "reclaimable", "tile", "warn"}, used)
        # A rule of its own, and not only one for what stands inside it.
        self.assertEqual({name for name in used if not re.search(rf"\.{name}(?![\w-])[^\s,{{]*\s*[,{{]", style)}, set())

    def test_an_empty_part_is_named_but_not_drawn(self) -> None:
        self.seed()
        html = self.drawn(ledger=_ledger([("waiting", 0), ("eligible", 5), ("reclaimable", 0)]))
        self.assertEqual(re.findall(r'<div class="(\w+)" style="width:([^"]+)"', html), [("eligible", "100.0%")])
        self.assertEqual(html.count('<span class="key '), 3)

    def test_a_ledger_without_bytes_says_what_was_scanned(self) -> None:
        def a_cycle() -> None:
            self.store()
            self.write_run()

        def actions(*names: str) -> None:
            for name in names:
                self.store().record_actions([_action("/data/old", name, "deleted", 1)], NOW)

        def by_hand() -> None:  # the one-shot `extract` records no action and writes no report
            self.extracted("/data/by-hand.rar")

        def skipped() -> None:  # what a cycle after it records, and the list of actions leaves out
            self.store().record_actions([_action("/data/by-hand.rar", "extract", "skipped_present")], NOW)

        scanned = "Scanned, and there is no space to give back."
        no_database = "No usable state database, so orphaned files are not counted."
        no_run = "No usable run report, so orphaned files are not counted."
        no_report = "No usable duplicate report, so redundant copies are not counted."
        for sources, sentences in (
            ([a_cycle, lambda: self.duplicates(0)], [scanned]),
            ([a_cycle], [scanned, no_report]),
            ([lambda: self.duplicates(0)], [scanned, no_database]),
            ([self.store, lambda: self.duplicates(0)], [scanned, no_run]),  # the first cycle has not ended
            # The owner of a retired cleaner has moved its last report away, as README says. The list of
            # actions tells neither that there was a scan nor that there was none: it leaves out what the
            # cycles skipped, and newer reclaims can fill it.
            ([by_hand], [no_run, no_report]),
            ([by_hand, skipped], [no_run, no_report]),
            ([lambda: actions("delete")], [no_run, no_report]),
            ([lambda: actions("delete", *["web-reclaim:radarr"] * 10)], [no_run, no_report]),
            ([lambda: actions("web-reclaim:radarr")], [no_run, no_report]),
            ([self.write_run], [no_database, no_report]),
            ([lambda: self.plex.write_text("{}")], [no_database, no_report]),
        ):
            with self.subTest(sentences, sources=len(sources)):
                self.setUp()  # a folder of its own for each
                for source in sources:
                    source()
                self.assertIn(f'<h2>Space ledger</h2><div class="empty">{" ".join(sentences)}</div>', self.drawn())

    def test_orphaned_files_are_not_counted_while_nothing_shows_a_cycle(self) -> None:
        self.store()
        self.duplicates(5)
        html = self.drawn()
        self.assertIn(("/cleanup", "—", "No usable run report"), self.tiles(html))
        self.assertIn('orphaned files are not counted.</p><div class="ledger"', html)
        self.assertEqual(re.findall(r'class="key (\w+)"', html), ["reclaimable"])
        # An orphan on record was found by a cycle, whatever became of that cycle's report.
        self.store().sync_candidates(_orphans(a=(7, 1)), NOW)
        html = self.drawn()
        self.assertIn(("/cleanup", "0 B", "Eligible in 0 orphaned file(s)"), self.tiles(html))
        self.assertEqual(re.findall(r'class="key (\w+)"', html), ["waiting", "eligible", "reclaimable"])

    def test_a_drawn_ledger_names_the_source_it_lacks(self) -> None:
        self.seed()
        self.assertIn('<h2>Space ledger</h2><div class="ledger"', self.drawn())
        self.plex.write_text("{}")
        self.assertIn('No usable duplicate report, so redundant copies are not counted.</p><div class="ledger"', self.drawn())

    def test_the_notice_names_each_switch_and_what_it_means_for_deletes(self) -> None:
        self.write_run()
        sentences = (
            "<code>DRY_RUN</code> was on in the last cleanup cycle, so it deleted nothing.",
            "<code>WEB_ACTIONS_DRY_RUN</code> is on, so confirming a reclaim deletes nothing.",
            "<code>DRY_RUN</code> was off in the last cleanup cycle, so its deletes were real.",
            "<code>WEB_ACTIONS_DRY_RUN</code> is off, so a confirmed reclaim deletes the copies.",
        )
        for switches in ((True, True), (True, False), (False, True), (False, False), (None, None)):
            with self.subTest(switches):
                html = self.drawn(dry_run=switches[0], web_actions_dry_run=switches[1])
                self.assertEqual(
                    [sentence in html for sentence in sentences],
                    [switch is state for state in (True, False) for switch in switches],
                )
                self.assertEqual('<div class="warn"><strong>Dry run.</strong>' in html, True in switches)
                self.assertEqual("<strong>Live.</strong>" in html, False in switches)

    def test_every_panel_links_to_its_page_and_says_when_its_source_is_missing(self) -> None:
        self.last_run.write_text("{torn")  # no first run, and nothing else to read
        with self.serve() as base:
            html = self.page(base)
        main = html.split("<main>", 1)[1]
        self.assertLessEqual({"/cleanup", "/extraction", "/duplicates", "/actions"}, set(re.findall(r'href="([^"]*)"', main)))
        self.assertEqual([(value, label) for _, value, label in self.tiles(html)], [
            ("—", "No usable duplicate report"), ("—", "No usable state database"), ("—", "No usable run report"),
        ])
        self.assertEqual(self.facts(html), {
            "/cleanup": "needs attention last run not usable", "/duplicates": "no data no usable report",
            "/extraction": "no data state database not available",
        })
        self.assertIn("No action history is available. For details", main)
        self.assertNotIn("0 B", main)

    def test_extraction_that_is_off_is_not_a_missing_source(self) -> None:
        self.seed()
        off = self.tiles(self.drawn(extraction={"enabled": False, "pending_count": 0}))
        self.assertIn(("/extraction", "—", "Extraction is off in this web process"), off)
        # A web container that was not given the cleaner's setting still shows what the cleaner deferred.
        self.assertIn(("/extraction", "3", "Archive(s) deferred by the last cycle"), self.tiles(self.drawn(extraction={"enabled": False})))

    def test_an_old_report_is_aging_and_not_an_error(self) -> None:
        self.seed()
        for days, aging in ((6, False), (8, True)):
            self.plex.write_text(json.dumps({"generated_at": NOW - days * 86400, "totals": {"reclaimable_bytes": 1}}))
            html = self.drawn()
            self.assertEqual(">aging</span>" in html, aging, days)
            self.assertNotIn('class="err"', html)

    def test_the_health_line_gives_each_source_its_own_state(self) -> None:
        self.seed()
        facts = {
            "/cleanup": "ok last cycle finished 10s ago", "/duplicates": "ok report generated 1m 0s ago",
            "/extraction": "2 failed and not extracted since",
        }
        self.assertEqual(self.facts(self.drawn()), facts)
        report = json.loads(self.last_run.read_text())
        for change, cleanup, *faults in (
            ({"finished_at": NOW - 901}, "last cycle finished 15m 1s ago", "more than 3 poll intervals ago"),
            ({"finished_at": NOW + 999}, "last cycle finished 2027-01-15 08:16:39 UTC", "dated in the future"),
            ({"errors": ["/data/x: <boom>"]}, "last cycle finished 10s ago", "recorded errors"),
            ({"finished_at": "?"}, "last run not usable", "does not have the shape"),
            ({"finished_at": NOW - 901, "errors": ["x"]}, "last cycle finished 15m 1s ago", "3 poll intervals", "recorded errors"),
        ):
            with self.subTest(change):
                self.last_run.write_text(json.dumps({**report, **change}))
                html = self.drawn()
                self.assertEqual(self.facts(html), {**facts, "/cleanup": f"needs attention {cleanup}"})
                self.assertEqual(html.count('class="err"'), len(faults))
                for fault in faults:
                    self.assertIn(fault, html)
                self.assertNotIn("boom", html)
        self.plex.write_text(json.dumps({"generated_at": NOW, "errors": ["x"]}))
        html = self.drawn()
        self.assertEqual(self.facts(html)["/duplicates"], "needs attention report generated 0s ago")
        self.assertIn("generated with errors", html)

    def test_the_health_line_where_nothing_is_wrong_and_nothing_is_known(self) -> None:
        self.duplicates(5)
        facts = self.facts(self.drawn())
        self.assertEqual((facts["/cleanup"], facts["/duplicates"]), ("no data no report of a finished cycle", "no data report without a date"))
        for enabled, failed, said in ((False, None, "off in this web process"), (True, 0, "on no failed archive on record")):
            html = self.drawn(health={"extraction": {"enabled": enabled, "failed_count": failed}})
            self.assertEqual(self.facts(html)["/extraction"], said)

    def test_a_run_report_that_cannot_be_read_is_a_fault(self) -> None:
        self.last_run.mkdir()
        self.assertIn("cannot read it", self.drawn())

    def test_recent_activity_lists_the_apis_rows_and_escapes_them(self) -> None:
        self.seed()
        self.store().record_actions([
            ActionRecord(Path("/m/<b>.mkv"), "web-reclaim:radarr", "error", 7 * GiB, ""),
            ActionRecord(Path("/data/later.rar"), "extract", "deferred_incomplete", 0, "", observed_size=2048),
        ], NOW - 5)
        with self.serve() as base:
            count, html = len(self.get(base, "/api/dashboard")["activity"]["rows"]), self.page(base)
        rows = re.findall(
            r'<tr><td title="([^"]+)">([^<]+)</td><td>([^<]+) <span class="tag (\w+)">([^<]+)</span><br>(.*?)</td><td class="num">([^<]+)<', html
        )
        self.assertEqual(len(rows), count)
        self.assertEqual(rows[:3], [
            ("2027-01-15 07:59:55 UTC", "5s ago", "extract", "unknown", "deferred incomplete", '<code class="path">/data/later.rar</code>', "2.0 KiB"),
            ("2027-01-15 07:59:55 UTC", "5s ago", "reclaim (radarr)", "bad", "error", '<code class="path">/m/&lt;b&gt;.mkv</code>', "—"),
            ("2027-01-15 07:59:50 UTC", "10s ago", "extract", "bad", "failed", '<code class="path">/data/f1.rar</code>', "—"),
        ])
        deleted = ("2027-01-15 07:59:40 UTC", "20s ago", "reclaim (radarr)", "keep", "deleted", '<code class="path">/m/20</code>', "1 B")
        self.assertIn(deleted, rows)
        self.assertIn("as of 2027-01-15 08:00:00 UTC", html)

    def test_an_empty_list_names_the_kinds_of_action_it_is_about_and_what_it_leaves_out(self) -> None:
        # Seeding retention's removals and skipped extractions are listed on the cleanup page alone.
        self.store().record_actions([
            _action("/data/torrent", "retention-remove", "removed", 5), _action("/data/a.rar", "extract", "skipped_present"),
        ], NOW)
        self.write_run()
        left_out = "actions to list yet. Skipped extractions are left out. For details"
        self.assertIn(f'<div class="empty">No orphan-cleanup, extraction or reclaim {left_out}', self.drawn())
        locked = self.drawn(activity={"history_locked": True})
        self.assertIn(f'<div class="empty">No orphan-cleanup or extraction {left_out}', locked)
        self.assertIn("that history is locked", locked)

    def test_a_locked_history_is_said_to_be_left_out(self) -> None:
        self.seed()
        service = wa._service(wa._untracked_payload())
        with self.serve(reclaim_service=service, history_auth=True) as base:
            locked, unlocked = self.page(base), self.page(base, AUTH)
        self.assertEqual(("that history is locked" in locked, "reclaim (" in locked), (True, False))
        self.assertIn("The newest orphan-cleanup and extraction actions. Skipped extractions are left out.", locked)
        self.assertEqual(("that history is locked" in unlocked, "reclaim (" in unlocked), (False, True))
        self.assertIn("The newest orphan-cleanup, extraction and reclaim actions. Skipped extractions are left out.", unlocked)

    def test_a_damaged_row_costs_only_its_own_figure(self) -> None:
        with self.store()._connection as connection:
            connection.execute(
                "INSERT INTO actions (path, action, status, size, message, occurred_at) VALUES ('/d/a', 'delete', 'deleted', 1, '', -9e999)"
            )
            for path in ("/d/b", "/d/c"):  # one such size still fits a float, and their sum does not
                connection.execute("INSERT INTO candidates (path, size, mtime, first_seen, last_seen) VALUES (?, 1e308, 1, 1, 1)", (path,))
        html = self.drawn()
        self.assertIn(">? ago</td><td>delete ", html)
        self.assertIn(("/cleanup", "?", "Eligible in 2 orphaned file(s)"), self.tiles(html))

    def test_the_page_answers_as_the_other_pages_do(self) -> None:
        self.seed()
        for service in (None, wa._service(wa._untracked_payload())):
            with self.subTest(actions=service is not None), self.serve(reclaim_service=service) as base:
                home, report = (dict(wo._fetch(base + path)[1]) for path in ("/", "/duplicates"))
                for headers in (home, report):
                    headers.pop("Content-Length"), headers.pop("Date")
                self.assertEqual(home, report)
                self.assertIn("style-src 'unsafe-inline'", home["Content-Security-Policy"])  # for the ledger's widths
                html = self.page(base)
                self.assertEqual(ws._nav_links(html)[:2], [("/", ' aria-current="page"'), ("/duplicates", "")])
                self.assertIn('<a href="/" aria-current="page">Dashboard</a>', html)

    def test_the_report_gate_refuses_the_page_and_unlocks_back_to_it(self) -> None:
        self.seed()
        service = wa._service(wa._untracked_payload())
        with self.serve(reclaim_service=service, report_auth=True) as base:
            refused, report = (wo._fetch(base + path) for path in ("/", "/duplicates"))
            self.assertEqual(wa._head_status(base + "/")[0], 403)
            self.assertIn("Space ledger", self.page(base, AUTH))
        self.assertEqual((refused[0], report[0]), (403, 403))
        self.assertIn(b'name="next" value="/"', refused[2])
        self.assertNotIn(b"Space ledger", refused[2])


if __name__ == "__main__":
    unittest.main()
