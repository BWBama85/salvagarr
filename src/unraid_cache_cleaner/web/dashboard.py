"""The dashboard's data (#168): one overview, gathered from what the other pages already read.

Nothing is measured here: each figure is read, or added up, from what an existing API carries for
the same sources. "Eligible" is counted now, as ``/api/cleanup`` marks its candidates, and not what
the last cycle found. A source that is missing reads as ``available: false`` with ``None`` for its
figures and has no share in the ledger: never a zero, and never an error.
"""

from __future__ import annotations

from typing import Optional, Sequence, Tuple

from ..extractor import DEFERRED_INCOMPLETE
from .components import _as_int, _number
from .operations import OperationsViewer
from .viewer import DuplicateReportViewer

#: How many of the newest actions the overview lists.
ACTIVITY_ROWS = 10


def dashboard_payload(
    operations: OperationsViewer,
    viewer: DuplicateReportViewer,
    *,
    web_actions_dry_run: Optional[bool],
    history_authorized: bool,
) -> dict:
    """The ``/api/dashboard`` payload.

    ``web_actions_dry_run`` is ``None`` when this server has no action layer, so that nothing
    can be deleted through it. Without ``history_authorized`` (the history gate refuses the
    request) the reclaim rows are neither read nor listed, and ``history_locked`` says so."""

    cleanup = operations.cleanup_api()
    report = viewer.report_api()
    history = viewer.actions_api() if history_authorized else {"available": False, "actions": []}
    health = operations.health(report, cleanup=cleanup)
    run = cleanup["report"]
    # What the last cycle deferred. The extraction page's count keeps an archive that was removed
    # before it could be extracted, because nothing later is ever recorded for it.
    pending = None if run is None else sum(
        row["action"] == "extract" and row["status"] == DEFERRED_INCOMPLETE for row in run["actions"]
    )

    known = cleanup["state_available"]
    eligible = [row for row in cleanup["candidates"] if row["eligible"]]
    waiting = [row for row in cleanup["candidates"] if not row["eligible"]]
    eligible_bytes, waiting_bytes = (sum(_as_int(row["size"]) for row in rows) for rows in (eligible, waiting))
    reclaimable = _reclaimable_bytes(report["report"])
    sizes = [("waiting", waiting_bytes), ("eligible", eligible_bytes)] if known else []
    if reclaimable is not None:
        sizes.append(("reclaimable", reclaimable))
    # Two lists that are newest first; the sort is stable, so rows of one moment keep their order.
    activity = sorted(
        [*cleanup["actions"], *history["actions"]], key=lambda row: _number(row["occurred_at"]) or 0.0, reverse=True
    )
    return {
        "now": cleanup["now"],
        # Nothing this overview could show. The service creates the database before its first
        # cycle ends, so an empty one is still a first run.
        "first_run": not (
            cleanup["report_available"] or cleanup["report_malformed"] or cleanup["report_unreadable"]
            or report["available"] or cleanup["candidates"] or activity or operations.extraction_recorded()
        ),
        "health": health,
        "dry_run": None if run is None else run["dry_run"],
        "web_actions_dry_run": web_actions_dry_run,
        "duplicates": {"available": reclaimable is not None, "reclaimable_bytes": reclaimable},
        "cleanup": {
            "available": known,
            "eligible_count": len(eligible) if known else None,
            "eligible_bytes": eligible_bytes if known else None,
            "waiting_count": len(waiting) if known else None,
            "waiting_bytes": waiting_bytes if known else None,
        },
        "extraction": {
            "available": pending is not None,
            "enabled": health["extraction"]["enabled"],
            "pending_count": pending,
        },
        "ledger": _ledger(sizes),
        "activity": {
            "available": known or history["available"],
            "history_locked": not history_authorized,
            "rows": activity[:ACTIVITY_ROWS],
        },
    }


def _reclaimable_bytes(report: Optional[dict]) -> Optional[int]:
    """The Plex report's reclaimable total, or ``None`` for anything that is not a size: its
    provider vouches only for a JSON object."""

    totals = (report or {}).get("totals")
    value = totals.get("reclaimable_bytes") if isinstance(totals, dict) else None
    return value if isinstance(value, int) and not isinstance(value, bool) and 0 <= value < 2**63 else None


def _ledger(sizes: Sequence[Tuple[str, int]]) -> dict:
    """The space ledger: each segment's bytes, and its share in percent to one decimal.

    The shares add up to exactly 100, so the bar is exactly full: what rounding down leaves over
    goes, a tenth each, to the segments that lost most. It is reckoned in whole numbers."""

    total = sum(size for _, size in sizes)
    if not total:
        return {"empty": True, "total_bytes": 0, "segments": []}
    tenths = [size * 1000 // total for _, size in sizes]
    by_loss = sorted(range(len(sizes)), key=lambda i: sizes[i][1] * 1000 % total, reverse=True)
    for i in by_loss[: 1000 - sum(tenths)]:
        tenths[i] += 1
    return {
        "empty": False,
        "total_bytes": total,
        "segments": [{"key": key, "bytes": size, "percent": share / 10} for (key, size), share in zip(sizes, tenths)],
    }
