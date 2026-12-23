"""Per-tracker seeding retention: may a finished torrent be removed? (#113)

Decision logic: nothing here talks to qBittorrent or changes a file. A torrent *and its data* are
removed on an ``eligible`` verdict, and a wrong one is a hit-and-run penalty on a private tracker, so
a fact that is missing, unreadable or unknown is a refusal that says why, never a guess.

A tracker is recognised only by the exact hosts of the torrent's full announce list. Its name need
not appear in any of them, and one tracker can announce under several unrelated domains.
"""

from __future__ import annotations

import errno
import math
import os
import re
from collections import deque
from dataclasses import dataclass
from itertools import chain
from pathlib import Path
from typing import Iterable, Optional, Sequence

from .models import TorrentRecord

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


#: How many symbolic links Linux follows on one path before it takes them for a loop.
_MAX_LINKS = 40


class UnlocatedData(Exception):
    """It cannot be told where one torrent's data is. Any other could then share it, so none may be removed."""


def _way_to(path: Path) -> list[Path]:
    """Every folder and link that the absolute ``path`` leads through, and last of all where it ends.

    Raises ``OSError`` when a part that is there cannot be followed (no permission, a loop of links).
    """

    way, links = [Path("/")], 0
    ahead = deque(str(path).split("/"))
    while ahead:
        name = ahead.popleft()
        step = os.path.join(way[-1], name)  # "." and "..", too, take the right to enter the folder
        way.append(way[-1].parent if name == ".." else way[-1] / name)
        try:
            target = os.readlink(step)
        except OSError as exc:
            # No link, or nothing can be there: not downloaded yet, or on a mount that only qBittorrent has.
            if exc.errno not in (errno.EINVAL, errno.ENOENT, errno.ENOTDIR, errno.ENAMETOOLONG):
                raise
            continue
        links += 1
        if links > _MAX_LINKS:
            raise OSError(errno.ELOOP, os.strerror(errno.ELOOP), str(path))
        way.append(Path("/") if target.startswith("/") else way[-1].parent)
        ahead.extendleft(reversed(target.split("/")))
    return way


def _locate(torrent: TorrentRecord) -> list[Path]:
    """The way to the torrent's data, which is where it ends.

    Raises :class:`UnlocatedData` when that cannot be told.
    """

    # qBittorrent moves torrents one by one, and lists each that waits where it was. By then its data can
    # have gone ahead with another torrent that shares it and is already listed at the new place. A restart
    # drops the moves that still wait: such a torrent is checked first, and then listed as missing its files.
    if torrent.state in ("moving", "checkingResumeData", "missingFiles"):
        raise UnlocatedData(f"qBittorrent lists {torrent.name} as {torrent.state}, so where its data is cannot be told")
    # Until its metadata arrives a torrent has no path to report, no size and no data. A guess will do for it.
    no_metadata = torrent.size == 0 and torrent.total_size is None
    if not (torrent.content_path_reported or no_metadata) or not torrent.content_path.is_absolute():
        raise UnlocatedData(f"qBittorrent reports no usable content path for {torrent.name}")
    try:
        return _way_to(torrent.content_path)
    except OSError as exc:
        raise UnlocatedData(f"the content path of {torrent.name} cannot be followed: {exc}") from exc


def data_sharers(torrents: Sequence[TorrentRecord]) -> list[Optional[TorrentRecord]]:
    """For each torrent, another one whose content path equals or leads through its own, or the reverse.

    qBittorrent deletes a removed torrent's files even while another torrent still seeds them, as when
    one download is cross-seeded to a second tracker. Links *inside* a torrent's folder are not followed.
    Raises :class:`UnlocatedData` when the data of any of them cannot be located.
    """

    ways = [_locate(torrent) for torrent in torrents]
    at: dict[Path, list[TorrentRecord]] = {}
    through: dict[Path, list[TorrentRecord]] = {}
    for torrent, way in zip(torrents, ways):
        at.setdefault(way[-1], []).append(torrent)
        for place in way:
            through.setdefault(place, []).append(torrent)

    def sharer(torrent: TorrentRecord, way: list[Path]) -> Optional[TorrentRecord]:
        near = chain(through[way[-1]], *(at.get(place, ()) for place in way))
        return next((other for other in near if other is not torrent), None)

    return [sharer(torrent, way) for torrent, way in zip(torrents, ways)]


#: qBittorrent's states of a finished torrent that is seeding, waiting or stopped (``pausedUP`` before
#: 5.0, ``stoppedUP`` since). In any other one the data is being moved or checked, is missing or is in error.
_SETTLED_STATES = frozenset({"uploading", "stalledUP", "queuedUP", "forcedUP", "pausedUP", "stoppedUP"})

#: How far the clock of qBittorrent's host may be off from this one's.
_CLOCK_TOLERANCE_SECONDS = 3600


def unreliable(torrent: TorrentRecord, now: float) -> Optional[str]:
    """Why the torrent list is no ground to judge ``torrent`` by its tracker's rule, or ``None``.

    An incomplete torrent is left to :func:`judge`, which refuses it. A check reports a progress of its
    own, so a torrent that is being checked is not taken for incomplete.
    """

    if torrent.progress < 1.0 and not torrent.state.startswith("checking"):
        return None
    if torrent.state not in _SETTLED_STATES:
        return f"state {torrent.state!r} is not that of a finished torrent at rest"
    # ``progress`` counts the selected files only; to its tracker, the torrent is still incomplete.
    if torrent.size is None or torrent.size != torrent.total_size:
        return f"selected size {torrent.size} is not the total size {torrent.total_size}"
    added_at, completed_at, active_time = torrent.added_at, torrent.completed_at, torrent.active_time
    latest = now + _CLOCK_TOLERANCE_SECONDS
    if (
        not all(map(_readable, (added_at, completed_at, active_time)))
        or not 0 < added_at <= completed_at <= latest
        # Active and seed time run on the clock of qBittorrent's host. Set forward while qBittorrent runs, as
        # after a start with a dead clock battery, it adds years to both, for every torrent at once.
        or active_time > latest - added_at
    ):
        return f"no usable times (added {added_at!r}, complete {completed_at!r}, active {active_time!r})"
    return None


def counted_seeding_time(torrent: TorrentRecord) -> Optional[float]:
    """How much of ``torrent.seeding_time`` counts, for a complete torrent that is not :func:`unreliable`.

    It can hold time from when only some of the files were selected, which the tracker did not credit.
    Where the rest was selected while the torrent was complete so far, all of that lies between adding the
    torrent and its completion, so that whole stretch is left out. A recheck can add time the torrent was
    stopped, so no more counts than the time it was active.
    """

    if not _readable(torrent.seeding_time):
        return torrent.seeding_time  # for the verdict to refuse, by its value
    return max(0, min(torrent.seeding_time, torrent.active_time) - (torrent.completed_at - torrent.added_at))
