"""The health verdict (#119): is the cleaner working, judged by what it left on disk.

Pure over the payloads that ``web.operations.OperationsViewer`` and the duplicate-report viewer
produce. A verdict holds states, times and counts, never a path or a recorded message (an error
can name a file or a torrent), so it can be shown to a reader without a credential.
"""

from __future__ import annotations

import time
from typing import List, Optional, Sequence, Tuple

OK, DEGRADED, UNKNOWN = "ok", "degraded", "unknown"

#: The last cleanup cycle is stale once it finished more than this many poll intervals ago.
STALE_POLL_INTERVALS = 3

#: Nothing schedules the Plex report, so its age only informs: it is stale after seven days.
REPORT_STALE_DAYS = 7

#: How far in the future a cycle may have finished before the clock is taken to be wrong.
CLOCK_SKEW_SECONDS = 60


def health_verdict(
    cleanup: dict,
    report: dict,
    *,
    extract_enabled: bool,
    failed_extractions: Optional[int],
    now: float,
    poll_interval_seconds: int,
) -> dict:
    """Judge the last cleanup cycle (the run-report keys of the cleanup payload) and the Plex
    report (the report API's payload), and report the failed extractions beside them.

    A cycle that was never recorded and a report that was never generated are ``unknown``, which
    is not a fault. The whole is ``degraded`` when either is, else ``ok`` when either is. Failed
    extractions only inform: an archive that never extracts stays failed, also once it is gone,
    so counting it as a fault would leave the container unhealthy for good. Their count is
    ``None`` while extraction is off, or when the ledger could not be read."""

    blocks = {"cleanup": _cleanup(cleanup, now, poll_interval_seconds), "report": _report(report, now)}
    states = [block["status"] for block in blocks.values()]
    return {
        "status": DEGRADED if DEGRADED in states else OK if OK in states else UNKNOWN,
        **blocks,
        "extraction": {"enabled": extract_enabled, "failed_count": failed_extractions},
    }


def _cleanup(payload: dict, now: float, poll_interval_seconds: int) -> dict:
    report = payload.get("report")
    finished = report["finished_at"] if report else None
    errors = len(report["errors"]) if report else 0
    stale = finished is not None and now - finished > STALE_POLL_INTERVALS * poll_interval_seconds
    reasons = _found(
        ("unreadable", payload.get("report_unreadable")),
        ("malformed", payload.get("report_malformed")),
        ("clock-skew", finished is not None and finished - now > CLOCK_SKEW_SECONDS),
        ("stale", stale),
        ("errors", errors),
    )
    return {
        "status": _status(reasons, finished),
        "reasons": reasons,
        "last_finished_at": finished,
        "stale": stale,
        "error_count": errors,
    }


def _report(payload: dict, now: float) -> dict:
    # The provider vouches only for a JSON object, so a value of the wrong type reads as absent.
    report = payload.get("report") or {}
    generated = _epoch(report.get("generated_at"))
    recorded = report.get("errors")
    errors = len(recorded) if isinstance(recorded, list) else 0
    reasons = _found(("errors", errors))
    return {
        "status": _status(reasons, generated),
        "reasons": reasons,
        "generated_at": generated,
        "stale": generated is not None and now - generated > REPORT_STALE_DAYS * 86400,
        "error_count": errors,
    }


def _found(*checks: Tuple[str, object]) -> List[str]:
    return [reason for reason, found in checks if found]


def _status(reasons: Sequence[str], stamp: Optional[float]) -> str:
    return DEGRADED if reasons else UNKNOWN if stamp is None else OK


def _epoch(value: object) -> Optional[float]:
    """``value`` when it is a time the clock functions accept (so also a finite number), else ``None``."""

    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    try:
        time.gmtime(value)
    except (OverflowError, OSError, ValueError):
        return None
    return float(value)


def _iso(epoch: float) -> str:
    try:
        return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(epoch))
    except (OverflowError, OSError, ValueError):  # gmtime accepts years that strftime does not
        return str(epoch)


def describe(verdict: dict) -> str:
    """The verdict as one line: ``healthy``, ``unhealthy`` or ``unknown``, and what says so."""

    cleanup, report = verdict["cleanup"], verdict["report"]
    if verdict["status"] == DEGRADED:
        faults = [_cleanup_fault(cleanup)] if cleanup["reasons"] else []
        if report["reasons"]:
            faults.append(f"the Plex duplicate report holds {report['error_count']} error(s)")
        return "unhealthy: " + "; ".join(faults)
    if cleanup["status"] == UNKNOWN:
        facts = ["no cleanup cycle recorded yet"]
    else:
        facts = [f"last cleanup cycle finished {_iso(cleanup['last_finished_at'])}"]
    if report["status"] == OK:
        age = f", more than {REPORT_STALE_DAYS} days ago" if report["stale"] else ""
        facts.append(f"Plex duplicate report generated {_iso(report['generated_at'])}{age}")
    failed = verdict["extraction"]["failed_count"]
    if failed:
        facts.append(f"{failed} failed extraction(s)")
    return ("healthy: " if verdict["status"] == OK else "unknown: ") + "; ".join(facts)


def _cleanup_fault(block: dict) -> str:
    texts = {
        "unreadable": "the last-run report exists but this process cannot read it",
        "malformed": "the last-run report is not one the service writes",
        "clock-skew": "in the future (clock-skew)",
        "stale": f"older than {STALE_POLL_INTERVALS}x POLL_INTERVAL_SECONDS",
        "errors": f"with {block['error_count']} error(s) in its report",
    }
    faults = [texts[reason] for reason in block["reasons"]]
    if block["last_finished_at"] is not None:
        faults.insert(0, f"last cleanup cycle finished {_iso(block['last_finished_at'])}")
    return ", ".join(faults)
