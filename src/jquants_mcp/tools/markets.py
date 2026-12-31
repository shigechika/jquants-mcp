"""Market-related tools for jquants-mcp."""

from __future__ import annotations

import logging
from datetime import date, datetime, timedelta
from typing import Any

from mcp.server.mcpserver import MCPServer

from ..cache.publication import JST, ttl_until_next_publication
from ..cache.store import TTL_24H, CacheStore, make_cache_key
from ..client import JQuantsClient
from .equities import _get_code_series_with_cache
from ..exceptions import (
    TOOL_API_ERRORS,
    APIError,
    RateLimitError,
    format_api_error,
)
from ..tool_annotations import READ_ONLY_API
from ..validators import (
    collect_errors,
    make_validation_error_response,
    validate_code,
    validate_date,
    validate_sector33,
)

logger = logging.getLogger(__name__)


def _normalize_date(d: str | None) -> str | None:
    """Normalize date string to YYYYMMDD format (strip hyphens)."""
    if d is None:
        return None
    return d.replace("-", "")


def register(
    mcp: MCPServer,
    get_client: callable,
    get_cache: callable,
) -> None:
    """Register market tools on the MCP server."""

    @mcp.tool(annotations=READ_ONLY_API)
    async def get_markets_margin_interest(
        code: str | None = None,
        date: str | None = None,
        date_from: str | None = None,
        date_to: str | None = None,
        detail: bool = False,
    ) -> dict[str, Any]:
        """Per-stock margin balance: 買残・売残・貸借倍率 (信用残). Standard+ only.

        Use for 信用残, 買い残, 売り残, 貸借倍率, margin loan/short balance.
        For margin trading restrictions (追証・増担保規制), use get_markets_margin_alert instead.

        When called with no parameters, returns a compact summary by default
        (``detail=False``): ``{count, latest_date, source, note}``. Pass ``detail=True``
        to retrieve full row data for the latest available date. Specifying any
        filter parameter (``code``, ``date``, etc.) always returns full data.

        partial=true: rows may be missing
        (the API failed and cached rows were returned, or the page limit
        cut the answer short).

        [Supported plans] Standard / Premium

        Args:
            code: Stock code (5 digits, e.g. 27800)
            date: Date (YYYYMMDD or YYYY-MM-DD)
            date_from: Start date for range query
            date_to: End date for range query
            detail: When True and no filter params given, return full row data instead of summary.
        """
        errors = collect_errors(
            validate_code(code),
            validate_date(date),
            validate_date(date_from, "date_from"),
            validate_date(date_to, "date_to"),
        )
        if errors:
            return make_validation_error_response(errors)

        client: JQuantsClient = await get_client()
        cache: CacheStore = get_cache()

        # When any parameter is given, go through the Tier 1 cache path
        if code or date or date_from or date_to:
            return await _get_with_tier1_cache(
                client,
                cache,
                table="markets_margin_interest",
                endpoint="/markets/margin-interest",
                key_name="code",
                key_value=code,
                key_column="Code",
                date=date,
                date_from=date_from,
                date_to=date_to,
            )

        # No parameters: Tier 2 fallback (Tier 1 snapshot when the API fails)
        result = await _tier2_fallback(
            client,
            cache,
            "/markets/margin-interest",
            {},
            tier1_table="markets_margin_interest",
        )
        if not detail and "error" not in result:
            return _summarise(result)
        return result

    @mcp.tool(annotations=READ_ONLY_API)
    async def get_markets_margin_alert(
        code: str | None = None,
        date: str | None = None,
        date_from: str | None = None,
        date_to: str | None = None,
    ) -> dict[str, Any]:
        """Per-stock margin trading restriction status: 増担保規制・信用規制. Standard+ only.

        Use for 追証, 規制銘柄, 増担保規制, 信用規制, margin restriction/alert.
        For margin balances (買残・売残・貸借倍率), use get_markets_margin_interest instead.

        partial=true: rows may be missing
        (the API failed and cached rows were returned, or the page limit
        cut the answer short).

        [Supported plans] Standard / Premium

        Args:
            code: Stock code (5 digits, e.g. 27800)
            date: Date (YYYYMMDD or YYYY-MM-DD)
            date_from: Start date for range query
            date_to: End date for range query
        """
        errors = collect_errors(
            validate_code(code),
            validate_date(date),
            validate_date(date_from, "date_from"),
            validate_date(date_to, "date_to"),
        )
        if errors:
            return make_validation_error_response(errors)

        client: JQuantsClient = await get_client()
        cache: CacheStore = get_cache()

        if code or date or date_from or date_to:
            return await _get_with_tier1_cache(
                client,
                cache,
                table="markets_margin_alert",
                endpoint="/markets/margin-alert",
                key_name="code",
                key_value=code,
                key_column="Code",
                date=date,
                date_from=date_from,
                date_to=date_to,
                date_field="PubDate",
            )

        return await _tier2_fallback(
            client,
            cache,
            "/markets/margin-alert",
            {},
            tier1_table="markets_margin_alert",
        )

    @mcp.tool(annotations=READ_ONLY_API)
    async def get_markets_short_ratio(
        s33: str | None = None,
        date: str | None = None,
        date_from: str | None = None,
        date_to: str | None = None,
        detail: bool = False,
    ) -> dict[str, Any]:
        """TSE 33-sector short selling ratio (業種別空売り比率). Standard+ only.

        Use for 業種別空売り比率, sector-level 空売り動向, industry short selling trends.
        Keyed by s33 sector code — not per stock. For per-stock institutional short
        positions (大量空売り残高), use get_markets_short_sale_report instead.

        When called with no parameters, returns a compact summary by default
        (``detail=False``): ``{count, latest_date, source, note}``. Pass ``detail=True``
        to retrieve full row data for the latest available date. Specifying any
        filter parameter (``s33``, ``date``, etc.) always returns full data.

        partial=true: rows may be missing
        (the API failed and cached rows were returned, or the page limit
        cut the answer short).

        [Supported plans] Standard / Premium

        Args:
            s33: TSE 33-sector code (e.g. 0050 = Fishery, Agriculture & Forestry)
            date: Date (YYYYMMDD or YYYY-MM-DD)
            date_from: Start date for range query
            date_to: End date for range query
            detail: When True and no filter params given, return full row data instead of summary.
        """
        errors = collect_errors(
            validate_sector33(s33, "s33"),
            validate_date(date),
            validate_date(date_from, "date_from"),
            validate_date(date_to, "date_to"),
        )
        if errors:
            return make_validation_error_response(errors)

        client: JQuantsClient = await get_client()
        cache: CacheStore = get_cache()

        if s33 or date or date_from or date_to:
            return await _get_with_tier1_cache(
                client,
                cache,
                table="markets_short_ratio",
                endpoint="/markets/short-ratio",
                key_name="s33",
                key_value=s33,
                key_column="S33",
                date=date,
                date_from=date_from,
                date_to=date_to,
            )

        result = await _tier2_fallback(
            client,
            cache,
            "/markets/short-ratio",
            {},
            tier1_table="markets_short_ratio",
        )
        if not detail and "error" not in result:
            return _summarise(result)
        return result

    @mcp.tool(annotations=READ_ONLY_API)
    async def get_markets_short_sale_report(
        code: str | None = None,
        disc_date: str | None = None,
        disc_date_from: str | None = None,
        disc_date_to: str | None = None,
        calc_date: str | None = None,
    ) -> dict[str, Any]:
        """Per-stock institutional short sale positions (大量空売り残高). Standard+ only.

        Use for 大量空売り残高, 空売り残, institutional short positions, short squeeze screening.
        Positions disclosed weekly per institution.
        Pair with get_equities_earnings_calendar for 決算またぎ空売り残 / 踏み上げリスク screening.
        For sector-level short ratios (業種別空売り比率), use get_markets_short_ratio instead.

        Answered from the local cache (source="cache") when it holds every
        business day of a bounded disclosure date range; otherwise from the
        API. Before the cache's full-history date (2022-01-04 for the JPX CSV
        import) it keeps one report per reporter, stock and disclosure date
        (the latest calculation date); answers reaching before that date carry
        collapsed="latest_calc_per_reporter" and a note.
        A cached answer holds at most
        10,000 rows; truncated=true means it was cut there (narrow the range or
        give a code). partial=true: rows may be missing (the API failed and the
        cached rows were returned instead, or the answer was truncated). When the
        API fails for a range outside the cached dates, the API error is returned.

        [Supported plans] Standard / Premium

        Args:
            code: Stock code (5 digits, e.g. 27800)
            disc_date: Disclosure date (YYYYMMDD or YYYY-MM-DD)
            disc_date_from: Start disclosure date for range query
            disc_date_to: End disclosure date for range query
            calc_date: Calculation date (YYYYMMDD or YYYY-MM-DD)
        """
        errors = collect_errors(
            validate_code(code),
            validate_date(disc_date, "disc_date"),
            validate_date(disc_date_from, "disc_date_from"),
            validate_date(disc_date_to, "disc_date_to"),
            validate_date(calc_date, "calc_date"),
        )
        if errors:
            return make_validation_error_response(errors)

        client: JQuantsClient = await get_client()
        cache: CacheStore = get_cache()

        return await _get_short_sale_report(
            client,
            cache,
            code=code,
            disc_date=disc_date,
            disc_date_from=disc_date_from,
            disc_date_to=disc_date_to,
            calc_date=calc_date,
        )

    @mcp.tool(annotations=READ_ONLY_API)
    async def get_markets_breakdown(
        code: str | None = None,
        date: str | None = None,
        date_from: str | None = None,
        date_to: str | None = None,
    ) -> dict[str, Any]:
        """Retrieve market breakdown data (sell/buy by investor type per issue).

        Returns daily buy/sell breakdown by investor type (proprietary, brokered, foreign, etc.)
        per individual issue.

        partial=true: rows may be missing
        (the API failed and cached rows were returned, or the page limit
        cut the answer short).

        [Supported plans] Premium

        Args:
            code: Stock code (5 digits, e.g. 27800; 4-digit codes match ordinary shares only)
            date: Date (YYYYMMDD or YYYY-MM-DD)
            date_from: Start date for range query
            date_to: End date for range query
        """
        errors = collect_errors(
            validate_code(code),
            validate_date(date),
            validate_date(date_from, "date_from"),
            validate_date(date_to, "date_to"),
        )
        if errors:
            return make_validation_error_response(errors)

        client: JQuantsClient = await get_client()
        cache: CacheStore = get_cache()

        if code or date or date_from or date_to:
            return await _get_with_tier1_cache(
                client,
                cache,
                table="markets_breakdown",
                endpoint="/markets/breakdown",
                key_name="code",
                key_value=code,
                key_column="Code",
                date=date,
                date_from=date_from,
                date_to=date_to,
            )

        return await _tier2_fallback(
            client,
            cache,
            "/markets/breakdown",
            {},
            tier1_table="markets_breakdown",
        )

    @mcp.tool(annotations=READ_ONLY_API)
    async def get_markets_calendar(
        hol_div: str | None = None,
        date_from: str | None = None,
        date_to: str | None = None,
    ) -> dict[str, Any]:
        """Retrieve market calendar (trading days and holidays).

        Returns trading calendar data including trading days, holidays, and half-day classifications.
        All data is returned in a single response without pagination.

        partial=true: rows may be missing
        (the API failed and cached rows were returned, or the page limit
        cut the answer short).

        [Supported plans] Free / Light / Standard / Premium

        Args:
            hol_div: Filter by holiday division code (1 = trading day / 営業日, 0 = non-trading weekend / 週末, 3 = national holiday on weekday / 祝日; other values may exist)
            date_from: Start date for range query (YYYYMMDD or YYYY-MM-DD)
            date_to: End date for range query (YYYYMMDD or YYYY-MM-DD)
        """
        # The cache lookup and the completeness check both rely on these two forms
        errors = collect_errors(
            validate_date(date_from, "date_from"),
            validate_date(date_to, "date_to"),
        )
        if errors:
            return make_validation_error_response(errors)

        client: JQuantsClient = await get_client()
        cache: CacheStore = get_cache()

        return await _get_calendar_with_cache(
            client,
            cache,
            hol_div,
            date_from,
            date_to,
        )


# ------------------------------------------------------------------
# Tier 1 cache helper: code+date / s33+date patterns
# ------------------------------------------------------------------


async def _get_with_tier1_cache(
    client: JQuantsClient,
    cache: CacheStore,
    *,
    table: str,
    endpoint: str,
    key_name: str,
    key_value: str | None,
    key_column: str,
    date: str | None,
    date_from: str | None,
    date_to: str | None,
    date_field: str = "Date",
) -> dict[str, Any]:
    """Generic Tier 1 cache retrieval for market tools.

    One key's range on a table with a row for that key on every trading day is
    provable, so it goes through the completeness proof of
    ``_get_code_series_with_cache`` and needs no API call once covered. Everything
    else asks the API for the requested range (see below).

    Args:
        date_field: Date field name in the API response (e.g. "Date", "PubDate").
    """
    if key_value and not date and _has_a_row_every_trading_day(table, _iso(date_from)):
        return await _get_code_series_with_cache(
            client,
            cache,
            table=table,
            endpoint=endpoint,
            head_name=f"{table}_head",
            code=key_value,
            date=None,
            date_from=date_from,
            date_to=date_to,
            key_name=key_name,
            key_column=key_column,
        )

    try:
        # Build the key filter
        key_filter: dict[str, str] = {}
        if key_value:
            cache_key_val = (
                key_value + "0" if len(key_value) == 4 and key_name == "code" else key_value
            )
            key_filter[key_name] = cache_key_val

        # The cache stores YYYY-MM-DD; the tools also accept YYYYMMDD. The API
        # params below keep the caller's form.
        iso_date, iso_from, iso_to = _iso(date), _iso(date_from), _iso(date_to)
        # A single date bounds the lookup on both sides
        effective_date_from = iso_date or iso_from
        effective_date_to = iso_date or iso_to
        # Fetch existing data from the cache
        cached_data = cache.get_rows(
            table,
            key_filter=key_filter,
            date_from=effective_date_from,
            date_to=effective_date_to,
        )

        # Build the API parameters
        params: dict[str, Any] = {}
        if key_value:
            params[key_name] = key_value
        if date:
            params["date"] = date
        if date_from:
            params["from"] = date_from
        if date_to:
            params["to"] = date_to

        # Always ask the API for the requested range. What reaches this point
        # cannot be proven complete from the cache: a key's series may be sparse by
        # nature (margin alerts, weekly margin interest), a date-only query asks for
        # every key, and whole days can be missing in the middle. The old "latest
        # cached date >= date_to" shortcut returned such ranges as complete, and
        # starting the fetch at the latest cached date never filled a gap before it.
        try:
            api_data = await client.get_all_pages(endpoint, params)
        except (APIError, RateLimitError) as e:
            # Includes a rate limit that outlasted the client's retries, and a
            # plan that does not cover the endpoint
            if cached_data:
                # Nothing here is proven covered. The exception is a single date
                # for one key: the lookup is bounded to that day, so the cached
                # row is the whole answer. A date-only query asks for every key,
                # and one cached key does not prove the rest are there.
                partial = not (iso_date and key_value)
                logger.info(
                    "%s failed (%s), returning cached %s (%d rows, partial=%s)",
                    endpoint,
                    type(e).__name__,
                    table,
                    len(cached_data),
                    partial,
                )
                result = {"count": len(cached_data), "data": cached_data, "source": "cache"}
                if partial:
                    result["partial"] = True
                return result
            raise

        if api_data:
            cache.put_rows(
                table,
                api_data,
                key_columns=[key_column, date_field],
            )

        # Merge (dedup): API data takes priority
        seen_keys: set[str] = set()
        merged: list[dict[str, Any]] = []
        for row in api_data:
            key = f"{row.get(key_column, '')}_{row.get(date_field, '')}"
            if key not in seen_keys:
                seen_keys.add(key)
                merged.append(row)
        for row in cached_data:
            key = f"{row.get(key_column, '')}_{row.get(date_field, '')}"
            if key not in seen_keys:
                seen_keys.add(key)
                merged.append(row)

        merged.sort(key=lambda r: r.get(date_field, ""))

        source = "cache+api" if cached_data and api_data else ("cache" if cached_data else "api")
        result = {"count": len(merged), "data": merged, "source": source}
        if getattr(api_data, "truncated", False):
            # The page limit cut the API answer short: later rows are missing
            result["partial"] = True
        return result

    except TOOL_API_ERRORS as e:
        return format_api_error(e)


def _summarise(result: dict[str, Any]) -> dict[str, Any]:
    """Return a compact summary of a no-params result (omits data rows)."""
    data = result.get("data", [])
    latest = max((r.get("Date", "") for r in data), default=None) if data else None
    summary = {
        "count": result.get("count", len(data)),
        "latest_date": latest,
        "source": result.get("source"),
        "note": "Use detail=True or specify a filter parameter for full data.",
    }
    if result.get("partial"):
        summary["partial"] = True
    return summary


def _iso(d: str | None) -> str | None:
    """Normalize a validated YYYYMMDD date to the cache's YYYY-MM-DD form."""
    if d and len(d) == 8 and d.isdigit():
        return f"{d[:4]}-{d[4:6]}-{d[6:]}"
    return d


def _get_latest_tier1_snapshot(
    cache: CacheStore,
    table: str,
    date_col: str = "date",
) -> list[dict[str, Any]]:
    """Return the most recent available rows from a Tier 1 table (30-day lookback)."""
    cutoff = (date.today() - timedelta(days=30)).isoformat()
    cached_dates = cache.get_cached_dates(
        table, key_filter={}, date_column=date_col, date_from=cutoff
    )
    if not cached_dates:
        return []
    latest = max(cached_dates)
    return cache.get_rows(
        table, key_filter={}, date_column=date_col, date_from=latest, date_to=latest
    )


# ------------------------------------------------------------------
# Short sale report: bulk table markets_short_sale_report
# ------------------------------------------------------------------
#
# The J-Quants endpoint returns 403 on the current plan since 2026-03-12, so the
# table is filled from the JPX CSV by an external importer (the publisher's
# import_csv_to_cache.py). Its rows are the API's records, keyed by
# (code, disc_date, reporter_name, calc_date), and each disclosure date is
# imported whole.

_SHORT_SALE_ENDPOINT = "/markets/short-sale-report"

#: Most rows one table answer returns. The table holds about 550 reports per
#: disclosure date, so this is roughly a month of every stock's reports.
_SHORT_SALE_TABLE_MAX_ROWS = 10_000

#: Marks a table answer whose disclosure range reaches before the table's
#: full-history date (``CacheStore.get_short_sale_report_full_from``; with no
#: such date, every answer). Before it, rows came under the old
#: (code, disc_date, reporter_name) key, which kept only the latest CalcDate per
#: reporter, stock and disclosure date, so reports of earlier calculation dates
#: disclosed on the same day (bulk back-disclosures) are missing and the answer
#: is not the full API set. For the JPX CSV importer the date is the CSV's
#: first disclosure date (2022-01-04); earlier rows came from the J-Quants API
#: and cannot be restored.
_SHORT_SALE_COLLAPSED = "latest_calc_per_reporter"


def _short_sale_collapsed_note(full_from: str | None) -> str:
    """The note of a collapsed table answer."""
    if full_from:
        return (
            f"From the local cache. Before {full_from} it holds one report per "
            "reporter, stock and disclosure date (the latest calculation date); "
            "earlier calculation dates disclosed on the same day are not included."
        )
    return (
        "From the local cache, which is not marked complete: reports of earlier "
        "calculation dates disclosed on the same day may be missing."
    )


async def _get_short_sale_report(
    client: JQuantsClient,
    cache: CacheStore,
    *,
    code: str | None,
    disc_date: str | None,
    disc_date_from: str | None,
    disc_date_to: str | None,
    calc_date: str | None,
) -> dict[str, Any]:
    """Answer a short-sale-report query from the table, the response cache or the API.

    1. A bounded disclosure date range that the table covers (see
       ``_short_sale_table_covers``) is answered from the table alone.
    2. Otherwise the response cache, then the API, as before.
    3. When the API fails (plan restriction, rate limit, API error), the
       table's matching rows are returned with ``partial: True``. With no
       rows the API error is returned as before.

    Table answers are not written to the response cache.
    """
    params = {
        "code": code,
        "disc_date": disc_date,
        "disc_date_from": disc_date_from,
        "disc_date_to": disc_date_to,
        "calc_date": calc_date,
    }
    query = _short_sale_table_query(code, disc_date, disc_date_from, disc_date_to, calc_date)
    if _short_sale_table_covers(cache, query):
        span = cache.get_short_sale_report_disc_range()
        if span is not None:
            return _short_sale_table_answer(cache, query, span)

    cache_key = make_cache_key(_SHORT_SALE_ENDPOINT, params)
    cached = cache.get_response(cache_key)
    if cached is not None:
        return cached

    try:
        data = await client.get_all_pages(_SHORT_SALE_ENDPOINT, params)
    except RateLimitError as e:
        # A rate limit that outlasted the client's retries: serve the table,
        # otherwise let the error surface as before
        fallback = _short_sale_table_fallback(cache, query, e)
        if fallback is not None:
            return fallback
        raise
    except TOOL_API_ERRORS as e:
        # Only an upstream failure (plan restriction, API error) falls back;
        # key and access errors surface as before
        if isinstance(e, APIError):
            fallback = _short_sale_table_fallback(cache, query, e)
            if fallback is not None:
                return fallback
        return format_api_error(e)

    result = {"count": len(data), "data": data}
    if _short_sale_query_is_historical(params):
        ttl = TTL_24H  # bounded in the past: a new delivery cannot change it
    else:
        ttl = _publication_ttl(cache, _SHORT_SALE_ENDPOINT, data)
    cache.put_response(cache_key, result, ttl_seconds=ttl)
    return result


def _short_sale_table_query(
    code: str | None,
    disc_date: str | None,
    disc_date_from: str | None,
    disc_date_to: str | None,
    calc_date: str | None,
) -> dict[str, str | None]:
    """Turn the tool's filters into ``CacheStore.get_short_sale_report_rows`` arguments.

    The table stores 5-digit codes and ``YYYY-MM-DD`` dates. ``disc_date`` and
    the range are combined as AND. A position is disclosed on or after its
    calculation date, so ``calc_date`` also bounds the disclosure dates from
    below (which lets the lookup use the ``disc_date`` index).
    """
    lowers = [d for d in (_iso(disc_date), _iso(disc_date_from), _iso(calc_date)) if d]
    uppers = [d for d in (_iso(disc_date), _iso(disc_date_to)) if d]
    return {
        "code": code + "0" if code and len(code) == 4 else code,
        "disc_date_from": max(lowers) if lowers else None,
        "disc_date_to": min(uppers) if uppers else None,
        "calc_date": _iso(calc_date),
    }


def _short_sale_table_covers(cache: CacheStore, query: dict[str, str | None]) -> bool:
    """True when the table alone answers ``query`` completely.

    The importer writes each disclosure date whole, and JPX discloses reports
    on every business day, so a range is covered when the table holds rows on
    every business day in it (``CacheStore.expected_trading_days``: the plan's
    window bounds an open lower side, and the range ends at today). A day
    missing from the table, such as an import that skipped a file, leaves the
    range unproven.

    Not covered:

    - a range without an upper bound: disclosures newer than the last import
      may exist;
    - a range without a lower bound on a plan without a retention floor;
    - a ``calc_date`` before the table's full-history date
      (``CacheStore.get_short_sale_report_full_from``), or any ``calc_date``
      when no such date is recorded: such a position can be disclosed where
      the table kept only the latest calculation date per reporter, stock and
      disclosure date. (From that date every calculation date is a row;
      ``calc_date`` also bounds the disclosure range from below.)
    """
    if query["calc_date"]:
        full_from = cache.get_short_sale_report_full_from()
        if full_from is None or query["calc_date"] < full_from:
            return False
    lo, hi = query["disc_date_from"], query["disc_date_to"]
    if not hi:
        return False
    if lo and lo > hi:
        # disc_date outside disc_date_from..disc_date_to: there is no range to
        # prove, and the API decides what such a query means
        return False
    expected = cache.expected_trading_days(lo, hi)
    if expected is None:
        return False
    if cache.get_short_sale_report_disc_range() is None:
        return False  # no table, or an empty one
    if not expected:
        return True  # no business day in the range: nothing can be disclosed
    present = cache.get_short_sale_report_disc_dates(expected[0], expected[-1])
    return set(expected) <= present


def _short_sale_table_fallback(
    cache: CacheStore, query: dict[str, str | None], error: Exception
) -> dict[str, Any] | None:
    """Table rows for ``query`` after an API failure, or None to surface the error.

    None when the table is absent or empty, when the requested disclosure
    range lies outside the table's span (or is inverted: ``disc_date`` outside
    ``disc_date_from``..``disc_date_to``), so the API error surfaces as before.
    Otherwise the matching rows are returned, possibly none (a stock without
    reports in the span), flagged ``partial`` because nothing proves them
    complete. A query without filters gets the newest disclosure date's rows,
    like the response-cache entry the importer writes for it.
    """
    if not any(query.values()):
        # The newest date the plan may read: a delayed plan (Free) cannot see
        # the table's MAX, and picking it would return nothing. None also
        # covers an absent or empty table.
        latest = cache.get_short_sale_report_latest_disc_date()
        if latest is None:
            return None
        query = {**query, "disc_date_from": latest, "disc_date_to": latest}
        span = (latest, latest)
    else:
        span = cache.get_short_sale_report_disc_range()
        if span is None:
            return None
        lo, hi = query["disc_date_from"], query["disc_date_to"]
        if (lo and hi and lo > hi) or (lo and lo > span[1]) or (hi and hi < span[0]):
            return None
    result = _short_sale_table_answer(cache, query, span)
    logger.info(
        "%s failed (%s), returning cached markets_short_sale_report (%d rows)",
        _SHORT_SALE_ENDPOINT,
        type(error).__name__,
        result["count"],
    )
    result["partial"] = True
    return result


def _short_sale_table_answer(
    cache: CacheStore, query: dict[str, str | None], span: tuple[str, str]
) -> dict[str, Any]:
    """Read ``query`` from the table, bounded in size.

    Without a code, an open side of the disclosure range is clamped to the
    table's span, and every answer is capped at ``_SHORT_SALE_TABLE_MAX_ROWS``
    rows (the earliest in disclosure date order). A capped answer carries
    ``truncated: True`` and ``partial: True``; narrow the range or give a code
    to get the rest. An answer whose disclosure range starts before the
    table's full-history date (an open lower side counts as the table's first
    date; with no recorded date, every answer) carries ``collapsed`` and
    ``note``: there the table
    holds the latest calculation per reporter, stock and disclosure date, not
    every report the API lists.
    """
    if not query["code"]:
        query = {
            **query,
            "disc_date_from": query["disc_date_from"] or span[0],
            "disc_date_to": query["disc_date_to"] or span[1],
        }
    # The mark is read BEFORE the rows: an import that completes in between
    # then only makes the answer conservatively collapsed, never certifies
    # rows read before it finished.
    full_from = cache.get_short_sale_report_full_from()
    rows = cache.get_short_sale_report_rows(**query, limit=_SHORT_SALE_TABLE_MAX_ROWS + 1)
    result: dict[str, Any] = {"source": "cache"}
    if full_from is None or (query["disc_date_from"] or span[0]) < full_from:
        result.update(collapsed=_SHORT_SALE_COLLAPSED, note=_short_sale_collapsed_note(full_from))
    if len(rows) > _SHORT_SALE_TABLE_MAX_ROWS:
        rows = rows[:_SHORT_SALE_TABLE_MAX_ROWS]
        result.update(truncated=True, partial=True)
    return {"count": len(rows), "data": rows, **result}


def _short_sale_query_is_historical(params: dict[str, Any]) -> bool:
    """True when a short-sale-report query cannot include today's disclosures.

    Only a disclosure date (``disc_date``) or range end (``disc_date_to``)
    before today proves that. A past ``calc_date`` does not: positions are
    disclosed some business days after their calculation date.
    """
    today = datetime.now(JST).date().isoformat()
    for key in ("disc_date", "disc_date_to"):
        value = str(params.get(key) or "").replace("-", "")
        if len(value) == 8 and f"{value[:4]}-{value[4:6]}-{value[6:8]}" < today:
            return True
    return False


def _publication_ttl(cache: CacheStore, endpoint: str, rows: list[Any] | None) -> int:
    """TTL until ``endpoint``'s next publication, with today's business-day status from the cache."""
    today = datetime.now(JST).date().isoformat()
    return ttl_until_next_publication(
        endpoint,
        rows,
        business_day=cache.is_business_day(today),
        previous_business_day=cache.previous_business_day(today),
    )


async def _tier2_fallback(
    client: JQuantsClient,
    cache: CacheStore,
    endpoint: str,
    params: dict[str, Any],
    tier1_table: str | None = None,
    tier1_date_col: str = "date",
) -> dict[str, Any]:
    """Tier 2 fallback for calls without parameters.

    When ``tier1_table`` is given and the API call fails, the most recent
    Tier 1 snapshot is returned so callers get cached data even on plan
    restriction or network errors. A response is cached until the endpoint's
    next daily publication (``cache/publication.py``), not for a fixed 24h.
    """
    cache_key = make_cache_key(endpoint, params)
    cached = cache.get_response(cache_key)
    if cached is not None:
        return cached

    def snapshot(error: Exception) -> dict[str, Any] | None:
        if not tier1_table:
            return None
        rows = _get_latest_tier1_snapshot(cache, tier1_table, tier1_date_col)
        if not rows:
            return None
        logger.warning(
            "API call to %s failed (%s); returning Tier 1 snapshot (%d rows)",
            endpoint,
            type(error).__name__,
            len(rows),
        )
        # The newest cached date may hold only the keys that per-key lookups
        # stored, so the snapshot is not proven to be the full cross-section
        return {"count": len(rows), "data": rows, "source": "cache", "partial": True}

    try:
        data = await client.get_all_pages(endpoint, params)
        result = {"count": len(data), "data": data}
        if getattr(data, "truncated", False):
            # Cut short by the page limit: say so, and do not cache it
            result["partial"] = True
            return result
        cache.put_response(cache_key, result, ttl_seconds=_publication_ttl(cache, endpoint, data))
        return result
    except RateLimitError as e:
        # A rate limit that outlasted the client's retries: serve the snapshot,
        # otherwise let the error surface as before
        fallback = snapshot(e)
        if fallback is not None:
            return fallback
        raise
    except TOOL_API_ERRORS as e:
        fallback = snapshot(e)
        if fallback is not None:
            return fallback
        return format_api_error(e)


# ------------------------------------------------------------------
# Tier 1 cache: calendar (date only, Pattern C)
# ------------------------------------------------------------------


async def _get_calendar_with_cache(
    client: JQuantsClient,
    cache: CacheStore,
    hol_div: str | None,
    date_from: str | None,
    date_to: str | None,
) -> dict[str, Any]:
    """Retrieve market calendar with Tier 1 cache."""
    try:
        # markets_calendar is a plan-agnostic reference table (trading-day
        # schedule, not embargoed data) — see get_trading_date_today, which
        # bypasses plan restriction for the same table. plan="premium"
        # resolves to an unrestricted date window (_plan_date_bounds), so a
        # non-Premium plan still gets cache hits and the API-failure
        # fallback below instead of a spurious clamped-empty miss.
        # The cache stores YYYY-MM-DD; the tool also accepts YYYYMMDD
        iso_from, iso_to = _iso(date_from), _iso(date_to)
        cached_data = cache.get_rows(
            "markets_calendar",
            key_filter={},
            date_from=iso_from,
            date_to=iso_to,
            plan="premium",
        )

        # Check which dates are already cached
        cached_dates = cache.get_cached_dates(
            "markets_calendar",
            key_filter={},
            date_from=iso_from,
            date_to=iso_to,
            plan="premium",
        )

        params: dict[str, Any] = {}
        # hol_div is not sent: the API would return only the matching days, and
        # storing those could never make a range "every calendar day cached".
        # The filter is applied locally to whatever is returned.
        if date_from:
            params["from"] = date_from
        if date_to:
            params["to"] = date_to

        # The calendar has one row per calendar day, so a bounded range is complete
        # exactly when every day of it is cached. Checked on the unfiltered rows:
        # hol_div only narrows what is returned. Anything else asks the API for
        # the requested range.
        if _calendar_range_is_cached(iso_from, iso_to, cached_dates):
            logger.info("Calendar range fully cached (%d rows)", len(cached_data))
            filtered = _filter_hol_div(cached_data, hol_div)
            return {"count": len(filtered), "data": filtered, "source": "cache"}

        # The calendar endpoint has no pagination. Fall back to the cache on
        # API failure, mirroring _get_with_tier1_cache's fallback — without
        # this, a transient API error would return a hard error even when
        # the requested range is already sitting in the local cache.
        try:
            response = await client.get("/markets/calendar", params)
        except (APIError, RateLimitError) as e:
            # Includes a rate limit that outlasted the client's retries. Filter
            # first: rows that the hol_div filter drops cannot answer the call.
            filtered = _filter_hol_div(cached_data, hol_div)
            if filtered:
                # A covered range returned above, so this one is incomplete
                logger.info(
                    "/markets/calendar failed (%s), returning cached rows (%d, partial)",
                    type(e).__name__,
                    len(filtered),
                )
                return {
                    "count": len(filtered),
                    "data": filtered,
                    "source": "cache",
                    "partial": True,
                }
            raise
        api_data = response.get("data", [])

        if api_data:
            cache.put_rows(
                "markets_calendar",
                api_data,
                key_columns=["Date"],
            )

        # Merge (dedup)
        seen_keys: set[str] = set()
        merged: list[dict[str, Any]] = []
        for row in api_data:
            key = row.get("Date", "")
            if key not in seen_keys:
                seen_keys.add(key)
                merged.append(row)
        for row in cached_data:
            key = row.get("Date", "")
            if key not in seen_keys:
                seen_keys.add(key)
                merged.append(row)

        merged.sort(key=lambda r: r.get("Date", ""))

        # Apply the hol_div filter
        filtered = _filter_hol_div(merged, hol_div)

        source = "cache+api" if cached_data and api_data else ("cache" if cached_data else "api")
        return {"count": len(filtered), "data": filtered, "source": source}

    except TOOL_API_ERRORS as e:
        return format_api_error(e)


# Margin interest became daily with the 2026-09-25 application date; before that it
# was weekly, so a per-code series has no row on most trading days.
_MARGIN_INTEREST_DAILY_SINCE = "2026-09-25"


def _has_a_row_every_trading_day(table: str, iso_from: str | None) -> bool:
    """Whether one key's series in ``table`` has a row on every trading day from ``iso_from``.

    True for sector short-sale ratios and the trade breakdown, and for margin
    interest when the range starts in its daily era. Margin alerts list an issue
    only while it is designated, so its per-code series is sparse by nature.
    """
    if table in ("markets_short_ratio", "markets_breakdown"):
        return True
    if table == "markets_margin_interest":
        return bool(iso_from) and iso_from >= _MARGIN_INTEREST_DAILY_SINCE
    return False


def _calendar_range_is_cached(
    iso_from: str | None, iso_to: str | None, cached_dates: set[str]
) -> bool:
    """Whether every calendar day of [iso_from, iso_to] is among ``cached_dates``.

    False for an open-ended or unparsable range: without both bounds there is no
    fixed set of days to check.
    """
    if not iso_from or not iso_to:
        return False
    try:
        start, end = date.fromisoformat(iso_from), date.fromisoformat(iso_to)
    except ValueError:
        return False
    if start > end:
        return False
    days = {str(d)[:10] for d in cached_dates}
    day = start
    while day <= end:
        if day.isoformat() not in days:
            return False
        day += timedelta(days=1)
    return True


def _filter_hol_div(data: list[dict[str, Any]], hol_div: str | None) -> list[dict[str, Any]]:
    """Filter by hol_div (post-filter since cache stores all records)."""
    if hol_div is None:
        return data
    return [r for r in data if str(r.get("HolDiv", "")) == hol_div]
