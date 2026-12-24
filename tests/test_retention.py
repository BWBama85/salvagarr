"""Seeding-retention tests: the per-torrent verdict (#160), whose data a torrent has (#218), which of
qBittorrent's figures count (#219), and the pass over a cycle's torrents (#220)."""

from __future__ import annotations

import dataclasses
import os
import sys
import tempfile
import unittest
import urllib.error
from pathlib import Path
from typing import Optional

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from unraid_cache_cleaner.config import Config
from unraid_cache_cleaner.models import ActionRecord, TorrentRecord
from unraid_cache_cleaner.qbittorrent import QbittorrentClient, QbittorrentClientError
from unraid_cache_cleaner.retention import (
    BY_NONE,
    BY_RATIO,
    BY_SEED_TIME,
    ELIGIBLE,
    NOT_YET,
    REFUSED,
    RetentionPass,
    RetentionRule,
    RetentionVerdict,
    UnlocatedData,
    counted_ratio,
    counted_seeding_time,
    data_sharers,
    judge,
    unreliable,
)

DAY = 86400
BUFFER = 14400
ADDED = 1_700_000_000
NOW = ADDED + 1000 * DAY
PASSKEY = "0123456789abcdef"

DARKPEERS = RetentionRule("Darkpeers", frozenset({"darkpeers.org"}), 6 * DAY, 1.0)
TORRENTLEECH = RetentionRule(
    "TorrentLeech", frozenset({"tracker.torrentleech.org", "tracker.tleechreload.org"}), 7 * DAY, 1.0
)
IPTORRENTS = RetentionRule(
    "iPTorrents",
    frozenset({"routing.bgp.technology", "ssl.empirehost.me", "localhost.stackoverflow.tech"}),
    14 * DAY,
    1.0,
)
RULES = (DARKPEERS, TORRENTLEECH, IPTORRENTS)
PSEUDO_ENTRIES = ("** [DHT] **", "** [PeX] **", "** [LSD] **")


def _announce(*hosts: str) -> tuple[str, ...]:
    return tuple(f"https://{host}/{PASSKEY}/announce" for host in hosts)


def _judge(*urls: str, **facts: object) -> RetentionVerdict:
    """The verdict for a finished Darkpeers torrent nowhere near its obligation, except ``facts``."""

    given: dict[str, object] = dict(progress=1.0, seeding_time=3600, ratio=0.5, rules=RULES)
    given.update(facts)
    announce_urls = urls or _announce("darkpeers.org")
    return judge(announce_urls=announce_urls, seed_buffer_seconds=BUFFER, **given)  # type: ignore[arg-type]


class ObligationTests(unittest.TestCase):
    def test_seed_time_is_met_exactly_at_the_days_plus_the_buffer(self) -> None:
        for rule, days in ((DARKPEERS, 6), (TORRENTLEECH, 7), (IPTORRENTS, 14)):
            for host in sorted(rule.hosts):
                with self.subTest(rule=rule.name, host=host):
                    early = _judge(*_announce(host), seeding_time=days * DAY + BUFFER - 1)
                    self.assertEqual((early.status, early.condition), (NOT_YET, BY_NONE))
                    met = _judge(*_announce(host), seeding_time=days * DAY + BUFFER)
                    self.assertEqual((met.status, met.condition), (ELIGIBLE, BY_SEED_TIME))
                    self.assertEqual(met.rule, rule.name)

    def test_ratio_is_met_exactly_at_the_minimum_with_no_buffer(self) -> None:
        self.assertEqual(_judge(ratio=0.999).status, NOT_YET)
        met = _judge(ratio=1.0, seeding_time=3600)
        self.assertEqual((met.status, met.condition), (ELIGIBLE, BY_RATIO))
        self.assertEqual(_judge(ratio=1.0, seeding_time=0).status, ELIGIBLE)

    def test_a_verdict_carries_every_fact_that_explains_it(self) -> None:
        self.assertEqual(
            _judge(*_announce("tracker.torrentleech.org"), seeding_time=8 * DAY, ratio=0.25),
            RetentionVerdict(ELIGIBLE, "TorrentLeech", 8 * DAY, 0.25, "seed time", ""),
        )
        self.assertEqual(
            _judge(*_announce("tracker.example"), seeding_time=8 * DAY, ratio=2.0),
            RetentionVerdict(REFUSED, None, 8 * DAY, 2.0, "none", "announce host in no rule: tracker.example"),
        )

    def test_a_torrent_on_two_trackers_owes_the_longer_seed_time(self) -> None:
        both = _announce("tracker.torrentleech.org", "ssl.empirehost.me")
        for urls in (both, both[::-1]):
            for rules in (RULES, RULES[::-1]):
                with self.subTest(urls=urls, rules=[rule.name for rule in rules]):
                    seven_days = _judge(*urls, rules=rules, seeding_time=7 * DAY + BUFFER)
                    self.assertEqual((seven_days.status, seven_days.rule), (NOT_YET, "iPTorrents"))
                    self.assertEqual(_judge(*urls, rules=rules, seeding_time=14 * DAY + BUFFER).status, ELIGIBLE)

    def test_a_torrent_on_two_trackers_owes_the_higher_ratio(self) -> None:
        # The tracker with the shorter seed time asks for the higher ratio: meeting only the other
        # tracker's ratio would still be a hit-and-run there.
        strict = RetentionRule("Strict", frozenset({"strict.example"}), 3 * DAY, 2.0)
        urls = _announce("darkpeers.org", "strict.example")
        for rules in ((DARKPEERS, strict), (strict, DARKPEERS)):
            with self.subTest(rules=[rule.name for rule in rules]):
                self.assertEqual(_judge(*urls, rules=rules, ratio=1.5).status, NOT_YET)
                met = _judge(*urls, rules=rules, ratio=2.0)
                self.assertEqual((met.condition, met.rule), (BY_RATIO, "Strict"))
                by_time = _judge(*urls, rules=rules, ratio=2.0, seeding_time=6 * DAY + BUFFER)
                self.assertEqual((by_time.condition, by_time.rule), (BY_SEED_TIME, "Darkpeers"))


class RefusalTests(unittest.TestCase):
    def assertRefused(self, verdict: RetentionVerdict, reason: str) -> None:
        self.assertEqual((verdict.status, verdict.condition), (REFUSED, BY_NONE))
        self.assertIn(reason, verdict.reason)
        self.assertNotIn(PASSKEY, repr(verdict))

    def test_an_incomplete_torrent_is_refused_whatever_else_it_has(self) -> None:
        for progress in (0, 0.0, 0.5, 0.999999):
            with self.subTest(progress=progress):
                self.assertRefused(_judge(progress=progress, seeding_time=522 * DAY, ratio=9.0), "incomplete")

    def test_a_progress_that_cannot_be_read_is_never_complete(self) -> None:
        for progress in (None, float("nan"), float("inf"), -1, 1.5, True, "1.0"):
            with self.subTest(progress=progress):
                self.assertRefused(_judge(progress=progress, ratio=9.0), "unreadable progress")

    def test_an_announce_host_in_no_rule_is_refused_by_name(self) -> None:
        self.assertRefused(_judge(*_announce("tracker.example"), ratio=9.0), "tracker.example")
        # Beside a host that does match, its obligation is still unknown.
        mixed = _judge(*_announce("darkpeers.org", "b.example", "a.example"), ratio=9.0)
        self.assertEqual((mixed.status, mixed.reason), (REFUSED, "announce host in no rule: a.example, b.example"))
        self.assertRefused(_judge(rules=(), ratio=9.0), "darkpeers.org")

    def test_without_a_tracker_there_is_no_usable_announce_list(self) -> None:
        for urls in ((), PSEUDO_ENTRIES, PSEUDO_ENTRIES[:1]):
            with self.subTest(urls=urls):
                verdict = judge(
                    progress=1.0, seeding_time=99 * DAY, ratio=9.0, announce_urls=urls, rules=RULES,
                    seed_buffer_seconds=BUFFER,
                )
                self.assertRefused(verdict, "no usable announce list")
        self.assertEqual(_judge(*PSEUDO_ENTRIES, *_announce("darkpeers.org"), ratio=1.0).status, ELIGIBLE)

    def test_an_announce_url_without_a_plain_host_name_is_refused_and_not_quoted(self) -> None:
        for url in (
            "", "** [I2P] **", f"**broken-tracker/{PASSKEY}", f"darkpeers.org/{PASSKEY}", f"https:///{PASSKEY}",
            *(f"https://tracker.example{text}{PASSKEY}/announce" for text in "\\ \t\r\n%,;&:\u212a"),
            f"https://[2001:db8::1]/{PASSKEY}", f"https://[2001:db8::1:{PASSKEY}]/announce",
            f"https://user@{PASSKEY}@tracker.example/announce", f"{PASSKEY} https://darkpeers.org/announce",
        ):
            with self.subTest(url=url):
                self.assertRefused(_judge(*_announce("darkpeers.org"), url, ratio=9.0), "no readable host name")

    def test_a_seed_time_or_ratio_that_cannot_be_read_is_refused(self) -> None:
        for bad in (None, -1, -0.5, float("nan"), float("inf"), float("-inf"), True, "9"):
            with self.subTest(bad=bad):
                # The other value alone would have met the obligation.
                self.assertRefused(_judge(seeding_time=bad, ratio=9.0), "unreadable seeding_time")
                self.assertRefused(_judge(seeding_time=99 * DAY, ratio=bad), "unreadable ratio")


class HostMatchingTests(unittest.TestCase):
    def test_only_the_host_of_the_announce_url_is_compared_in_any_case(self) -> None:
        for url in (
            "https://darkpeers.org/announce",
            f"HTTPS://DarkPeers.ORG:2096/{PASSKEY}/announce",
            f"udp://darkpeers.org:6969/announce?passkey={PASSKEY}",
            f"wss://{PASSKEY}:x@darkpeers.org",
            "http://darkpeers.org/tracker.torrentleech.org/announce",
        ):
            with self.subTest(url=url):
                self.assertEqual(_judge(url, ratio=1.0).rule, "Darkpeers")
        shouting = RetentionRule("Darkpeers", frozenset({"DARKPEERS.ORG"}), 6 * DAY, 1.0)
        self.assertEqual(_judge(ratio=1.0, rules=(shouting,)).status, ELIGIBLE)

    def test_a_host_that_only_resembles_a_listed_one_is_unknown(self) -> None:
        for host in (
            "www.darkpeers.org", "notdarkpeers.org", "darkpeers.org.example", "torrentleech.org",
            "iptorrents.com", "tracker.iptorrents.com",
        ):
            with self.subTest(host=host):
                verdict = _judge(*_announce(host), ratio=9.0)
                self.assertEqual((verdict.status, verdict.reason), (REFUSED, f"announce host in no rule: {host}"))


def _torrent(name: str, **facts: object) -> TorrentRecord:
    """A finished torrent that has met its obligation by seed time, except for ``facts``.

    It has uploaded ten times its size, so that no lower ratio counts than the one given.
    """

    given: dict[str, object] = dict(
        torrent_hash=f"id-{name}", name=name, state="stalledUP", save_path=Path("/data"),
        content_path=Path("/data") / name, progress=1.0, size=1234, total_size=1234,
        ratio=0.5, uploaded=12340, seeding_time=99 * DAY, active_time=999 * DAY, added_at=ADDED, completed_at=ADDED,
    )
    given.update(facts)
    return TorrentRecord(**given)  # type: ignore[arg-type]


class DataSharerTests(unittest.TestCase):
    """Whose data a torrent has (#218)."""

    def _sharers(self, *torrents: TorrentRecord) -> list[Optional[str]]:
        """For each torrent, the name of the one it is said to share its data with."""

        return [sharer and sharer.name for sharer in data_sharers(torrents)]

    def test_equal_and_nested_content_paths_are_shared_whatever_the_other_torrent_is(self) -> None:
        for path in ("/data/show", "/data/show/", "/data/x/../show", "/data/show/e01.mkv", "/data", "/"):
            for facts in ({}, {"progress": 0.4, "state": "downloading"}, {"state": "error"}):
                with self.subTest(path=path, facts=facts):
                    show, twin = _torrent("show"), _torrent("twin", content_path=Path(path), **facts)
                    self.assertEqual(self._sharers(show, twin), ["twin", "show"])
                    self.assertEqual(self._sharers(twin, show), ["show", "twin"])

    def test_no_torrent_is_named_as_its_own_sharer(self) -> None:
        same = [_torrent("show", torrent_hash=f"id-{n}") for n in (1, 2, 3)]
        sharers = data_sharers([*same, _torrent("alone")])
        self.assertEqual([sharer and sharer.torrent_hash for sharer in sharers], ["id-2", "id-1", "id-1", None])

    def test_a_neighbour_shares_nothing(self) -> None:
        names = ("show", "show.extras", "Show", "sho")  # none of them is here, as on a mount only qBittorrent has
        self.assertEqual(self._sharers(*map(_torrent, names)), [None] * 4)

    def test_a_symbolic_link_does_not_hide_shared_data(self) -> None:
        with tempfile.TemporaryDirectory() as tempdir:
            real, folder, alias = Path(tempdir, "real"), Path(tempdir, "folder"), Path(tempdir, "alias")
            (real / "sub").mkdir(parents=True)
            folder.mkdir()
            os.symlink(real / "sub", folder / "link")
            os.symlink(Path(tempdir, "elsewhere"), folder / "gone")
            os.symlink(folder, alias)
            (folder / "sub").mkdir()
            os.symlink(folder / "sub", Path(tempdir, "alias to sub"))
            os.symlink("../../real/sub", folder / "sub" / "link")
            os.symlink(folder / "link", Path(tempdir, "alias to link"))
            os.symlink(".", folder / "here")
            os.symlink("/", folder / "root")
            (folder / "file.mkv").touch()
            for one, other in (
                (folder / "a.mkv", alias / "a.mkv"),
                (folder, folder / "link" / "a.mkv"),
                (folder, alias / "link" / "a.mkv"),  # through the folder, which neither end of the path shows
                (folder, Path(tempdir, "alias to sub", "link", "a.mkv")),
                (folder, Path(tempdir, "alias to link", "a.mkv")),
                (folder / "here", alias),
                (folder / "root", Path("/data")),
                (real / "sub", folder / "link" / "a.mkv"),
                (real, folder / "link" / "a.mkv"),
                (Path(tempdir, "elsewhere"), folder / "gone"),  # a link to what is not there (yet)
                (folder / "file.mkv", folder / "file.mkv" / "file.mkv"),  # nor can anything be below a file
                (folder, folder / ("x" * 256)),  # or under a name this long
            ):
                with self.subTest(one=one, other=other):
                    pair = _torrent("a", content_path=one), _torrent("b", content_path=other)
                    self.assertEqual(self._sharers(*pair), ["b", "a"])
            beside = _torrent("a", content_path=real / "other"), _torrent("b", content_path=folder / "link" / "a.mkv")
            self.assertEqual(self._sharers(*beside), [None, None])

    def _assert_unlocated(self, reason: str, **facts: object) -> None:
        """One torrent whose data cannot be located leaves no answer about any other."""

        for torrents in ((_torrent("done"), _torrent("other", **facts)), (_torrent("other", **facts),)):
            with self.assertRaises(UnlocatedData) as raised:
                data_sharers(torrents)
            self.assertIn(reason, str(raised.exception))

    def test_a_torrent_that_may_not_be_where_it_is_listed_is_not_located(self) -> None:
        # Its data can already be where another torrent, which shares it, was moved a moment ago. A restart cuts
        # such a relocation short: what still waited is checked, and then misses its files.
        for state, progress in (("moving", 1.0), ("moving", 0.99), ("checkingResumeData", 0.0), ("missingFiles", 0.0)):
            with self.subTest(state=state, progress=progress):
                self._assert_unlocated(f"other as {state}", state=state, progress=progress)

    def test_a_content_path_that_was_not_reported_is_no_place(self) -> None:
        reason = "no usable content path for other"
        self._assert_unlocated(reason, content_path=Path("relative"))
        for size, total_size in ((1234, 1234), (None, None), (0, 1234)):
            with self.subTest(size=size, total_size=total_size):
                self._assert_unlocated(reason, content_path_reported=False, size=size, total_size=total_size)

    def test_a_torrent_without_metadata_is_taken_to_be_where_its_name_points(self) -> None:
        # It has no data yet, and qBittorrent reports no path for it: the client's guess is all there is.
        waiting = dict(state="metaDL", progress=0.0, size=0, total_size=None, content_path_reported=False)
        self.assertEqual(self._sharers(_torrent("magnet", **waiting), _torrent("done")), [None, None])
        there = _torrent("magnet", content_path=Path("/data/done"), **waiting)
        self.assertEqual(self._sharers(there, _torrent("done")), ["done", "magnet"])

    def test_a_loop_of_links_cannot_be_followed(self) -> None:
        with tempfile.TemporaryDirectory() as tempdir:
            os.symlink("loop", Path(tempdir, "loop"))
            for path in (Path(tempdir, "loop"), Path(tempdir, "loop", "show")):
                with self.subTest(path=path):
                    self._assert_unlocated("the content path of other cannot be followed: ", content_path=path)

    @unittest.skipIf(os.geteuid() == 0, "root can look into every folder")
    def test_a_folder_the_cleaner_may_not_enter_cannot_be_followed(self) -> None:
        with tempfile.TemporaryDirectory() as tempdir:
            private = Path(tempdir, "private")
            private.mkdir()
            os.symlink("/data", private / "link")
            os.symlink("private/../show", Path(tempdir, "in and out"))
            os.symlink("private/.", Path(tempdir, "into"))
            private.chmod(0)
            try:
                for path in (private / "link" / "done", Path(tempdir, "in and out", "done"), Path(tempdir, "into")):
                    with self.subTest(path=path):
                        self._assert_unlocated("Permission denied", content_path=path)
            finally:
                private.chmod(0o700)


class ListedFiguresTests(unittest.TestCase):
    """What qBittorrent's torrent list says about a finished torrent, and how far it goes (#219)."""

    def test_a_finished_torrent_at_rest_gives_no_reason_to_refuse_it(self) -> None:
        for state in ("uploading", "stalledUP", "queuedUP", "forcedUP", "pausedUP", "stoppedUP"):
            with self.subTest(state=state):
                self.assertIsNone(unreliable(_torrent("one", state=state), NOW))
        self.assertIsNone(unreliable(_torrent("empty files", size=0, total_size=0), NOW))

    def test_any_other_state_does(self) -> None:
        # A check reports its own progress, so 0.4 here does not mean an incomplete torrent.
        for state, progress in (("checkingUP", 0.4), ("checkingUP", 1.0), ("checkingDL", 0.4), ("error", 1.0),
                                ("moving", 1.0), ("missingFiles", 1.0), ("unknown", 1.0)):
            with self.subTest(state=state, progress=progress):
                reason = unreliable(_torrent("one", state=state, progress=progress), NOW)
                self.assertEqual(reason, f"state {state!r} is not that of a finished torrent at rest")

    def test_an_incomplete_torrent_is_left_to_the_verdict(self) -> None:
        for state in ("downloading", "stalledDL", "stoppedDL", "error", "missingFiles"):
            with self.subTest(state=state):
                torrent = _torrent("one", state=state, progress=0.99, size=10, completed_at=-1)
                self.assertIsNone(unreliable(torrent, NOW))

    def test_deselected_files_do(self) -> None:
        for size, total_size in ((1234, 5678), (0, 1234), (None, 1234), (1234, None), (None, None)):
            with self.subTest(size=size, total_size=total_size):
                reason = unreliable(_torrent("one", size=size, total_size=total_size), NOW)
                self.assertEqual(reason, f"selected size {size} is not the total size {total_size}")

    def _assert_times(self, usable: bool, **times: object) -> None:
        given = {"added_at": ADDED, "completed_at": ADDED, "active_time": 999 * DAY, **times}
        reason = unreliable(_torrent("one", **given), NOW)
        shown = "added {added_at!r}, complete {completed_at!r}, active {active_time!r}".format(**given)
        self.assertEqual(reason, None if usable else f"no usable times ({shown})")

    def test_times_that_are_missing_or_no_numbers_do(self) -> None:
        for name in ("added_at", "completed_at", "active_time"):
            for bad in (None, -1, float("nan"), float("inf"), True, "9"):
                with self.subTest(name=name, bad=bad):
                    self._assert_times(False, **{name: bad})
        self._assert_times(False, added_at=0)
        self._assert_times(False, completed_at=0)
        self._assert_times(True, active_time=0)

    def test_times_that_cannot_be_do(self) -> None:
        latest = NOW + 3600  # the clock of qBittorrent's host may be a little ahead of this one
        for usable, times in (
            (True, dict(completed_at=ADDED)), (False, dict(completed_at=ADDED - 1)),
            (True, dict(added_at=NOW - DAY, completed_at=latest, active_time=DAY)),
            (False, dict(added_at=NOW - DAY, completed_at=latest + 1, active_time=DAY)),
            # Set forward while qBittorrent runs, that clock adds the jump to the active time (and to the seed time).
            (True, dict(added_at=NOW - DAY, completed_at=NOW - DAY, active_time=DAY + 3600)),
            (False, dict(added_at=NOW - DAY, completed_at=NOW - DAY, active_time=DAY + 3601)),
            (False, dict(added_at=NOW - DAY, completed_at=NOW, active_time=3000 * DAY)),
        ):
            with self.subTest(**times):
                self._assert_times(usable, **times)

    def _counted(self, **facts: object) -> object:
        return counted_seeding_time(_torrent("one", **facts))

    def test_seed_time_from_before_the_torrent_was_complete_does_not_count(self) -> None:
        # One episode was selected and seeded for 99 days, then the rest of the season: its tracker starts there.
        # qBittorrent's count goes on, and at once passes a limit of its own that stops the torrent.
        for early in (0, 1, 3600, 99 * DAY, 522 * DAY):
            for since in (0, 60, 7 * DAY):
                for state in ("stoppedUP", "stalledUP"):
                    with self.subTest(early=early, since=since, state=state):
                        facts = dict(state=state, completed_at=ADDED + early, seeding_time=early + since)
                        self.assertEqual(self._counted(**facts), since)
        self.assertEqual(self._counted(completed_at=ADDED + DAY, seeding_time=60), 0)  # never below zero

    def test_no_more_seed_time_counts_than_the_torrent_was_active(self) -> None:
        # With libtorrent 2.0.11, a recheck of a stopped torrent counts all the time since it was started as seeding.
        for early in (0, 30 * DAY):  # a download that was active all the time before it was complete
            for since in (0, DAY):
                with self.subTest(early=early, since=since):
                    facts = dict(completed_at=ADDED + early, active_time=early + since, seeding_time=early + 90 * DAY)
                    self.assertEqual(self._counted(**facts), since)

    def test_a_seed_time_that_cannot_be_read_is_left_to_the_verdict(self) -> None:
        for bad in (None, -1, "9"):
            with self.subTest(bad=bad):
                self.assertEqual(self._counted(seeding_time=bad), bad)

    def test_no_higher_ratio_counts_than_the_uploaded_bytes_over_the_size(self) -> None:
        for ratio, uploaded, counts in (
            (1.0, 100, 0.1),  # nine tenths of it were there when it was added again
            (9.99, 999, 0.999), (1.5, 0, 0), (1.0, 1000, 1.0), (0.999, 1000, 0.999), (1.0, 5000, 1.0), (0, 0, 0),
            (11.0, 1100, 1.1), (0.9, 90, 0.09), (0.05, 100, 0.05),  # a rule can ask for more than 1.0, or for less
        ):
            with self.subTest(ratio=ratio, uploaded=uploaded):
                torrent = _torrent("one", ratio=ratio, uploaded=uploaded, size=1000, total_size=1000)
                self.assertEqual(counted_ratio(torrent), counts)
        self.assertEqual(counted_ratio(_torrent("empty files", ratio=0, uploaded=0, size=0, total_size=0)), 0)


CONFIG = Config(
    "http://qbt:8080", "u", "p", 15, True, (Path("/data"),), 300, 0, 0, False, True, True, (),
    Path("/config/s.sqlite3"), Path("/config/r.json"), "INFO", retention_enabled=True, retention_rules=RULES,
)


class _BrokenOpener:
    def __init__(self, failure: Exception) -> None:
        self._failure = failure

    def open(self, request: object, timeout: float) -> None:
        raise self._failure


def _client_error(failure: Exception) -> QbittorrentClientError:
    """What the real client raises when its request ends in ``failure``."""

    client = QbittorrentClient("http://qbt:8080", "u", "p")
    client._opener = _BrokenOpener(failure)  # type: ignore[assignment]
    try:
        client.login()
    except QbittorrentClientError as exc:
        return exc
    raise AssertionError("the client raised nothing")


NO_REPLY = _client_error(TimeoutError("timed out"))
NOT_SENT = _client_error(urllib.error.URLError("refused"))


def _bugs() -> list[Exception]:
    """Exceptions nobody expects, with a text that must not be repeated."""

    return [kind(f"https://tracker.example/{PASSKEY}/announce") for kind in (KeyError, RuntimeError, OSError)]


def _http_error(status: int) -> QbittorrentClientError:
    return QbittorrentClientError(f"HTTP {status} from qBittorrent", status_code=status)


class FakeClient:
    """Answers tracker lists (Darkpeers' unless told otherwise) and removals, and records every call in order.

    ``torrents`` is the list qBittorrent has when the pass asks for a new one, or the error it gets.
    """

    def __init__(self, trackers: object = None, removals: object = None, torrents: object = None) -> None:
        self._trackers, self._removals = dict(trackers or {}), dict(removals or {})  # type: ignore[call-overload]
        self.torrents = torrents
        self.calls: list[tuple[str, str]] = []

    @property
    def asked(self) -> list[str]:
        return [name for call, name in self.calls if call == "trackers"]

    @property
    def removed(self) -> list[str]:
        return [name for call, name in self.calls if call == "remove"]

    def fetch_torrents(self) -> list[TorrentRecord]:
        self.calls.append(("list", ""))
        if isinstance(self.torrents, Exception):
            raise self.torrents
        return self.torrents  # type: ignore[return-value]

    def fetch_trackers(self, torrent_hash: str) -> tuple[str, ...]:
        name = torrent_hash.partition("id-")[2]  # nothing, for a name passed as the hash
        self.calls.append(("trackers", name))
        answer = self._trackers.get(name, PSEUDO_ENTRIES + _announce("darkpeers.org"))
        if isinstance(answer, Exception):
            raise answer
        return answer

    def remove_torrent(self, torrent_hash: str) -> None:
        name = torrent_hash.partition("id-")[2]
        self.calls.append(("remove", name))
        if name in self._removals:
            raise self._removals[name]


class RetentionPassTests(unittest.TestCase):
    def _run(self, client: FakeClient, *torrents: TorrentRecord, **config: object):
        """The pass's outcomes as ``{torrent name: status}``, with its actions, errors and log lines."""

        settings = dataclasses.replace(CONFIG, **config)  # type: ignore[arg-type]
        if client.torrents is None:  # nothing changed since the pass was given its list
            client.torrents = list(torrents)
        retention = RetentionPass(client, settings, lambda: NOW)  # type: ignore[arg-type]
        with self.assertLogs("unraid_cache_cleaner.retention", "INFO") as logs:
            actions, errors = retention.run(torrents)
        self.assertTrue(all(action.action == "retention-remove" for action in actions))
        self.assertNotIn(PASSKEY, repr((actions, errors, logs.output)))
        outcomes = {action.message.split(":")[0]: action.status for action in actions}
        self.assertEqual(len(outcomes), len(actions))  # one outcome per torrent
        return outcomes, actions, errors, logs.output

    def test_disabled_makes_no_call_and_no_action(self) -> None:
        client = FakeClient()
        config = dataclasses.replace(CONFIG, retention_enabled=False)
        self.assertEqual(RetentionPass(client, config).run([_torrent("done")]), ([], []))  # type: ignore[arg-type]
        self.assertEqual(client.calls, [])

    def test_dry_run_reports_and_never_removes(self) -> None:
        client = FakeClient()
        outcomes, _actions, errors, logs = self._run(client, _torrent("a"), _torrent("b"), dry_run=True)
        self.assertEqual((outcomes, errors), (dict.fromkeys("ab", "would_remove"), []))
        self.assertTrue(logs[0].startswith("INFO:unraid_cache_cleaner.retention:Retention would_remove a: "), logs[0])
        self.assertEqual(client.calls, [("trackers", "a"), ("trackers", "b")])

    def test_a_met_obligation_is_removed_and_explained(self) -> None:
        strict = RetentionRule("Strict", frozenset({"strict.example"}), 3 * DAY, 2.0)
        client = FakeClient(
            {"b": _announce("tracker.torrentleech.org"), "c": _announce("darkpeers.org", "strict.example")}
        )
        renamed = _torrent("a", content_path=Path("/data/A/a.mkv"))
        torrents = renamed, _torrent("b", seeding_time=3600, ratio=1.0), _torrent("c", seeding_time=60, ratio=2.0)
        _outcomes, actions, errors, logs = self._run(client, *torrents, retention_rules=(*RULES, strict))
        self.assertEqual((client.removed, errors), (["a", "b", "c"], []))
        self.assertEqual(actions, [
            ActionRecord(Path("/data/A/a.mkv"), "retention-remove", "removed", 1234,
                         "a: Darkpeers: seed time met (hash=id-a, seeding_time=8553600, ratio=0.5)"),
            ActionRecord(Path("/data/b"), "retention-remove", "removed", 1234,
                         "b: TorrentLeech: ratio met (hash=id-b, seeding_time=3600, ratio=1.0)"),
            ActionRecord(Path("/data/c"), "retention-remove", "removed", 1234,
                         "c: Strict: ratio met (hash=id-c, seeding_time=60, ratio=2.0)"),
        ])
        self.assertEqual(logs[0], f"INFO:unraid_cache_cleaner.retention:Retention removed {actions[0].message}")

    def test_what_cannot_be_judged_is_refused_and_logged_with_its_reason(self) -> None:
        mixed = _announce("tracker.torrentleech.org", "tracker.example", "tracker.tleechreload.org")
        client = FakeClient({"unknown": PSEUDO_ENTRIES + mixed, "none": PSEUDO_ENTRIES})
        reasons = {
            "stalled": "incomplete (progress 0.0)", "unknown": "announce host in no rule: tracker.example",
            "none": "no usable announce list", "ratio": "unreadable ratio (None)",
            "uploads": "unreadable uploaded (None)",
            "timeless": "unreadable seeding_time (None)", "negative": "unreadable seeding_time (-1)",
            "partial": "selected size 1234 is not the total size 5678", "checked": "state 'checkingUP' is not",
            "over": "unreadable progress (1.5)",
            # By the clock the pass was given: by today's, it can have been active for that long.
            "jumped": f"no usable times (added {ADDED}, complete {ADDED}, active {1001 * DAY})",
        }
        outcomes, actions, errors, logs = self._run(
            client,
            _torrent("stalled", progress=0.0, seeding_time=522 * DAY, ratio=9.0, state="stalledDL"),
            _torrent("unknown"), _torrent("none"), _torrent("ratio", ratio=None), _torrent("uploads", uploaded=None),
            _torrent("timeless", seeding_time=None), _torrent("negative", seeding_time=-1),
            _torrent("partial", total_size=5678), _torrent("checked", state="checkingUP", progress=0.4),
            _torrent("over", progress=1.5), _torrent("jumped", active_time=1001 * DAY, ratio=9.0),
        )
        self.assertEqual((outcomes, errors), (dict.fromkeys(reasons, "refused"), []))
        for (name, reason), action, line in zip(reasons.items(), actions, logs):
            with self.subTest(name=name):
                self.assertIn(reason, action.message)
                self.assertTrue(line.startswith("WARNING:") and name in line and reason in line, line)
        self.assertTrue(actions[0].message.endswith(f"(hash=id-stalled, seeding_time={522 * DAY}, ratio=9.0)"))
        # What anything but its trackers rules out costs no call.
        self.assertEqual(client.calls, [("trackers", "unknown"), ("trackers", "none")])

    def test_only_the_seed_time_that_is_certain_counts_and_the_record_shows_both(self) -> None:
        needed = 6 * DAY + BUFFER
        for since, removed in ((needed - 1, []), (needed, ["pack"])):
            with self.subTest(since=since):
                client = FakeClient()
                pack = _torrent("pack", completed_at=ADDED + 90 * DAY, seeding_time=90 * DAY + since)
                _outcomes, actions, *_rest = self._run(client, pack)
                self.assertEqual(client.removed, removed)
                figures = f"(hash=id-pack, seeding_time={90 * DAY + needed}, counted={needed}, ratio=0.5)"
                self.assertTrue(all(figures in action.message for action in actions))
        # By its ratio it goes all the same. A refusal has qBittorrent's figure too, and the other one once it is known.
        late = dict(completed_at=ADDED + DAY, seeding_time=60)
        met, unknown = _torrent("ratio", ratio=1.0, **late), _torrent("unknown", **late)
        client = FakeClient({"unknown": _announce("tracker.example")})
        _outcomes, actions, *_rest = self._run(client, met, unknown, _torrent("shut", state="error", **late))
        shown = {action.message.split(":")[0]: action.message.partition("seeding_time=")[2] for action in actions}
        self.assertEqual(shown, {
            "ratio": "60, counted=0, ratio=1.0)", "unknown": "60, counted=0, ratio=0.5)", "shut": "60, ratio=0.5)",
        })

    def test_a_ratio_that_rests_on_lost_download_counters_does_not_count_as_met(self) -> None:
        for ratio, uploaded, removed in (
            (1.0, 100, False), (9.99, 999, False),  # qBittorrent remembers downloading a tenth of it
            (0.999, 1000, False), (1.0, 1000, True), (0.999, 5000, False), (1.0, 5000, True),
        ):
            with self.subTest(ratio=ratio, uploaded=uploaded):
                client = FakeClient()
                torrent = _torrent("again", ratio=ratio, uploaded=uploaded, size=1000, total_size=1000, seeding_time=60)
                outcomes, _actions, errors, logs = self._run(client, torrent)
                self.assertEqual((outcomes, errors), ({"again": "removed"} if removed else {}, []))
                self.assertEqual(client.removed, ["again"] if removed else [])
                self.assertIn(f" refused=0 not_yet={int(not removed)} left=0 ", logs[-1])

    def test_the_record_shows_qbittorrents_ratio_and_the_lower_one_that_counted(self) -> None:
        lost = dict(ratio=1.0, uploaded=100, size=1000, total_size=1000)
        client = FakeClient({"unknown": _announce("tracker.example")})
        outcomes, actions, *_rest = self._run(
            client, _torrent("time", **lost), _torrent("unknown", **lost), _torrent("shut", state="error", **lost),
            _torrent("idle", ratio=0, uploaded=0),  # nobody ever wanted it: that is known, and not refused
        )
        self.assertEqual(outcomes, {"time": "removed", "unknown": "refused", "shut": "refused", "idle": "removed"})
        shown = {action.message.split(":")[0]: action.message.partition(", ratio=")[2] for action in actions}
        self.assertEqual(
            shown, {"time": "1.0, counted=0.1)", "unknown": "1.0, counted=0.1)", "shut": "1.0)", "idle": "0)"}
        )

    def test_what_changed_since_the_list_was_fetched_is_judged_anew(self) -> None:
        # The cycle can extract an archive for an hour after it fetched the list it hands over.
        again = dict(added_at=ADDED + DAY, completed_at=ADDED + DAY, ratio=1.0)
        changes = (
            ("shares data with twin", [_torrent("done"), _torrent("twin", content_path=Path("/data/done"))]),
            ("state 'checkingUP' is not", [_torrent("done", state="checkingUP")]),
            ("no longer in qBittorrent", []),
            ("no longer in qBittorrent", [_torrent("done", **again)]),  # the trackers asked for were the old one's
            ("", [_torrent("done", seeding_time=60)]),  # not yet, by figures that went back
        )
        for reason, now in changes:
            with self.subTest(reason=reason, now=len(now)):
                client = FakeClient(torrents=[*now, _torrent("other", content_path=Path("/moved/other"))])
                outcomes, actions, errors, logs = self._run(client, _torrent("done"), _torrent("other"))
                # No request that could fail, or take time, stands between the new list and a removal.
                self.assertEqual(
                    client.calls, [("trackers", "done"), ("trackers", "other"), ("list", ""), ("remove", "other")]
                )
                self.assertEqual(outcomes, {"done": "refused", "other": "removed"} if reason else {"other": "removed"})
                self.assertEqual((errors, actions[-1].path), ([], Path("/moved/other")))
                self.assertIn(reason, actions[0].message)
                self.assertTrue(logs[0].startswith("WARNING:" if reason else "INFO:"), logs[0])
                self.assertIn("eligible=1 removed=1 ", logs[-1])
                self.assertIn("refused=1 not_yet=0 left=0" if reason else "refused=0 not_yet=1 left=0", logs[-1])

    def test_the_only_torrent_that_met_its_rule_is_judged_anew_as_well(self) -> None:
        injected = _torrent("twin", content_path=Path("/data/done"), state="checkingDL", progress=0.0)
        for facts in ({}, {"seeding_time": 60, "ratio": 1.0}):
            for now in ([_torrent("done", **facts), injected], []):
                with self.subTest(facts=facts, now=len(now)):
                    client = FakeClient(torrents=now)
                    outcomes, *_rest = self._run(client, _torrent("done", **facts), _torrent("young", seeding_time=0))
                    self.assertEqual((outcomes, client.removed), ({"done": "refused"}, []))

    def test_without_a_usable_new_list_nothing_is_removed(self) -> None:
        moving = [_torrent("a"), _torrent("b"), _torrent("late", state="moving")]
        for now, reason in ((NO_REPLY, str(NO_REPLY)), (_http_error(500), "HTTP 500"), (moving, "late as moving")):
            with self.subTest(reason=reason):
                client = FakeClient(torrents=now)
                outcomes, _actions, errors, _logs = self._run(client, _torrent("a"), _torrent("b"))
                self.assertEqual((outcomes, client.removed, len(errors)), ({}, [], 1))
                self.assertIn("Retention pass stopped with 2 of 2 torrents left: ", errors[0])
                self.assertIn(reason, errors[0])

    def test_an_http_error_on_one_tracker_list_refuses_that_torrent_only(self) -> None:
        client = FakeClient({"gone": _http_error(404), "broken": _http_error(500)})
        outcomes, actions, errors, _logs = self._run(client, _torrent("gone"), _torrent("broken"), _torrent("done"))
        self.assertEqual(outcomes, {"gone": "refused", "broken": "refused", "done": "removed"})
        self.assertEqual((client.removed, errors), (["done"], []))
        self.assertEqual(
            actions[0].message,
            "gone: tracker list unavailable: HTTP 404 from qBittorrent (hash=id-gone, seeding_time=8553600, ratio=0.5)",
        )

    def test_no_reply_or_a_refused_session_while_judging_removes_nothing(self) -> None:
        for error in (NO_REPLY, _http_error(401), _http_error(403)):
            with self.subTest(error=str(error)):
                client = FakeClient({"lost": error})
                torrents = _torrent("met"), _torrent("lost"), _torrent("later")
                outcomes, _actions, errors, logs = self._run(client, *torrents)
                self.assertEqual((outcomes, client.asked, client.removed), ({}, ["met", "lost"], []))
                self.assertEqual(errors, [f"Retention pass stopped with 3 of 3 torrents left: {error}"])
                self.assertIn("eligible=1 removed=0 would_remove=0 failed=0 refused=0 not_yet=0 left=3 ", logs[-1])

    def test_no_reply_or_a_refused_session_on_a_removal_stops_the_pass(self) -> None:
        for error, doubt in ((NO_REPLY, True), (NOT_SENT, False), (_http_error(401), False), (_http_error(403), False)):
            with self.subTest(error=str(error)):
                client = FakeClient(removals={"b": error})
                outcomes, actions, errors, logs = self._run(client, _torrent("a"), _torrent("b"), _torrent("c"))
                self.assertEqual((outcomes, client.removed), ({"a": "removed", "b": "failed"}, ["a", "b"]))
                self.assertEqual("may have removed" in actions[1].message, doubt)
                self.assertEqual(errors, [f"Retention pass stopped with 1 of 3 torrents left: {error}"])
                self.assertEqual(logs[-2], f"ERROR:unraid_cache_cleaner.retention:{errors[0]}")
                self.assertIn("eligible=3 removed=1 would_remove=0 failed=1 refused=0 not_yet=0 left=1 ", logs[-1])

    def test_an_http_error_on_a_removal_is_recorded_and_the_pass_goes_on(self) -> None:
        for status, doubt in ((404, False), (504, True)):  # a proxy's 504 can follow a removal
            with self.subTest(status=status):
                client = FakeClient(removals={"a": _http_error(status)})
                outcomes, actions, errors, logs = self._run(client, _torrent("a"), _torrent("b"))
                self.assertEqual((outcomes, errors), ({"a": "failed", "b": "removed"}, []))
                self.assertTrue(logs[0].startswith("ERROR:"), logs[0])
                self.assertIn("Darkpeers: seed time met", actions[0].message)
                self.assertIn(f"HTTP {status}", actions[0].message)
                self.assertEqual("may have removed" in actions[0].message, doubt)

    def test_shared_data_is_refused_even_when_the_other_torrent_is_incomplete(self) -> None:
        client = FakeClient()
        twin = _torrent("twin", content_path=Path("/data/show"), progress=0.4, state="downloading")
        outcomes, actions, *_rest = self._run(client, _torrent("show"), twin)
        self.assertEqual((outcomes, client.calls), ({"show": "refused", "twin": "refused"}, []))
        self.assertIn("shares data with twin (hash id-twin)", actions[0].message)
        self.assertIn("incomplete (progress 0.4)", actions[1].message)

    def test_torrents_of_one_name_and_path_are_told_apart_by_their_hashes(self) -> None:
        client = FakeClient()
        same = [_torrent("show", torrent_hash=f"id-{n}") for n in (1, 2, 3)]
        with self.assertLogs("unraid_cache_cleaner.retention", "WARNING"):
            actions, _errors = RetentionPass(client, CONFIG).run(same)  # type: ignore[arg-type]
        self.assertEqual(([action.status for action in actions], client.removed), (["refused"] * 3, []))
        for action, own, other in zip(actions, (1, 2, 3), (2, 1, 1)):
            self.assertIn(f"show: shares data with show (hash id-{other}) (hash=id-{own}, ", action.message)

    def test_a_torrent_whose_data_cannot_be_located_stops_the_pass(self) -> None:
        for facts in ({"state": "missingFiles", "progress": 0.0}, {"content_path_reported": False}):
            with self.subTest(facts=facts):
                client = FakeClient()
                outcomes, _actions, errors, logs = self._run(client, _torrent("done"), _torrent("other", **facts))
                self.assertEqual((outcomes, client.calls, len(errors)), ({}, [], 1))
                self.assertIn("Retention pass stopped with 2 of 2 torrents left: qBittorrent ", errors[0])
                self.assertIn(" other", errors[0])
                self.assertEqual(logs[0], f"ERROR:unraid_cache_cleaner.retention:{errors[0]}")

    def test_not_yet_makes_no_action_and_one_line_sums_up_the_pass(self) -> None:
        client = FakeClient()
        early = _torrent("early", seeding_time=6 * DAY + 2 * BUFFER - 1)  # past the default buffer
        torrents = early, _torrent("done"), _torrent("stalled", progress=0.0), _torrent("empty", progress=0.0)
        for dry_run, expected in ((False, "removed=1 would_remove=0"), (True, "removed=0 would_remove=1")):
            with self.subTest(dry_run=dry_run):
                outcomes, _actions, _errors, logs = self._run(
                    client, *torrents, dry_run=dry_run, retention_seed_buffer_seconds=2 * BUFFER
                )
                self.assertNotIn("early", outcomes)
                self.assertEqual(
                    [line for line in logs if "Retention pass" in line],
                    ["INFO:unraid_cache_cleaner.retention:Retention pass: eligible=1 "
                     f"{expected} failed=0 refused=2 not_yet=1 left=0 dry_run={dry_run}"],
                )

    def test_an_unknown_size_is_recorded_as_a_number(self) -> None:
        # The audit table and the cleanup page both reject a size that is not one.
        _outcomes, actions, _errors, _logs = self._run(FakeClient(), _torrent("done", size=None))
        self.assertEqual((actions[0].status, actions[0].size), ("refused", 0))

    def test_a_removal_that_ends_in_a_bug_is_on_record_and_the_last_one(self) -> None:
        for bug in _bugs():  # _run checks that no part of the text is on record or in the log
            with self.subTest(bug=type(bug).__name__):
                client = FakeClient(removals={"b": bug})
                outcomes, actions, errors, logs = self._run(client, _torrent("a"), _torrent("b"), _torrent("c"))
                self.assertEqual((outcomes, client.removed), ({"a": "removed", "b": "failed"}, ["a", "b"]))
                name = type(bug).__name__
                self.assertTrue(actions[1].message.endswith(f": {name}; qBittorrent may have removed it"))
                self.assertEqual(errors, [f"Retention pass stopped with 1 of 3 torrents left: {name}"])
                self.assertIn("in remove_torrent", logs[-2])  # where it was raised

    def test_a_bug_while_judging_removes_nothing(self) -> None:
        for bug in _bugs():
            with self.subTest(bug=type(bug).__name__):
                client = FakeClient({"b": bug})
                outcomes, _actions, errors, logs = self._run(client, _torrent("a"), _torrent("b"))
                self.assertEqual((outcomes, client.removed), ({}, []))
                self.assertEqual(errors, [f"Retention pass stopped with 2 of 2 torrents left: {type(bug).__name__}"])
                self.assertIn("in fetch_trackers", logs[-2])


if __name__ == "__main__":
    unittest.main()
