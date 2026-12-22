"""Per-tracker seeding retention: remove a finished torrent once its tracker's obligation is met (#113).

:func:`judge` decides about one torrent, without I/O, and :class:`RetentionPass` applies it to a
cycle's torrents. A torrent *and its data* are removed on an ``eligible`` verdict, and a wrong one is a
hit-and-run penalty on a private tracker, so a fact that is missing, unreadable or unknown is a refusal
that says why, never a guess.

A tracker is recognised only by the exact hosts of the torrent's full announce list. Its name need
not appear in any of them, and one tracker can announce under several unrelated domains.
"""

from __future__ import annotations

import errno
import logging
import math
import re
import time
import traceback
import urllib.error
from collections import Counter
from dataclasses import dataclass
from itertools import chain
from pathlib import Path
from typing import TYPE_CHECKING, Callable, Iterable, Optional, Sequence

from .models import ActionRecord, TorrentRecord
from .qbittorrent import QbittorrentClient, QbittorrentClientError

if TYPE_CHECKING:  # config.py imports the rule parser from here
    from .config import Config

LOGGER = logging.getLogger(__name__)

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


#: The audit name of everything the pass records.
RETENTION_ACTION = "retention-remove"

#: qBittorrent's states of a finished torrent that is seeding, waiting or stopped (``pausedUP`` before
#: 5.0, ``stoppedUP`` since). In any other one the data is being checked, is missing or is in error.
_SETTLED_STATES = frozenset({"uploading", "stalledUP", "queuedUP", "forcedUP", "pausedUP", "stoppedUP"})

#: HTTP answers about the session, not about one torrent. Every later call would get them too, and after
#: a 403 each would log in again; failed logins end in a ban of this address.
_SESSION_REFUSED = (401, 403)


class _Unlocated(Exception):
    """It cannot be told where one torrent's data is. Any other could then share it, so none may be removed."""


#: What is expected to stop a pass, or to end one removal. Only these are recorded with their text, which is
#: written for it. That of any other exception could hold anything, an announce URL with its passkey included.
_EXPECTED = (QbittorrentClientError, _Unlocated)


def _follow_links(path: Path) -> Path:
    """``path`` with its symbolic links resolved, as far as it exists here.

    Raises when a part that does exist cannot be followed (no permission, a loop).
    """

    try:
        return path.resolve(strict=True)
    except OSError as exc:
        # Nothing can be there: not downloaded yet, or on a mount that only qBittorrent has.
        if exc.errno not in (errno.ENOENT, errno.ENOTDIR, errno.ENAMETOOLONG):
            raise
        return path.resolve()


def _locate(torrent: TorrentRecord) -> tuple[Path, set[Path]]:
    """Where the torrent's data is, and every folder that leads there, all with symbolic links resolved.

    Raises :class:`_Unlocated` when that cannot be told.
    """

    # qBittorrent moves torrents one by one, and lists each that waits where it was. By then its data can
    # have gone ahead with another torrent that shares it and is already listed at the new place.
    if torrent.state == "moving":
        raise _Unlocated(f"qBittorrent is moving {torrent.name}, so where its data is cannot be told")
    # Until its metadata arrives a torrent has no path to report, no size and no data. A guess will do for it.
    no_metadata = torrent.size == 0 and torrent.total_size is None
    if not (torrent.content_path_reported or no_metadata) or not torrent.content_path.is_absolute():
        raise _Unlocated(f"qBittorrent reports no usable content path for {torrent.name}")
    try:
        data = _follow_links(torrent.content_path)
        return data, {*data.parents, *(_follow_links(folder) for folder in torrent.content_path.parents)}
    except (OSError, RuntimeError) as exc:  # up to Python 3.12, a loop of links is a RuntimeError
        raise _Unlocated(f"the content path of {torrent.name} cannot be followed: {exc}") from exc


def _data_sharers(torrents: Sequence[TorrentRecord]) -> list[Optional[TorrentRecord]]:
    """For each torrent, another one whose content path equals, contains or sits inside its own.

    qBittorrent deletes a removed torrent's files even while another torrent still seeds them, as when
    one download is cross-seeded to a second tracker. Links *inside* a torrent's folder are not followed.
    """

    located = [_locate(torrent) for torrent in torrents]
    at: dict[Path, list[TorrentRecord]] = {}
    below: dict[Path, list[TorrentRecord]] = {}
    for torrent, (data, folders) in zip(torrents, located):
        at.setdefault(data, []).append(torrent)
        for folder in folders:
            below.setdefault(folder, []).append(torrent)

    def sharer(torrent: TorrentRecord, data: Path, folders: set[Path]) -> Optional[TorrentRecord]:
        near = chain(at[data], below.get(data, ()), *(at.get(folder, ()) for folder in folders))
        return next((other for other in near if other is not torrent), None)

    return [sharer(torrent, *place) for torrent, place in zip(torrents, located)]


def _refusal(torrent: TorrentRecord, reason: str) -> RetentionVerdict:
    return RetentionVerdict(REFUSED, None, torrent.seeding_time, torrent.ratio, reason=reason)


def _stops_the_pass(exc: Exception) -> bool:
    """Whether ``exc`` says that qBittorrent cannot be relied on, not that one torrent has a problem."""

    status = getattr(exc, "status_code", None)
    return status is None or status in _SESSION_REFUSED


def _may_have_happened(exc: Exception) -> bool:
    """Whether a removal that failed with ``exc`` can have been carried out all the same: it was sent, and
    what came back is no answer, or a server error such as a proxy's timeout."""

    status = getattr(exc, "status_code", None)
    never_sent = isinstance(exc.__cause__, urllib.error.URLError)
    return not never_sent and (status is None or status >= 500)


def _describe(exc: Exception) -> str:
    """What the record says about ``exc``."""

    return str(exc) if isinstance(exc, _EXPECTED) else type(exc).__name__


class RetentionPass:
    """Judges a cycle's torrents and removes, with its data, each one whose obligation is met.

    A torrent that cannot be judged is refused with a reason, never skipped quietly, and an HTTP error
    about one torrent refuses that torrent. When qBittorrent gives no answer or refuses the session, or
    when it cannot be told where some torrent's data is, the pass stops and removes nothing more.
    """

    def __init__(
        self, client: QbittorrentClient, config: Config, clock: Callable[[], float] = time.time
    ) -> None:
        self._client = client
        self._config = config
        self._clock = clock

    def run(self, torrents: Sequence[TorrentRecord]) -> tuple[list[ActionRecord], list[str]]:
        """Return what one pass did, for the caller to record, and the error that stopped it, if any.

        Every torrent is judged before the first one is removed, so a failure while judging removes
        nothing. The pass never raises: what it removed before a failure must still be recorded.
        """

        actions: list[ActionRecord] = []
        errors: list[str] = []
        if not self._config.retention_enabled:
            return actions, errors
        counts: Counter[str] = Counter()
        met: list[tuple[TorrentRecord, RetentionVerdict]] = []

        def record(
            level: int, status: str, torrent: TorrentRecord, verdict: RetentionVerdict, note: str = ""
        ) -> None:
            # The path alone does not say which torrent this was: two of them can have the same one.
            rule = f"{verdict.rule}: " if verdict.rule else ""
            message = (
                f"{torrent.name}: {rule}{verdict.reason or f'{verdict.condition} met'} "
                f"(seeding_time={verdict.seeding_time}, ratio={verdict.ratio}){note}"
            )
            counts[status] += 1
            actions.append(
                ActionRecord(torrent.content_path, RETENTION_ACTION, status, torrent.size or 0, message)
            )
            LOGGER.log(level, "Retention %s %s", status, message)

        try:
            for torrent, sharer in zip(torrents, _data_sharers(torrents)):
                try:
                    verdict = self._judge(torrent, sharer)
                except QbittorrentClientError as exc:
                    if _stops_the_pass(exc):
                        raise
                    verdict = _refusal(torrent, f"tracker list unavailable: {exc}")
                if verdict.status == ELIGIBLE:
                    met.append((torrent, verdict))
                elif verdict.status == REFUSED:
                    record(logging.WARNING, "refused", torrent, verdict)
                else:
                    counts[verdict.status] += 1

            for torrent, verdict in met:
                if self._config.dry_run:
                    record(logging.INFO, "would_remove", torrent, verdict)
                    continue
                try:
                    self._client.remove_torrent(torrent.torrent_hash)
                except Exception as exc:  # noqa: BLE001 — whatever ended it, the attempt goes on record
                    doubt = "; qBittorrent may have removed it" if _may_have_happened(exc) else ""
                    record(logging.ERROR, "failed", torrent, verdict, f": {_describe(exc)}{doubt}")
                    if _stops_the_pass(exc):
                        raise
                else:
                    record(logging.INFO, "removed", torrent, verdict)
        except Exception as exc:  # noqa: BLE001 — see above
            left = len(torrents) - sum(counts.values())
            errors.append(f"Retention pass stopped with {left} of {len(torrents)} torrents left: {_describe(exc)}")
            # The log also says where an unexpected exception was raised, but no more of its text.
            where = [] if isinstance(exc, _EXPECTED) else ["\n", *traceback.format_tb(exc.__traceback__)]
            LOGGER.error("%s%s", errors[0], "".join(where).rstrip())

        LOGGER.info(
            "Retention pass: eligible=%s removed=%s would_remove=%s failed=%s refused=%s not_yet=%s left=%s dry_run=%s",
            len(met), counts["removed"], counts["would_remove"], counts["failed"], counts["refused"],
            counts[NOT_YET], len(torrents) - sum(counts.values()), self._config.dry_run,
        )
        return actions, errors

    def _judge(self, torrent: TorrentRecord, sharer: Optional[TorrentRecord]) -> RetentionVerdict:
        """One torrent's verdict. What the torrent list tells is checked before its trackers are asked for."""

        announce_urls: Sequence[str] = ()  # not asked for: an incomplete torrent is refused in any case
        seeding_time = torrent.seeding_time
        # While its data is checked or missing, ``progress`` does not say whether the torrent was finished.
        if torrent.progress >= 1.0 or torrent.state.startswith(("checking", "missingFiles")):
            if torrent.state not in _SETTLED_STATES:
                return _refusal(torrent, f"state {torrent.state!r} is not that of a finished torrent at rest")
            # ``progress`` counts the selected files only; to its tracker, the torrent is still incomplete.
            if torrent.size is None or torrent.size != torrent.total_size:
                return _refusal(torrent, f"selected size {torrent.size} is not the total size {torrent.total_size}")
            if sharer is not None:
                return _refusal(torrent, f"shares data with {sharer.name} (hash {sharer.torrent_hash})")
            # qBittorrent's seed time includes any from when only some of the files were selected, and the
            # tracker's does not. So at most the time since the last completion counts. The list does not say
            # how much of that the torrent was stopped.
            now = self._clock()
            if not _readable(torrent.completed_at) or not 0 < torrent.completed_at <= now:
                return _refusal(torrent, f"no usable completion time ({torrent.completed_at!r})")
            if _readable(seeding_time):
                seeding_time = min(seeding_time, int(now - torrent.completed_at))
            announce_urls = self._client.fetch_trackers(torrent.torrent_hash)
        return judge(
            progress=torrent.progress,
            seeding_time=seeding_time,
            ratio=torrent.ratio,
            announce_urls=announce_urls,
            rules=self._config.retention_rules,
            seed_buffer_seconds=self._config.retention_seed_buffer_seconds,
        )
