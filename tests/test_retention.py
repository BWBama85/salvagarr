"""Seeding-retention tests: the per-torrent verdict (#160) and the pass over a cycle's torrents (#163)."""

from __future__ import annotations

import dataclasses
import os
import sys
import tempfile
import unittest
import urllib.error
from pathlib import Path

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
    judge,
)

DAY = 86400
BUFFER = 14400
NOW = 2_000_000_000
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


def _torrent(name: str, **facts: object) -> TorrentRecord:
    """A finished torrent that has met its obligation by seed time, except for ``facts``."""

    given: dict[str, object] = dict(
        torrent_hash=f"id-{name}", name=name, state="stalledUP", save_path=Path("/data"),
        content_path=Path("/data") / name, progress=1.0, ratio=0.5, seeding_time=99 * DAY, size=1234, total_size=1234,
        completed_at=NOW - 100 * DAY,
    )
    given.update(facts)
    return TorrentRecord(**given)  # type: ignore[arg-type]


class FakeClient:
    """Answers tracker lists (Darkpeers' unless told otherwise) and removals, and records whose they were."""

    def __init__(self, trackers: object = None, removals: object = None) -> None:
        self._trackers, self._removals = dict(trackers or {}), dict(removals or {})  # type: ignore[call-overload]
        self.asked: list[str] = []
        self.removed: list[str] = []

    def fetch_trackers(self, torrent_hash: str) -> tuple[str, ...]:
        name = torrent_hash.partition("id-")[2]  # nothing, for a name passed as the hash
        self.asked.append(name)
        answer = self._trackers.get(name, PSEUDO_ENTRIES + _announce("darkpeers.org"))
        if isinstance(answer, Exception):
            raise answer
        return answer

    def remove_torrent(self, torrent_hash: str) -> None:
        name = torrent_hash.partition("id-")[2]
        self.removed.append(name)
        if name in self._removals:
            raise self._removals[name]


class RetentionPassTests(unittest.TestCase):
    def _run(self, client: FakeClient, *torrents: TorrentRecord, **config: object):
        """The pass's outcomes as ``{torrent name: status}``, with its actions, errors and log lines."""

        settings = dataclasses.replace(CONFIG, **config)  # type: ignore[arg-type]
        retention = RetentionPass(client, settings, lambda: NOW + 0.5)  # type: ignore[arg-type]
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
        self.assertEqual((client.asked, client.removed), ([], []))

    def test_dry_run_reports_and_never_removes(self) -> None:
        client = FakeClient()
        outcomes, _actions, errors, _logs = self._run(client, _torrent("a"), _torrent("b"), dry_run=True)
        self.assertEqual((outcomes, errors, client.removed), (dict.fromkeys("ab", "would_remove"), [], []))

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
                         "a: Darkpeers: seed time met (seeding_time=8553600, ratio=0.5)"),
            ActionRecord(Path("/data/b"), "retention-remove", "removed", 1234,
                         "b: TorrentLeech: ratio met (seeding_time=3600, ratio=1.0)"),
            ActionRecord(Path("/data/c"), "retention-remove", "removed", 1234,
                         "c: Strict: ratio met (seeding_time=60, ratio=2.0)"),
        ])
        self.assertEqual(logs[0], f"INFO:unraid_cache_cleaner.retention:Retention removed {actions[0].message}")

    def test_what_cannot_be_judged_is_refused_and_logged_with_its_reason(self) -> None:
        mixed = _announce("tracker.torrentleech.org", "tracker.example", "tracker.tleechreload.org")
        client = FakeClient({"unknown": PSEUDO_ENTRIES + mixed, "none": PSEUDO_ENTRIES})
        reasons = {
            "stalled": "incomplete (progress 0.0)", "unknown": "announce host in no rule: tracker.example",
            "none": "no usable announce list", "partial": "selected size 1234 is not the total size 5678",
            "unsized": "selected size None is not the total size None", "ratio": "unreadable ratio (None)",
            "timeless": "unreadable seeding_time (None)", "undated": "no usable completion time (None)",
            "never": "no usable completion time (-1)", "unset": "no usable completion time (0)",
            "future": f"no usable completion time ({NOW + 60})",
        }
        outcomes, actions, errors, logs = self._run(
            client,
            _torrent("stalled", progress=0.0, seeding_time=522 * DAY, ratio=9.0, state="stalledDL"),
            _torrent("unknown"), _torrent("none"), _torrent("partial", total_size=5678),
            _torrent("unsized", size=None, total_size=None), _torrent("ratio", ratio=None),
            _torrent("timeless", seeding_time=None), _torrent("undated", completed_at=None),
            _torrent("never", completed_at=-1), _torrent("unset", completed_at=0),
            _torrent("future", completed_at=NOW + 60),
        )
        self.assertEqual((outcomes, client.removed, errors), (dict.fromkeys(reasons, "refused"), [], []))
        for (name, reason), action, line in zip(reasons.items(), actions, logs):
            with self.subTest(name=name):
                self.assertIn(reason, action.message)
                self.assertTrue(line.startswith("WARNING:") and name in line and reason in line, line)
        # An incomplete torrent, or one refused by its size or its completion time, costs no call.
        self.assertEqual(client.asked, ["unknown", "none", "ratio", "timeless"])

    def test_only_a_finished_torrent_at_rest_is_removed(self) -> None:
        for state in ("uploading", "stalledUP", "queuedUP", "forcedUP", "pausedUP", "stoppedUP"):
            with self.subTest(state=state):
                client = FakeClient()
                self._run(client, _torrent("one", state=state))
                self.assertEqual(client.removed, ["one"])
        # A check reports its own progress, so 0.4 here does not mean an incomplete torrent.
        for state, progress in (("checkingUP", 0.4), ("checkingUP", 1.0), ("checkingResumeData", 0.0),
                                ("missingFiles", 0.0), ("error", 1.0), ("unknown", 1.0)):
            with self.subTest(state=state, progress=progress):
                client = FakeClient()
                outcomes, actions, _errors, _logs = self._run(client, _torrent("one", state=state, progress=progress))
                self.assertEqual((outcomes, client.asked, client.removed), ({"one": "refused"}, [], []))
                self.assertIn(f"one: state {state!r} is not", actions[0].message)

    def test_seed_time_from_before_the_torrent_was_complete_does_not_count(self) -> None:
        # One episode was selected and seeded for 99 days, then the rest of the season: its tracker starts there.
        needed = 6 * DAY + BUFFER
        for completed_at, removed in ((NOW, []), (NOW - needed + 1, []), (NOW - needed, ["pack"])):
            with self.subTest(completed_at=completed_at):
                client = FakeClient()
                outcomes, actions, _errors, _logs = self._run(client, _torrent("pack", completed_at=completed_at))
                self.assertEqual((client.removed, outcomes), (removed, dict.fromkeys(removed, "removed")))
                self.assertTrue(all("seed time met (seeding_time=532800, " in action.message for action in actions))
        by_ratio, *_rest = self._run(FakeClient(), _torrent("pack", completed_at=NOW, ratio=1.0))
        self.assertEqual(by_ratio, {"pack": "removed"})

    def test_an_http_error_on_one_tracker_list_refuses_that_torrent_only(self) -> None:
        client = FakeClient({"gone": _http_error(404), "broken": _http_error(500)})
        outcomes, actions, errors, _logs = self._run(client, _torrent("gone"), _torrent("broken"), _torrent("done"))
        self.assertEqual(outcomes, {"gone": "refused", "broken": "refused", "done": "removed"})
        self.assertEqual((client.removed, errors), (["done"], []))
        self.assertEqual(
            actions[0].message,
            "gone: tracker list unavailable: HTTP 404 from qBittorrent (seeding_time=8553600, ratio=0.5)",
        )

    def test_no_reply_or_a_refused_session_while_judging_removes_nothing(self) -> None:
        for error in (NO_REPLY, _http_error(401), _http_error(403)):
            with self.subTest(error=str(error)):
                client = FakeClient({"lost": error})
                torrents = _torrent("met"), _torrent("lost"), _torrent("later")
                outcomes, _actions, errors, _logs = self._run(client, *torrents)
                self.assertEqual((outcomes, client.asked, client.removed), ({}, ["met", "lost"], []))
                self.assertEqual(errors, [f"Retention pass stopped with 3 of 3 torrents left: {error}"])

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

    def test_shared_data_is_refused_whatever_the_other_torrent_is(self) -> None:
        for other in ("/data/show", "/data/show/", "/data/x/../show", "/data/show/e01.mkv", "/data", "/"):
            for facts in ({}, {"progress": 0.4, "state": "downloading"}, {"seeding_time": 0}):
                with self.subTest(other=other, facts=facts):
                    client = FakeClient()
                    outcomes, actions, _errors, _logs = self._run(
                        client, _torrent("show"), _torrent("twin", content_path=Path(other), **facts)
                    )
                    self.assertEqual((outcomes, client.removed), ({"show": "refused", "twin": "refused"}, []))
                    # By its hash too: the other half of a cross-seed usually has the same name.
                    self.assertIn("shares data with twin (hash id-twin)", actions[0].message)

    def test_two_torrents_of_one_name_and_path_are_told_apart_by_their_hashes(self) -> None:
        client = FakeClient()
        pair = [_torrent("show", torrent_hash=f"id-{n}") for n in (1, 2)]
        with self.assertLogs("unraid_cache_cleaner.retention", "WARNING"):
            actions, _errors = RetentionPass(client, CONFIG).run(pair)  # type: ignore[arg-type]
        self.assertEqual(([action.status for action in actions], client.removed), (["refused"] * 2, []))
        self.assertIn("shares data with show (hash id-2)", actions[0].message)
        self.assertIn("shares data with show (hash id-1)", actions[1].message)

    def test_a_neighbour_with_a_longer_name_shares_nothing(self) -> None:
        client = FakeClient()
        self._run(client, _torrent("show"), _torrent("show.extras"), _torrent("Show"))
        self.assertEqual(client.removed, ["show", "show.extras", "Show"])

    def test_a_symbolic_link_neither_hides_shared_data_nor_excuses_it(self) -> None:
        with tempfile.TemporaryDirectory() as tempdir:
            real, folder, alias = Path(tempdir, "real"), Path(tempdir, "folder"), Path(tempdir, "alias")
            (real / "sub").mkdir(parents=True)
            folder.mkdir()
            os.symlink(real / "sub", folder / "link")
            os.symlink(Path(tempdir, "elsewhere"), folder / "gone")
            os.symlink(folder, alias)
            (folder / "file.mkv").touch()
            for one, other in (
                (folder / "a.mkv", alias / "a.mkv"),
                (folder, folder / "link" / "a.mkv"),
                (folder, alias / "link" / "a.mkv"),  # through the folder, which neither end of the path shows
                (real / "sub", folder / "link" / "a.mkv"),
                (real, folder / "link" / "a.mkv"),
                (Path(tempdir, "elsewhere"), folder / "gone"),  # a link to what is not there (yet)
                (folder / "file.mkv", folder / "file.mkv" / "file.mkv"),  # nor can anything be below a file
                (folder, folder / ("x" * 256)),  # or under a name this long
            ):
                with self.subTest(one=one, other=other):
                    client = FakeClient()
                    outcomes, _actions, _errors, _logs = self._run(
                        client, _torrent("a", content_path=one), _torrent("b", content_path=other)
                    )
                    self.assertEqual((outcomes, client.removed), ({"a": "refused", "b": "refused"}, []))

    def _assert_nothing_removed_beside(self, reason: str, **facts: object) -> None:
        """A torrent whose data cannot be located keeps every other one from being removed."""

        client = FakeClient()
        outcomes, _actions, errors, _logs = self._run(client, _torrent("done"), _torrent("other", **facts))
        self.assertEqual((outcomes, client.asked, client.removed, len(errors)), ({}, [], [], 1))
        self.assertIn("Retention pass stopped with 2 of 2 torrents left: ", errors[0])
        self.assertIn(reason, errors[0])

    def test_a_torrent_that_is_being_moved_removes_nothing(self) -> None:
        # Its data can already be where another torrent, which shares it, was moved a moment ago.
        self._assert_nothing_removed_beside("moving other", state="moving", content_path=Path("/elsewhere/done"))

    def test_a_content_path_that_was_not_reported_removes_nothing(self) -> None:
        reason = "no usable content path for other"
        self._assert_nothing_removed_beside(reason, content_path=Path("relative"))
        for size, total_size in ((1234, 1234), (None, None), (0, 1234)):
            self._assert_nothing_removed_beside(
                reason, content_path_reported=False, size=size, total_size=total_size
            )

    def test_a_torrent_without_metadata_holds_back_only_what_its_name_points_at(self) -> None:
        # It has no data yet, and qBittorrent reports no path for it: the client's guess is all there is.
        waiting = dict(state="metaDL", progress=0.0, size=0, total_size=None, content_path_reported=False)
        client = FakeClient()
        outcomes, _actions, errors, _logs = self._run(client, _torrent("magnet", **waiting), _torrent("done"))
        self.assertEqual((outcomes, errors), ({"magnet": "refused", "done": "removed"}, []))
        client = FakeClient()
        again = _torrent("magnet", content_path=Path("/data/done"), **waiting)
        outcomes, _actions, errors, _logs = self._run(client, again, _torrent("done"))
        self.assertEqual((outcomes, client.removed), ({"magnet": "refused", "done": "refused"}, []))

    def test_a_link_loop_in_any_content_path_removes_nothing(self) -> None:
        with tempfile.TemporaryDirectory() as tempdir:
            os.symlink("loop", Path(tempdir, "loop"))
            self._assert_nothing_removed_beside(
                "the content path of other cannot be followed: ", content_path=Path(tempdir, "loop", "show")
            )

    @unittest.skipIf(os.geteuid() == 0, "root can look into every folder")
    def test_a_folder_the_cleaner_may_not_enter_removes_nothing(self) -> None:
        with tempfile.TemporaryDirectory() as tempdir:
            private = Path(tempdir, "private")
            private.mkdir()
            os.symlink("/data", private / "link")
            private.chmod(0)
            try:
                self._assert_nothing_removed_beside("Permission denied", content_path=private / "link" / "done")
            finally:
                private.chmod(0o700)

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
        self.assertEqual(actions[0].size, 0)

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
