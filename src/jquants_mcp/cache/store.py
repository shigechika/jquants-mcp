"""SQLite-based cache store with row-level and response-level caching."""

from __future__ import annotations

import json
import logging
import os
import sqlite3
import tempfile
import threading
import time
from collections.abc import Callable
from datetime import date, datetime, timedelta
from pathlib import Path
from typing import Any

from jquants_mcp.cache.schema import (
    ALL_TABLE_NAMES as _ALL_TABLE_NAMES,
    EBD_DATE_INDEX_DDL as _EBD_DATE_INDEX_DDL,
    RESPONSE_CACHE_DDL as _RESPONSE_CACHE_DDL,
    SCREENER_RESULTS_DDL as _SCREENER_RESULTS_DDL,
    SCREENER_RESULTS_INDEX_DDL as _SCREENER_RESULTS_INDEX_DDL,
    TIER1_KEY_COLUMNS as _TIER1_KEY_COLUMNS,
    TIER1_TABLES as _TIER1_TABLES,
    ensure_cross_section_indexes,
    generate_ddl,
    migrate_add_fins_indexes,
    migrate_add_fwdnp_index,
    SHORT_SALE_CALC_DATE_SQL as _SHORT_SALE_CALC_DATE_SQL,
    get_short_sale_full_history_from,
    migrate_short_sale_calc_date_pk,
    migrate_split_fins_pk,
    migrate_drop_plan,
)
from jquants_mcp.cache.screener_compute import (
    complete_dates,
    latest_session_date,
    recent_day_counts,
    SCREENER_CACHE_LOOKBACK_WEEKS as _SCREENER_CACHE_LOOKBACK_WEEKS,
)

logger = logging.getLogger(__name__)

INTEGRITY_OK = "ok"
INTEGRITY_PENDING = "pending"
INTEGRITY_NOT_CHECKED = "not-checked"
#: Prefixes, not values: the produced string is the prefix plus a detail
#: string, so consumers must use ``startswith`` (or ``integrity_is_failure``).
INTEGRITY_FAILED_PREFIX = "failed: "
INTEGRITY_ERROR_PREFIX = "error: "

#: The complete vocabulary of ``CacheStore.integrity_status``. Entries ending
#: in ": " are prefixes. This tuple is the single source of truth: the
#: health_check tool's description is pinned against it by
#: tests/test_health_check.py, because a docstring that promises a value the
#: code never produces is a lie an LLM will act on — which is exactly the bug
#: that prompted this (``failed`` was documented, ``failed: <detail>`` was
#: produced, and ``error: <detail>`` was undocumented entirely).
INTEGRITY_STATES: tuple[str, ...] = (
    INTEGRITY_OK,
    INTEGRITY_PENDING,
    INTEGRITY_NOT_CHECKED,
    INTEGRITY_FAILED_PREFIX,
    INTEGRITY_ERROR_PREFIX,
)


def integrity_is_failure(status: str) -> bool:
    """Return True when ``status`` reports a failed or errored integrity check.

    The two failure forms carry a detail string, so identity comparison does
    not work. Callers used to hand-roll the pair of ``startswith`` calls.
    """
    return status.startswith((INTEGRITY_FAILED_PREFIX, INTEGRITY_ERROR_PREFIX))


# TTL definitions (seconds)
TTL_NONE = 0  # do not cache
TTL_6H = 6 * 3600
TTL_24H = 24 * 3600
TTL_7D = 7 * 24 * 3600
TTL_90D = 90 * 24 * 3600

# Mapping of legacy J-Quants API field names → current short names.
# Normalizes data stored in the cache in the legacy format on read.
_LEGACY_FIELD_MAP: dict[str, str] = {
    "Open": "O",
    "High": "H",
    "Low": "L",
    "Close": "C",
    "Volume": "Vo",
    "TurnoverValue": "Va",
    "AdjustmentOpen": "AdjO",
    "AdjustmentHigh": "AdjH",
    "AdjustmentLow": "AdjL",
    "AdjustmentClose": "AdjC",
    "AdjustmentVolume": "AdjVo",
    "AdjustmentFactor": "AdjFactor",
    "UpperLimit": "UL",
    "LowerLimit": "LL",
}


def _normalize_fields(row: dict[str, Any]) -> dict[str, Any]:
    """Rename legacy J-Quants field names to current short names.

    Cached rows may contain both legacy and current field names
    (e.g. {"Open": 3103, "O": ""}).  Non-empty values always win.
    """
    result: dict[str, Any] = {}
    for k, v in row.items():
        new_key = _LEGACY_FIELD_MAP.get(k, k)
        if new_key not in result or v not in ("", None):
            result[new_key] = v
    return result


_CALENDAR_OPEN_CODES = ("1", "2")
_CALENDAR_CLOSED_CODES = ("0", "3")


def _calendar_code(row: dict[str, Any]) -> str | None:
    """The holiday-division code of a markets_calendar row, or None if absent.

    V2 rows carry ``HolDiv`` and legacy V1 rows ``HolidayDivision``, with the
    same codes: 1 = business day, 2 = half day, 0 / 3 = non-business.
    """
    hol = row.get("HolDiv", row.get("HolidayDivision"))
    return None if hol is None else str(hol).strip()


def calendar_is_business_day(row: dict[str, Any]) -> bool | None:
    """Whether a markets_calendar row is a business day, or None if it cannot tell.

    An unrecognized code counts as non-business here; see ``_calendar_code``.
    """
    code = _calendar_code(row)
    if code is None:
        return None
    return code in _CALENDAR_OPEN_CODES


# Mapping of endpoint path → TTL
ENDPOINT_TTL: dict[str, int] = {
    "/markets/calendar": TTL_7D,
    "/equities/earnings-calendar": TTL_90D,
    "/equities/investor-types": TTL_7D,
    # Daily since the 2026-09-28 spec change (weekly before). The /markets/* entries below are
    # documentation only: tools/markets.py caches them until the next daily publication
    # (cache/publication.py), so changing a value here changes nothing for them.
    "/markets/margin-interest": TTL_24H,
    "/markets/margin-alert": TTL_24H,
    "/markets/short-ratio": TTL_24H,
    "/markets/short-sale-report": TTL_24H,
    "/markets/breakdown": TTL_24H,
    "/indices/bars/daily": TTL_24H,
    "/derivatives/bars/daily/futures": TTL_24H,
    "/derivatives/bars/daily/options": TTL_24H,
    "/derivatives/bars/daily/options/225": TTL_24H,
    "/edinet/major-shareholders": TTL_24H,
    "/edinet/cross-shareholdings": TTL_24H,
    "/edinet/large-volume-shareholders": TTL_24H,
    "/equities/bars/daily/am": TTL_NONE,  # intraday data, do not cache
    "/equities/bars/minute": TTL_24H,
    "/fins/details": TTL_24H,
    "/fins/dividend": TTL_24H,
    "/bulk/list": TTL_6H,
    "/bulk/get": TTL_NONE,  # signed URL, do not cache
}

# Tier 1 table -> minimum required plan
_TABLE_MIN_PLAN: dict[str, str] = {
    "equities_bars_daily": "free",
    "equities_master": "free",
    "equities_valuation": "free",
    "fins_summary": "free",
    "indices_bars_daily_topix": "light",
    "investor_types": "light",
    "markets_margin_interest": "standard",
    "markets_margin_alert": "standard",
    "markets_short_ratio": "standard",
    "markets_breakdown": "premium",
    "markets_calendar": "free",
}

# Plan hierarchy for comparison
_PLAN_LEVEL: dict[str, int] = {
    "free": 0,
    "light": 1,
    "standard": 2,
    "premium": 3,
}

# Data retention period per plan (years). None = no limit
_PLAN_RETENTION_YEARS: dict[str, int | None] = {
    "free": 2,
    "light": 5,
    "standard": 10,
    "premium": None,
}

# Data delay for the Free plan (weeks)
_FREE_DELAY_WEEKS = 12

# Cache freshness: a (re)connected cache.db whose latest equities date is more
# than this many calendar days behind today is almost certainly stale (the
# publisher stopped). The tolerance absorbs weekends, the longest normal JP
# market closure (year-end / Golden Week) and the daily publish lag, so it does
# not fire every pre-publish morning. Mirrors verify_cache_completeness's
# default _STALE_THRESHOLD of 7.
_CACHE_STALE_DAYS = 7

# Stable phrase emitted on a stale load and grepped by
# ops/alerts/07-cache-stale.yaml. Keep the two in lockstep — a mismatch silently
# disables the alert (see the dead 05 alert fixed in PR #443).
# tests/test_cache_freshness.py asserts the YAML filter contains this phrase.
_STALE_LOG_PHRASE = "cache.db is stale"


def _cache_stale_message(latest_date: str | None, today: str, stale_days: int) -> str | None:
    """Return a stale-cache WARNING message, or None when the cache is fresh.

    ``latest_date`` / ``today`` are ``YYYY-MM-DD`` strings; a gap beyond
    ``stale_days`` calendar days (or no data at all) is treated as stale. Pure
    and side-effect-free so it can be unit-tested without a CacheStore.
    """
    if not latest_date:
        return f"{_STALE_LOG_PHRASE}: equities_bars_daily is empty (as of {today})"
    try:
        gap = (date.fromisoformat(today[:10]) - date.fromisoformat(latest_date[:10])).days
    except ValueError:
        return None
    if gap > stale_days:
        return (
            f"{_STALE_LOG_PHRASE}: latest equities date {latest_date} is {gap} days behind {today}"
        )
    return None


# --- Integrity-check sidecar cache ------------------------------------------
#
# mcp-stdio serve's per-user child-process model means claude.ai's Web UI
# (which re-initializes its MCP session on every message rather than reusing
# one) causes a fresh jquants-mcp child — and therefore a fresh CacheStore —
# to spawn on every single message. Without this cache, PRAGMA quick_check
# (4-6s on the ~3.5 GB cache.db) would re-run every time, so health_check
# would report "pending" for most of a conversation. The sidecar remembers
# the verdict for a given (dev, ino): as long as the file identity is
# unchanged, a fresh process can trust a prior process's verification.
#
# Keyed on (st_dev, st_ino) rather than mtime/size: normal cache writes
# (put_rows/put_response, WAL) touch mtime/size constantly, which would
# defeat the cache on every write. All on-disk *replacements* of cache.db
# (GCS re-download, request_reload's SIGHUP path) go through an atomic
# rename, which always allocates a new inode — so a stale verdict cannot
# survive a real replacement. In-place mutation of the same inode (e.g.
# daily.sh's import_csv_to_cache.py writing through the existing file) is
# exactly the case request_reload() handles by unlinking the sidecar itself.
# Inode reuse is not a practical risk here: Cloud Run's /tmp is a tmpfs with
# a monotonically increasing allocator, and local development runs on APFS,
# neither of which recycles inode numbers on any timescale this cache cares
# about.
_SIDECAR_VERSION = 1


def _sidecar_path(db_path: Path) -> Path:
    """Return the integrity-verification sidecar path for ``db_path``.

    A visible suffix (``cache.db.verified.json``), not a dotfile, so it
    reads clearly alongside the existing ``.cache.db.download`` /
    ``.cache.db.reload`` sentinels instead of blending into "hidden file"
    noise.
    """
    return db_path.with_name(db_path.name + ".verified.json")


def _read_verified_sidecar(db_path: Path) -> dict[str, Any] | None:
    """Read and validate the sidecar; ``None`` on any shape/parse problem.

    Reading is strict by design: a version bump, a hand-edited file, a
    non-UTF-8 file, or a partially-written file (shouldn't happen given the
    mkstemp+os.replace writer, but cheap to guard anyway) all fall through
    to a fresh quick_check rather than trusting a verdict we can't fully
    validate.
    Only ``ok`` / ``failed: <detail>`` are ever accepted — ``error: <detail>``
    is never written to the sidecar in the first place (see
    ``verify_and_record``), so a status of that shape here means the file
    was tampered with and is rejected too.
    """
    try:
        raw = _sidecar_path(db_path).read_text()
    except (OSError, UnicodeDecodeError):
        return None
    try:
        data = json.loads(raw)
    except json.JSONDecodeError:
        return None
    if not isinstance(data, dict) or data.get("version") != _SIDECAR_VERSION:
        return None
    dev, ino, status = data.get("dev"), data.get("ino"), data.get("status")
    # `type(x) is int` rather than isinstance: bool is an int subclass, and a
    # JSON `true`/`false` sneaking through as dev/ino should not validate.
    if type(dev) is not int or type(ino) is not int:
        return None
    if not isinstance(status, str) or not (
        status == INTEGRITY_OK or status.startswith(INTEGRITY_FAILED_PREFIX)
    ):
        return None
    return data


def _write_verified_sidecar(db_path: Path, dev: int, ino: int, status: str) -> None:
    """Best-effort atomic write of the sidecar; every failure is swallowed.

    ``tempfile.mkstemp`` (same directory as the sidecar, so ``os.replace``
    stays same-filesystem and atomic) plus ``os.replace`` avoids a torn read
    from a concurrent writer: the per-message child-process model means
    several jquants-mcp children can race to verify and record the same
    cache.db at once. A failed write must not affect
    ``CacheStore._integrity_status`` — the sidecar is purely an optimization,
    never the source of truth for the current process's own check.
    """
    sidecar = _sidecar_path(db_path)
    payload = {
        "version": _SIDECAR_VERSION,
        "dev": dev,
        "ino": ino,
        "status": status,
        # Diagnostic only (operator inspecting the sidecar by hand) — never
        # read back by this module. No TTL/staleness logic keys off it: a
        # stale "failed:" self-heals within one GCS re-download cycle (new
        # inode -> sidecar miss), so age-based expiry would add complexity
        # without closing a real gap.
        "checked_at": time.time(),
    }
    try:
        fd, tmp_name = tempfile.mkstemp(
            dir=str(sidecar.parent), prefix=f".{sidecar.name}.", suffix=".tmp"
        )
    # Broad on purpose: this is a pure optimization, so any failure — disk
    # full, read-only filesystem, an unexpected serialization error — must
    # be swallowed rather than surfaced, and must never touch
    # CacheStore._integrity_status.
    except Exception:
        return
    try:
        with os.fdopen(fd, "w") as f:
            json.dump(payload, f)
        os.replace(tmp_name, sidecar)
    except Exception:
        try:
            os.unlink(tmp_name)
        except OSError:
            pass


def verify_and_record(db_path: Path) -> str:
    """Run ``PRAGMA quick_check`` against ``db_path`` and cache the verdict.

    Returns one of ``INTEGRITY_OK``, ``"failed: <detail>"``, or
    ``"error: <detail>"`` — the same vocabulary as
    ``CacheStore.integrity_status``. This is the single implementation of
    "open a probe connection and run quick_check": both
    ``CacheStore._start_integrity_check``'s background thread and the
    stand-alone prewarm script (``scripts/verify_cache.py``) call this
    rather than each keeping their own copy.

    Only ``ok`` and ``failed: <detail>`` are durable. An ``error: <detail>``
    means the *check itself* could not run (missing file, locked file,
    transient I/O) rather than the database being bad — caching it would
    make an unrelated, transient hiccup look like a permanent integrity
    failure until the next GCS download happens to replace the inode.

    The (dev, ino) pair is captured before the probe connection is opened
    and re-read once the check completes; the sidecar is written only when
    the two agree. This closes a narrow but real race: if ``db_path`` is
    atomically replaced while quick_check is running, the open file
    descriptor keeps reading the *old* file, so the verdict is only valid
    for the *old* identity — recording it under whatever now sits at
    ``db_path`` would be a lie.

    A missing ``db_path`` is one of the ``error:`` cases above (the initial
    ``stat()`` fails before any connection is attempted) — this function
    does *not* special-case "no file yet" as a benign outcome. A caller that
    wants "database not present yet" to be a success (e.g. a prewarm script
    running before the first GCS download completes) must check
    ``db_path.exists()`` itself before calling this function.
    """
    # Behavior note vs. the pre-refactor `_run` body: that code went
    # straight to `sqlite3.connect(missing_path)`, which silently creates an
    # empty on-disk database and then reports `ok` (quick_check passes
    # trivially on an empty file). Stat-ing first turns that into an
    # explicit `error:` instead — "I couldn't check" is more honest than
    # "ok, I just created an empty database for you" — but it is a real
    # behavior change, not a no-op refactor, for the "no file yet" case.
    try:
        pre_stat = db_path.stat()
    except OSError as exc:
        return f"{INTEGRITY_ERROR_PREFIX}{exc}"

    # Broad on purpose (this mirrors the pre-refactor `_run` body): opening
    # the probe connection or running quick_check can fail for reasons that
    # have nothing to do with database corruption (locked file, disk I/O
    # error, etc). test_error_prefix_is_actually_produced pins that this
    # catch-all is what produces INTEGRITY_ERROR_PREFIX.
    try:
        probe = sqlite3.connect(str(db_path), check_same_thread=False)
        try:
            row = probe.execute("PRAGMA quick_check").fetchone()
        finally:
            probe.close()
        result = row[0] if row else "unknown"
    except Exception as exc:
        return f"{INTEGRITY_ERROR_PREFIX}{exc}"

    status = INTEGRITY_OK if result == INTEGRITY_OK else f"{INTEGRITY_FAILED_PREFIX}{result}"

    try:
        post_stat = db_path.stat()
    except OSError:
        # Can't confirm the file identity held for the duration of the
        # check; report the verdict to the caller but don't cache it.
        return status

    if (post_stat.st_dev, post_stat.st_ino) == (pre_stat.st_dev, pre_stat.st_ino):
        _write_verified_sidecar(db_path, pre_stat.st_dev, pre_stat.st_ino, status)

    return status


class CacheStore:
    """SQLite-based two-tier cache store.

    Plan is used only for date-range restriction on reads (via
    ``_plan_date_bounds``), not for storage isolation.

    When the database file is missing or corrupt (e.g. GCS copy still in
    progress on Cloud Run), the store enters a *not-ready* state where all
    reads return cache-miss results and all writes are silently skipped.
    The store periodically retries the connection so it recovers
    automatically once the file becomes valid.
    """

    # Retry interval (seconds) when the DB is unavailable
    _RETRY_INTERVAL = 30

    def __init__(
        self,
        db_path: Path,
        default_plan: str = "free",
        *,
        check_integrity_async: bool = False,
        plan_resolver: Callable[[], str | None] | None = None,
    ):
        self._db_path = db_path
        self._default_plan = default_plan
        self._plan_resolver = plan_resolver
        self._conn: sqlite3.Connection | None = None
        self._ready: bool = False
        self._last_retry: float = 0.0
        self._needs_reload: bool = False
        # Integrity check state — populated asynchronously after first
        # successful connection. The vocabulary lives in INTEGRITY_STATES;
        # do not restate it here, or this comment becomes the next stale copy.
        self._integrity_status: str = INTEGRITY_NOT_CHECKED
        self._integrity_thread: threading.Thread | None = None
        # One sqlite3.Connection is shared by the event loop AND worker threads
        # (the connection is opened with check_same_thread=False, and tools such
        # as health_check / cache_status offload their bodies to a thread). The
        # module's implicit-transaction bookkeeping is not safe under that mix:
        # two writers racing produce "cannot start a transaction within a
        # transaction" or "bad parameter or other API misuse" (#537). Every
        # method that writes — including the readers that prune expired rows —
        # takes this lock. Re-entrant because guarded methods call each other.
        self._write_lock = threading.RLock()
        # When True, kick off the background SQLite integrity check at
        # construction time so callers that read ``integrity_status``
        # without first opening a connection (e.g. ``health_check``)
        # see ``"pending"`` / ``"ok"`` instead of ``"not-checked"``.
        # Defaults to False so test fixtures don't spawn extra threads.
        if check_integrity_async and self._db_path.exists():
            self._start_integrity_check()

    @property
    def default_plan(self) -> str:
        """Return the default plan used for cache operations."""
        return self._default_plan

    @default_plan.setter
    def default_plan(self, value: str) -> None:
        """Update the default plan (e.g. after auto-detection)."""
        self._default_plan = value

    def _effective_plan(self, plan: str | None = None) -> str:
        """Resolve the plan that governs date restrictions for a query.

        Priority: explicit ``plan`` arg > per-request plan set via
        ``request_context`` (still supported for callers that push a plan
        onto the contextvar explicitly) > this store's ``plan_resolver``
        (server-supplied, e.g. the authenticated user's plan looked up and
        cached by ``_resolve_current_plan``) > this store's configured
        ``default_plan``.
        """
        if plan is not None:
            return plan
        from ..request_context import get_current_plan

        resolved = get_current_plan()
        if resolved is None and self._plan_resolver is not None:
            resolved = self._plan_resolver()
        return resolved or self._default_plan

    def effective_plan(self) -> str:
        """Public accessor for the current request's effective plan.

        Intended for tools that build a Tier2 ``response_cache`` key: mixing
        this into the key prevents a response computed under one user's plan
        from being served to a different plan within the TTL window (see
        ``get_market_briefing`` / ``get_stock_briefing``).
        """
        return self._effective_plan()

    def plan_bounds(self) -> tuple[str | None, str | None]:
        """Return (min_date, max_date) ISO strings for the effective plan (None = no limit)."""
        return self._plan_bounds()

    def _plan_bounds(self) -> tuple[str | None, str | None]:
        """Return (min_date, max_date) ISO strings for the effective plan.

        ``None`` on either side means no limit. Used by the "latest"-aggregate
        readers so a lower-tier plan does not see embargoed / out-of-retention
        rows via the cache-only briefing tools.
        """
        return _plan_date_bounds(self._effective_plan())

    @property
    def ready(self) -> bool:
        """Return whether the cache database is usable."""
        return self._ready

    @property
    def integrity_status(self) -> str:
        """Return the result of the background SQLite integrity check.

        One of ``INTEGRITY_STATES``: ``"not-checked"`` (DB never opened),
        ``"pending"`` (check running), ``"ok"`` (passed), or one of the two
        failure forms ``"failed: <detail>"`` / ``"error: <detail>"`` — use
        ``integrity_is_failure`` rather than comparing. Surfaced
        via ``cache_status`` / ``health_check`` so operators can spot cache
        corruption without waiting for downstream queries to silent-fail.
        """
        return self._integrity_status

    def _start_integrity_check(self) -> None:
        """Kick off PRAGMA quick_check in a background thread, or reuse a cached verdict.

        quick_check on a 3.5 GB cache.db takes ~4-6s — running it on the
        event loop would freeze the server. A dedicated thread with its own
        sqlite connection (``verify_and_record``, shared with the
        stand-alone prewarm script) runs the check in parallel with normal
        traffic and records the result on ``self._integrity_status``.

        Before spawning that thread, this checks for a sidecar file recorded
        by a prior verification of the exact same (dev, ino) and short-
        circuits if it matches, skipping the thread entirely. This matters
        because mcp-stdio serve's per-user child-process model means a fresh
        jquants-mcp child — and therefore a fresh ``CacheStore`` — spawns on
        every claude.ai Web UI message (it re-initializes its MCP session
        each time rather than reusing one); without the sidecar,
        quick_check would re-run on an unchanged multi-GB file on every
        single message, and ``health_check`` would report "pending" for
        most of a conversation.

        The existing "is a check already running" guard stays first: it
        must win over the sidecar lookup so a check already in flight is
        never abandoned or duplicated.

        The file identity is stat'd twice around the sidecar read (before
        and after), not once: an atomic replacement (a GCS re-download or
        a SIGHUP reload) landing in the gap between the first stat and the
        sidecar read would otherwise let a verdict recorded for the *old*
        file get trusted for whatever new file now occupies db_path --
        e.g. reporting a fresh, healthy replacement as "failed" (or worse,
        a corrupt replacement as "ok") on the strength of a stale sidecar
        that merely happened to match a stat taken before the swap
        (ai-review R1F1). Mirrors the pre-stat/re-stat check
        ``verify_and_record`` already does around the check thread itself.
        """
        if self._integrity_thread is not None and self._integrity_thread.is_alive():
            return

        try:
            pre_stat = self._db_path.stat()
        except OSError:
            pre_stat = None

        if pre_stat is not None:
            cached = _read_verified_sidecar(self._db_path)
            if cached is not None and (cached["dev"], cached["ino"]) == (
                pre_stat.st_dev,
                pre_stat.st_ino,
            ):
                try:
                    post_stat = self._db_path.stat()
                except OSError:
                    post_stat = None
                if post_stat is not None and (post_stat.st_dev, post_stat.st_ino) == (
                    pre_stat.st_dev,
                    pre_stat.st_ino,
                ):
                    status = cached["status"]
                    self._integrity_status = status
                    if status == INTEGRITY_OK:
                        logger.info("cache.db integrity check: ok (cached verification)")
                    else:
                        logger.warning(
                            "cache.db integrity check failed: %s (cached verification)",
                            status[len(INTEGRITY_FAILED_PREFIX) :],
                        )
                    return

        self._integrity_status = INTEGRITY_PENDING

        def _run() -> None:
            status = verify_and_record(self._db_path)
            self._integrity_status = status
            if status == INTEGRITY_OK:
                logger.info("cache.db integrity check: ok")
            elif status.startswith(INTEGRITY_FAILED_PREFIX):
                logger.warning(
                    "cache.db integrity check failed: %s",
                    status[len(INTEGRITY_FAILED_PREFIX) :],
                )
            # Not "no cover": test_error_prefix_is_actually_produced drives this
            # branch on purpose, because INTEGRITY_ERROR_PREFIX is a documented
            # state and a documented state needs a producer that really runs.
            else:
                logger.warning(
                    "cache.db integrity check errored: %s",
                    status[len(INTEGRITY_ERROR_PREFIX) :],
                )

        t = threading.Thread(target=_run, name="cache-integrity-check", daemon=True)
        self._integrity_thread = t
        t.start()

    def request_reload(self) -> None:
        """Request a lazy reload of the SQLite connection.

        The actual reconnection happens on the next ``_ensure_connection``
        call. The current connection object is detached without calling
        ``close()`` so that any in-flight queries holding a reference
        continue to succeed; the old connection is released when all
        references go out of scope. This is intended to be called from
        a signal handler after an external process (e.g. daily.sh's
        ``import_csv_to_cache.py``) has updated the on-disk database.

        Also drops the integrity-check sidecar (best-effort). An in-place
        update from ``import_csv_to_cache.py`` reuses the same inode, so
        without this the sidecar would still match on the next
        ``_start_integrity_check`` call and the just-modified file would
        never be re-verified. GCS's atomic-rename replacement path doesn't
        need this — a rename always allocates a new inode, so the sidecar
        already misses on its own — but dropping it unconditionally here is
        simpler than distinguishing the two reload triggers, and requesting
        one extra quick_check on an already-fresh sidecar costs nothing.
        """
        self._needs_reload = True
        try:
            _sidecar_path(self._db_path).unlink(missing_ok=True)
        except OSError:
            pass

    def _ensure_connection(self) -> sqlite3.Connection | None:
        """Lazy initialization of SQLite connection with integrity check.

        Returns the connection if the database is ready, or ``None`` if
        the database file is missing, corrupt, or still being copied.
        When not ready, retries at most once every ``_RETRY_INTERVAL``
        seconds.

        Serialized: initialization is slow (connect + table creation +
        migrations) and leaves ``_ready`` False while it runs, so a concurrent
        caller used to hit the retry throttle and get ``None`` — which callers
        treat as "cache unavailable" and turn into a dropped write or an empty
        read, silently. Holding the lock makes the second caller wait for the
        first to finish instead (#537).
        """
        with self._write_lock:
            return self._ensure_connection_locked()

    def _ensure_connection_locked(self) -> sqlite3.Connection | None:
        """``_ensure_connection`` body; callers must hold ``_write_lock``."""
        # Handle a pending reload request from request_reload()
        if self._needs_reload:
            self._needs_reload = False
            # Do not explicitly close the old connection: in-flight queries
            # may still hold a reference, and closing would break them.
            # Setting self._conn to None forces a fresh connection on the
            # next access; the old connection is released by Python's GC
            # once all references go out of scope.
            self._conn = None
            self._ready = False
            self._last_retry = 0.0  # reset retry interval for immediate reconnect
            logger.info("Cache DB reload requested; will reconnect on next access")

        if self._conn is not None and self._ready:
            return self._conn

        # Throttle retries to the configured interval
        now = time.time()
        if not self._ready and (now - self._last_retry) < self._RETRY_INTERVAL:
            return None
        self._last_retry = now

        # Close any existing broken connection
        if self._conn is not None:
            try:
                self._conn.close()
            except Exception:
                pass
            self._conn = None
            self._ready = False

        # If a download is in progress (sentinel file present), wait for it
        # to finish. Otherwise we'd create an empty DB, and the subsequent
        # atomic rename would produce a new inode that our open handle never
        # sees, leaving us to serve empty results forever.
        download_sentinel = self._db_path.parent / f".{self._db_path.name}.download"
        if download_sentinel.exists() and not self._db_path.exists():
            logger.info(
                "Cache DB download in progress: %s (waiting for completion)",
                download_sentinel,
            )
            return None

        try:
            conn = sqlite3.connect(str(self._db_path), check_same_thread=False)
            conn.row_factory = sqlite3.Row
            # Previously we ran `PRAGMA quick_check` here, but on the
            # 3.5 GB cache.db it takes ~4-6s and would block the event loop.
            # Atomic download (see gcs_sync._reinitialize temp-file rename)
            # already prevents reading a half-written file, so this check
            # is no longer needed here — it runs non-blocking instead via
            # _start_integrity_check() below (#71).
            conn.execute("PRAGMA journal_mode=WAL")
            self._conn = conn
            self._init_tables()
            self._ready = True
            logger.info("Cache DB connected: %s", self._db_path)
            self._log_cache_freshness(conn)
            self._start_integrity_check()
            return self._conn
        except sqlite3.DatabaseError as e:
            logger.warning("Cache DB connection failed: %s", e)
            return None

    def _log_cache_freshness(self, conn: sqlite3.Connection) -> None:
        """Log the freshly-loaded cache's latest equities date once per connect.

        Runs in the fresh-connect branch of ``_ensure_connection``, so it fires
        at startup and after every reload — making a stale snapshot visible in
        the logs and driving ``ops/alerts/07-cache-stale.yaml`` (a log-match
        alert on the WARNING phrase).

        Limitation: this only catches a stale snapshot AT LOAD TIME. It cannot
        detect a publisher that silently stops *after* a good load (no reload
        fires) — that needs an external periodic check (e.g. Cloud Scheduler).
        """
        try:
            # The latest *complete* day: a partial tail day written by a
            # per-code API fallback would otherwise hide a stale bulk import (#656).
            latest = latest_session_date(conn)
        except sqlite3.Error:
            return
        today = date.today().isoformat()
        msg = _cache_stale_message(latest, today, _CACHE_STALE_DAYS)
        if msg:
            logger.warning(msg)
        else:
            logger.info("cache.db freshness: latest equities date %s (as of %s)", latest, today)

    def _init_tables(self) -> None:
        """Create cache tables if they don't exist, then migrate existing ones."""
        conn = self._conn
        assert conn is not None

        # Tier 1 tables
        for table_name, schema in _TIER1_TABLES.items():
            conn.execute(generate_ddl(table_name, schema))

        # Tier 2 table
        conn.execute(_RESPONSE_CACHE_DDL)

        # Screener result cache (pre-computed results, PK = tool/params/date)
        conn.execute(_SCREENER_RESULTS_DDL)
        conn.execute(_SCREENER_RESULTS_INDEX_DDL)

        # Single-column index on equities_bars_daily(date) for O(log n) MAX(date).
        conn.execute(_EBD_DATE_INDEX_DDL)
        conn.commit()

        # Migrate existing tables
        self._migrate_normalize_fields()
        self._migrate_drop_plan()
        self._migrate_normalize_calendar_dates()
        self._migrate_add_fins_indexes()
        self._migrate_split_fins_pk()
        self._migrate_add_fwdnp_index()
        migrate_short_sale_calc_date_pk(conn)
        ensure_cross_section_indexes(conn)

    def _migrate_drop_plan(self) -> None:
        """Drop the legacy plan column (delegates to the shared schema migration).

        The implementation lives in ``schema.migrate_drop_plan`` so that
        daily_fetch.py — which connects directly, bypassing CacheStore — runs
        the exact same migration instead of a hand-copied variant that
        produced structurally-degraded tables.
        """
        assert self._conn is not None
        migrate_drop_plan(self._conn)

    def _migrate_add_fins_indexes(self) -> None:
        """Add fins_summary FY/dividend generated columns + indexes.

        Delegates to ``schema.migrate_add_fins_indexes`` (shared with
        daily_fetch.py and gcs_export_cache.py) so the readers that filter on
        ``is_fy`` / ``is_fy_results`` and the dividend predicates seek an index
        instead of full-scanning the blob.
        """
        assert self._conn is not None
        migrate_add_fins_indexes(self._conn)

    def _migrate_split_fins_pk(self) -> None:
        """Add doc_type to fins_summary's PRIMARY KEY (issue #473).

        Delegates to ``schema.migrate_split_fins_pk`` (shared with daily_fetch.py
        and gcs_export_cache.py). Runs after ``_migrate_add_fins_indexes`` because
        it re-creates the FY/dividend generated columns and indexes on the rebuilt
        table.
        """
        assert self._conn is not None
        migrate_split_fins_pk(self._conn)

    def _migrate_add_fwdnp_index(self) -> None:
        """Add the forward net-profit partial index (idx_fs_fwdnp).

        Delegates to ``schema.migrate_add_fwdnp_index`` (shared with
        daily_fetch.py and gcs_export_cache.py) so ``get_forward_np_map``'s
        latest-forecast subquery seeks an index instead of full-scanning
        fins_summary. Runs after ``_migrate_split_fins_pk``.
        """
        assert self._conn is not None
        migrate_add_fwdnp_index(self._conn)

    def _migrate_normalize_calendar_dates(self) -> None:
        """Remove timestamp-suffix duplicates from markets_calendar.date.

        Runs once: skipped when ``PRAGMA user_version >= 3``.

        daily_fetch._store_tier1 normalizes date keys to YYYY-MM-DD, but rows
        that were stored before that normalization existed carry dates like
        '2026-05-18 00:00:00'.  Since the PRIMARY KEY is TEXT, both forms coexist
        and get_rows returns duplicates for date-range queries.  All 4,301
        timestamp rows have a clean counterpart, so deletion is safe.
        """
        conn = self._conn
        assert conn is not None

        version = conn.execute("PRAGMA user_version").fetchone()[0]
        if version >= 3:
            return

        try:
            result = conn.execute("DELETE FROM markets_calendar WHERE date LIKE '% %'")
            deleted = result.rowcount
        except sqlite3.OperationalError:
            deleted = 0

        conn.execute("PRAGMA user_version = 3")
        conn.commit()
        if deleted:
            logger.info(
                "Migration: removed %d timestamp-format rows from markets_calendar (user_version=3)",
                deleted,
            )
        else:
            logger.info("Migration: markets_calendar already clean (user_version=3)")

    def _migrate_normalize_fields(self) -> None:
        """Normalize legacy J-Quants v1 field names to v2 in Tier 1 data JSON.

        Runs once: skipped when ``PRAGMA user_version >= 1``.
        Rewrites the ``data`` column in-place, removing redundant legacy
        fields (Open, Close, AdjustmentOpen, etc.) and keeping only
        current short names (O, C, AdjO, etc.) with non-empty values.
        """
        conn = self._conn
        assert conn is not None

        version = conn.execute("PRAGMA user_version").fetchone()[0]
        if version >= 1:
            return

        total_updated = 0
        batch_size = 5000
        for table_name in _TIER1_TABLES:
            table_updated = 0
            last_rowid = 0
            while True:
                # Read in rowid-ordered batches so peak memory stays bounded even
                # on a large pre-v1 DB. Each SELECT cursor is fully drained before
                # the UPDATE runs, and UPDATE never changes a rowid, so paginating
                # by rowid is stable across the writes.
                try:
                    batch = conn.execute(
                        f"SELECT rowid, data FROM {table_name} "
                        "WHERE rowid > ? ORDER BY rowid LIMIT ?",
                        (last_rowid, batch_size),
                    ).fetchall()
                except sqlite3.OperationalError:
                    break
                if not batch:
                    break
                last_rowid = batch[-1]["rowid"]

                updates: list[tuple[str, int]] = []
                for row in batch:
                    parsed = json.loads(row["data"])
                    # Skip if no legacy field names are present
                    if not any(k in parsed for k in _LEGACY_FIELD_MAP):
                        continue
                    normalized = _normalize_fields(parsed)
                    updates.append((json.dumps(normalized, ensure_ascii=False), row["rowid"]))

                if updates:
                    conn.executemany(f"UPDATE {table_name} SET data = ? WHERE rowid = ?", updates)
                    table_updated += len(updates)

            if table_updated:
                total_updated += table_updated
                logger.info("Migration: normalized %d rows in %s", table_updated, table_name)

        conn.execute("PRAGMA user_version = 1")
        conn.commit()
        if total_updated:
            logger.info("Migration: field normalization complete (%d rows total)", total_updated)

    # ----------------------------------------------------------------
    # Tier 1: row-level cache
    # ----------------------------------------------------------------

    def get_rows(
        self,
        table: str,
        key_filter: dict[str, str],
        date_column: str = "date",
        date_from: str | None = None,
        date_to: str | None = None,
        plan: str | None = None,
    ) -> list[dict[str, Any]]:
        """Retrieve cached rows matching filters.

        Args:
            table: Tier 1 table name
            key_filter: Column name -> value pairs (e.g. {"code": "72030"})
            date_column: Name of the date column for range filtering
            date_from: Start date (inclusive)
            date_to: End date (inclusive)
            plan: Subscription plan for date range restriction.
                  Defaults to ``default_plan``.

        Returns:
            List of cached data dicts
        """
        if table not in _TIER1_TABLES:
            return []

        _validate_column(date_column, table)
        for col in key_filter:
            _validate_column(col, table)

        effective_plan = self._effective_plan(plan)
        conn = self._ensure_connection()
        if conn is None:
            return []
        where, params = _build_where_clause(
            key_filter, effective_plan, date_column, date_from, date_to
        )
        sql = f"SELECT data FROM {table} WHERE {where} ORDER BY {date_column}"
        rows = conn.execute(sql, params).fetchall()
        if table == "equities_bars_daily":
            return [_normalize_fields(json.loads(row["data"])) for row in rows]
        return [json.loads(row["data"]) for row in rows]

    def get_name_map(self) -> dict[str, str]:
        """Return a mapping of 5-digit code to company name from equities_master.

        Uses the most recent record per code. Falls back to the English name when
        the Japanese name is absent. Returns an empty dict when the table is empty
        or the connection is unavailable.

        Note: intentionally bypasses ``_build_where_clause`` / plan-based date
        restrictions.  ``equities_master`` is a reference table; plan gating on
        the name lookup would incorrectly suppress names for older codes.
        """
        conn = self._ensure_connection()
        if conn is None:
            return {}
        try:
            rows = conn.execute(
                "SELECT e.data FROM equities_master e "
                "JOIN (SELECT code, MAX(date) AS max_date "
                "      FROM equities_master GROUP BY code) AS m "
                "ON e.code = m.code AND e.date = m.max_date"
            ).fetchall()
        except Exception:
            return {}
        result: dict[str, str] = {}
        for row in rows:
            try:
                data = json.loads(row["data"])
            except Exception:
                continue
            code = str(data.get("Code") or "")
            name = str(data.get("CoName") or data.get("CoNameEn") or "")
            if code and name:
                result[code] = name
        return result

    def get_sector_map(self) -> dict[str, dict[str, str]]:
        """Return a mapping of 5-digit code to sector/market info from equities_master.

        Each value is a dict with keys ``s33``, ``s33_name``, ``s17``, ``s17_name``,
        ``mkt``, ``mkt_name`` (each may be an empty string if the master row lacks that field).
        Uses the most recent record per code, mirroring ``get_name_map``.

        Note: intentionally bypasses ``_build_where_clause`` / plan-based date
        restrictions for the same reason as ``get_name_map``.
        """
        conn = self._ensure_connection()
        if conn is None:
            return {}
        try:
            rows = conn.execute(
                "SELECT e.data FROM equities_master e "
                "JOIN (SELECT code, MAX(date) AS max_date "
                "      FROM equities_master GROUP BY code) AS m "
                "ON e.code = m.code AND e.date = m.max_date"
            ).fetchall()
        except Exception:
            return {}
        result: dict[str, dict[str, str]] = {}
        for row in rows:
            try:
                data = json.loads(row["data"])
            except Exception:
                continue
            code = str(data.get("Code") or "")
            if not code:
                continue
            result[code] = {
                "s33": str(data.get("S33") or ""),
                "s33_name": str(data.get("S33Nm") or ""),
                "s17": str(data.get("S17") or ""),
                "s17_name": str(data.get("S17Nm") or ""),
                "mkt": str(data.get("Mkt") or ""),
                "mkt_name": str(data.get("MktNm") or ""),
            }
        return result

    def get_all_equities_master_rows(self) -> list[dict[str, Any]]:
        """Return the latest equities_master row (raw JSON) for every code.

        Note: intentionally bypasses ``_build_where_clause`` / plan-based date
        restrictions, for the same reason as ``get_name_map``/``get_sector_map``
        — ``equities_master`` is a reference table; plan gating on the latest
        snapshot would incorrectly suppress a code whose only cached row falls
        inside a lower-tier plan's embargo/retention window (e.g. a recent
        listing). Used by ``search_equities``.
        """
        conn = self._ensure_connection()
        if conn is None:
            return []
        try:
            rows = conn.execute(
                "SELECT e.data FROM equities_master e "
                "JOIN (SELECT code, MAX(date) AS max_date "
                "      FROM equities_master GROUP BY code) AS m "
                "ON e.code = m.code AND e.date = m.max_date"
            ).fetchall()
        except Exception:
            return []
        result: list[dict[str, Any]] = []
        for row in rows:
            try:
                result.append(json.loads(row["data"]))
            except Exception:
                continue
        return result

    def get_earnings_dates(self, code: str, date_from: str, date_to: str) -> list[str]:
        """Return sorted earnings announcement dates for a stock within a date range.

        Queries ``equities_earnings_calendar`` Tier 1 table which is populated
        daily by ``daily_fetch.py`` and retains ~3 months of history.
        Returns an empty list when the table is missing, the code has no entries
        in the range, or the connection is unavailable.

        Args:
            code: 5-digit stock code.
            date_from: Start date inclusive (YYYY-MM-DD).
            date_to:   End date inclusive (YYYY-MM-DD).
        """
        conn = self._ensure_connection()
        if conn is None:
            return []
        try:
            rows = conn.execute(
                "SELECT date FROM equities_earnings_calendar "
                "WHERE code = ? AND date >= ? AND date <= ? "
                "ORDER BY date",
                (code, date_from, date_to),
            ).fetchall()
        except Exception:
            return []
        return [str(row[0]) for row in rows]

    def get_earnings_in_range(self, date_from: str, date_to: str) -> list[dict[str, Any]]:
        """Return full earnings-calendar records announced within a date range.

        Cross-sectional read over ``equities_earnings_calendar`` — a date-only
        filter that the single-column ``idx_eec_date`` index resolves with a
        range scan (the composite PK ``(code, date)`` leads with ``code`` and
        cannot seek a date-only predicate). Returns the raw stored records
        (the JSON ``data`` blob, field-normalized short names such as ``CoName``
        / ``SectorNm`` / ``FQ`` / ``FY``), sorted by ``(date, code)``. Empty list
        when the table is missing, the range has no entries, or the connection
        is unavailable.

        The table is plan-agnostic (no ``plan`` column) and holds only forward
        near-term announcements, so no plan date clamping is applied — mirroring
        ``get_earnings_dates``.

        Args:
            date_from: Start date inclusive (YYYY-MM-DD).
            date_to:   End date inclusive (YYYY-MM-DD).
        """
        conn = self._ensure_connection()
        if conn is None:
            return []
        try:
            rows = conn.execute(
                "SELECT data FROM equities_earnings_calendar "
                "WHERE date >= ? AND date <= ? "
                "ORDER BY date, code",
                (date_from, date_to),
            ).fetchall()
        except Exception:
            return []
        out: list[dict[str, Any]] = []
        for row in rows:
            try:
                out.append(json.loads(row["data"]))
            except (TypeError, ValueError):
                continue
        return out

    def get_div_ann_map(self) -> dict[str, tuple[float, str]]:
        """Return a mapping of 5-digit code to (annual dividend per share, disclosure date).

        Selects the most recent disclosure with a non-null, non-empty DivAnn per code.
        Codes whose most recent such disclosure has DivAnn == 0 are excluded — this
        represents an explicit dividend cut (annual result filed with zero dividend),
        distinct from interim reports that leave DivAnn null/empty (which are simply
        skipped by the WHERE clause so the previous annual disclosure is used instead).

        The disclosure date is needed by callers to apply split adjustments.
        Returns an empty dict when the table is missing, empty, or the
        connection is unavailable.
        """
        conn = self._ensure_connection()
        if conn is None:
            return {}
        # Clamp the latest disclosure to the plan window so a lower-tier plan's
        # trailing DivAnn does not come from an embargoed / out-of-retention row.
        plan_min, plan_max = self._plan_bounds()
        bound_clause = ""
        params: list[str] = []
        if plan_max:
            bound_clause += "    AND substr(disc_date, 1, 10) <= ? "
            params.append(plan_max)
        if plan_min:
            bound_clause += "    AND substr(disc_date, 1, 10) >= ? "
            params.append(plan_min)
        try:
            # GROUP BY + MAX collapses multiple rows that share the same normalised
            # disc_date for a code: legacy timestamp duplicates ("2026-05-13" vs
            # "2026-05-13 00:00:00", which coexist under the (code, disc_date) primary
            # key) and same-day multi-document filings (FYFinancialStatements +
            # DividendForecastRevision). Without it the JOIN emits every such row and
            # the Python dict-overwrite below would pick one non-deterministically.
            # CAST('' AS REAL) = 0.0, so empty-DivAnn rows never win over a real value.
            rows = conn.execute(
                "SELECT f.code, "
                "  MAX(CAST(json_extract(f.data, '$.DivAnn') AS REAL)) AS div_ann, m.md "
                "FROM fins_summary f "
                "JOIN ("
                "  SELECT code, MAX(substr(disc_date, 1, 10)) AS md "
                "  FROM fins_summary "
                "  WHERE json_extract(data, '$.DivAnn') IS NOT NULL "
                "    AND json_extract(data, '$.DivAnn') != '' "
                f"{bound_clause}"
                "  GROUP BY code"
                ") m ON f.code = m.code AND substr(f.disc_date, 1, 10) = m.md "
                "GROUP BY f.code, m.md",
                params,
            ).fetchall()
        except Exception:
            return {}
        result: dict[str, tuple[float, str]] = {}
        for row in rows:
            code = str(row[0] or "")
            disc_date = str(row[2] or "")
            try:
                val = float(row[1])
            except (TypeError, ValueError):
                continue
            # Explicit zero: company cut dividends — exclude from ranking.
            # Null/empty (interim reports) never reach here due to the SQL WHERE clause.
            if code and val > 0 and disc_date:
                result[code] = (val, disc_date)
        return result

    def get_forward_div_ann_map(
        self,
        as_of_date: str | None = None,
    ) -> dict[str, tuple[float, str]]:
        """Return forward annual dividend per share: NxFDivAnn > FDivAnn.

        Picks the most recent disclosure per code where FDivAnn or NxFDivAnn
        is non-empty, with NxFDivAnn taking priority over FDivAnn.
        NxFDivAnn is only present in annual (FY) earnings filings and always
        represents the NEXT fiscal year forecast; at annual results, FDivAnn
        equals the just-confirmed trailing actual, so NxFDivAnn is the only
        truly forward-looking value.  At mid-year filings NxFDivAnn is absent,
        so FDivAnn (the current-FY forecast) is used as the fallback.
        These values are reported in post-split per-share terms and do NOT
        require get_split_factors_before_disc (FY-end split) correction.
        get_split_factors_after still applies for splits after the filing.

        Args:
            as_of_date: Upper bound for disc_date (YYYY-MM-DD).  When supplied,
                only disclosures on or before this date are considered, which
                prevents lookahead bias in back-tests.  Defaults to all data.

        Returns {code: (val, disc_date)} for codes with forward guidance,
        including codes where the forward dividend is explicitly 0 (dividend
        cut forecast).  Callers must NOT fall back to trailing DivAnn for
        codes present in this map — even when val==0.
        Returns an empty dict when the table is missing or the connection is unavailable.
        """
        # nx_only_on_fy_date=False keeps the long-standing dividend behavior:
        # on the annual-results date a same-day DividendForecastRevision row's
        # FDivAnn can still win when the FY row carries no NxFDivAnn.
        # Tightening that would change existing tool outputs (see the profit
        # twin get_forward_np_map, which does enforce it).
        return self._forward_guidance_map(
            "NxFDivAnn",
            "FDivAnn",
            as_of_date=as_of_date,
            require_non_negative=True,
            nx_only_on_fy_date=False,
        )

    def get_forward_np_map(
        self,
        as_of_date: str | None = None,
    ) -> dict[str, tuple[float, str]]:
        """Return forward net-profit forecast per code: NxFNp > FNP.

        Profit twin of get_forward_div_ann_map.  Picks the most recent
        disclosure per code where FNP or NxFNp is non-empty, with NxFNp taking
        priority.  NxFNp is only present in annual (FY) earnings filings and
        always represents the NEXT fiscal year forecast; on those rows FNP is
        empty.  At mid-year filings NxFNp is absent, so FNP (the current-FY
        forecast, revised quarterly) is used as the fallback.  NP/FNP/NxFNp are
        absolute company-level amounts and never need split adjustment.

        On the annual-results date itself only NxFNp counts
        (nx_only_on_fy_date=True): a same-day forecast-revision row's FNP
        targets the fiscal year that was just reported, so treating it as
        forward guidance would compare a forecast against its own actual.

        Args:
            as_of_date: Upper bound for disc_date (YYYY-MM-DD).  When supplied,
                only disclosures on or before this date are considered, which
                prevents lookahead bias in back-tests.  Defaults to all data.

        Returns {code: (forecast_np, disc_date)} for codes with forward
        guidance.  Unlike the dividend map, negative values are kept — a loss
        forecast is valid guidance (callers compare against the FY actual).
        Returns an empty dict when the table is missing or the connection is unavailable.
        """
        return self._forward_guidance_map(
            "NxFNp",
            "FNP",
            as_of_date=as_of_date,
            require_non_negative=False,
            nx_only_on_fy_date=True,
        )

    def _forward_guidance_map(
        self,
        nx_field: str,
        fallback_field: str,
        *,
        as_of_date: str | None,
        require_non_negative: bool,
        nx_only_on_fy_date: bool,
    ) -> dict[str, tuple[float, str]]:
        """Shared engine for the forward guidance maps (dividend / net profit).

        Picks, per code, the most recent disclosure where ``nx_field`` or
        ``fallback_field`` is non-empty, with the NX (next-FY) field taking
        priority.  Field names are trusted literals supplied by the two public
        wrappers — never caller input.

        Annual results generate TWO rows on the same disc_date:
          FYFinancialStatements: NxF*=<next-FY forecast>, F*=''
          revision document:     F*=<value for the just-ended FY>, NxF*=''
        Selecting MAX(NxF*) and MAX(F*) separately and preferring NxF*
        resolves the pair correctly; MAX(COALESCE(NxF*, F*)) would be wrong
        (it can pick the larger, non-forward value).  At mid-year filings only
        one row exists with F*, so the fallback applies as intended.
        GROUP BY + HAVING (rather than a bare WHERE on the alias) keeps the
        query valid standard SQL regardless of SQLite alias scoping.

        The fy_latest CTE guards against stale mid-year fallbacks: if a newer
        FYFinancialStatements row exists but has no guidance (NxF*='' and
        F*=''), the subquery would fall back to an older Q-report's F* that
        belongs to a completed fiscal year.  The HAVING condition
        ``fl.fy_md <= m.md`` rejects those results (240+ codes affected in
        real data).  Revision rows are intentionally excluded from fy_latest
        because they share CurPerType='FY' but are NOT annual results filings.
        With ``nx_only_on_fy_date`` the same-day case is additionally dropped
        when only the fallback field is present on the fy_latest date.
        """
        conn = self._ensure_connection()
        if conn is None:
            return {}
        # Date bound applied to BOTH fy_latest and inner subquery m so the guard
        # `fl.fy_md <= m.md` stays consistent (both see the same horizon). The
        # upper bound folds in the plan window so a lower-tier plan does not see
        # an embargoed / out-of-retention forward forecast.
        plan_min, plan_max = self._plan_bounds()
        upper = as_of_date
        if plan_max and (upper is None or upper > plan_max):
            upper = plan_max
        bound_clause = ""
        _bound_params: list[str] = []
        if upper:
            bound_clause += "  AND substr(disc_date, 1, 10) <= ? "
            _bound_params.append(upper)
        if plan_min:
            bound_clause += "  AND substr(disc_date, 1, 10) >= ? "
            _bound_params.append(plan_min)
        # The bound is interpolated twice (fy_latest CTE + subquery m).
        params = tuple(_bound_params * 2)
        nx = f"json_extract(f.data, '$.{nx_field}')"
        fb = f"json_extract(f.data, '$.{fallback_field}')"
        try:
            # The inner subquery's COALESCE predicate matches the partial
            # indexes idx_fs_fwddiv / idx_fs_fwdnp; the fy_latest CTE filter on
            # the generated column matches idx_fs_fy_results.
            rows = conn.execute(
                "WITH fy_latest AS ("
                "  SELECT code, MAX(substr(disc_date, 1, 10)) AS fy_md "
                "  FROM fins_summary "
                "  WHERE is_fy_results = 1"
                f"{bound_clause}"
                "  GROUP BY code"
                ") "
                "SELECT f.code, "
                f"  MAX(CAST(NULLIF({nx}, '') AS REAL)) AS nx_val, "
                f"  MAX(CAST(NULLIF({fb}, '') AS REAL)) AS fb_val, "
                "  m.md, fl.fy_md "
                "FROM fins_summary f "
                "JOIN ("
                "  SELECT code, MAX(substr(disc_date, 1, 10)) AS md "
                "  FROM fins_summary "
                "  WHERE COALESCE("
                f"    NULLIF(json_extract(data, '$.{nx_field}'), ''), "
                f"    NULLIF(json_extract(data, '$.{fallback_field}'), '')"
                "  ) IS NOT NULL "
                f"{bound_clause}"
                "  GROUP BY code"
                ") m ON f.code = m.code AND substr(f.disc_date, 1, 10) = m.md "
                "LEFT JOIN fy_latest fl ON f.code = fl.code "
                "GROUP BY f.code, m.md "
                "HAVING COALESCE(nx_val, fb_val) IS NOT NULL "
                "  AND (fl.fy_md IS NULL OR fl.fy_md <= m.md)",
                params,
            ).fetchall()
        except Exception:
            return {}
        result: dict[str, tuple[float, str]] = {}
        for code_raw, nx_val, fb_val, md, fy_md in rows:
            code = str(code_raw or "")
            disc_date = str(md or "")
            try:
                val = float(nx_val if nx_val is not None else fb_val)
            except (TypeError, ValueError):
                continue
            if not code or not disc_date:
                continue
            if require_non_negative and val < 0:
                continue
            if nx_only_on_fy_date and nx_val is None and str(fy_md or "") == disc_date:
                continue
            result[code] = (val, disc_date)
        return result

    def get_split_factors_after(self, code_disc_dates: dict[str, str]) -> dict[str, float]:
        """Return cumulative split adjustment factors for multiple codes.

        For each code, multiplies all AdjFactor values in equities_bars_daily
        where date > disc_date for that code.  Codes with no splits after their
        date are omitted (callers should default to 1.0).

        Splits on disc_date itself are excluded (strict ``>``, not ``>=``).
        In J-Quants, DisclosedDate (TDnet filing date) and adj_factor record
        date (split ex-date) coinciding on the same calendar day is virtually
        impossible in practice, so this boundary is safe to ignore.

        Args:
            code_disc_dates: Mapping of 5-digit code to disclosure date (YYYY-MM-DD).

        Returns:
            Mapping of code to cumulative split factor (e.g., 0.1 for a 1:10 split).
        """
        conn = self._ensure_connection()
        if conn is None or not code_disc_dates:
            return {}
        codes = list(code_disc_dates.keys())
        # Fetch all split rows for relevant codes; SQLite limit is 999 variables.
        all_rows: list[tuple[str, str, float]] = []
        for i in range(0, len(codes), 900):
            batch = codes[i : i + 900]
            placeholders = ",".join("?" * len(batch))
            try:
                rows = conn.execute(
                    f"SELECT code, date, adj_factor FROM ("
                    f"  SELECT code, date, "
                    f"  COALESCE(adj_factor, json_extract(data, '$.AdjFactor')) AS adj_factor "
                    f"  FROM equities_bars_daily WHERE code IN ({placeholders})"
                    f") WHERE adj_factor IS NOT NULL AND adj_factor != 1.0 AND adj_factor != 0.0",
                    batch,
                ).fetchall()
            except Exception:
                continue
            all_rows.extend((str(r[0]), str(r[1]), float(r[2])) for r in rows)
        result: dict[str, float] = {}
        for code, bar_date, factor in all_rows:
            disc_date = code_disc_dates.get(code)
            if disc_date is None or bar_date <= disc_date:
                continue
            result[code] = result.get(code, 1.0) * factor
        return result

    def get_split_events_by_code(
        self,
        codes: list[str],
    ) -> dict[str, list[tuple[str, float]]]:
        """Return all split events for multiple codes, sorted ascending by date.

        Fetches every (date, adj_factor) row in equities_bars_daily for the
        given codes where adj_factor differs from 1.0 and 0.0.  Callers can
        then compute cumulative factors for arbitrary (code, disc_date) pairs
        in Python, avoiding per-entry SQLite round-trips.

        Args:
            codes: List of 5-digit codes.

        Returns:
            {code: [(date, factor), ...]} sorted ascending by date.
            Codes with no split events are omitted.
        """
        conn = self._ensure_connection()
        if conn is None or not codes:
            return {}
        all_rows: list[tuple[str, str, float]] = []
        for i in range(0, len(codes), 900):
            batch = codes[i : i + 900]
            placeholders = ",".join("?" * len(batch))
            try:
                rows = conn.execute(
                    f"SELECT code, date, adj_factor FROM ("
                    f"  SELECT code, date, "
                    f"  COALESCE(adj_factor, json_extract(data, '$.AdjFactor')) AS adj_factor "
                    f"  FROM equities_bars_daily WHERE code IN ({placeholders})"
                    f") WHERE adj_factor IS NOT NULL AND adj_factor != 1.0 AND adj_factor != 0.0"
                    f" ORDER BY code, date",
                    batch,
                ).fetchall()
            except Exception:
                continue
            all_rows.extend((str(r[0]), str(r[1]), float(r[2])) for r in rows)
        result: dict[str, list[tuple[str, float]]] = {}
        for code, bar_date, factor in all_rows:
            if code not in result:
                result[code] = []
            result[code].append((bar_date, factor))
        return result

    def get_split_factors_before_disc(
        self,
        code_disc_dates: dict[str, str],
        lookback_days: int = 90,
    ) -> dict[str, float]:
        """Return cumulative split factors for splits that occurred just before disc_date.

        Handles the case where a fiscal-year-end split occurred ~45 days before the
        annual results were disclosed, but the financial statement still reports DivAnn
        in pre-split per-share terms (e.g., 5:1 split on 2026-03-30 with DivAnn
        disclosed on 2026-05-13 still in original per-share units).

        lookback_days=90 covers the typical FY-end split scenario (split at March 30,
        disclosure in mid-May, ~45 days gap) with a safety margin.

        EPS and BPS are NOT affected — post-split disclosures report those in
        post-split terms per Japanese GAAP. Only DivAnn requires this correction.

        Args:
            code_disc_dates: Mapping of 5-digit code to disclosure date (YYYY-MM-DD).
            lookback_days: Window before disc_date to search for splits (default 90).

        Returns:
            Mapping of code to cumulative factor (e.g., 0.2 for a 5:1 split).
            Codes with no splits in the lookback window are omitted (callers default to 1.0).
        """
        conn = self._ensure_connection()
        if conn is None or not code_disc_dates:
            return {}
        codes = list(code_disc_dates.keys())
        all_rows: list[tuple[str, str, float]] = []
        for i in range(0, len(codes), 900):
            batch = codes[i : i + 900]
            placeholders = ",".join("?" * len(batch))
            try:
                rows = conn.execute(
                    f"SELECT code, date, adj_factor FROM ("
                    f"  SELECT code, date, "
                    f"  COALESCE(adj_factor, json_extract(data, '$.AdjFactor')) AS adj_factor "
                    f"  FROM equities_bars_daily WHERE code IN ({placeholders})"
                    f") WHERE adj_factor IS NOT NULL AND adj_factor != 1.0 AND adj_factor != 0.0",
                    batch,
                ).fetchall()
            except Exception:
                continue
            all_rows.extend((str(r[0]), str(r[1]), float(r[2])) for r in rows)

        result: dict[str, float] = {}
        for code, bar_date, factor in all_rows:
            disc_date = code_disc_dates.get(code)
            if disc_date is None:
                continue
            disc_dt = datetime.strptime(disc_date[:10], "%Y-%m-%d")
            lookback_start = (disc_dt - timedelta(days=lookback_days)).strftime("%Y-%m-%d")
            # Strict upper bound: split on the exact disc_date is handled by
            # get_split_factors_after's lower bound (bar_date > disc_date).
            # Applying it here too would double-count it.
            if bar_date < lookback_start or bar_date >= disc_date[:10]:
                continue
            result[code] = result.get(code, 1.0) * factor
        return result

    def iter_session_dates(
        self,
        date_from: str,
        date_to: str,
    ) -> list[str]:
        """Return distinct trading dates in ``equities_bars_daily``.

        Used by the screener range tools to enumerate trading days
        without round-tripping through ``get_cached_dates`` (which
        requires a key_filter and would touch every code's row to
        deduplicate). The returned list is ordered ascending.
        """
        conn = self._ensure_connection()
        if conn is None:
            return []
        rows = conn.execute(
            "SELECT DISTINCT date FROM equities_bars_daily "
            "WHERE date >= ? AND date <= ? ORDER BY date",
            (date_from, date_to),
        ).fetchall()
        return [str(r[0])[:10] for r in rows]

    def get_cached_dates(
        self,
        table: str,
        key_filter: dict[str, str],
        date_column: str = "date",
        date_from: str | None = None,
        date_to: str | None = None,
        plan: str | None = None,
    ) -> set[str]:
        """Return the set of dates already cached for the given key.

        Args:
            plan: Subscription plan for date range restriction.
                  Defaults to ``default_plan``.
        """
        if table not in _TIER1_TABLES:
            return set()

        _validate_column(date_column, table)
        for col in key_filter:
            _validate_column(col, table)

        effective_plan = self._effective_plan(plan)
        conn = self._ensure_connection()
        if conn is None:
            return set()
        where, params = _build_where_clause(
            key_filter, effective_plan, date_column, date_from, date_to
        )
        sql = f"SELECT {date_column} FROM {table} WHERE {where}"
        rows = conn.execute(sql, params).fetchall()
        return {row[0] for row in rows}

    def put_rows(
        self,
        table: str,
        rows: list[dict[str, Any]],
        key_columns: list[str],
        adj_factor_key: str | None = None,
    ) -> int:
        """Insert or replace rows into a Tier 1 table.

        Args:
            table: Tier 1 table name
            rows: List of data dicts from the API response
            key_columns: Column names to extract as key values (e.g. ["code", "date"])
            adj_factor_key: If set, extract this key from data as adj_factor column

        Returns:
            Number of rows inserted
        """
        if table not in _TIER1_TABLES or not rows:
            return 0

        conn = self._ensure_connection()
        if conn is None:
            return 0
        with self._write_lock:
            now = time.time()
            count = 0

            has_adj = bool(adj_factor_key) and "adj_factor" in (
                _TIER1_TABLES[table].get("extra_columns", "")
            )

            db_cols = _key_col_names(table)

            for row in rows:
                key_values = [_normalize_date_value(str(row.get(k, ""))) for k in key_columns]
                # Schema key columns the caller did not supply (e.g. fins_summary's
                # doc_type, part of the PK since issue #473). Extract them from the
                # record WITHOUT date-normalisation — doc_type strings can contain
                # 'T' (e.g. "REITFinancialStatements...") which the date normaliser
                # would truncate.
                if len(db_cols) > len(key_values):
                    for extra_col in db_cols[len(key_values) :]:
                        if extra_col == "doc_type":
                            key_values.append(
                                str(row.get("DocType") or row.get("TypeOfDocument") or "")
                            )
                        else:
                            key_values.append("")
                data_json = json.dumps(row, ensure_ascii=False)

                if has_adj:
                    adj = row.get(adj_factor_key)
                    col_names = ", ".join(_key_col_names(table)) + ", data, fetched_at, adj_factor"
                    placeholders = ", ".join(["?"] * (len(key_values) + 3))
                    values = key_values + [data_json, now, adj]
                else:
                    col_names = ", ".join(_key_col_names(table)) + ", data, fetched_at"
                    placeholders = ", ".join(["?"] * (len(key_values) + 2))
                    values = key_values + [data_json, now]

                sql = f"INSERT OR REPLACE INTO {table} ({col_names}) VALUES ({placeholders})"
                conn.execute(sql, values)
                count += 1

            conn.commit()
            return count

    def invalidate_rows(
        self,
        table: str,
        key_filter: dict[str, str],
    ) -> int:
        """Delete cached rows matching the filter (e.g. for stock split invalidation).

        Returns:
            Number of rows deleted
        """
        if table not in _TIER1_TABLES:
            return 0

        for col in key_filter:
            _validate_column(col, table)

        conn = self._ensure_connection()
        if conn is None:
            return 0
        conditions = [f"{col} = ?" for col in key_filter]
        params = list(key_filter.values())

        sql = f"DELETE FROM {table} WHERE {' AND '.join(conditions)}"
        with self._write_lock:
            cursor = conn.execute(sql, params)
            conn.commit()
            return cursor.rowcount

    def detect_split_in_batch(
        self,
        code: str,
        api_data: list[dict],
    ) -> str | None:
        """Scan a freshly-fetched batch of daily bars for a split/consolidation/
        rights-issue event the cache does not already reflect.

        AdjFactor is a per-date event flag (1.0 on ordinary days, the split
        ratio only on the effective date) rather than a cumulative running
        value, so this inspects every row in the batch instead of diffing two
        single most-recent scalars — comparing only the batch's last row
        (the previous implementation) missed splits that occurred earlier in
        the batch and could also misfire on reversal-to-1.0 transitions that
        are not new events (jquants-mcp#597).

        For each row, compares against the *cache's own value for that exact
        date* rather than skipping whenever the newly-fetched value looks
        "ordinary" (1.0/0.0/None) — J-Quants does retroactively correct a
        previously-reported non-1.0 AdjFactor back to 1.0 on the same date
        (confirmed in production for a rights-issue reversal), and that
        correction must still trigger invalidation (jquants-mcp#598 R1F1).
        A date with no prior cached row at all is only treated as a new
        event if this code already has *some* cached history — an initial
        full-history fetch into an empty cache is not a "change" and would
        otherwise trigger a redundant duplicate fetch for every historical
        split in that code's history (jquants-mcp#598 R1F2).

        Returns:
            The effective date (YYYY-MM-DD) of the first new/changed event
            found in the batch, or None if none is present.
        """
        conn = self._ensure_connection()
        if conn is None:
            return None  # DB not ready → cannot check splits, treat as cache miss

        dates = [row.get("Date") for row in api_data if row.get("Date") is not None]
        if not dates:
            return None

        cached_by_date: dict[str, float | None] = {}
        # SQLite の変数上限（既定999）を踏まえ、900件ずつに分割してクエリする
        # （get_cumulative_split_factor と同じ既存のチャンク方式に合わせる）。
        for i in range(0, len(dates), 900):
            chunk = dates[i : i + 900]
            placeholders = ",".join("?" * len(chunk))
            rows = conn.execute(
                f"SELECT date, COALESCE(adj_factor, json_extract(data, '$.AdjFactor')) AS adj_factor "
                f"FROM equities_bars_daily WHERE code = ? AND date IN ({placeholders})",
                (code, *chunk),
            ).fetchall()
            cached_by_date.update({r["date"]: r["adj_factor"] for r in rows})

        has_any_cache = bool(cached_by_date) or (
            conn.execute(
                "SELECT 1 FROM equities_bars_daily WHERE code = ? LIMIT 1", (code,)
            ).fetchone()
            is not None
        )

        def _is_ordinary(value: float | None) -> bool:
            # None/0.0/1.0 はいずれも「その日はイベントなし」を表す同値の表現
            # （None=未取得・未計算、0.0=一部の古い応答、1.0=通常の event flag）。
            # cached 側と new 側で異なる「通常値」表現を使っていても、両方が
            # 通常値なら実際には変化が無い（jquants-mcp#598 R2F1）。
            return value is None or value in (0.0, 1.0)

        for row in api_data:
            row_date = row.get("Date")
            if row_date is None:
                continue
            adj_factor = row.get("AdjFactor")
            was_cached = row_date in cached_by_date

            if not was_cached:
                if not has_any_cache:
                    continue  # コールドキャッシュへの初回投入は「変化」ではない
                if _is_ordinary(adj_factor):
                    continue
                logger.info(
                    "Stock split detected: code=%s date=%s (new event, AdjFactor=%s)",
                    code,
                    row_date,
                    adj_factor,
                )
                return row_date

            cached_adj = cached_by_date[row_date]
            if _is_ordinary(cached_adj) and _is_ordinary(adj_factor):
                continue  # どちらも通常値の別表現なだけで、実際の変化ではない

            effective_cached = 1.0 if cached_adj is None else cached_adj
            effective_new = 1.0 if adj_factor is None else adj_factor
            if abs(effective_cached - effective_new) > 1e-10:
                logger.info(
                    "Stock split detected: code=%s date=%s (AdjFactor: %s -> %s)",
                    code,
                    row_date,
                    effective_cached,
                    effective_new,
                )
                return row_date

        return None

    def get_cumulative_split_factor(self, code: str, target_date: str) -> float:
        """Get the cumulative split adjustment factor for a stock after target_date.

        J-Quants AdjFactor represents the split ratio on the day it occurred
        (e.g., 0.2 for a 1:5 split). This method multiplies all AdjFactor
        values after target_date to compute the total adjustment needed.

        Returns:
            Cumulative factor (e.g., 0.2 for a 1:5 split after target_date).
            Returns 1.0 if no splits occurred after target_date.
        """
        conn = self._ensure_connection()
        if conn is None:
            return 1.0
        rows = conn.execute(
            "SELECT adj_factor FROM ("
            "  SELECT COALESCE(adj_factor, json_extract(data, '$.AdjFactor')) AS adj_factor "
            "  FROM equities_bars_daily WHERE code = ? AND date > ?"
            ") WHERE adj_factor IS NOT NULL AND adj_factor != 1.0 AND adj_factor != 0.0",
            (code, target_date),
        ).fetchall()
        if not rows:
            return 1.0
        factor = 1.0
        for row in rows:
            factor *= row["adj_factor"]
        return factor

    def get_latest_adj_factor(self, code: str) -> float | None:
        """Get the most recent AdjFactor for a stock.

        Returns:
            Latest AdjFactor value, or None if no cached data available.
        """
        conn = self._ensure_connection()
        if conn is None:
            return None
        row = conn.execute(
            "SELECT COALESCE(adj_factor, json_extract(data, '$.AdjFactor')) AS adj_factor "
            "FROM equities_bars_daily WHERE code = ? ORDER BY date DESC LIMIT 1",
            (code,),
        ).fetchone()
        if row is None or row["adj_factor"] is None:
            return None
        return float(row["adj_factor"])

    def get_latest_bars(self, code: str, n: int = 2) -> list[dict]:
        """Return the n most recent daily bars for a stock (newest-first).

        Rows are field-normalised (legacy field names mapped to current short
        names) and returned as plain dicts.  Returns an empty list when no
        cached data is available.

        Args:
            code: 5-digit stock code.
            n:    Maximum number of bars to return (default 2 — current + prev).
        """
        conn = self._ensure_connection()
        if conn is None:
            return []
        # Clamp to the plan window so a lower-tier plan's "latest" bar is the
        # latest session within its entitled window, not today's unembargoed bar.
        plan_min, plan_max = self._plan_bounds()
        conds = ["code = ?"]
        params: list[Any] = [code]
        if plan_max:
            conds.append("date <= ?")
            params.append(plan_max)
        if plan_min:
            conds.append("date >= ?")
            params.append(plan_min)
        params.append(n)
        try:
            rows = conn.execute(
                f"SELECT data FROM equities_bars_daily WHERE {' AND '.join(conds)} "
                "ORDER BY date DESC LIMIT ?",
                tuple(params),
            ).fetchall()
        except Exception:
            return []
        return [_normalize_fields(json.loads(row["data"])) for row in rows]

    def get_latest_fins_row(self, code: str) -> dict | None:
        """Return the most recent FY financial-summary row for a stock.

        Queries ``fins_summary`` for the latest full-year (FY) disclosure
        using either the ``CurPerType`` / ``TypeOfCurrentPeriod`` field or
        the ``DocType`` / ``TypeOfDocument`` prefix.  Returns ``None`` when
        no FY row is cached or the connection is unavailable.

        The returned dict is the raw JSON blob stored in the cache — callers
        should apply split adjustment (``_apply_split_adjustment``) and
        period annotation (``_annotate_fiscal_period``) before use.

        Args:
            code: 5-digit stock code.
        """
        conn = self._ensure_connection()
        if conn is None:
            return None
        # Clamp to the plan window so a lower-tier plan's "latest FY" is the
        # latest disclosure within its entitled window, not an embargoed one.
        plan_min, plan_max = self._plan_bounds()
        conds = ["code = ?", "is_fy = 1"]
        params: list[Any] = [code]
        if plan_max:
            conds.append("substr(disc_date, 1, 10) <= ?")
            params.append(plan_max)
        if plan_min:
            conds.append("substr(disc_date, 1, 10) >= ?")
            params.append(plan_min)
        try:
            row = conn.execute(
                # is_fy generated column (same 4-way FY test) → idx_fs_is_fy.
                # is_fy_results DESC prefers the actual FYFinancialStatements over
                # a same-day DividendForecastRevision (both carry is_fy=1). Since
                # issue #473 both can coexist for one (code, disc_date), so without
                # this tiebreaker the revision (no Sales/OP/EPS actuals) could win.
                f"SELECT data FROM fins_summary WHERE {' AND '.join(conds)} "
                "ORDER BY substr(disc_date, 1, 10) DESC, is_fy_results DESC, "
                "length(disc_date) ASC LIMIT 1",
                tuple(params),
            ).fetchone()
        except Exception:
            return None
        if row is None:
            return None
        try:
            return json.loads(row["data"])
        except Exception:
            return None

    def get_latest_margin_interest_row(self, code: str) -> dict | None:
        """Return the most recent markets_margin_interest row for a stock.

        Args:
            code: 5-digit stock code.
        """
        conn = self._ensure_connection()
        if conn is None:
            return None
        # Clamp to the plan window so a lower-tier plan does not see an
        # embargoed / out-of-retention margin row via "latest".
        plan_min, plan_max = self._plan_bounds()
        conds = ["code = ?"]
        params: list[Any] = [code]
        if plan_max:
            conds.append("date <= ?")
            params.append(plan_max)
        if plan_min:
            conds.append("date >= ?")
            params.append(plan_min)
        try:
            row = conn.execute(
                f"SELECT data FROM markets_margin_interest WHERE {' AND '.join(conds)} "
                "ORDER BY date DESC LIMIT 1",
                tuple(params),
            ).fetchone()
        except Exception:
            return None
        if row is None:
            return None
        try:
            return json.loads(row["data"])
        except Exception:
            return None

    def get_all_latest_fy_fins(
        self,
        as_of_date: str | None = None,
        results_only: bool = False,
    ) -> dict[str, dict]:
        """Return the most recent FY financial-summary row for every code in fins_summary.

        Uses a JOIN against a per-code MAX(disc_date) subquery to avoid a full
        table scan with a correlated subquery.  The FY filter is applied inside
        the subquery so only full-year rows are considered.

        Args:
            as_of_date: Upper bound for disc_date (YYYY-MM-DD).  When supplied,
                only disclosures on or before this date are considered, which
                prevents lookahead bias in back-tests.  Defaults to all data.
            results_only: When True, restrict to annual-RESULTS filings
                (is_fy_results = 1, i.e. DocType LIKE 'FYFinancial%').  The
                default False also matches forecast/dividend-revision documents
                that share CurPerType='FY' but carry no EPS/BPS/NP — when such
                a revision is a code's newest FY-flagged disclosure, that code's
                row lacks those fields.  Pass True when the caller needs the
                actual statement figures.

        Returns:
            Mapping of 5-digit code to raw JSON dict (as stored in the cache).
            Returns an empty dict when the connection is unavailable.
        """
        conn = self._ensure_connection()
        if conn is None:
            return {}
        # Filter on the is_fy / is_fy_results generated columns
        # (schema.migrate_add_fins_indexes) so the partial indexes idx_fs_is_fy /
        # idx_fs_fy_results are used instead of a full scan; is_fy encodes the
        # same 4-way FY test inline-OR'd here before.
        _fy_cond = "is_fy_results = 1" if results_only else "is_fy = 1"
        # Clamp the upper bound to the plan window so a lower-tier plan's "latest
        # FY" is the latest disclosure within its entitled window.
        plan_min, plan_max = self._plan_bounds()
        upper = as_of_date
        if plan_max and (upper is None or upper > plan_max):
            upper = plan_max
        bound_clause = ""
        params_list: list[str] = []
        if upper:
            bound_clause += "  AND substr(disc_date, 1, 10) <= ? "
            params_list.append(upper)
        if plan_min:
            bound_clause += "  AND substr(disc_date, 1, 10) >= ? "
            params_list.append(plan_min)
        params: tuple[str, ...] = tuple(params_list)
        sql = (
            "SELECT fs.code, fs.data FROM fins_summary fs "
            "INNER JOIN ("
            "  SELECT code, MAX(substr(disc_date, 1, 10)) AS max_date FROM fins_summary "
            f" WHERE ({_fy_cond})"
            f"{bound_clause}"
            " GROUP BY code"
            ") AS latest ON fs.code = latest.code AND substr(fs.disc_date, 1, 10) = latest.max_date "
            f"WHERE ({_fy_cond})"
        )
        try:
            rows = conn.execute(sql, params).fetchall()
        except Exception:
            return {}
        result: dict[str, dict] = {}
        for row in rows:
            code = str(row[0] or "")
            if not code:
                continue
            try:
                result[code] = json.loads(row[1])
            except Exception:
                continue
        return result

    def get_fins_disclosures_in_range(self, date_from: str, date_to: str) -> list[dict[str, Any]]:
        """Return full fins_summary records disclosed within a date range.

        Cross-sectional read over ``fins_summary`` by disclosure date — the
        index ``idx_fs_disc_date ON fins_summary(substr(disc_date,1,10), code)``
        resolves the range with a seek (the composite PK ``(code, disc_date)``
        leads with ``code`` and cannot seek a date-only predicate). The filter
        keys ``substr(disc_date, 1, 10)`` to match the index expression and to
        tolerate a 19-char timestamp in ``disc_date``; results are ordered by
        ``(disc_date, code)``.

        Unlike the earnings *calendar* (plan-agnostic, near-term schedule), the
        actual financial *results* carry plan retention — so the range is clamped
        to ``_plan_bounds()``. A Free user (12-week delay) therefore sees nothing
        for the current week, matching the embargo applied elsewhere.

        Args:
            date_from: Start date inclusive (YYYY-MM-DD).
            date_to:   End date inclusive (YYYY-MM-DD).

        Returns an empty list when the table is missing, the (clamped) range is
        empty, or the connection is unavailable.
        """
        conn = self._ensure_connection()
        if conn is None:
            return []
        # Clamp to the effective plan window (embargo + retention).
        plan_min, plan_max = self._plan_bounds()
        lo = max(date_from, plan_min) if plan_min else date_from
        hi = min(date_to, plan_max) if plan_max else date_to
        if lo > hi:
            return []
        try:
            rows = conn.execute(
                "SELECT data FROM fins_summary "
                "WHERE substr(disc_date, 1, 10) >= ? AND substr(disc_date, 1, 10) <= ? "
                "ORDER BY substr(disc_date, 1, 10), code",
                (lo, hi),
            ).fetchall()
        except Exception:
            return []
        out: list[dict[str, Any]] = []
        for row in rows:
            try:
                out.append(json.loads(row["data"]))
            except (TypeError, ValueError):
                continue
        return out

    def get_all_latest_margin_interest(self, as_of: str | None = None) -> dict[str, dict]:
        """Return the most recent (or as-of) markets_margin_interest row for every code.

        Uses a JOIN against a per-code MAX(date) subquery to avoid N+1 queries.

        Args:
            as_of: Optional YYYY-MM-DD. When given, each code's row is the
                latest one on or before this date instead of the latest overall.

        Returns:
            Mapping of 5-digit code to raw JSON dict (as stored in the cache).
            Returns an empty dict when the table is unavailable or empty.
        """
        conn = self._ensure_connection()
        if conn is None:
            return {}
        # Restrict the per-code MAX(date) to the plan window so a lower-tier plan
        # does not see embargoed / out-of-retention margin rows.
        plan_min, plan_max = self._plan_bounds()
        conds: list[str] = []
        params: list[str] = []
        if plan_max:
            conds.append("date <= ?")
            params.append(plan_max)
        if plan_min:
            conds.append("date >= ?")
            params.append(plan_min)
        if as_of:
            conds.append("date <= ?")
            params.append(as_of)
        inner_where = ("WHERE " + " AND ".join(conds) + " ") if conds else ""
        sql = (
            "SELECT m.code, m.data FROM markets_margin_interest m "
            "INNER JOIN ("
            f"  SELECT code, MAX(date) AS max_date FROM markets_margin_interest {inner_where}"
            "GROUP BY code"
            ") latest ON m.code = latest.code AND m.date = latest.max_date"
        )
        try:
            rows = conn.execute(sql, params).fetchall()
        except Exception:
            return {}
        result: dict[str, dict] = {}
        for row in rows:
            code = str(row[0] or "")
            if not code:
                continue
            try:
                result[code] = json.loads(row[1])
            except Exception:
                continue
        return result

    @staticmethod
    def _norm_s33(raw: str) -> str:
        """Normalize a raw S33 key to its integer string form.

        The /markets/short-ratio API has historically returned S33 as both an
        integer (50) and a zero-padded string ("0050").  Converting through int
        collapses both forms to the same key ("50") so lookups are consistent.
        Non-numeric values are returned unchanged.
        """
        try:
            return str(int(raw))
        except (ValueError, TypeError):
            return raw

    def get_all_latest_short_ratio(self, as_of: str | None = None) -> dict[str, dict]:
        """Return the most recent (or as-of) markets_short_ratio row for every S33 sector.

        Uses a JOIN against a per-sector MAX(date) subquery to avoid N+1 queries.
        S33 keys are normalised via ``_norm_s33`` so that legacy zero-padded
        entries (e.g. ``"0050"``) and integer-derived entries (``"50"``) are
        merged into a single key (``"50"``).

        Args:
            as_of: Optional YYYY-MM-DD. When given, each sector's row is the
                latest one on or before this date instead of the latest overall.

        Returns:
            Mapping of normalised S33 sector code to raw JSON dict.
            Returns an empty dict when the table is unavailable or empty.
        """
        conn = self._ensure_connection()
        if conn is None:
            return {}
        # Restrict the per-sector MAX(date) to the plan window so a
        # lower-tier plan does not see embargoed / out-of-retention rows.
        plan_min, plan_max = self._plan_bounds()
        conds: list[str] = []
        params: list[str] = []
        if plan_max:
            conds.append("date <= ?")
            params.append(plan_max)
        if plan_min:
            conds.append("date >= ?")
            params.append(plan_min)
        if as_of:
            conds.append("date <= ?")
            params.append(as_of)
        inner_where = ("WHERE " + " AND ".join(conds) + " ") if conds else ""
        sql = (
            "SELECT m.s33, m.data FROM markets_short_ratio m "
            "INNER JOIN ("
            f"  SELECT s33, MAX(date) AS max_date FROM markets_short_ratio {inner_where}GROUP BY s33"
            ") latest ON m.s33 = latest.s33 AND m.date = latest.max_date"
        )
        try:
            rows = conn.execute(sql, params).fetchall()
        except Exception:
            return {}
        result: dict[str, dict] = {}
        for row in rows:
            s33 = self._norm_s33(str(row[0] or ""))
            if not s33:
                continue
            try:
                data = json.loads(row[1])
            except Exception:
                continue
            existing = result.get(s33)
            if existing is None or existing.get("Date", "") < data.get("Date", ""):
                result[s33] = data
        return result

    def get_latest_short_ratio_row(self, s33_code: str) -> dict | None:
        """Return the most recent markets_short_ratio row for a single S33 sector.

        Accepts any S33 format (integer string or zero-padded) and searches
        both the normalised form and the original to handle legacy cache entries.

        Args:
            s33_code: TSE 33-sector code in any format (e.g. ``"50"`` or ``"0050"``).
        """
        conn = self._ensure_connection()
        if conn is None:
            return None
        norm = self._norm_s33(s33_code)
        # Build the set of stored key forms that normalise to `norm`:
        # the integer form ("50"), the 4-digit zero-padded form ("0050"),
        # and the caller's original input. Using IN (...) keeps the PK index
        # on (s33, date) usable, unlike a per-row CAST in the WHERE clause.
        candidates = {s33_code, norm, norm.zfill(4)}
        placeholders = ",".join("?" * len(candidates))
        # Clamp to the plan window so a lower-tier plan does not see an
        # embargoed / out-of-retention short-ratio row via "latest".
        plan_min, plan_max = self._plan_bounds()
        conds = [f"s33 IN ({placeholders})"]
        params: list[str] = list(candidates)
        if plan_max:
            conds.append("date <= ?")
            params.append(plan_max)
        if plan_min:
            conds.append("date >= ?")
            params.append(plan_min)
        try:
            row = conn.execute(
                f"SELECT data FROM markets_short_ratio WHERE {' AND '.join(conds)} "
                "ORDER BY date DESC LIMIT 1",
                tuple(params),
            ).fetchone()
        except Exception:
            return None
        if row is None:
            return None
        try:
            return json.loads(row["data"])
        except Exception:
            return None

    # ----------------------------------------------------------------
    # markets_short_sale_report (bulk table, filled from the JPX CSV)
    # ----------------------------------------------------------------

    def get_short_sale_report_full_from(self) -> str | None:
        """First disclosure date from which the table holds every calculation date.

        None until an importer recorded a full import under the calc_date key
        (``schema.set_short_sale_full_history_from``): until then every row may
        be collapsed to the latest calculation date per reporter, stock and
        disclosure date.
        """
        conn = self._ensure_connection()
        if conn is None:
            return None
        return get_short_sale_full_history_from(conn)

    def get_short_sale_report_disc_range(self) -> tuple[str, str] | None:
        """Return ``(MIN, MAX)`` of ``disc_date`` in ``markets_short_sale_report``.

        The table is a bulk table (``BULK_TABLES``): ``_init_tables`` does not
        create it, so it is absent unless an importer created it. Returns None
        when the table is absent or empty.
        """
        conn = self._ensure_connection()
        if conn is None:
            return None
        try:
            row = conn.execute(
                "SELECT MIN(disc_date), MAX(disc_date) FROM markets_short_sale_report"
            ).fetchone()
        except sqlite3.OperationalError:
            return None
        if row is None or not row[0] or not row[1]:
            return None
        return (str(row[0])[:10], str(row[1])[:10])

    def get_short_sale_report_latest_disc_date(self) -> str | None:
        """Return the newest ``disc_date`` inside the effective plan's window.

        A plan with a delay (Free) cannot see the newest dates, so the newest
        date it may read is picked, not the table's MAX. Returns None when the
        table is absent or has no row in the window.
        """
        conn = self._ensure_connection()
        if conn is None:
            return None
        plan_min, plan_max = self._plan_bounds()
        conds: list[str] = []
        params: list[str] = []
        if plan_min:
            conds.append("disc_date >= ?")
            params.append(plan_min)
        if plan_max:
            conds.append("disc_date <= ?")
            params.append(plan_max)
        where = f"WHERE {' AND '.join(conds)}" if conds else ""
        try:
            row = conn.execute(
                f"SELECT MAX(disc_date) FROM markets_short_sale_report {where}", params
            ).fetchone()
        except sqlite3.OperationalError:
            return None
        return str(row[0])[:10] if row and row[0] else None

    def get_short_sale_report_disc_dates(self, date_from: str, date_to: str) -> set[str]:
        """Return the distinct ``disc_date`` values in [date_from, date_to].

        Returns an empty set when the table is absent.
        """
        conn = self._ensure_connection()
        if conn is None:
            return set()
        try:
            rows = conn.execute(
                "SELECT DISTINCT disc_date FROM markets_short_sale_report "
                "WHERE disc_date >= ? AND disc_date <= ?",
                (date_from, date_to),
            ).fetchall()
        except sqlite3.OperationalError:
            return set()
        return {str(row[0])[:10] for row in rows}

    def get_short_sale_report_rows(
        self,
        *,
        code: str | None = None,
        disc_date_from: str | None = None,
        disc_date_to: str | None = None,
        calc_date: str | None = None,
        limit: int | None = None,
    ) -> list[dict[str, Any]]:
        """Return ``markets_short_sale_report`` rows (API-shaped JSON records).

        Dates are ``YYYY-MM-DD``; ``code`` is the 5-digit code. The plan's date
        window is applied to ``disc_date`` as in ``get_rows``. ``calc_date``
        matches the record's ``CalcDate`` date part. Rows are
        ordered by (disc_date, code, reporter_name, calc_date). Returns an
        empty list when the table is absent.

        Args:
            code: 5-digit stock code.
            disc_date_from: First disclosure date (inclusive).
            disc_date_to: Last disclosure date (inclusive).
            calc_date: Calculation date (``CalcDate``) to match.
            limit: Return at most this many rows (the earliest in disclosure
                date order); None for no limit.
        """
        conn = self._ensure_connection()
        if conn is None:
            return []
        key_filter = {"code": code} if code else {}
        where, params = _build_where_clause(
            key_filter, self._effective_plan(), "disc_date", disc_date_from, disc_date_to
        )
        # CalcDate is read from the record, not the calc_date column, so the
        # query also works on a table that still has the old key (migration
        # deferred because another process held the write lock).
        if calc_date:
            where += f" AND {_SHORT_SALE_CALC_DATE_SQL} = ?"
            params.append(calc_date)
        sql = (
            f"SELECT data FROM markets_short_sale_report WHERE {where} "
            f"ORDER BY disc_date, code, reporter_name, {_SHORT_SALE_CALC_DATE_SQL}"
        )
        if limit is not None:
            sql += " LIMIT ?"
            params.append(limit)
        try:
            rows = conn.execute(sql, params).fetchall()
        except sqlite3.OperationalError:
            return []
        records = [json.loads(row["data"]) for row in rows]
        for rec in records:
            # bulk_fetch_all.py stores every numeric-looking CSV value as a
            # number; the API returns Code as a string
            if isinstance(rec.get("Code"), int):
                rec["Code"] = str(rec["Code"])
        return records

    def get_latest_close_map(
        self,
        as_of_date: str | None = None,
    ) -> dict[str, float]:
        """Return a mapping of 5-digit code to latest adjusted-close price.

        Picks the most recent date on or before the latest *complete* day
        (:meth:`get_latest_complete_equities_date`) and returns AdjC (falling
        back to C) for every row on that date.

        Args:
            as_of_date: Upper bound for date (YYYY-MM-DD).  When supplied,
                returns the latest date on or before this date (and on or
                before the latest complete day), which prevents lookahead bias
                in back-tests.

        Returns an empty dict when the table is empty or unavailable.
        """
        conn = self._ensure_connection()
        if conn is None:
            return {}
        # Clamp the upper bound to the plan window so a Free user's "latest"
        # close is the latest session at/before their 12-week delay, not today.
        plan_min, plan_max = self._plan_bounds()
        # Never land on a partial day: the newest date may hold only the few
        # codes a per-code API fallback wrote, and this map would then cover
        # just those codes (#656). An explicit bound is clamped the same way.
        upper = self.get_latest_complete_equities_date()
        if as_of_date is not None and (upper is None or as_of_date < upper):
            upper = as_of_date
        if plan_max and (upper is None or upper > plan_max):
            upper = plan_max
        conds: list[str] = []
        params: list[str] = []
        if upper:
            conds.append("date <= ?")
            params.append(upper)
        if plan_min:
            conds.append("date >= ?")
            params.append(plan_min)
        inner_where = ("WHERE " + " AND ".join(conds)) if conds else ""
        try:
            rows = conn.execute(
                "SELECT code, "
                "  COALESCE("
                "    NULLIF(json_extract(data, '$.AdjC'), ''),"
                "    NULLIF(json_extract(data, '$.C'), '')"
                "  ) AS close "
                "FROM equities_bars_daily "
                f"WHERE date = (SELECT MAX(date) FROM equities_bars_daily {inner_where})",
                params,
            ).fetchall()
        except Exception:
            return {}
        result: dict[str, float] = {}
        for row in rows:
            code = str(row[0] or "")
            if not code:
                continue
            try:
                close = float(row[1])
                if close > 0:
                    result[code] = close
            except (TypeError, ValueError):
                continue
        return result

    def get_fy_dividend_history(
        self,
        as_of_date: str | None = None,
    ) -> dict[str, list[dict[str, Any]]]:
        """Return FY annual dividend history for all codes, deduplicated by fiscal year end.

        Queries ``fins_summary`` for full-year (DocType LIKE 'FY%') filings only,
        excluding REIT and US-structure issues.  When multiple disclosures exist for
        the same (code, CurFYEn) — e.g. initial filing vs. amended — only the most
        recent disc_date is kept.

        Args:
            as_of_date: Upper bound on disc_date (``YYYY-MM-DD``).  When provided,
                only filings disclosed on or before this date are included, which
                prevents lookahead bias in back-testing.

        Returns:
            Mapping of 5-digit code to a list of dicts, each with keys
            ``fy_end`` (str), ``disc_date`` (str), ``div_ann`` (float).
            The list is sorted by ``fy_end`` ascending.
            Zero values (``div_ann == 0.0``) are included — they represent a year
            where no dividend was paid and will break any consecutive-growth streak
            in callers.
            Returns an empty dict when the table is unavailable or the connection
            is unavailable.
        """
        conn = self._ensure_connection()
        if conn is None:
            return {}
        # Clamp the upper bound to the plan window (and enforce the lower
        # bound) so a lower-tier plan's dividend history matches its
        # entitled window, not the caller-supplied as_of_date alone.
        plan_min, plan_max = self._plan_bounds()
        upper = as_of_date
        if plan_max and (upper is None or upper > plan_max):
            upper = plan_max
        conds: list[str] = []
        params_list: list[str] = []
        if upper:
            conds.append("substr(disc_date, 1, 10) <= ?")
            params_list.append(upper)
        if plan_min:
            conds.append("substr(disc_date, 1, 10) >= ?")
            params_list.append(plan_min)
        date_filter = ("    AND " + " AND ".join(conds)) if conds else ""
        params: tuple[str, ...] = tuple(params_list)
        sql = (
            "WITH ranked AS ("
            "  SELECT code,"
            "    substr(json_extract(data, '$.CurFYEn'), 1, 10) AS fy_end,"
            "    substr(disc_date, 1, 10) AS disc_date_norm,"
            "    json_extract(data, '$.DivAnn') AS div_ann,"
            "    ROW_NUMBER() OVER ("
            "      PARTITION BY code, substr(json_extract(data, '$.CurFYEn'), 1, 10)"
            "      ORDER BY substr(disc_date, 1, 10) DESC"
            "    ) AS rn"
            "  FROM fins_summary"
            "  WHERE json_extract(data, '$.DocType') LIKE 'FY%'"
            "    AND json_extract(data, '$.DocType') NOT LIKE '%REIT%'"
            "    AND json_extract(data, '$.DocType') NOT LIKE '%US%'"
            f"{date_filter}"
            ")"
            " SELECT code, fy_end, disc_date_norm, div_ann"
            " FROM ranked"
            " WHERE rn = 1"
            "   AND fy_end IS NOT NULL AND fy_end != ''"
            "   AND div_ann IS NOT NULL AND div_ann != ''"
            " ORDER BY code, fy_end"
        )
        try:
            rows = conn.execute(sql, params).fetchall()
        except Exception:
            return {}
        result: dict[str, list[dict[str, Any]]] = {}
        for row in rows:
            code = str(row[0] or "")
            if not code:
                continue
            try:
                div_ann = float(row[3])
            except (TypeError, ValueError):
                continue
            entry = {
                "fy_end": str(row[1] or "")[:10],
                "disc_date": str(row[2] or ""),
                "div_ann": div_ann,
            }
            result.setdefault(code, []).append(entry)
        return result

    # ----------------------------------------------------------------
    # Tier 2: response-level cache
    # ----------------------------------------------------------------

    def get_response(self, cache_key: str) -> dict[str, Any] | None:
        """Retrieve a cached response if it exists and hasn't expired."""
        conn = self._ensure_connection()
        if conn is None:
            return None
        # Locked despite being a "get": the expiry path below deletes.
        with self._write_lock:
            row = conn.execute(
                "SELECT data, fetched_at, ttl_seconds FROM response_cache WHERE cache_key = ?",
                (cache_key,),
            ).fetchone()

            if row is None:
                return None

            age = time.time() - row["fetched_at"]
            if row["ttl_seconds"] > 0 and age > row["ttl_seconds"]:
                conn.execute("DELETE FROM response_cache WHERE cache_key = ?", (cache_key,))
                conn.commit()
                return None

            return json.loads(row["data"])

    def put_response(
        self,
        cache_key: str,
        data: Any,
        ttl_seconds: int,
    ) -> None:
        """Store a response in the cache."""
        if ttl_seconds == TTL_NONE:
            return  # configured to not cache

        conn = self._ensure_connection()
        if conn is None:
            return
        with self._write_lock:
            conn.execute(
                "INSERT OR REPLACE INTO response_cache (cache_key, data, fetched_at, ttl_seconds) "
                "VALUES (?, ?, ?, ?)",
                (cache_key, json.dumps(data, ensure_ascii=False), time.time(), ttl_seconds),
            )
            conn.commit()

    # ----------------------------------------------------------------
    # Screener result cache (pre-computed cross-sectional outputs)
    # Read-only on Cloud Run; writes happen on the self-hosted publisher
    # via daily_fetch and the one-off populate-history script.
    # ----------------------------------------------------------------

    def screener_result_get(
        self,
        tool_name: str,
        params_hash: str,
        date: str,
    ) -> dict[str, Any] | None:
        """Return the cached payload for ``(tool_name, params_hash, date)``.

        The requested ``date`` is gated by the plan's entitled window
        (``_plan_date_bounds(default_plan)``) — consistent with ``get_rows`` —
        so a lower-tier plan cannot read an embargoed (e.g. Free 12-week delay)
        or out-of-retention screener snapshot. Returns ``None`` on miss, when
        the date is outside the plan window, or when the cache DB is not ready.
        """
        conn = self._ensure_connection()
        if conn is None:
            return None
        plan_min, plan_max = _plan_date_bounds(self._effective_plan())
        if (plan_min and date < plan_min) or (plan_max and date > plan_max):
            return None
        row = conn.execute(
            "SELECT payload_json FROM screener_results "
            "WHERE tool_name = ? AND params_hash = ? AND date = ?",
            (tool_name, params_hash, date),
        ).fetchone()
        if row is None:
            return None
        try:
            return json.loads(row["payload_json"])
        except (TypeError, ValueError):
            return None

    def screener_result_get_latest(
        self,
        tool_name: str,
        params_hash: str,
    ) -> dict[str, Any] | None:
        """Return the most recent cached payload for ``(tool_name, params_hash)``.

        Used for screeners that have no ``date`` parameter (e.g., consecutive
        dividend increase). The "most recent" row is taken from within the
        plan's entitled window (``_plan_date_bounds(default_plan)``), so a Free
        plan sees the latest snapshot at or before its 12-week delay rather than
        today's. Returns ``None`` on miss or when the cache DB is not ready.
        """
        conn = self._ensure_connection()
        if conn is None:
            return None
        plan_min, plan_max = _plan_date_bounds(self._effective_plan())
        conditions = ["tool_name = ?", "params_hash = ?"]
        params: list[str] = [tool_name, params_hash]
        if plan_min:
            conditions.append("date >= ?")
            params.append(plan_min)
        if plan_max:
            conditions.append("date <= ?")
            params.append(plan_max)
        row = conn.execute(
            f"SELECT payload_json FROM screener_results WHERE {' AND '.join(conditions)} "
            "ORDER BY date DESC LIMIT 1",
            params,
        ).fetchone()
        if row is None:
            return None
        try:
            return json.loads(row["payload_json"])
        except (TypeError, ValueError):
            return None

    def screener_result_get_range(
        self,
        tool_name: str,
        params_hash: str,
        date_from: str,
        date_to: str,
    ) -> dict[str, dict[str, Any]]:
        """Return all cached payloads in [date_from, date_to] keyed by date.

        The requested range is clamped to the plan's entitled window
        (``_plan_date_bounds(default_plan)``) — consistent with ``get_rows`` —
        so a lower-tier plan cannot read embargoed or out-of-retention rows.
        """
        conn = self._ensure_connection()
        if conn is None:
            return {}
        plan_min, plan_max = _plan_date_bounds(self._effective_plan())
        if plan_min and date_from < plan_min:
            date_from = plan_min
        if plan_max and date_to > plan_max:
            date_to = plan_max
        rows = conn.execute(
            "SELECT date, payload_json FROM screener_results "
            "WHERE tool_name = ? AND params_hash = ? "
            "AND date >= ? AND date <= ? ORDER BY date",
            (tool_name, params_hash, date_from, date_to),
        ).fetchall()
        out: dict[str, dict[str, Any]] = {}
        for r in rows:
            try:
                out[str(r["date"])] = json.loads(r["payload_json"])
            except (TypeError, ValueError):
                continue
        return out

    def screener_result_put(
        self,
        tool_name: str,
        params_hash: str,
        date: str,
        payload: dict[str, Any],
    ) -> None:
        """INSERT OR REPLACE one row. Caller must own write rights.

        The MCP tool layer never calls this — Cloud Run instances run on
        ephemeral ``/tmp`` storage, so any tool-side write would be lost
        on cold start. The on-disk cache is owned by the self-hosted publisher
        daily fetch pipeline.
        """
        conn = self._ensure_connection()
        if conn is None:
            return
        with self._write_lock:
            conn.execute(
                "INSERT OR REPLACE INTO screener_results "
                "(tool_name, params_hash, date, payload_json, computed_at) "
                "VALUES (?, ?, ?, ?, ?)",
                (
                    tool_name,
                    params_hash,
                    date,
                    json.dumps(payload, ensure_ascii=False),
                    time.time(),
                ),
            )
            conn.commit()

    def screener_result_prune(self, retention_weeks: int = _SCREENER_CACHE_LOOKBACK_WEEKS) -> int:
        """Delete ``screener_results`` rows older than ``retention_weeks``.

        Returns the number of rows deleted. The cutoff is computed in
        Python (``date.today()``) rather than via SQLite's
        ``date('now')`` so the boundary follows the local timezone of
        the writing host (JST). SQLite ``date('now')`` is
        UTC and would shift the cutoff by ~9 hours during the JST
        evening window — harmless on rolling 52-week retention but
        avoidably ambiguous.
        """
        conn = self._ensure_connection()
        if conn is None:
            return 0
        cutoff = (date.today() - timedelta(weeks=int(retention_weeks))).isoformat()
        with self._write_lock:
            cursor = conn.execute(
                "DELETE FROM screener_results WHERE date < ?",
                (cutoff,),
            )
            deleted = cursor.rowcount if cursor.rowcount is not None else 0
            conn.commit()
            return deleted

    def screener_result_count(self) -> int:
        """Return the row count in ``screener_results`` (0 when not ready)."""
        conn = self._ensure_connection()
        if conn is None:
            return 0
        row = conn.execute("SELECT COUNT(*) FROM screener_results").fetchone()
        return int(row[0]) if row else 0

    def get_latest_equities_date(self, code: str | None = None) -> str | None:
        """Return the most recent date in equities_bars_daily, or None when not ready.

        This is "the newest date any row exists for" (for ``code`` when given),
        which is what per-code reads need. Market-wide readers must use
        :meth:`get_latest_complete_equities_date` instead (#656).
        """
        conn = self._ensure_connection()
        if conn is None:
            return None
        try:
            if code:
                row = conn.execute(
                    "SELECT MAX(date) FROM equities_bars_daily WHERE code = ?", (code,)
                ).fetchone()
            else:
                row = conn.execute("SELECT MAX(date) FROM equities_bars_daily").fetchone()
            return str(row[0])[:10] if row and row[0] else None
        except sqlite3.OperationalError:
            return None

    def get_latest_complete_equities_date(self) -> str | None:
        """Return the most recent date whose equities_bars_daily rows look complete.

        A date counts once its row count is at least ``COMPLETE_DAY_MIN_RATIO``
        of the busiest of the last ``COMPLETE_DAY_LOOKBACK_SESSIONS`` cached
        dates. Per-code tools that fall back to the live API write today's rows
        for just the codes they were asked about, so ``MAX(date)`` can point at
        a day holding a handful of codes long before the bulk import lands
        (#656). Readiness checks and market-wide tools use this date.

        Returns None when the cache is not ready.
        """
        conn = self._ensure_connection()
        if conn is None:
            return None
        try:
            return latest_session_date(conn)
        except sqlite3.OperationalError:
            return None

    def get_market_va_by_date(self, date_from: str, date_to: str) -> dict[str, float]:
        """Return total market turnover value (sum of Va) per trading date.

        Aggregates ``Va`` (yen turnover) across all equities in
        ``equities_bars_daily`` for each date in [date_from, date_to].
        Used by distribution-day / follow-through-day detection as a
        volume proxy for the broad market.

        Note: intentionally bypasses ``_build_where_clause`` / plan-based date
        restrictions — only a numeric aggregate is returned, no individual stock
        data is exposed.  Callers are responsible for bounding date ranges.

        Args:
            date_from: Start date (YYYY-MM-DD, inclusive).
            date_to:   End date (YYYY-MM-DD, inclusive).

        Returns:
            Dict mapping ISO date string to total Va (float, yen).
            Empty dict when the connection is unavailable or no rows match.
        """
        conn = self._ensure_connection()
        if conn is None:
            return {}
        try:
            rows = conn.execute(
                "SELECT date, SUM(json_extract(data, '$.Va')) AS total_va, COUNT(*) "
                "FROM equities_bars_daily "
                "WHERE date >= ? AND date <= ? "
                "GROUP BY date ORDER BY date",
                (date_from, date_to),
            ).fetchall()
        except Exception:
            return {}
        # A partial day (a few codes written by a per-code API fallback) would
        # report a turnover two to three orders of magnitude too low and skew
        # the volume confirmation of distribution / follow-through days (#656).
        # Leave such days out so callers see "no data" rather than a wrong sum.
        # Judge against the recent baseline as well as the range itself, so a
        # range made only of partial days (or a single partial day) is not its
        # own reference.
        try:
            recent_peak = max((n for _, n in recent_day_counts(conn)), default=None)
        except sqlite3.Error:
            recent_peak = None
        complete = set(complete_dates([(str(r[0])[:10], r[2]) for r in rows], recent_peak))
        return {
            str(r[0])[:10]: float(r[1])
            for r in rows
            if r[1] is not None and str(r[0])[:10] in complete
        }

    def is_business_day(self, day: str) -> bool | None:
        """Whether ``day`` (YYYY-MM-DD) is an exchange business day per markets_calendar.

        None when the calendar is unavailable or has no readable row for that day.
        """
        conn = self._ensure_connection()
        if conn is None:
            return None
        try:
            row = conn.execute(
                "SELECT data FROM markets_calendar WHERE date = ?", (day,)
            ).fetchone()
            if row is None or not row[0]:
                return None
            return calendar_is_business_day(json.loads(row[0]))
        except (sqlite3.Error, json.JSONDecodeError, TypeError, AttributeError):
            return None

    def expected_trading_days(
        self,
        date_from: str | None,
        date_to: str,
        guessed: set[str] | None = None,
    ) -> list[str] | None:
        """Exchange business days a per-stock series must cover in [date_from, date_to].

        Used to prove that a cached range is complete before serving it without
        hitting the API (jquants-mcp#625). The range is clamped to the effective
        plan's bounds and to today, matching what ``get_rows`` can return.

        Each day is classified by its markets_calendar row (``HolDiv`` 1/2 =
        business, 0/3 = closed). A day with no row or an unrecognized code falls
        back to Monday-Friday. That guess errs only towards "incomplete": a
        weekday holiday never gets a bar, so the range keeps missing the cache
        until the calendar is loaded. Callers see which days were guessed via
        ``guessed`` and can load the calendar for them.

        Args:
            date_from: Range start (YYYY-MM-DD), or None for "earliest available".
            date_to: Range end (YYYY-MM-DD).
            guessed: If given, receives the business days inferred from the
                weekday because no calendar row classified them.

        Returns:
            Sorted ISO dates, or None when the lower bound is unknowable (no
            ``date_from`` and a plan without a retention floor).
        """
        plan_min, plan_max = self._plan_bounds()
        lo = date_from
        if plan_min and (lo is None or lo < plan_min):
            lo = plan_min
        if lo is None:
            return None
        hi = min(date_to, date.today().isoformat())
        if plan_max and hi > plan_max:
            hi = plan_max
        try:
            start = date.fromisoformat(lo)
            end = date.fromisoformat(hi)
        except ValueError:
            return None
        if start > end:
            return []

        verdicts: dict[str, bool] = {}
        conn = self._ensure_connection()
        if conn is not None:
            try:
                rows = conn.execute(
                    "SELECT date, data FROM markets_calendar WHERE date >= ? AND date <= ?",
                    (lo, hi),
                ).fetchall()
            except sqlite3.Error:
                rows = []
            for row in rows:
                try:
                    data = json.loads(row[1]) if row[1] else {}
                except (json.JSONDecodeError, TypeError):
                    continue
                if not isinstance(data, dict):
                    continue
                code = _calendar_code(data)
                if code in _CALENDAR_OPEN_CODES:
                    verdicts[str(row[0])[:10]] = True
                elif code in _CALENDAR_CLOSED_CODES:
                    verdicts[str(row[0])[:10]] = False

        days: list[str] = []
        d = start
        while d <= end:
            iso = d.isoformat()
            verdict = verdicts.get(iso)
            if verdict is None and d.weekday() < 5:
                days.append(iso)
                if guessed is not None:
                    guessed.add(iso)
            elif verdict:
                days.append(iso)
            d += timedelta(days=1)
        return days

    def previous_business_day(self, day: str) -> str | None:
        """Latest business day strictly before ``day`` per markets_calendar, or None."""
        conn = self._ensure_connection()
        if conn is None:
            return None
        try:
            rows = conn.execute(
                "SELECT date, data FROM markets_calendar WHERE date < ? ORDER BY date DESC LIMIT 14",
                (day,),
            ).fetchall()
            for row in rows:
                business = calendar_is_business_day(json.loads(row[1]) if row[1] else {})
                if business is None:
                    return None
                if business:
                    return str(row[0])[:10]
        except (sqlite3.Error, json.JSONDecodeError, TypeError, AttributeError):
            return None
        return None

    def get_trading_date_today(self) -> str:
        """Return today's date if it is a trading day, else the most recent trading day.

        Queries markets_calendar for the latest business day (``HolDiv`` 1 or 2, see
        ``calendar_is_business_day``) at or before today. Falls back to the nearest past weekday when the calendar
        table is unavailable.
        """
        today = date.today()
        today_str = today.isoformat()
        conn = self._ensure_connection()
        if conn is not None:
            try:
                # LIMIT 14 covers Japan's longest holiday streak (~10 days,
                # e.g. Golden Week + adjacent weekends) plus a safety buffer.
                rows = conn.execute(
                    "SELECT date, data FROM markets_calendar "
                    "WHERE date <= ? ORDER BY date DESC LIMIT 14",
                    (today_str,),
                ).fetchall()
                for row in rows:
                    cal_data = json.loads(row[1]) if row[1] else {}
                    if calendar_is_business_day(cal_data):
                        return str(row[0])[:10]
            except Exception:
                pass
        d = today
        while d.weekday() >= 5:
            d -= timedelta(days=1)
        return d.isoformat()

    # ----------------------------------------------------------------
    # Utilities
    # ----------------------------------------------------------------

    def status(self) -> dict[str, Any]:
        """Return cache statistics."""
        conn = self._ensure_connection()

        stats: dict[str, Any] = {
            "db_path": str(self._db_path),
            "plan": self._default_plan,
        }

        if conn is None:
            # DB not ready — return only the file size
            if self._db_path.exists():
                stats["db_size_mb"] = round(self._db_path.stat().st_size / (1024 * 1024), 2)
            return stats

        # Empty plan (auto-detect pending): show all tables without restriction
        plan_known = self._default_plan in _PLAN_LEVEL
        current_level = _PLAN_LEVEL.get(self._default_plan, 0) if plan_known else None
        for table_name in _TIER1_TABLES:
            if plan_known:
                min_plan = _TABLE_MIN_PLAN.get(table_name, "free")
                if _PLAN_LEVEL.get(min_plan, 0) > current_level:
                    stats[table_name] = None  # plan restriction
                    continue
            row = conn.execute(f"SELECT COUNT(*) as cnt FROM {table_name}").fetchone()
            stats[table_name] = row["cnt"] if row else 0

        now = time.time()
        row = conn.execute(
            "SELECT COUNT(*) as cnt FROM response_cache "
            "WHERE ttl_seconds = 0 OR fetched_at + ttl_seconds > ?",
            (now,),
        ).fetchone()
        stats["response_cache"] = row["cnt"] if row else 0

        # Evict expired entries while we're here
        with self._write_lock:
            conn.execute(
                "DELETE FROM response_cache WHERE ttl_seconds > 0 AND fetched_at + ttl_seconds <= ?",
                (now,),
            )
            conn.commit()

        # Pre-computed screener results
        try:
            stats["screener_results"] = self.screener_result_count()
        except sqlite3.OperationalError:
            stats["screener_results"] = 0

        # DB file size
        if self._db_path.exists():
            stats["db_size_mb"] = round(self._db_path.stat().st_size / (1024 * 1024), 2)

        stats["integrity"] = self._integrity_status
        return stats

    def clear(self, table: str | None = None) -> dict[str, int]:
        """Clear cache data.

        Args:
            table: If specified, clear only this table. Otherwise clear all.

        Returns:
            Dict of table_name -> rows_deleted
        """
        if table is not None:
            _validate_table(table)

        conn = self._ensure_connection()
        if conn is None:
            return {}

        result: dict[str, int] = {}

        tables = (
            [table]
            if table
            else list(_TIER1_TABLES.keys()) + ["response_cache", "screener_results"]
        )
        with self._write_lock:
            for t in tables:
                cursor = conn.execute(f"DELETE FROM {t}")
                result[t] = cursor.rowcount

            conn.commit()
            return result

    def close(self) -> None:
        """Close the database connection."""
        if self._conn is not None:
            self._conn.close()
            self._conn = None
        self._ready = False


def _plan_date_bounds(plan: str) -> tuple[str | None, str | None]:
    """Return (min_date, max_date) for the given subscription plan.

    Args:
        plan: Subscription plan name (free, light, standard, premium).

    Returns:
        Tuple of (earliest_date, latest_date) as ISO strings.
        ``None`` means no limit on that side.
    """
    retention_years = _PLAN_RETENTION_YEARS.get(plan)
    if retention_years is None:
        return (None, None)

    today = date.today()
    try:
        min_date = today.replace(year=today.year - retention_years)
    except ValueError:
        # 2/29 → 2/28 fallback (leap-year handling)
        min_date = today.replace(year=today.year - retention_years, month=today.month, day=28)

    max_date = None
    if plan == "free":
        max_date = (today - timedelta(weeks=_FREE_DELAY_WEEKS)).isoformat()

    return (min_date.isoformat(), max_date)


def _build_where_clause(
    key_filter: dict[str, str],
    effective_plan: str,
    date_column: str = "date",
    date_from: str | None = None,
    date_to: str | None = None,
) -> tuple[str, list[str]]:
    """Build a WHERE clause and parameter list for Tier 1 cache queries.

    Date range is restricted based on ``effective_plan`` so that
    lower-tier users see only their entitled window
    (e.g. Free = 2 years with 12-week delay).

    Args:
        key_filter: Column name -> value pairs (e.g. {"code": "72030"})
        effective_plan: Subscription plan (for date restriction only).
        date_column: Name of the date column for range filtering.
        date_from: Start date (inclusive).
        date_to: End date (inclusive).

    Returns:
        (where_clause, params) tuple ready to be used in a SQL query.
    """
    conditions: list[str] = []
    params: list[str] = []

    for col, val in key_filter.items():
        conditions.append(f"{col} = ?")
        params.append(val)

    # Do not filter on the plan column (mixing data from multiple plans in the DB is fine)
    # Apply the plan-based date range restriction
    plan_min, plan_max = _plan_date_bounds(effective_plan)
    if plan_min and (not date_from or date_from < plan_min):
        date_from = plan_min
    if plan_max and (not date_to or date_to > plan_max):
        date_to = plan_max

    if date_from:
        conditions.append(f"{date_column} >= ?")
        params.append(date_from)
    if date_to:
        conditions.append(f"{date_column} <= ?")
        params.append(date_to)

    where = " AND ".join(conditions) if conditions else "1=1"
    return where, params


def _validate_column(name: str, table: str) -> None:
    """Raise ValueError if *name* is not a known column for *table*.

    Prevents SQL injection via untrusted column name interpolation.
    """
    allowed = _TIER1_KEY_COLUMNS.get(table, frozenset())
    if name not in allowed:
        raise ValueError(
            f"Invalid column name {name!r} for table {table!r}. Allowed: {sorted(allowed)}"
        )


def _validate_table(name: str) -> None:
    """Raise ValueError if *name* is not a known cache table.

    Prevents SQL injection via untrusted table name interpolation.
    """
    if name not in _ALL_TABLE_NAMES:
        raise ValueError(f"Invalid table name {name!r}. Allowed: {sorted(_ALL_TABLE_NAMES)}")


def _key_col_names(table: str) -> list[str]:
    """Extract key column names from table schema definition."""
    schema = _TIER1_TABLES[table]
    # "code TEXT NOT NULL, date TEXT NOT NULL" -> ["code", "date"]
    return [part.strip().split()[0] for part in schema["key_columns"].split(",")]


def _normalize_date_value(value: str) -> str:
    """Normalize date-like strings: strip time suffix and hyphens.

    "2026-03-16 00:00:00" -> "2026-03-16"
    "2026-03-16T00:00:00" -> "2026-03-16"
    """
    if " " in value:
        value = value.split(" ")[0]
    elif "T" in value:
        value = value.split("T")[0]
    return value


def make_cache_key(endpoint: str, params: dict[str, Any] | None = None) -> str:
    """Generate a deterministic cache key from endpoint and params."""
    parts = [endpoint]
    if params:
        sorted_params = sorted((k, str(v)) for k, v in params.items() if v is not None)
        if sorted_params:
            parts.append("&".join(f"{k}={v}" for k, v in sorted_params))
    return "|".join(parts)
