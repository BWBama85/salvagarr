"""Persistent candidate state."""

from __future__ import annotations

import logging
import os
import stat
import secrets
import sqlite3
import threading
import time
from pathlib import Path
from typing import Callable, Optional, Sequence, TypeVar

from .extractor import DEFERRED_INCOMPLETE, FAILED, SKIPPED_PRESENT, WOULD_EXTRACT
from .models import (
    CLAIM_BUSY,
    CLAIM_DONE,
    CLAIM_NEW,
    ActionRecord,
    CandidateRecord,
    ClaimResult,
    FileRecord,
)

LOGGER = logging.getLogger(__name__)

T = TypeVar("T")

# SQLite's default busy timeout is 5s. A slow complete_extraction (an
# executemany over many extraction_outputs rows on a contended disk) can hold the
# write lock longer than that, so a concurrent claim_extraction INSERT would raise
# "database is locked" and surface as a spurious extraction failure (#45). Raise
# the per-connection wait so a claim blocks for the writer to finish instead. This
# is SQLite's own busy-handler (it sleeps and retries acquiring the lock up to the
# timeout), so it needs no application-level retry on top — which would only
# compound the wait and, on the rollback-journal fallback path, risk replaying a
# transaction whose commit failed. Past the timeout the OperationalError simply
# propagates and the caller (Extractor.extract_all) retries the archive next
# cycle, exactly as before — just far less often.
_BUSY_TIMEOUT_SECONDS = 30.0

# A claim held by a crashed extraction would otherwise block that archive from
# ever being retried. A claim older than this is considered abandoned and may be
# reclaimed. Comfortably longer than any real extraction (unar's own timeout is
# an hour), short enough that a crash recovers within a few poll cycles.
#
# This constant is also the *bound* on the crash-window exposure (#41 fix 3): if a
# process dies after `unar` has written the media but before `complete_extraction`
# records it, the row stays `'claimed'` and the next cycle returns CLAIM_BUSY
# (the media is on disk but unrecorded, hence unprotected) for at most this long.
# Once the TTL lapses the claim is reclaimed, the archive re-extracted, and its
# outputs re-recorded — so eventual correctness holds and the gap is bounded.
# Keep it >= the archive tool's own timeout (default 3600s) so a genuinely slow
# extraction is never mistaken for a crash and reclaimed out from under itself.
CLAIM_TTL_SECONDS = 7200

#: SQL ``LIKE`` prefix selecting only the web GUI's reclaim audit rows (written by
#: :class:`~salvagarr.web_actions.ReclaimService` as ``web-reclaim:*``),
#: so the read-only history endpoint never surfaces the cleaner's/extractor's own
#: rows in the shared ``actions`` table.
_WEB_RECLAIM_LIKE = "web-reclaim:%"

#: The web pages' two newest-first lists: the cleaner's own actions and the web reclaims. Each
#: names its rows as the partial index it is read from does (``ix_actions_cleanup_unskipped``,
#: ``ix_actions_web_reclaim``), in literals: a bound ``LIKE`` pattern would not match the index.
#: The first leaves out skipped extractions (#237): an archive that is extracted already adds one in
#: every live cycle while it is on disk, and a few such archives would crowd out all the rest.
_CLEANUP_ROWS = f"action IN ('delete', 'rmdir', 'extract') AND status != '{SKIPPED_PRESENT}'"
_WEB_RECLAIM_ROWS = f"action LIKE '{_WEB_RECLAIM_LIKE}'"
_NEWEST = "SELECT path, action, status, size, message, occurred_at{} FROM actions WHERE {} ORDER BY occurred_at DESC, id DESC LIMIT ?"

#: Hard cap on the history the read-only endpoint returns, so a page load can never
#: pull an unbounded audit table into memory regardless of the requested limit.
_ACTION_HISTORY_MAX = 1000

#: Cap on the per-path audit rows the reconciliation sweep loads for one sibling (#74).
#: A single media path accrues at most a handful of reclaim/reconcile rows, so this
#: bounds a pathological case without limiting any real trail.
_RECONCILE_EVIDENCE_LIMIT = 50

#: The content-hash cache (#92) is a cache, not a source of truth: never let a lock
#: on it stall a read-only report for the store's 30s. A brief wait, then fail open.
_HASH_CACHE_BUSY_TIMEOUT_SECONDS = 5.0

#: Bound on the hash cache's row count. ``ON CONFLICT`` already caps a live copy to
#: one row per mode, so the only unbounded source is copies that vanish from the
#: library entirely; the least-recently-updated rows past this cap are pruned on
#: close. Generous enough never to evict a real library's working set.
_HASH_CACHE_MAX_ROWS = 500_000


#: Cap on the cleanup page's recent-actions list (#116). The candidate, archive and
#: output lists are never capped: each is bounded by what is on disk now.
_WEB_ROW_MAX = 1000


#: How many archives the extraction page shows as failed: those the ledger does not hold whose
#: latest outcome, a dry run's ``would_extract`` aside, is a failure. The page ranks the whole
#: history to say so; this reads the failed rows (``ix_actions_failed_extract``) and the history of
#: their paths. The statuses are literals so that the planner knows them and can match that index.
_FAILED_ARCHIVES = f"""
    SELECT COUNT(*) FROM (
        SELECT DISTINCT path FROM actions WHERE action = 'extract' AND status = '{FAILED}'
    ) AS failed
    WHERE NOT EXISTS (SELECT 1 FROM extractions WHERE archive_path = failed.path)
    AND '{FAILED}' = (
        SELECT status FROM actions
        WHERE path = failed.path AND action = 'extract' AND status != '{WOULD_EXTRACT}'
        ORDER BY occurred_at DESC, id DESC LIMIT 1
    )
"""


class _ReadOnlyStore:
    """A long-lived, read-only connection to the state DB for web request threads.

    * **One long-lived connection, reused** (opened lazily, guarded by a lock). A
      per-request connection on a WAL DB is a write on GET: closing the last one
      checkpoints the WAL. A reused connection makes a page load a pure ``SELECT``.
      The lock serializes request threads (SQLite forbids concurrent use).
    * **Opened ``mode=ro``, then ``PRAGMA query_only``**: the open itself can never
      create a missing DB (no exists-then-open race), and no statement can write.
    * A missing, legacy (table absent) or corrupt store reads as ``None``
      (unavailable), never a propagated exception or a page 500.
    """

    def __init__(self, db_path: Path) -> None:
        self._db_path = db_path
        self._lock = threading.Lock()
        self._conn: Optional[sqlite3.Connection] = None
        self._identity: Optional[tuple] = None

    def _read(self, query: Callable[[sqlite3.Connection], T]) -> Optional[T]:
        """Run ``query`` inside one read transaction (a single WAL snapshot, so related
        tables are mutually consistent), or return ``None`` when the store is unusable."""

        with self._lock:
            conn = self._ensure_conn()
            if conn is None:
                return None
            try:
                conn.execute("BEGIN")
                try:
                    return query(conn)
                finally:
                    conn.execute("ROLLBACK")
            except sqlite3.DatabaseError:
                return None

    def _ensure_conn(self) -> Optional[sqlite3.Connection]:
        # The connection is reused only while the path still names the file it opened: a
        # database moved aside reads as unavailable, and one replaced at the path is reopened.
        try:
            st = os.stat(self._db_path)
            # Only a regular file is a database: SQLite's open of a FIFO would block the reader
            # (and the navigation check) with its lock held.
            identity: Optional[tuple] = (st.st_dev, st.st_ino) if stat.S_ISREG(st.st_mode) else None
        except OSError:
            identity = None
        if self._conn is not None and identity == self._identity:
            return self._conn
        if self._conn is not None:
            self._conn.close()
            self._conn = None
        if identity is None:
            return None
        # A path swapped for a FIFO between the check above and SQLite's open can still block
        # here: SQLite opens the database by name, to find its -wal and -shm files beside it.
        conn: Optional[sqlite3.Connection] = None
        try:
            uri = self._db_path.absolute().as_uri() + "?mode=ro"
            conn = sqlite3.connect(
                uri, uri=True, check_same_thread=False, timeout=_BUSY_TIMEOUT_SECONDS,
                isolation_level=None,
            )
            conn.row_factory = sqlite3.Row
            conn.execute("PRAGMA query_only=ON")
            # Make SQLite open the file now, then check the path still names the file it was
            # checked as: a database swapped in meanwhile must not be cached under the old
            # identity (restoring the old one would then keep serving the other).
            conn.execute("SELECT 1 FROM sqlite_master LIMIT 1").fetchall()
        except (sqlite3.DatabaseError, ValueError):
            if conn is not None:
                conn.close()  # a corrupt file: never leave its descriptor open
            return None
        try:
            after = os.stat(self._db_path)
            same = (after.st_dev, after.st_ino) == identity
        except OSError:
            same = False
        if not same:
            conn.close()
            return None
        self._conn, self._identity = conn, identity
        return conn


class WebActionHistoryReader(_ReadOnlyStore):
    """The web-reclaim audit rows for ``/actions`` + ``/api/actions`` (#62).

    Only ``web-reclaim:*`` rows (not the cleaner's/extractor's own), ordered
    ``occurred_at DESC, id DESC`` and capped.
    """

    def __init__(self, db_path: Path, *, limit: int = 200) -> None:
        super().__init__(db_path)
        self._limit = max(0, min(int(limit), _ACTION_HISTORY_MAX))

    def __call__(self) -> Optional[list[dict]]:
        if self._limit == 0:
            return None
        query = _NEWEST.format("", _WEB_RECLAIM_ROWS)
        return self._read(lambda conn: [dict(row) for row in conn.execute(query, (self._limit,))])


class CleanupStateReader(_ReadOnlyStore):
    """The cleanup page's view of the store (#116): the live orphan candidates and the
    recent cleaner/extractor actions, read in one snapshot.

    Returns ``{"candidates", "candidate_count", "actions"}`` or ``None``: every
    candidate, and the most recent ``delete``, ``rmdir`` and ``extract`` actions (never
    the web layer's ``web-reclaim:*`` rows, nor a skipped extraction).
    """

    def __init__(self, db_path: Path, *, limit: int = 200) -> None:
        super().__init__(db_path)
        self._limit = max(1, min(int(limit), _WEB_ROW_MAX))

    def __call__(self) -> Optional[dict]:
        return self._read(self._query)

    def _query(self, conn: sqlite3.Connection) -> dict:
        candidates = conn.execute(
            "SELECT path, size, mtime, first_seen, last_seen FROM candidates "
            "ORDER BY first_seen ASC, path ASC"
        ).fetchall()
        observed = "observed_size" if "observed_size" in {
            row[1] for row in conn.execute("PRAGMA table_info(actions)")
        } else "NULL AS observed_size"
        actions = conn.execute(_NEWEST.format(f", {observed}", _CLEANUP_ROWS), (self._limit,)).fetchall()
        return {
            "candidates": [dict(row) for row in candidates],
            "candidate_count": len(candidates),
            "actions": [dict(row) for row in actions],
        }


class ExtractionLedgerReader(_ReadOnlyStore):
    """The extraction page's view of the store (#117), read in one snapshot.

    The ledger (``extractions``) only ever holds ``claimed`` or ``extracted`` rows: a
    deferral never claims and a failure releases its claim. So each archive's latest
    *recorded service outcome* (the ``extract`` rows the service writes per cycle) is
    returned beside it, taken over the whole history; the one-shot ``extract`` command
    records none. Nothing is capped: the archives and outputs are bounded by the
    ledger itself. The claim ``token`` is never selected.
    """

    def __call__(self) -> Optional[dict]:
        return self._read(self._query)

    def has_ledger_rows(self) -> bool:
        """Whether the ledger holds any archive or output row (the nav predicate when
        extraction is disabled). Unreadable reads as ``False``."""

        found = self._read(
            lambda conn: conn.execute("SELECT EXISTS(SELECT 1 FROM extractions)").fetchone()[0]
            or conn.execute(
                "SELECT EXISTS(SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'extraction_outputs')"
            ).fetchone()[0]
            and conn.execute("SELECT EXISTS(SELECT 1 FROM extraction_outputs)").fetchone()[0]
        )
        return bool(found)

    def failed_count(self) -> Optional[int]:
        """The extraction page's failed count, for the health check that asks for it every
        minute: read without ranking the whole history. ``None`` when unreadable."""

        return self._read(lambda conn: conn.execute(_FAILED_ARCHIVES).fetchone()[0])

    @staticmethod
    def _query(conn: sqlite3.Connection) -> dict:
        # A ledger from before #41 has no size/mtime fingerprint columns: read NULL for them
        # rather than failing the whole snapshot (the reader never migrates the schema).
        present = {row[1] for row in conn.execute("PRAGMA table_info(extractions)")}
        size, mtime = (column if column in present else f"NULL AS {column}" for column in ("size", "mtime"))
        archives = conn.execute(
            f"SELECT archive_path, status, claimed_at, extracted_at, {size}, {mtime} FROM extractions "
            "ORDER BY COALESCE(extracted_at, claimed_at) DESC, archive_path ASC"
        ).fetchall()
        has_outputs = conn.execute(
            "SELECT EXISTS(SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'extraction_outputs')"
        ).fetchone()[0]
        outputs = conn.execute(
            "SELECT output_path, archive_path, created_at FROM extraction_outputs "
            "ORDER BY created_at DESC, output_path ASC"
        ).fetchall() if has_outputs else []
        # observed_size is absent from a database the service has not upgraded yet.
        columns = {row[1] for row in conn.execute("PRAGMA table_info(actions)")}
        observed = "observed_size" if "observed_size" in columns else "NULL AS observed_size"
        latest = (
            "SELECT id, path, status, message, observed_size, occurred_at FROM ("
            f" SELECT id, path, status, message, {observed}, occurred_at, ROW_NUMBER() OVER ("
            "  PARTITION BY path ORDER BY occurred_at DESC, id DESC) AS rank"
            " FROM actions WHERE action = 'extract'{}) WHERE rank = 1 ORDER BY path"
        )
        # Each archive's latest extract action (newest occurred_at, newest id on a tie), and
        # its latest live one: a dry run's would_extract never consults the ledger, so it is
        # shown as an observation but never decides the status.
        outcomes = conn.execute(latest.format("")).fetchall()
        live = conn.execute(latest.format(" AND status != ?"), (WOULD_EXTRACT,)).fetchall()
        # And its latest deferral or failure, which a later skip or dry run does not hide.
        problems = conn.execute(
            latest.format(" AND status IN (?, ?)"), (DEFERRED_INCOMPLETE, FAILED)
        ).fetchall()
        return {
            "archives": [dict(row) for row in archives],
            "outputs": [dict(row) for row in outputs],
            "outcomes": [dict(row) for row in outcomes],
            "live_outcomes": [dict(row) for row in live],
            "problem_outcomes": [dict(row) for row in problems],
        }


class HashCache:
    """Persistent, fail-open cache of content-hash digests for the Plex report (#92).

    Keyed by a logical copy's ordered part identities plus a mode/algorithm
    discriminator, so ``HASH_MODE=full``/``partial`` no longer re-reads every media
    file on every report run. Speed is never traded for a wrong verdict:

    * A hit returns a previously computed digest **only** when the copy's full
      fingerprint (each part's ``size`` and ``mtime_ns``) still matches — any drift is
      a miss, so a changed file is re-hashed. The hasher still repeats every safety
      check (path map, regular-file, symlink, root-escape, on-disk size) on a hit; the
      cache elides only the byte read, never the safety re-validation.
    * The ``mode_key`` folds in the digest algorithm and sampled-region size (see
      :func:`hasher._cache_mode_key`), so a future tuning of either can never serve a
      digest computed under the old scheme, and a ``full`` digest is never served for a
      ``partial`` request or vice-versa (distinct ``mode_key`` rows).
    * Every failure is swallowed and disables the cache for the rest of the run
      (fail-open): a corrupt, locked, or unwritable DB degrades to live hashing — never
      a wrong verdict, and never a repeated multi-second lock wait.

    Opened only when the hash pass actually runs (never for ``HASH_MODE=off``), on its
    own sidecar DB so it never touches the cleaner's ``state.sqlite3`` schema. Its
    parent directory is created lazily here, not in :meth:`Config.ensure_directories`,
    to keep ``HASH_MODE=off`` free of all cache I/O. Writes are buffered and flushed in
    one transaction at :meth:`close`; a single cache instance is created, used, and
    closed within one report generation on one thread.
    """

    def __init__(
        self,
        db_path: Path,
        *,
        busy_timeout_seconds: float = _HASH_CACHE_BUSY_TIMEOUT_SECONDS,
        max_rows: int = _HASH_CACHE_MAX_ROWS,
    ) -> None:
        self._db_path = db_path
        self._max_rows = max_rows
        self._pending: dict[tuple[str, str], tuple[str, str]] = {}
        self._disabled = False
        self._conn: Optional[sqlite3.Connection] = None
        conn: Optional[sqlite3.Connection] = None
        try:
            db_path.parent.mkdir(parents=True, exist_ok=True)
            conn = sqlite3.connect(db_path, timeout=busy_timeout_seconds)
            conn.row_factory = sqlite3.Row
            # WAL keeps a concurrent second generation (rare, but possible: a CLI
            # plex-duplicates alongside a web rescan) from blocking a read; if the
            # mount rejects WAL, SQLite silently keeps the default journal mode.
            try:
                conn.execute("PRAGMA journal_mode=WAL")
            except sqlite3.OperationalError:  # pragma: no cover - mount-dependent
                pass
            with conn:
                conn.execute(
                    """
                    CREATE TABLE IF NOT EXISTS hash_cache (
                        copy_key TEXT NOT NULL,
                        mode_key TEXT NOT NULL,
                        fingerprint TEXT NOT NULL,
                        digest TEXT NOT NULL,
                        updated_at REAL NOT NULL,
                        PRIMARY KEY (copy_key, mode_key)
                    )
                    """
                )
        except (sqlite3.DatabaseError, OSError) as exc:
            LOGGER.warning("hash cache disabled (open failed) at %s: %s", db_path, exc)
            self._disabled = True
            if conn is not None:
                try:
                    conn.close()
                except sqlite3.DatabaseError:  # pragma: no cover - defensive
                    pass
            return
        self._conn = conn

    def get(self, copy_key: str, mode_key: str, fingerprint: str) -> Optional[str]:
        """Return the cached digest for this copy+mode, or ``None`` on any miss.

        A miss is: cache disabled, no row, or a row whose stored fingerprint no longer
        matches (size/mtime drift) — the caller then hashes live. A read failure
        disables the cache for the rest of the run.
        """

        if self._disabled or self._conn is None:
            return None
        try:
            row = self._conn.execute(
                "SELECT fingerprint, digest FROM hash_cache WHERE copy_key = ? AND mode_key = ?",
                (copy_key, mode_key),
            ).fetchone()
        except sqlite3.DatabaseError as exc:
            self._disable("read failed", exc)
            return None
        if row is None or row["fingerprint"] != fingerprint:
            return None
        return row["digest"]

    def put(self, copy_key: str, mode_key: str, fingerprint: str, digest: str) -> None:
        """Buffer a freshly computed digest; persisted in one batch at :meth:`close`."""

        if self._disabled:
            return
        self._pending[(copy_key, mode_key)] = (fingerprint, digest)

    def close(self) -> None:
        """Flush buffered digests in one transaction, prune to the cap, and close.

        Idempotent and fail-open: a flush failure is logged and the buffered writes are
        simply dropped (the next run recomputes them) — it never propagates."""

        conn = self._conn
        self._conn = None
        if conn is None:
            self._pending.clear()
            return
        try:
            if self._pending and not self._disabled:
                now = time.time()
                conn.executemany(
                    """
                    INSERT INTO hash_cache (copy_key, mode_key, fingerprint, digest, updated_at)
                    VALUES (?, ?, ?, ?, ?)
                    ON CONFLICT(copy_key, mode_key) DO UPDATE SET
                        fingerprint = excluded.fingerprint,
                        digest = excluded.digest,
                        updated_at = excluded.updated_at
                    """,
                    [(ck, mk, fp, dg, now) for (ck, mk), (fp, dg) in self._pending.items()],
                )
                self._prune(conn)
                conn.commit()
        except sqlite3.DatabaseError as exc:
            LOGGER.warning("hash cache flush failed at %s: %s", self._db_path, exc)
        finally:
            self._pending.clear()
            try:
                conn.close()
            except sqlite3.DatabaseError:  # pragma: no cover - defensive
                pass

    def _prune(self, conn: sqlite3.Connection) -> None:
        if self._max_rows <= 0:
            return
        # ``updated_at`` is unindexed, so the eviction sort is O(n log n) over the whole
        # table; skip it entirely on the common path where the table is under the cap
        # (a cheap COUNT, no sort) and only pay the sort when there is actually
        # something to evict.
        count = conn.execute("SELECT COUNT(*) FROM hash_cache").fetchone()[0]
        if count <= self._max_rows:
            return
        conn.execute(
            "DELETE FROM hash_cache WHERE rowid NOT IN "
            "(SELECT rowid FROM hash_cache ORDER BY updated_at DESC, rowid DESC LIMIT ?)",
            (self._max_rows,),
        )

    def _disable(self, why: str, exc: Exception) -> None:
        LOGGER.warning("hash cache disabled (%s) at %s: %s", why, self._db_path, exc)
        self._disabled = True


class StateStore:
    """Tracks candidates across polling cycles."""

    def __init__(
        self,
        db_path: Path,
        *,
        busy_timeout_seconds: float = _BUSY_TIMEOUT_SECONDS,
        check_same_thread: bool = True,
    ) -> None:
        # ``check_same_thread=False`` lets the web action layer (#34 Phase 2) record
        # an audit row from a request worker thread while the store was opened on
        # the main thread. It is only safe because every reclaim serializes all
        # store access behind the ReclaimService lock — SQLite forbids *concurrent*
        # use of one connection, which that lock prevents; it does not forbid use
        # from another thread once the original is quiescent. The default stays
        # True so the single-threaded cleaner/extractor keep the built-in guard.
        self.db_path = db_path
        self._connection = sqlite3.connect(
            self.db_path, timeout=busy_timeout_seconds, check_same_thread=check_same_thread
        )
        self._connection.row_factory = sqlite3.Row
        self._enable_wal()
        self._initialize()

    def _enable_wal(self) -> None:
        """Switch the DB to WAL journaling so readers never block the writer.

        WAL lets a read (``get_protected_extracted_paths``) run concurrently with
        a slow write (``complete_extraction``), cutting the contention that made a
        concurrent claim time out (#45). It does **not** permit two simultaneous
        *writers* — that is what the raised ``busy_timeout`` covers. Setting the
        mode is idempotent and persists in the DB header. The connection already
        carries the raised ``busy_timeout``, so a momentary lock while a concurrent
        process performs the one-time journal→WAL conversion is waited out rather
        than raised. If the underlying mount genuinely rejects WAL (some network
        filesystems do), SQLite silently keeps the prior mode instead of raising,
        so this degrades to the default journaling rather than failing startup;
        the effective mode is logged either way.
        """

        try:
            row = self._connection.execute("PRAGMA journal_mode=WAL").fetchone()
        except sqlite3.OperationalError as exc:  # pragma: no cover - mount-dependent
            LOGGER.warning("Could not enable WAL journaling on %s: %s", self.db_path, exc)
            return
        effective = (row[0] if row else "") or ""
        if effective.lower() != "wal":
            LOGGER.debug(
                "WAL journaling not enabled on %s (effective mode: %s)",
                self.db_path,
                effective,
            )

    def _initialize(self) -> None:
        with self._connection:
            self._connection.execute(
                """
                CREATE TABLE IF NOT EXISTS candidates (
                    path TEXT PRIMARY KEY,
                    size INTEGER NOT NULL,
                    mtime REAL NOT NULL,
                    first_seen REAL NOT NULL,
                    last_seen REAL NOT NULL
                )
                """
            )
            self._connection.execute(
                """
                CREATE TABLE IF NOT EXISTS actions (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    path TEXT NOT NULL,
                    action TEXT NOT NULL,
                    status TEXT NOT NULL,
                    size INTEGER NOT NULL,
                    message TEXT NOT NULL,
                    occurred_at REAL NOT NULL
                )
                """
            )
            self._exchange_indexes()
            # One row per archive that has been claimed/extracted. Replaces the
            # bash tool's flat processed_files.log: `status='claimed'` is an
            # in-flight claim (with a TTL so a crash can't wedge it), `'extracted'`
            # is the durable idempotency record that stops re-extraction.
            self._connection.execute(
                """
                CREATE TABLE IF NOT EXISTS extractions (
                    archive_path TEXT PRIMARY KEY,
                    status TEXT NOT NULL,
                    claimed_at REAL NOT NULL,
                    extracted_at REAL
                )
                """
            )
            # #41 hardening columns, added out-of-band so an operator's existing
            # state DB (created before this change) upgrades in place rather than
            # needing a rebuild. All three are nullable: `size`/`mtime` fingerprint
            # the claimed archive so a *different* archive later written to the same
            # path is re-extracted instead of wrongly skipped; `token` is the
            # per-claim ownership token guarding release/complete against a stale
            # reclaim. Rows written before the upgrade carry NULLs and permanently
            # keep the pre-#41 (path-only, unguarded) behavior; identity/token
            # protection applies to extractions recorded after the upgrade.
            self._ensure_columns(
                "extractions",
                {"size": "INTEGER", "mtime": "REAL", "token": "TEXT"},
            )
            # The size an extract outcome measured (#117): NULL in older rows and when nothing
            # was measured, so a measured 0 stays distinct from "not recorded".
            self._ensure_columns("actions", {"observed_size": "INTEGER"})
            # Files produced by extraction. The deletion planner consults these
            # as first-party protected inputs (Child C) so extracted media is not
            # deleted before Radarr/Sonarr import it, even after the source
            # torrent deregisters. Pruned once older than EXTRACT_PROTECT_SECONDS.
            self._connection.execute(
                """
                CREATE TABLE IF NOT EXISTS extraction_outputs (
                    output_path TEXT PRIMARY KEY,
                    archive_path TEXT NOT NULL,
                    created_at REAL NOT NULL
                )
                """
            )

    def _exchange_indexes(self) -> None:
        """Build the indexes of the ``actions`` table, then drop those that they replace.

        No answer depends on an index, only how long it takes. So one that cannot be built (a full disk, a
        database that this process may only read, no folder for the temporary file in which SQLite sorts a
        long history) is a warning, and the next open tries again. The replaced ones go last: as long as a
        new one is missing, they keep the lists fast, and an earlier version can open the database again.
        """

        try:
            # One index for each of the web pages' newest-first lists (#62, #116), which the
            # dashboard (#120) reads on every visit. An index on ``occurred_at`` implicitly
            # carries the rowid (= ``id``), so traversing it in reverse yields ``occurred_at
            # DESC, id DESC`` directly and stops at the ``LIMIT``. It holds the rows of its list
            # alone: a table can hold few of them among very many others (seeding retention and
            # skipped extractions can add rows in every cycle), and an index that holds those too
            # would be walked to its end. The two that did are dropped, as nothing else read them.
            # A list whose rows change needs a new name here: an index that has the name already
            # is kept as it is. An existing store changes on the next open.
            for name, rows in (("cleanup_unskipped", _CLEANUP_ROWS), ("web_reclaim", _WEB_RECLAIM_ROWS)):
                self._connection.execute(
                    f"CREATE INDEX IF NOT EXISTS ix_actions_{name} ON actions(occurred_at) WHERE {rows}"
                )
            # Secondary index on ``path`` for the startup staging-reconciliation sweep
            # (#74): it looks up the recent ``web-reclaim:*`` rows for one media path to
            # tell a committed-purge leftover (→ remove) from a crash-mid-move staging
            # sibling (→ restore). Without it that per-path lookup scans the whole shared
            # actions table; additive, so an existing store gains it on the next open.
            self._connection.execute(
                "CREATE INDEX IF NOT EXISTS ix_actions_path ON actions(path)"
            )
            # Partial index for the health check's failed count (#119), so that it does not
            # read a history that grows by a row per archive and cycle. It holds only the
            # failed extractions; additive, so an existing store gains it on the next open.
            self._connection.execute(
                "CREATE INDEX IF NOT EXISTS ix_actions_failed_extract ON actions(path) "
                f"WHERE action = 'extract' AND status = '{FAILED}'"
            )
            for replaced in ("occurred_at", "cleanup"):
                self._connection.execute(f"DROP INDEX IF EXISTS ix_actions_{replaced}")
        except sqlite3.Error as exc:
            LOGGER.warning(
                "The indexes of the state database %s could not be brought up to date, which matters only for speed: %s",
                self.db_path,
                exc,
            )

    def _ensure_columns(self, table: str, columns: dict[str, str]) -> None:
        """Additively add any missing columns to ``table`` (in-place migration).

        SQLite ``ALTER TABLE ADD COLUMN`` only appends nullable columns, which is
        exactly what the #41 fingerprint/token fields are. Idempotent: a fresh DB
        adds them all once; an already-migrated DB is a no-op. ``table``/column
        names are internal constants, never user input, so the f-string is safe.

        Concurrency-safe across processes: the service and a one-shot ``extract`` can
        both open the DB during an upgrade and each compute ``existing`` before the
        other's ``ALTER`` commits, so the loser would hit ``duplicate column name``.
        That is swallowed per column — the column exists either way, so the goal is
        met — rather than aborting startup.
        """

        existing = {row["name"] for row in self._connection.execute(f"PRAGMA table_info({table})")}
        for name, ddl in columns.items():
            if name in existing:
                continue
            try:
                self._connection.execute(f"ALTER TABLE {table} ADD COLUMN {name} {ddl}")
            except sqlite3.OperationalError as exc:
                if "duplicate column name" not in str(exc).lower():
                    raise

    def sync_candidates(self, candidates: dict[Path, FileRecord], now: float) -> None:
        """Replace the live candidate set while preserving first_seen."""

        with self._connection:
            self._connection.executemany(
                """
                INSERT INTO candidates (path, size, mtime, first_seen, last_seen)
                VALUES (?, ?, ?, ?, ?)
                ON CONFLICT(path) DO UPDATE SET
                    size = excluded.size,
                    mtime = excluded.mtime,
                    last_seen = excluded.last_seen
                """,
                [
                    (str(path), record.size, record.mtime, now, now)
                    for path, record in candidates.items()
                ],
            )

            current_paths = [str(path) for path in candidates]
            if current_paths:
                placeholders = ",".join("?" for _ in current_paths)
                self._connection.execute(
                    f"DELETE FROM candidates WHERE path NOT IN ({placeholders})",
                    current_paths,
                )
            else:
                self._connection.execute("DELETE FROM candidates")

    def get_eligible_candidates(
        self,
        now: float,
        *,
        orphan_grace_seconds: int,
        min_file_age_seconds: int,
    ) -> list[CandidateRecord]:
        """Return candidates eligible for deletion."""

        rows = self._connection.execute(
            """
            SELECT path, size, mtime, first_seen, last_seen
            FROM candidates
            WHERE (? - first_seen) >= ?
              AND (? - mtime) >= ?
            ORDER BY first_seen ASC, path ASC
            """,
            (now, orphan_grace_seconds, now, min_file_age_seconds),
        ).fetchall()
        return [
            CandidateRecord(
                path=Path(row["path"]),
                size=int(row["size"]),
                mtime=float(row["mtime"]),
                first_seen=float(row["first_seen"]),
                last_seen=float(row["last_seen"]),
            )
            for row in rows
        ]

    def remove_candidates(self, paths: list[Path]) -> None:
        """Drop deleted or externally removed candidates from live state."""

        if not paths:
            return
        with self._connection:
            self._connection.executemany(
                "DELETE FROM candidates WHERE path = ?",
                [(str(path),) for path in paths],
            )

    def recent_web_reclaim_actions(
        self, path: Path, *, limit: int = _RECONCILE_EVIDENCE_LIMIT
    ) -> list[dict]:
        """Return recent ``web-reclaim:*`` audit rows for ``path`` (newest first).

        Read-only helper for the startup staging-reconciliation sweep (#74), which
        consults the audit trail to disambiguate a missing-original staging sibling: a
        *committed-purge* leftover (an earlier part's unlink already committed, so the
        reclaim is irreversible) is **removed** to complete the delete, while a
        crash-mid-move sibling (nothing committed) is **restored**. Bounded and indexed
        (``ix_actions_path``) so the per-sibling lookup never scans the whole shared
        ``actions`` table. Includes the sweep's own ``web-reclaim:reconcile`` rows (they
        match ``web-reclaim:%``) so evidence a prior sweep already acted on is visible.
        """

        rows = self._connection.execute(
            "SELECT path, action, status, size, message, occurred_at "
            "FROM actions WHERE path = ? AND action LIKE ? "
            "ORDER BY occurred_at DESC, id DESC LIMIT ?",
            (str(path), _WEB_RECLAIM_LIKE, max(0, int(limit))),
        ).fetchall()
        return [dict(row) for row in rows]

    def record_actions(self, actions: list[ActionRecord], now: float) -> None:
        """Persist action history."""

        if not actions:
            return
        with self._connection:
            self._connection.executemany(
                """
                INSERT INTO actions (path, action, status, size, message, occurred_at, observed_size)
                VALUES (?, ?, ?, ?, ?, ?, ?)
                """,
                [
                    (str(action.path), action.action, action.status, action.size, action.message, now,
                     action.observed_size)
                    for action in actions
                ],
            )

    def claim_extraction(
        self,
        archive: Path,
        now: float,
        *,
        size: int,
        mtime: float,
        ttl_seconds: int = CLAIM_TTL_SECONDS,
    ) -> ClaimResult:
        """Atomically claim an archive for extraction (identity- and token-aware).

        ``size``/``mtime`` fingerprint the archive currently on disk. Returns a
        :class:`ClaimResult`:

        - ``CLAIM_NEW`` (with a fresh ownership ``token``) when this caller now
          owns the claim — either the archive is unseen, an equal-path record
          describes a *different* archive (reused path → re-extract, #41 fix 1),
          or a prior claim has gone stale past ``ttl_seconds`` (crash recovery).
        - ``CLAIM_DONE`` when the *same* archive (matching fingerprint) is already
          extracted — skip with no re-invoke.
        - ``CLAIM_BUSY`` when a still-fresh claim is held by another run.

        The ``INSERT OR IGNORE`` + ``rowcount`` check is atomic under SQLite's
        write lock, so a concurrent one-shot ``extract`` and a running ``service``
        cannot both win the same archive. Winning a claim always rotates the
        ``token`` so any earlier owner's in-flight ``release``/``complete`` becomes
        a no-op (#41 fix 2). The connection's raised ``busy_timeout`` (#45) makes
        this write wait for a slow concurrent ``complete`` rather than surfacing a
        spurious lock failure.
        """

        key = str(archive)
        with self._connection:
            token = secrets.token_hex(16)
            cursor = self._connection.execute(
                """
                INSERT OR IGNORE INTO extractions
                    (archive_path, status, claimed_at, size, mtime, token)
                VALUES (?, 'claimed', ?, ?, ?, ?)
                """,
                (key, now, size, mtime, token),
            )
            if cursor.rowcount == 1:
                return ClaimResult(CLAIM_NEW, token)

            row = self._connection.execute(
                "SELECT status, claimed_at, size, mtime FROM extractions WHERE archive_path = ?",
                (key,),
            ).fetchone()
            if row["status"] == "extracted":
                if _identity_matches(row, size, mtime):
                    return ClaimResult(CLAIM_DONE)
                # A genuinely different archive now occupies this path: the old
                # idempotency record must not suppress extracting the new one.
                self._reclaim(key, now, size, mtime, token)
                return ClaimResult(CLAIM_NEW, token)
            if (now - float(row["claimed_at"])) >= ttl_seconds:
                self._reclaim(key, now, size, mtime, token)
                return ClaimResult(CLAIM_NEW, token)
            return ClaimResult(CLAIM_BUSY)

    def _reclaim(self, key: str, now: float, size: int, mtime: float, token: str) -> None:
        """Re-arm an existing row as a fresh ``claimed`` owned by ``token``.

        Used for both a reused-path re-extraction and a stale-TTL recovery. Guarded
        on ``archive_path`` only (not ``status``) because it must overwrite either a
        stale ``claimed`` row or a superseded ``extracted`` one; either way the new
        token revokes the prior owner's write access.

        The superseded archive's recorded outputs are intentionally *left in place*
        here: reclaim happens at claim time, before the replacement has passed its
        integrity test or extracted. Dropping the old outputs now would strip
        protection from the previously extracted media, and a corrupt/aborted
        replacement (which then ``release``s the claim without completing) would
        leave that still-wanted media exposed to the orphan sweep. The old outputs
        are replaced only once the new extraction succeeds — see
        :meth:`complete_extraction`.
        """

        self._connection.execute(
            """
            UPDATE extractions
            SET status = 'claimed', claimed_at = ?, size = ?, mtime = ?, token = ?,
                extracted_at = NULL
            WHERE archive_path = ?
            """,
            (now, size, mtime, token, key),
        )

    def complete_extraction(
        self,
        archive: Path,
        outputs: Sequence[Path],
        now: float,
        *,
        token: Optional[str],
    ) -> None:
        """Promote *our* claim to ``extracted`` and record its output files.

        No-op unless the row is still ``claimed`` under the caller's ``token``: if a
        concurrent run reclaimed the archive after our claim went stale, that run —
        not us — owns the outputs, so we must neither promote its claim nor record
        files under it (#41 fix 2).
        """

        key = str(archive)
        with self._connection:
            cursor = self._connection.execute(
                """
                UPDATE extractions SET status = 'extracted', extracted_at = ?
                WHERE archive_path = ? AND status = 'claimed' AND token IS ?
                """,
                (now, key, token),
            )
            if cursor.rowcount == 0:
                return
            # Now that extraction has succeeded, atomically replace this archive's
            # protected outputs: drop the superseded set (a reused path's old files
            # may have unrelated names that the per-path upsert below would not
            # overwrite, leaving now-orphaned media force-protected) and record the
            # new one. Deferring the drop to here — rather than at reclaim time —
            # keeps the previous media protected right up until the replacement is
            # safely on disk.
            self._connection.execute(
                "DELETE FROM extraction_outputs WHERE archive_path = ?",
                (key,),
            )
            if outputs:
                self._connection.executemany(
                    """
                    INSERT INTO extraction_outputs (output_path, archive_path, created_at)
                    VALUES (?, ?, ?)
                    ON CONFLICT(output_path) DO UPDATE SET
                        archive_path = excluded.archive_path,
                        created_at = excluded.created_at
                    """,
                    [(str(path), key, now) for path in outputs],
                )

    def release_extraction(self, archive: Path, *, token: Optional[str]) -> None:
        """Drop *our* in-flight claim so a deferred/failed archive retries.

        Only a ``claimed`` row held under the caller's ``token`` is removed: a
        durable ``extracted`` record is never touched, and a claim a concurrent run
        has since reclaimed (different token) is left alone (#41 fix 2).
        """

        with self._connection:
            self._connection.execute(
                "DELETE FROM extractions WHERE archive_path = ? AND status = 'claimed' AND token IS ?",
                (str(archive), token),
            )

    def get_protected_extracted_paths(self, now: float, *, protect_seconds: int) -> set[Path]:
        """Return extracted output files still within their protection window."""

        rows = self._connection.execute(
            "SELECT output_path FROM extraction_outputs WHERE (? - created_at) < ?",
            (now, protect_seconds),
        ).fetchall()
        return {Path(row["output_path"]) for row in rows}

    def prune_extraction_outputs(self, now: float, *, protect_seconds: int) -> None:
        """Forget output files past their protection window (normal rules resume)."""

        with self._connection:
            self._connection.execute(
                "DELETE FROM extraction_outputs WHERE (? - created_at) >= ?",
                (now, protect_seconds),
            )


def _identity_matches(row: sqlite3.Row, size: int, mtime: float) -> bool:
    """Whether a stored extraction row describes the archive now on disk.

    A pre-#41 row (migrated in with NULL ``size``/``mtime``) carries no recorded
    identity, so it cannot be proven stale — treated as a match, which keeps its
    original path-only idempotency permanently. (Identity-based reuse detection
    therefore only ever fires for archives extracted *after* the upgrade; a legacy
    row is never re-extracted on identity grounds.) ``mtime`` is compared exactly:
    an unchanged file returns the same
    ``st_mtime`` every stat, and any real overwrite changes ``mtime`` and/or
    ``size`` — so any difference correctly forces a re-extract.
    """

    stored_size = row["size"]
    stored_mtime = row["mtime"]
    if stored_size is None or stored_mtime is None:
        return True
    return int(stored_size) == size and float(stored_mtime) == mtime


class StateExtractionLedger:
    """Adapts :class:`StateStore` to the extractor's claim/complete/release ledger.

    Kept thin so the extractor stays independent of the persistence layer (it only
    depends on the structural ``ExtractionLedger`` protocol); the concrete store is
    injected here by the CLI/service.
    """

    def __init__(self, store: StateStore, *, claim_ttl_seconds: int = CLAIM_TTL_SECONDS) -> None:
        self._store = store
        self._ttl = claim_ttl_seconds

    def claim(self, archive: Path, now: float, *, size: int, mtime: float) -> ClaimResult:
        return self._store.claim_extraction(
            archive, now, size=size, mtime=mtime, ttl_seconds=self._ttl
        )

    def complete(
        self, archive: Path, outputs: Sequence[Path], now: float, *, token: Optional[str]
    ) -> None:
        self._store.complete_extraction(archive, outputs, now, token=token)

    def release(self, archive: Path, *, token: Optional[str]) -> None:
        self._store.release_extraction(archive, token=token)

