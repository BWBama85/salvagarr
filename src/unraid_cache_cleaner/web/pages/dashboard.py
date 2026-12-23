"""The dashboard (#170), the home page: does the cleaner work, what waits, what can it give back.

It renders the ``/api/dashboard`` payload and nothing else."""

from __future__ import annotations

from typing import List, Optional, Tuple

from ...health import DEGRADED, OK, STALE_POLL_INTERVALS, UNKNOWN
from ..components import _esc, _fmt_bytes, _number, _path_html, _stamp, _tag
from ..layout import NavEntry, NavItems, _page, ops_footer
from . import actions as actions_page
from . import cleanup as cleanup_page
from . import duplicates as duplicates_page
from . import extraction as extraction_page

PATH = "/"
NAV = NavEntry("Dashboard", PATH)

_QUICK_START = "https://github.com/BWBama85/unraid-cache-cleaner#quick-start"

_STATE_TAGS = {
    OK: _tag("ok", "keep"), DEGRADED: _tag("needs attention", "bad"), UNKNOWN: _tag("no data", "unknown"),
}

#: What is wrong with the last cycle, and what to do about it, by the health verdict's reasons.
_CLEANUP_FAULTS = {
    "unreadable": "The last run&#x27;s report exists, but this web process cannot read it "
    "(permissions, or not a regular file).",
    "malformed": "The last run&#x27;s report does not have the shape the cleaner writes.",
    "clock-skew": "The last cleanup cycle is dated in the future. Check the clocks of the server and its containers.",
    "stale": f"The last cleanup cycle finished more than {STALE_POLL_INTERVALS} poll intervals ago. "
    "Check that the cleaner is still running, and its log for failed cycles.",
    "errors": "The last cleanup cycle recorded errors. The Cleanup page lists them.",
}

_STATUS_CSS = {"deleted": "keep", "extracted": "keep", "failed": "bad", "error": "bad"}

#: The ledger's segments: name, page, and what each part waits for.
_SEGMENTS = {
    "waiting": ("Waiting", cleanup_page.PATH, "Orphaned files whose grace period or minimum age has not passed"),
    "eligible": ("Eligible", cleanup_page.PATH, "Orphaned files that the next live cycle can delete"),
    "reclaimable": ("Reclaimable", duplicates_page.PATH, "Redundant copies in the duplicate report, never deleted on their own"),
}


def _mode(payload: dict) -> str:
    """Whether deletes are real, for each of the two switches this server knows about."""

    dry, live = [], []
    if payload["dry_run"] is not None:
        if payload["dry_run"]:
            dry.append("<code>DRY_RUN</code> was on in the last cleanup cycle, so it deleted nothing.")
        else:
            live.append("<code>DRY_RUN</code> was off in the last cleanup cycle, so its deletes were real.")
    if payload["web_actions_dry_run"] is not None:
        if payload["web_actions_dry_run"]:
            dry.append("<code>WEB_ACTIONS_DRY_RUN</code> is on, so confirming a reclaim deletes nothing.")
        else:
            live.append("<code>WEB_ACTIONS_DRY_RUN</code> is off, so a confirmed reclaim deletes the copies.")
    notice = f'<div class="warn"><strong>Dry run.</strong> {" ".join(dry)}</div>' if dry else ""
    return notice + (f'<p class="sub"><strong>Live.</strong> {" ".join(live)}</p>' if live else "")


def _ago(now: float, then: object) -> str:
    """The age of ``then``, or its time where that lies ahead of this server's clock."""

    moment = _number(then)
    return _stamp(then) if moment is None or moment > now else f"{cleanup_page._duration(now - moment)} ago"


def _health(payload: dict) -> str:
    """One line of facts, one for each source, and a sentence for each fault."""

    now, health = payload["now"], payload["health"]
    cleanup, report, extraction = health["cleanup"], health["report"], health["extraction"]

    if cleanup["last_finished_at"] is not None:
        cycle = f"last cycle finished {_ago(now, cleanup['last_finished_at'])}"
    else:
        cycle = "last run not usable" if cleanup["reasons"] else "no report of a finished cycle"

    report_tag = _STATE_TAGS[report["status"]]
    if report["generated_at"] is not None:
        generated = f"report generated {_ago(now, report['generated_at'])}"
        if report["stale"]:
            report_tag += " " + _tag("aging", "unknown")
            generated += ", regenerate it for current figures"
    else:
        generated = "report without a date" if payload["duplicates"]["available"] else "no usable report"

    failed = extraction["failed_count"]
    if not extraction["enabled"]:
        extraction_tag, archives = _tag("off", "unknown"), "in this web process"
    elif failed is None:
        extraction_tag, archives = _STATE_TAGS[UNKNOWN], "state database not available"
    elif failed:
        extraction_tag, archives = _tag(f"{failed} failed", "unknown"), "and not extracted since"
    else:
        extraction_tag, archives = _tag("on", "unknown"), "no failed archive on record"

    facts = (
        (cleanup_page, _STATE_TAGS[cleanup["status"]], cycle),
        (duplicates_page, report_tag, generated),
        (extraction_page, extraction_tag, archives),
    )
    line = "".join(
        f'<li><a href="{page.PATH}">{_esc(page.NAV.title)}</a> {tag} {_esc(text)}</li>' for page, tag, text in facts
    )
    faults = [_CLEANUP_FAULTS[reason] for reason in cleanup["reasons"]]
    if report["reasons"]:
        faults.append("The duplicate report was generated with errors. The Duplicates page lists them.")
    return f'<ul class="facts">{line}</ul>' + "".join(f'<div class="err">{fault}</div>' for fault in faults)


def _tile(href: str, value: object, label: str, css: str = "") -> str:
    return (
        f'<a class="tile{css}" href="{href}"><div class="n">{_esc(value)}</div>'
        f'<div class="l">{_esc(label)}</div></a>'
    )


def _uncounted(payload: dict) -> Tuple[str, str]:
    """Why there is no figure for the orphaned files, and for the redundant copies ("" where there is one).

    That the state database opens does not mean that anything was scanned: it is created before the
    first cycle ends, and also by the action layer and by ``extract``. So without a run report its
    count stands only where it holds an orphan. The actions do not tell: the payload has the newest alone."""

    cleanup, orphans, copies = payload["cleanup"], "", ""
    if not cleanup["available"]:
        orphans = "No usable state database"
    elif payload["health"]["cleanup"]["status"] == UNKNOWN and not (cleanup["eligible_count"] or cleanup["waiting_count"]):
        orphans = "No usable run report"
    if not payload["duplicates"]["available"]:
        copies = "No usable duplicate report"
    return orphans, copies


def _headlines(payload: dict) -> str:
    duplicates, cleanup, extraction = payload["duplicates"], payload["cleanup"], payload["extraction"]
    no_orphans, no_copies = _uncounted(payload)
    reclaimable, eligible, pending = ("—", no_copies), ("—", no_orphans), ("—", "No usable run report")
    if not no_copies:
        reclaimable = _fmt_bytes(duplicates["reclaimable_bytes"]), "Reclaimable in the duplicate report"
    if not no_orphans:
        eligible = _fmt_bytes(cleanup["eligible_bytes"]), f"Eligible in {cleanup['eligible_count']} orphaned file(s)"
    if extraction["pending_count"] or (extraction["enabled"] and extraction["available"]):
        pending = extraction["pending_count"], "Archive(s) deferred by the last cycle"
    elif not extraction["enabled"]:
        pending = "—", "Extraction is off in this web process"
    return (
        '<div class="totals">'
        + _tile(duplicates_page.PATH, *reclaimable, " primary")
        + _tile(cleanup_page.PATH, *eligible)
        + _tile(extraction_page.PATH, *pending)
        + "</div>"
    )


def _ledger(payload: dict) -> str:
    ledger, activity, (no_orphans, no_copies) = payload["ledger"], payload["activity"], _uncounted(payload)
    notes = [f"{no_orphans}, so orphaned files are not counted."] if no_orphans else []
    if no_copies:
        notes.append(f"{no_copies}, so redundant copies are not counted.")
    if ledger["empty"]:
        if len(notes) < 2:
            notes.insert(0, "Scanned, and there is no space to give back.")
        elif payload["cleanup"]["available"] and not (activity["rows"] or activity["history_locked"]):
            # There is no run report, and the record can be read and holds no trace of a cycle or a reclaim.
            notes.insert(0, "Nothing scanned yet.")
        return f'<div class="empty">{" ".join(notes)}</div>'

    bar, rows = [], []
    for segment in ledger["segments"]:
        key, share = segment["key"], f'{segment["percent"]:.1f}%'
        if no_orphans and key != "reclaimable":
            continue
        name, href, waits_for = _SEGMENTS[key]
        size = _fmt_bytes(segment["bytes"])
        if segment["bytes"]:
            bar.append(f'<div class="{key}" style="width:{share}" title="{name}: {size}, {share}"></div>')
        rows.append(
            f'<tr><td><span class="key {key}"></span><a href="{href}">{name}</a><br><span class="sub">{waits_for}</span></td>'
            f'<td class="num">{size}</td><td class="num">{share}</td></tr>'
        )
    note = f'<p class="sub">{" ".join(notes)}</p>' if notes else ""
    return (
        f'{note}<div class="ledger" aria-hidden="true">{"".join(bar)}</div>'
        "<table><thead><tr><th>Part</th><th>Size</th><th>Share</th></tr></thead>"
        f'<tbody>{"".join(rows)}</tbody></table>'
    )


def _activity_row(now: float, row: dict) -> str:
    action, status = str(row["action"]), str(row["status"])
    if action.startswith("web-reclaim:"):
        action = f"reclaim ({actions_page._action_backend(action)})"
        size = _fmt_bytes(row["size"]) if status == "deleted" else "—"
    else:
        size = cleanup_page._action_size(row)
    tag = _tag(status.replace("_", " "), _STATUS_CSS.get(status, "unknown"))
    return (
        f'<tr><td title="{_esc(_stamp(row["occurred_at"]))}">{_esc(_ago(now, row["occurred_at"]))}</td>'
        f'<td>{_esc(action)} {tag}<br>{_path_html(row["path"])}</td><td class="num">{_esc(size)}</td></tr>'
    )


def _activity(payload: dict) -> str:
    activity = payload["activity"]
    kinds = "orphan-cleanup, extraction and reclaim"
    more = f'For details, see <a href="{cleanup_page.PATH}">Cleanup</a> and the <a href="{actions_page.PATH}">reclaim history</a>.'
    if activity["history_locked"]:
        kinds = "orphan-cleanup and extraction"
        more += " Reclaims are left out here, because that history is locked."
    if activity["rows"]:
        return (
            f'<p class="sub">The newest {kinds} actions. {more}</p>'
            "<table><thead><tr><th>When</th><th>What</th><th>Size</th></tr></thead>"
            f'<tbody>{"".join(_activity_row(payload["now"], row) for row in activity["rows"])}</tbody></table>'
        )
    # Seeding retention's own removals are not among these kinds, so the sentence names what it is about.
    found = f"No {kinds.replace(' and ', ' or ')} actions recorded yet." if activity["available"] else "No action history is available."
    return f'<div class="empty">{found} {more}</div>'


def render_dashboard_html(payload: dict, *, nav: Optional[NavItems] = None) -> str:
    """Render the ``/api/dashboard`` payload as the home page (pure)."""

    body: List[str] = ["<h1>Dashboard</h1>", _mode(payload)]
    if payload["first_run"]:
        body.append(
            '<div class="empty">Nothing is recorded yet. This page fills in once the cleaner has finished its '
            "first cycle. If it stays empty, compare the qBittorrent address and login and the download "
            f'folder with the <a href="{_QUICK_START}">Quick Start</a>. Duplicates appear once '
            "<code>plex-duplicates</code> has written its first report.</div>"
        )
    else:
        body += [
            _health(payload), _headlines(payload),
            "<h2>Space ledger</h2>", _ledger(payload),
            "<h2>Recent activity</h2>", _activity(payload),
        ]
    return _page("Dashboard", "".join(body), footer_note=ops_footer(payload["now"]), nav=nav, active=PATH)
