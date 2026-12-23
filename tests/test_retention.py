"""Seeding-retention tests: the per-torrent verdict (#160), whose data a torrent has (#218), and which of
qBittorrent's figures count (#219)."""

from __future__ import annotations

import os
import sys
import tempfile
import unittest
from pathlib import Path
from typing import Optional

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from unraid_cache_cleaner.models import TorrentRecord
from unraid_cache_cleaner.retention import (
    BY_NONE,
    BY_RATIO,
    BY_SEED_TIME,
    ELIGIBLE,
    NOT_YET,
    REFUSED,
    RetentionRule,
    RetentionVerdict,
    UnlocatedData,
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
    """A finished torrent at rest, with a content path of its own, except for ``facts``."""

    given: dict[str, object] = dict(
        torrent_hash=f"id-{name}", name=name, state="stalledUP", save_path=Path("/data"),
        content_path=Path("/data") / name, progress=1.0, size=1234, total_size=1234,
        seeding_time=99 * DAY, active_time=999 * DAY, added_at=ADDED, completed_at=ADDED,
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


if __name__ == "__main__":
    unittest.main()
