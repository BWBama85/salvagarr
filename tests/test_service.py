"""Service integration tests."""

from __future__ import annotations

import errno
import json
import sqlite3
import tempfile
import sys
import time
import unittest
from pathlib import Path
from typing import Optional
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
sys.path.insert(0, str(Path(__file__).resolve().parent))  # for a run by module name

from _failing_lookup import failing_lookup
from unraid_cache_cleaner.config import Config
from unraid_cache_cleaner.extractor import Extractor
from unraid_cache_cleaner.models import ActionRecord, CandidateRecord, TorrentRecord
from unraid_cache_cleaner.planner import normalize_path
from unraid_cache_cleaner.qbittorrent import QbittorrentClientError
from unraid_cache_cleaner.retention import RetentionRule
from unraid_cache_cleaner.service import CleanerService
from unraid_cache_cleaner.state import StateExtractionLedger, StateStore
from unraid_cache_cleaner.web.operations import validated_report


class FakeClient:
    def __init__(self, torrents: list[TorrentRecord], default_save_path: Path) -> None:
        self._torrents = torrents
        self._default_save_path = default_save_path

    def fetch_torrents(self) -> list[TorrentRecord]:
        return list(self._torrents)

    def fetch_default_save_path(self) -> Path:
        return self._default_save_path


class FakeExtractTool:
    """Injected archive tool that writes a `.mkv` on extract; records calls."""

    def __init__(self, *, available: bool = True) -> None:
        self.available = available
        self.extract_calls: list[Path] = []

    def is_available(self) -> bool:
        return self.available

    def test(self, archive: Path) -> bool:
        return True

    def extract(self, archive: Path, dest_dir: Path) -> None:
        self.extract_calls.append(archive)
        (dest_dir / (Path(archive.name).stem + ".mkv")).write_text("extracted")


def _config(watch_root: Path, config_root: Path, **overrides: object) -> Config:
    base: dict[str, object] = dict(
        qbittorrent_url="http://qbt:8080",
        qbittorrent_username="admin",
        qbittorrent_password="secret",
        qbittorrent_timeout_seconds=15,
        qbittorrent_verify_tls=True,
        watch_paths=(watch_root,),
        poll_interval_seconds=300,
        orphan_grace_seconds=0,
        min_file_age_seconds=0,
        dry_run=False,
        delete_empty_dirs=True,
        protect_single_file_parent_dirs=True,
        excluded_globs=(),
        state_db_path=config_root / "state.sqlite3",
        report_path=config_root / "last-run.json",
        log_level="INFO",
        plex_duplicate_report_path=config_root / "plex-duplicates.json",
        extract_min_age_seconds=0,
    )
    base.update(overrides)
    config = Config(**base)  # type: ignore[arg-type]
    config.ensure_directories()
    return config


class ExtractionServiceTests(unittest.TestCase):
    """Extraction folded into run_once, reconciled with the deletion path (#35/#36)."""

    def _service(self, config: Config, torrents: list[TorrentRecord], watch_root: Path, tool):
        store = StateStore(config.state_db_path)
        extractor = Extractor(config, tool=tool, ledger=StateExtractionLedger(store))
        return CleanerService(config, FakeClient(torrents, watch_root), store, extractor=extractor)

    def test_extracted_output_is_not_deleted_in_the_same_cycle(self) -> None:
        with tempfile.TemporaryDirectory() as tempdir:
            root = Path(tempdir)
            watch_root, config_root = root / "data", root / "config"
            job = watch_root / "job"
            job.mkdir(parents=True)
            config_root.mkdir()
            (job / "release.rar").write_text("rar")
            (watch_root / "orphan.txt").write_text("orphan")

            # Single-file torrent, parent protection OFF: the extracted .mkv is only
            # safe because extraction injects it into this cycle's protection.
            torrent = TorrentRecord(
                torrent_hash="abc",
                name="release.rar",
                state="uploading",
                save_path=watch_root,
                content_path=job / "release.rar",
                progress=1.0,
            )
            config = _config(
                watch_root, config_root,
                extract_enabled=True,
                protect_single_file_parent_dirs=False,
            )
            tool = FakeExtractTool()
            service = self._service(config, [torrent], watch_root, tool)

            report = service.run_once()

            self.assertEqual(len(tool.extract_calls), 1)
            self.assertTrue((job / "release.mkv").exists())  # extracted media kept
            self.assertFalse((watch_root / "orphan.txt").exists())  # cleanup still ran
            statuses = {(a.action, a.status) for a in report.actions}
            self.assertIn(("extract", "extracted"), statuses)

    def test_output_is_kept_when_another_file_of_the_archive_cannot_be_looked_up(self) -> None:
        class TwoFileTool(FakeExtractTool):
            def extract(self, archive: Path, dest_dir: Path) -> None:
                super().extract(archive, dest_dir)
                (dest_dir / "extra.mkv").write_text("extracted")

        with tempfile.TemporaryDirectory() as tempdir:
            watch_root, config_root = Path(tempdir) / "data", Path(tempdir) / "config"
            job = watch_root / "job"
            job.mkdir(parents=True)
            config_root.mkdir()
            (job / "release.rar").write_text("rar")
            torrent = TorrentRecord(
                torrent_hash="abc", name="release.rar", state="uploading", save_path=watch_root,
                content_path=job / "release.rar", progress=1.0,
            )
            config = _config(watch_root, config_root, extract_enabled=True, protect_single_file_parent_dirs=False)
            service = self._service(config, [torrent], watch_root, TwoFileTool())

            with failing_lookup(job / "extra.mkv"):
                report = service.run_once()

            self.assertEqual([(a.action, a.status) for a in report.actions], [("extract", "failed")])
            self.assertTrue((job / "release.mkv").exists())
            self.assertTrue((job / "extra.mkv").exists())

    def test_fresh_output_protected_even_when_window_is_zero(self) -> None:
        # With EXTRACT_PROTECT_SECONDS=0 the persisted-window query protects
        # nothing, yet this cycle's just-extracted media must still survive — the
        # same-cycle guarantee is independent of the window/clock math.
        with tempfile.TemporaryDirectory() as tempdir:
            root = Path(tempdir)
            watch_root, config_root = root / "data", root / "config"
            job = watch_root / "job"
            job.mkdir(parents=True)
            config_root.mkdir()
            (job / "release.rar").write_text("rar")

            torrent = TorrentRecord(
                torrent_hash="abc",
                name="release.rar",
                state="uploading",
                save_path=watch_root,
                content_path=job / "release.rar",
                progress=1.0,
            )
            config = _config(
                watch_root, config_root,
                extract_enabled=True,
                protect_single_file_parent_dirs=False,
                extract_protect_seconds=0,
            )
            service = self._service(config, [torrent], watch_root, FakeExtractTool())

            service.run_once()

            self.assertTrue((job / "release.mkv").exists())  # kept via fresh-output union

    def test_disabled_never_invokes_the_extractor(self) -> None:
        with tempfile.TemporaryDirectory() as tempdir:
            root = Path(tempdir)
            watch_root, config_root = root / "data", root / "config"
            watch_root.mkdir(parents=True)
            config_root.mkdir()
            (watch_root / "movie.rar").write_text("rar")

            config = _config(watch_root, config_root, extract_enabled=False)
            tool = FakeExtractTool()
            service = self._service(config, [], watch_root, tool)

            report = service.run_once()

            self.assertEqual(tool.extract_calls, [])
            self.assertFalse(any(a.action == "extract" for a in report.actions))

    def test_missing_binary_logs_and_cleanup_continues(self) -> None:
        with tempfile.TemporaryDirectory() as tempdir:
            root = Path(tempdir)
            watch_root, config_root = root / "data", root / "config"
            watch_root.mkdir(parents=True)
            config_root.mkdir()
            (watch_root / "orphan.txt").write_text("orphan")

            config = _config(watch_root, config_root, extract_enabled=True)
            service = self._service(config, [], watch_root, FakeExtractTool(available=False))

            report = service.run_once()  # must not raise

            self.assertFalse(any(a.action == "extract" for a in report.actions))
            self.assertFalse((watch_root / "orphan.txt").exists())  # deletion still ran

    def test_dry_run_reports_would_extract_and_writes_nothing(self) -> None:
        with tempfile.TemporaryDirectory() as tempdir:
            root = Path(tempdir)
            watch_root, config_root = root / "data", root / "config"
            job = watch_root / "job"
            job.mkdir(parents=True)
            config_root.mkdir()
            (job / "release.rar").write_text("rar")

            config = _config(watch_root, config_root, extract_enabled=True, dry_run=True)
            tool = FakeExtractTool()
            store = StateStore(config.state_db_path)
            extractor = Extractor(config, tool=tool, ledger=StateExtractionLedger(store))
            service = CleanerService(config, FakeClient([], watch_root), store, extractor=extractor)

            report = service.run_once()

            self.assertEqual(tool.extract_calls, [])
            self.assertFalse((job / "release.mkv").exists())
            statuses = {(a.action, a.status) for a in report.actions}
            self.assertIn(("extract", "would_extract"), statuses)
            self.assertEqual(store.get_protected_extracted_paths(0.0, protect_seconds=10**9), set())


class SeedingClient(FakeClient):
    """Records every call, and what the audit table held at each tracker call. The call ``lost`` gets no answer."""

    def __init__(self, torrents: list[TorrentRecord], save_path: Path, db_path: Path, *, lost: str = "") -> None:
        super().__init__(torrents, save_path)
        self._db_path, self._lost = db_path, lost
        self.calls: list[str] = []
        self.audited: list[list[tuple]] = []

    def _record(self, call: str) -> None:
        self.calls.append(call)
        if call == self._lost:
            raise QbittorrentClientError("Unable to connect to qBittorrent")

    def fetch_torrents(self) -> list[TorrentRecord]:
        self._record("torrents")
        return super().fetch_torrents()

    def fetch_default_save_path(self) -> Path:
        self._record("save path")
        return super().fetch_default_save_path()

    def fetch_trackers(self, torrent_hash: str) -> tuple[str, ...]:
        self.audited.append(_audit(self._db_path))
        self._record(f"trackers {torrent_hash}")
        return ("** [DHT] **", "https://tracker.example/key/announce")

    def remove_torrent(self, torrent_hash: str) -> None:
        self._record(f"remove {torrent_hash}")


def _audit(db_path: Path, columns: str = "action, status, path, size, message") -> list[tuple]:
    connection = sqlite3.connect(db_path)
    try:
        return connection.execute(f"SELECT {columns} FROM actions ORDER BY id").fetchall()
    finally:
        connection.close()


class RetentionServiceTests(unittest.TestCase):
    """The retention pass inside run_once (#164)."""

    def setUp(self) -> None:
        tempdir = tempfile.TemporaryDirectory()
        self.addCleanup(tempdir.cleanup)
        self.watch_root, self.config_root = Path(tempdir.name, "data"), Path(tempdir.name, "config")
        self.watch_root.mkdir()
        self.config_root.mkdir()
        self.orphan = self.watch_root / "orphan.txt"
        self.orphan.write_text("orphan")
        self.now = time.time() + 60

    def _torrent(self, name: str, root: Optional[Path] = None, **facts: object) -> TorrentRecord:
        content = (root or self.watch_root) / name
        content.mkdir()
        (content / "movie.mkv").write_text(name)
        given: dict[str, object] = dict(
            progress=1.0, ratio=1.5, uploaded=1851, seeding_time=60, active_time=60, size=1234, total_size=1234,
            added_at=1, completed_at=1,
        )
        given.update(facts)
        return TorrentRecord(name, name, "stalledUP", self.watch_root, content, **given)  # type: ignore[arg-type]

    def _cycle(self, *torrents: TorrentRecord, lost: str = "", store: type = StateStore, **overrides: object):
        """Run one cycle; its client, its published report and the audit table."""

        overrides.setdefault("retention_enabled", True)
        rule = RetentionRule("Example", frozenset({"tracker.example"}), 86400, 1.0)
        config = _config(self.watch_root, self.config_root, retention_rules=(rule,), **overrides)
        client = SeedingClient(list(torrents), self.watch_root, config.state_db_path, lost=lost)
        state = store(config.state_db_path)
        CleanerService(config, client, state, clock=lambda: self.now).run_once()  # type: ignore[arg-type]
        report = validated_report(json.loads(config.report_path.read_text(encoding="utf-8")))
        self.assertIsNotNone(report)  # the cleanup page accepts it
        self.assertEqual(set(_audit(config.state_db_path, "occurred_at")), {(self.now,)})
        return client, report, _audit(config.state_db_path)

    @staticmethod
    def _rows(report: dict) -> list[tuple]:
        columns = ("action", "status", "path", "size", "message")
        return [tuple(action[column] for column in columns) for action in report["actions"]]

    def test_off_makes_only_the_calls_of_a_plain_cycle(self) -> None:
        client, report, audit = self._cycle(self._torrent("done"), retention_enabled=False)
        self.assertEqual(client.calls, ["torrents"])
        self.assertEqual([row[:2] for row in audit], [("delete", "deleted")])
        self.assertEqual((self._rows(report), report["errors"]), (audit, []))

    def test_dry_run_previews_in_the_report_and_the_audit_and_removes_nothing(self) -> None:
        client, report, audit = self._cycle(self._torrent("done"), self._torrent("stalled", progress=0.0), dry_run=True)
        self.assertEqual(client.calls, ["torrents", "trackers done"])  # judged on the list of the cycle
        self.assertEqual(
            [row[:4] for row in audit],
            [
                ("delete", "would_delete", str(normalize_path(self.orphan)), 6),
                ("retention-remove", "refused", str(self.watch_root / "stalled"), 1234),
                ("retention-remove", "would_remove", str(self.watch_root / "done"), 1234),
            ],
        )
        self.assertEqual(self._rows(report), audit)

    def test_live_removals_are_recorded_with_their_rule_and_condition(self) -> None:
        torrent = self._torrent("done")
        elsewhere = self._torrent("elsewhere", self.config_root)  # in no watch root, and judged all the same
        client, report, audit = self._cycle(torrent, elsewhere)
        # What is about to be removed is judged on the list of the cycle first, then on a new one.
        self.assertEqual(client.calls, [
            "torrents", "trackers done", "trackers elsewhere", "torrents", "remove done", "remove elsewhere",
        ])
        self.assertEqual([row[:2] for row in audit[-2:]], [("retention-remove", "removed")] * 2)
        self.assertIn("Example: ratio met", audit[-1][4])
        self.assertEqual(self._rows(report), audit)
        self.assertTrue((torrent.content_path / "movie.mkv").exists())  # not an orphan in this cycle

    def test_the_pass_goes_by_the_clock_of_the_service(self) -> None:
        self.now, added = time.time() + 864000, int(time.time())  # five days active are possible by this clock only
        client, _report, _audit_rows = self._cycle(
            self._torrent("done", added_at=added, completed_at=added, active_time=432000)
        )
        self.assertEqual(client.calls[-1], "remove done")

    def test_a_stopped_pass_leaves_the_cleanup_recorded_and_is_named_in_the_report(self) -> None:
        client, report, audit = self._cycle(self._torrent("a"), self._torrent("b"), lost="trackers b")
        self.assertEqual(client.calls, ["torrents", "trackers a", "trackers b"])
        self.assertFalse(self.orphan.exists())
        self.assertEqual([row[:2] for row in audit], [("delete", "deleted")])
        self.assertEqual(client.audited[0], audit)  # on record before the pass made its first call
        self.assertEqual(self._rows(report), audit)
        self.assertEqual(len(report["errors"]), 1)
        self.assertIn("Unable to connect to qBittorrent", report["errors"][0])

    def test_what_a_pass_removed_before_it_stopped_is_recorded(self) -> None:
        client, report, audit = self._cycle(*map(self._torrent, "abc"), lost="remove b")
        self.assertEqual(client.calls[-2:], ["remove a", "remove b"])
        self.assertEqual(
            [row[:2] for row in audit[1:]], [("retention-remove", "removed"), ("retention-remove", "failed")]
        )
        self.assertEqual((self._rows(report), len(report["errors"])), (audit, 1))

    def test_a_removal_that_cannot_be_audited_is_still_reported(self) -> None:
        class FullStore(StateStore):
            def record_actions(self, actions, now):  # type: ignore[no-untyped-def]
                if any(action.action == "retention-remove" for action in actions):
                    raise sqlite3.OperationalError("database or disk is full")
                super().record_actions(actions, now)

        with self.assertLogs("unraid_cache_cleaner.service", "ERROR") as logs:
            client, report, audit = self._cycle(self._torrent("done"), store=FullStore)
        self.assertEqual(client.calls[-1], "remove done")
        self.assertEqual([row[:2] for row in audit], [("delete", "deleted")])
        self.assertEqual(self._rows(report)[-1][:2], ("retention-remove", "removed"))
        self.assertEqual(report["errors"], ["Retention actions are missing from the audit table: OperationalError"])
        self.assertIn("database or disk is full", logs.output[0])


class ServiceTests(unittest.TestCase):
    def test_dry_run_reports_eligible_files(self) -> None:
        with tempfile.TemporaryDirectory() as tempdir:
            root = Path(tempdir)
            watch_root = root / "data"
            config_root = root / "config"
            watch_root.mkdir()
            config_root.mkdir()
            orphan = watch_root / "orphan.mkv"
            orphan.write_text("orphan")

            config = Config(
                qbittorrent_url="http://qbt:8080",
                qbittorrent_username="admin",
                qbittorrent_password="secret",
                qbittorrent_timeout_seconds=15,
                qbittorrent_verify_tls=True,
                watch_paths=(watch_root,),
                poll_interval_seconds=300,
                orphan_grace_seconds=0,
                min_file_age_seconds=0,
                dry_run=True,
                delete_empty_dirs=True,
                protect_single_file_parent_dirs=True,
                excluded_globs=(),
                state_db_path=config_root / "state.sqlite3",
                report_path=config_root / "last-run.json",
                log_level="INFO",
                plex_duplicate_report_path=config_root / "plex-duplicates.json",
            )
            config.ensure_directories()
            service = CleanerService(config, FakeClient([], watch_root), StateStore(config.state_db_path))

            report = service.run_once()

            self.assertTrue(orphan.exists())
            self.assertEqual(report.eligible_count, 1)
            self.assertEqual(report.actions[0].status, "would_delete")

    def test_deletes_orphans_and_removes_empty_directories(self) -> None:
        with tempfile.TemporaryDirectory() as tempdir:
            root = Path(tempdir)
            watch_root = root / "data"
            config_root = root / "config"
            active_dir = watch_root / "active-release"
            orphan_dir = watch_root / "old-release"
            active_dir.mkdir(parents=True)
            orphan_dir.mkdir(parents=True)
            config_root.mkdir()

            active_file = active_dir / "release.rar"
            orphan_file = orphan_dir / "release.mkv"
            active_file.write_text("tracked")
            orphan_file.write_text("orphan")

            torrent = TorrentRecord(
                torrent_hash="abc",
                name="active-release",
                state="uploading",
                save_path=watch_root,
                content_path=active_dir,
            )
            config = Config(
                qbittorrent_url="http://qbt:8080",
                qbittorrent_username="admin",
                qbittorrent_password="secret",
                qbittorrent_timeout_seconds=15,
                qbittorrent_verify_tls=True,
                watch_paths=(watch_root,),
                poll_interval_seconds=300,
                orphan_grace_seconds=0,
                min_file_age_seconds=0,
                dry_run=False,
                delete_empty_dirs=True,
                protect_single_file_parent_dirs=True,
                excluded_globs=(),
                state_db_path=config_root / "state.sqlite3",
                report_path=config_root / "last-run.json",
                log_level="INFO",
                plex_duplicate_report_path=config_root / "plex-duplicates.json",
            )
            config.ensure_directories()
            service = CleanerService(config, FakeClient([torrent], watch_root), StateStore(config.state_db_path))

            report = service.run_once()

            self.assertFalse(orphan_file.exists())
            self.assertFalse(orphan_dir.exists())
            self.assertTrue(active_file.exists())
            self.assertEqual({action.action for action in report.actions}, {"delete", "rmdir"})

    def test_a_torrent_folder_that_cannot_be_looked_up_stops_the_cycle(self) -> None:
        with tempfile.TemporaryDirectory() as tempdir:
            watch_root, config_root = Path(tempdir) / "data", Path(tempdir) / "config"
            folder = watch_root / "Show.S01"
            folder.mkdir(parents=True)
            config_root.mkdir()
            seeding, orphan = folder / "e01.mkv", watch_root / "orphan.mkv"
            seeding.write_text("seeding")
            orphan.write_text("orphan")
            torrent = TorrentRecord(
                torrent_hash="abc", name="Show.S01", state="uploading", save_path=watch_root, content_path=folder
            )
            config = _config(watch_root, config_root)
            service = CleanerService(config, FakeClient([torrent], watch_root), StateStore(config.state_db_path))

            # The mount fails for a moment, while the plan is made. When the scan lists the folder, it answers again.
            with failing_lookup(folder, times=1), self.assertRaises(OSError) as raised:
                service.run_once()

            self.assertEqual(raised.exception.errno, errno.EIO)
            self.assertTrue(seeding.exists())
            self.assertTrue(orphan.exists())
            self.assertFalse(config.report_path.exists())

    def test_a_watch_root_that_cannot_be_looked_up_stops_the_cycle_and_keeps_every_timer(self) -> None:
        with tempfile.TemporaryDirectory() as tempdir:
            good, failing, config_root = (Path(tempdir) / name for name in ("good", "failing", "config"))
            for folder in (good, failing, config_root):
                folder.mkdir()
            orphans = (good / "a.mkv", failing / "b.mkv")
            for orphan in orphans:
                orphan.write_text("orphan")
            config = _config(good, config_root, watch_paths=(good, failing), orphan_grace_seconds=3600)
            now = [time.time()]
            service = CleanerService(
                config, FakeClient([], good), StateStore(config.state_db_path), clock=lambda: now[0]
            )
            service.run_once()
            now[0] += 3600  # from here on both files are eligible

            with failing_lookup(failing), self.assertRaises(OSError) as raised:
                service.run_once()

            self.assertEqual(raised.exception.errno, errno.EIO)
            self.assertEqual([orphan.exists() for orphan in orphans], [True, True])
            service.run_once()
            self.assertEqual([orphan.exists() for orphan in orphans], [False, False])

    def test_an_eligible_file_that_cannot_be_looked_up_is_not_recorded_as_gone(self) -> None:
        with tempfile.TemporaryDirectory() as tempdir:
            watch_root, config_root = Path(tempdir) / "data", Path(tempdir) / "config"
            watch_root.mkdir()
            config_root.mkdir()
            orphan = watch_root / "orphan.mkv"
            orphan.write_text("orphan")
            config = _config(watch_root, config_root)
            store = StateStore(config.state_db_path)
            service = CleanerService(config, FakeClient([], watch_root), store)
            delete = service._delete_candidate

            # The scan still finds the file. The mount fails when its turn to be deleted comes.
            def delete_while_the_mount_fails(candidate: CandidateRecord) -> ActionRecord:
                with failing_lookup(candidate.path):
                    return delete(candidate)

            with mock.patch.object(service, "_delete_candidate", delete_while_the_mount_fails):
                with self.assertRaises(OSError) as raised:
                    service.run_once()

            self.assertEqual(raised.exception.errno, errno.EIO)
            self.assertTrue(orphan.exists())
            tracked = store.get_eligible_candidates(time.time(), orphan_grace_seconds=0, min_file_age_seconds=0)
            self.assertEqual([candidate.path for candidate in tracked], [orphan])

    def test_excluded_globs_keep_non_torrent_files(self) -> None:
        with tempfile.TemporaryDirectory() as tempdir:
            root = Path(tempdir)
            watch_root = root / "data"
            config_root = root / "config"
            logs_dir = watch_root / "logs"
            logs_dir.mkdir(parents=True)
            config_root.mkdir()

            excluded_file = logs_dir / "script.log"
            orphan_file = watch_root / "orphan.mkv"
            excluded_file.write_text("keep")
            orphan_file.write_text("delete")

            config = Config(
                qbittorrent_url="http://qbt:8080",
                qbittorrent_username="admin",
                qbittorrent_password="secret",
                qbittorrent_timeout_seconds=15,
                qbittorrent_verify_tls=True,
                watch_paths=(watch_root,),
                poll_interval_seconds=300,
                orphan_grace_seconds=0,
                min_file_age_seconds=0,
                dry_run=True,
                delete_empty_dirs=True,
                protect_single_file_parent_dirs=True,
                excluded_globs=("script.log",),
                state_db_path=config_root / "state.sqlite3",
                report_path=config_root / "last-run.json",
                log_level="INFO",
                plex_duplicate_report_path=config_root / "plex-duplicates.json",
            )
            config.ensure_directories()
            service = CleanerService(config, FakeClient([], watch_root), StateStore(config.state_db_path))

            report = service.run_once()

            self.assertEqual(report.eligible_count, 1)
            self.assertEqual(report.actions[0].path, normalize_path(orphan_file))
            self.assertNotEqual(report.actions[0].path, normalize_path(excluded_file))


if __name__ == "__main__":
    unittest.main()
