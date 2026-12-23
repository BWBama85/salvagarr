"""Seeding-retention tests: the per-torrent verdict (#160)."""

from __future__ import annotations

import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from unraid_cache_cleaner.retention import (
    BY_NONE,
    BY_RATIO,
    BY_SEED_TIME,
    ELIGIBLE,
    NOT_YET,
    REFUSED,
    RetentionRule,
    RetentionVerdict,
    judge,
)

DAY = 86400
BUFFER = 14400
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


if __name__ == "__main__":
    unittest.main()
