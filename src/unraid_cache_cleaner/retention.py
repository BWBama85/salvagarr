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
#: ``scheme://[user@]host[:port]``, then a path, a query or nothing. Matched against the raw text,
#: because a refusal names the host: ``urlsplit`` drops tabs and newlines and lets a backslash or a
#: space into the host, and what it then takes for one can hold the passkey.
_ANNOUNCE_URL = re.compile(
    r"[a-z][a-z0-9+.-]*://(?:[^\s\\/?#@]*@)?(\[[0-9a-f:.]+\]|[\w.-]+)(?::[0-9]*)?(?=[/?#]|\Z)", re.IGNORECASE
)


@dataclass(frozen=True)
class RetentionRule:
    """One tracker's obligation: met after ``seed_seconds`` of seeding, or at ``min_ratio``."""

    name: str
    hosts: frozenset[str]
    seed_seconds: int
    min_ratio: float

    def __post_init__(self) -> None:
        object.__setattr__(self, "hosts", frozenset(host.lower() for host in self.hosts))


@dataclass(frozen=True)
class RetentionVerdict:
    """The decision for one torrent, with the facts that explain it afterwards.

    ``rule`` names the rule the torrent was judged by, ``None`` when none was resolved, and
    ``reason`` says why a ``refused`` torrent was refused. No field ever holds an announce URL,
    which carries the user's passkey.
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
    """The lower-cased host of an announce URL, or ``None`` when it has none that can be read."""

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

    if not _readable(progress):
        return refuse(f"unreadable progress ({progress!r})")
    if progress < 1.0:
        return refuse(f"incomplete (progress {progress})")

    hosts = {_announce_host(url) for url in announce_urls if url not in _PSEUDO_ENTRIES}
    if not hosts:
        return refuse("no usable announce list")
    if None in hosts:
        return refuse("an announce URL has no readable host")
    owed = [rule for rule in rules if hosts & rule.hosts]
    unknown = hosts.difference(*(rule.hosts for rule in owed))
    if unknown:
        return refuse(f"announce host in no rule: {', '.join(sorted(unknown))}")

    longest = max(owed, key=lambda rule: rule.seed_seconds)
    for name, value in (("seeding_time", seeding_time), ("ratio", ratio)):
        if not _readable(value):
            return refuse(f"unreadable {name} ({value!r})", longest.name)

    condition = BY_NONE
    if seeding_time >= longest.seed_seconds + seed_buffer_seconds:
        condition = BY_SEED_TIME
    elif ratio >= max(rule.min_ratio for rule in owed):
        condition = BY_RATIO
    status = NOT_YET if condition == BY_NONE else ELIGIBLE
    return RetentionVerdict(status, longest.name, seeding_time, ratio, condition)
