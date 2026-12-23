"""Per-tracker seeding retention: has a finished torrent met its tracker's obligation? (#113)

Pure decision logic, no I/O. A torrent *and its data* are removed on an ``eligible`` verdict, and a
wrong one is a hit-and-run penalty on a private tracker, so a fact that is missing, unreadable or
unknown is a refusal that says why, never a guess.

A tracker is recognised only by the exact hosts of the torrent's full announce list. Its name need
not appear in any of them, and one tracker can announce under several unrelated domains.
"""

from __future__ import annotations

import math
import re
from dataclasses import dataclass
from typing import Iterable, Optional, Sequence

#: What a verdict says: the obligation is met, not met yet, or cannot be judged.
ELIGIBLE = "eligible"
NOT_YET = "not_yet"
REFUSED = "refused"

#: Which condition met the obligation. Seed time is named when both do.
BY_SEED_TIME = "seed time"
BY_RATIO = "ratio"
BY_NONE = "none"

#: The peer sources qBittorrent lists beside the trackers. Any other entry is a tracker.
_PSEUDO_ENTRIES = frozenset({"** [DHT] **", "** [PeX] **", "** [LSD] **"})
#: ``scheme://[user@]host[:port]``, where the host is a plain name, as in every tracker's rule. Any
#: other text there is unreadable, so that what a refusal names is a host name and nothing else.
_ANNOUNCE_URL = re.compile(r"(?ai)[a-z][a-z0-9+.-]*://(?:[^\s\\/?#@]*@)?([a-z0-9._-]+)(?::[0-9]*)?(?=[/?#]|\Z)")

#: The forms a configured rule's fields take, each matching the whole field. ``int`` and ``float``
#: would also take ``1_0``, ``+6``, ``1e-3``, ``nan`` and the digits of other alphabets.
_RULE_HOST = re.compile(r"[a-z0-9_-]+(?:\.[a-z0-9_-]+)+")
_RULE_DAYS = re.compile(r"[0-9]+")
_RULE_RATIO = re.compile(r"[0-9]+\.[0-9]+")


@dataclass(frozen=True)
class RetentionRule:
    """One tracker's obligation: met after ``seed_seconds`` of seeding, or at ``min_ratio``."""

    name: str
    hosts: frozenset[str]
    seed_seconds: int
    min_ratio: float

    def __post_init__(self) -> None:
        object.__setattr__(self, "hosts", frozenset(host.lower() for host in self.hosts))


def parse_rules(value: Optional[str]) -> tuple[RetentionRule, ...]:
    """Parse ``RETENTION_RULES``: ``name|host,host,...|seed_days|min_ratio`` entries joined by ``;``.

    A typo read as a looser rule would remove a torrent before its obligation is met, so anything but
    that exact form raises ``ValueError`` with the variable and the entry's number. No message quotes a
    value: a pasted announce URL carries the user's passkey.
    """

    rules: list[RetentionRule] = []
    for number, entry in enumerate((value or "").split(";"), start=1):
        if not entry.strip():
            continue
        try:
            rule = _parse_rule(entry)
            if any(rule.hosts & earlier.hosts for earlier in rules):
                raise ValueError("a host of this rule is already in an earlier one")
        except ValueError as exc:
            raise ValueError(f"RETENTION_RULES entry {number}: {exc}") from None
        rules.append(rule)
    return tuple(rules)


def _parse_rule(entry: str) -> RetentionRule:
    fields = [field.strip() for field in entry.split("|")]
    if len(fields) != 4:
        raise ValueError("expected name|host,host,...|seed_days|min_ratio")
    name, host_list, days, ratio = fields
    hosts = [host.strip().lower() for host in host_list.split(",")]
    if not name or "/" in name:  # every verdict carries the name, so a URL must not pass for one
        raise ValueError("the rule needs a name, without a slash")
    if not all(_RULE_HOST.fullmatch(host) for host in hosts):
        raise ValueError("the hosts must be bare host names joined by commas, such as tracker.example.org")
    if not _RULE_DAYS.fullmatch(days) or int(days) == 0:
        raise ValueError("seed_days must be a whole number of days, 1 or more")
    # The decimal point tells the ratio from the days, so the two cannot be swapped unnoticed. A
    # ratio of zero would be met by every torrent at once.
    if not _RULE_RATIO.fullmatch(ratio) or not 0 < float(ratio) < math.inf:
        raise ValueError("min_ratio must be above 0 and written with a decimal point, such as 1.0")
    return RetentionRule(name, frozenset(hosts), int(days) * 86400, float(ratio))


@dataclass(frozen=True)
class RetentionVerdict:
    """The decision for one torrent, with the facts that explain it afterwards.

    ``rule`` names the rule that decided, ``None`` when none was resolved, and ``reason`` says why a
    ``refused`` torrent was refused. No field ever holds an announce URL, which carries the user's
    passkey.
    """

    status: str
    rule: Optional[str]
    seeding_time: Optional[float]
    ratio: Optional[float]
    condition: str = BY_NONE
    reason: str = ""


def _readable(value: object) -> bool:
    """Whether ``value`` is a real number a decision may rest on: finite and not negative."""

    return isinstance(value, (int, float)) and not isinstance(value, bool) and 0 <= value < math.inf


def _announce_host(url: str) -> Optional[str]:
    """The lower-cased host name in an announce URL, or ``None`` when it has none that can be read."""

    match = _ANNOUNCE_URL.match(url)
    return match.group(1).lower() if match else None


def judge(
    *,
    progress: float,
    seeding_time: Optional[float],
    ratio: Optional[float],
    announce_urls: Iterable[str],
    rules: Sequence[RetentionRule],
    seed_buffer_seconds: int,
) -> RetentionVerdict:
    """Decide whether one torrent has met the obligation of the tracker it came from.

    ``seed_buffer_seconds`` is added to a rule's seed time only, never to its ratio. A torrent on
    the hosts of several rules owes each of them, so it takes the longest seed time and the highest
    ratio among them; one that also announces to a host in no rule is refused.
    """

    def refuse(reason: str, rule: Optional[str] = None) -> RetentionVerdict:
        return RetentionVerdict(REFUSED, rule, seeding_time, ratio, reason=reason)

    if not _readable(progress) or progress > 1.0:
        return refuse(f"unreadable progress ({progress!r})")
    if progress < 1.0:
        return refuse(f"incomplete (progress {progress})")

    hosts = {_announce_host(url) for url in announce_urls if url not in _PSEUDO_ENTRIES}
    if not hosts:
        return refuse("no usable announce list")
    if None in hosts:
        return refuse("an announce URL has no readable host name")
    owed = [rule for rule in rules if hosts & rule.hosts]
    unknown = hosts.difference(*(rule.hosts for rule in owed))
    if unknown:
        return refuse(f"announce host in no rule: {', '.join(sorted(unknown))}")

    longest = max(owed, key=lambda rule: rule.seed_seconds)
    for name, value in (("seeding_time", seeding_time), ("ratio", ratio)):
        if not _readable(value):
            return refuse(f"unreadable {name} ({value!r})", longest.name)

    highest = max(owed, key=lambda rule: rule.min_ratio)
    if seeding_time >= longest.seed_seconds + seed_buffer_seconds:
        return RetentionVerdict(ELIGIBLE, longest.name, seeding_time, ratio, BY_SEED_TIME)
    if ratio >= highest.min_ratio:
        return RetentionVerdict(ELIGIBLE, highest.name, seeding_time, ratio, BY_RATIO)
    return RetentionVerdict(NOT_YET, longest.name, seeding_time, ratio)
