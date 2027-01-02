"""EDINET-derived shareholder tools for jquants-mcp.

Three J-Quants endpoints built from EDINET filings (Standard plan and above):
major shareholders, cross-shareholdings, and large-volume holding reports.
They share one query shape: ``code`` or ``edinet_code`` (not both) and/or a
submission ``date``.
"""

from __future__ import annotations

import logging
import re
from datetime import datetime
from typing import Any

from mcp.server.mcpserver import MCPServer

from ..cache.publication import JST
from ..cache.store import _PLAN_LEVEL, CacheStore, TTL_6H, TTL_24H, make_cache_key
from ..client import JQuantsClient
from ..exceptions import (
    TOOL_API_ERRORS,
    format_api_error,
)
from ..tool_annotations import READ_ONLY_API
from ..validators import make_validation_error_response, validate_code, validate_date

logger = logging.getLogger(__name__)

_EDINET_CODE_RE = re.compile(r"^E\d{5}$")

# A date-wide answer holds every filing of the day with its nested detail
# (0.5-1 MB measured). Without an issuer filter the nested fields are dropped.
_MAX_LIMIT = 100

# The endpoints need the Standard plan. The response cache is shared by every
# user, so an entry must not answer a caller whose plan is below it.
_MIN_PLAN = "standard"

# Long enough to page through today's listing, short enough to see new filings
_TODAY_TTL_SECONDS = 600


def _validate(code: str, edinet_code: str, date: str, limit: int, offset: int) -> list[str]:
    """Return the validation errors of the shared EDINET query shape."""
    errors: list[str] = []
    if code and edinet_code:
        errors.append("code and edinet_code cannot be combined; give one of them")
    if not (code or edinet_code or date):
        errors.append("give at least one of code, edinet_code, date")
    if code:
        err = validate_code(code)
        if err:
            errors.append(err)
    if edinet_code and not _EDINET_CODE_RE.match(edinet_code):
        errors.append(f"edinet_code must look like E02144 (got {edinet_code!r})")
    if date:
        err = validate_date(date)
        if err:
            errors.append(err)
    if not 1 <= limit <= _MAX_LIMIT:
        errors.append(f"limit must be between 1 and {_MAX_LIMIT} (got {limit})")
    if offset < 0:
        errors.append(f"offset must be 0 or more (got {offset})")
    return errors


def _newest_first(rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
    return sorted(
        rows,
        key=lambda r: (str(r.get("SubDate") or ""), str(r.get("SubTime") or "")),
        reverse=True,
    )


def _holder_names(row: dict[str, Any]) -> list[str]:
    holders = row.get("Hldrs")
    if not isinstance(holders, list):
        return []
    return [str(h.get("HldrName")) for h in holders if isinstance(h, dict) and h.get("HldrName")]


def _shape(
    rows: list[dict[str, Any]],
    *,
    with_detail: bool,
    limit: int,
    offset: int,
    partial: bool,
    nested: tuple[str, ...],
    summarise: Any = None,
) -> dict[str, Any]:
    """Order newest first, take ``limit`` from ``offset``, drop nested detail if asked."""
    ordered = _newest_first(rows)
    out = ordered[offset : offset + limit]
    if not with_detail:
        slim = []
        for row in out:
            kept = {k: v for k, v in row.items() if k not in nested}
            if summarise is not None:
                kept.update(summarise(row))
            slim.append(kept)
        out = slim
    result: dict[str, Any] = {"count": len(out), "total": len(ordered), "data": out}
    if offset + len(out) < len(ordered):
        result["truncated"] = True
        result["next_offset"] = offset + len(out)
    if partial:
        result["partial"] = True
    if not with_detail:
        result["detail_omitted"] = True
        result["note"] = "Nested detail omitted; query by code or edinet_code for it."
    return result


def register(
    mcp: MCPServer,
    get_client: callable,
    get_cache: callable,
) -> None:
    """Register EDINET tools on the MCP server."""

    async def _fetch(
        path: str, code: str, edinet_code: str, date: str
    ) -> tuple[list[dict[str, Any]], bool]:
        """Return (rows, partial). ``partial`` means the page limit cut the fetch."""
        client: JQuantsClient = await get_client()
        cache: CacheStore = get_cache()
        params: dict[str, str] = {}
        if code:
            params["code"] = code
        if edinet_code:
            params["edinet_code"] = edinet_code
        compact_date = date.replace("-", "")
        if compact_date:
            params["date"] = compact_date
        cache_key = make_cache_key(path, params)
        # Below the minimum plan the API decides (it refuses), never the cache
        covered = _PLAN_LEVEL.get(cache._effective_plan(), 0) >= _PLAN_LEVEL[_MIN_PLAN]
        if covered:
            cached = cache.get_response(cache_key)
            if cached is not None:
                return cached["data"], False
        rows = await client.get_all_pages(path, params)
        partial = bool(getattr(rows, "truncated", False))
        data = list(rows)
        # Filings arrive during the day, so today's listing is kept only long
        # enough for one caller to page through it without the rows shifting.
        # An empty or cut answer is not kept at all. An issuer's list can grow
        # any day, so it is kept for a shorter time than a closed day's.
        if data and not partial:
            today = datetime.now(JST).strftime("%Y%m%d")
            if compact_date and compact_date >= today:
                ttl = _TODAY_TTL_SECONDS
            else:
                ttl = TTL_24H if compact_date else TTL_6H
            cache.put_response(cache_key, {"count": len(data), "data": data}, ttl_seconds=ttl)
        return data, partial

    @mcp.tool(annotations=READ_ONLY_API)
    async def get_edinet_major_shareholders(
        code: str = "",
        edinet_code: str = "",
        date: str = "",
        limit: int = 5,
        offset: int = 0,
    ) -> dict[str, Any]:
        """Major shareholders (大株主の状況) from annual/semi-annual reports. Standard+.

        Use for 大株主, 筆頭株主, 株主構成, 持株比率, top-10 shareholders of a company.
        Each filing lists holders in Hldrs (Rank, HldrName, ShsHeld, ShsRatio).
        For 5%-rule filings (大量保有報告書) use get_edinet_large_volume_shareholders.

        [Supported plans] Standard / Premium

        Args:
            code: Stock code (e.g. 7203, 72030, 130A). Not with edinet_code.
            edinet_code: EDINET code of the filer (e.g. E02144). Not with code.
            date: Submission date (YYYYMMDD or YYYY-MM-DD). Alone it lists the
                day's filings without the Hldrs detail; page with limit/offset.
            limit: Newest filings to return (1-100, default 5).
            offset: Filings to skip, newest first (default 0); use next_offset.

        Returns:
            count, total (filings matched), data. truncated=true: more than limit
            matched, continue from next_offset. partial=true: the API page limit cut
            the fetch, total is a lower bound. detail_omitted=true: date-only
            listing without nested detail.
        """
        errors = _validate(code, edinet_code, date, limit, offset)
        if errors:
            return make_validation_error_response(errors)
        try:
            rows, partial = await _fetch("/edinet/major-shareholders", code, edinet_code, date)
        except TOOL_API_ERRORS as e:
            return format_api_error(e)
        return _shape(
            rows,
            with_detail=bool(code or edinet_code),
            limit=limit,
            offset=offset,
            partial=partial,
            nested=("Hldrs",),
            summarise=lambda r: {"TopHldrNames": _holder_names(r)[:3]},
        )

    @mcp.tool(annotations=READ_ONLY_API)
    async def get_edinet_cross_shareholdings(
        code: str = "",
        edinet_code: str = "",
        date: str = "",
        limit: int = 5,
        offset: int = 0,
    ) -> dict[str, Any]:
        """Cross-shareholdings (政策保有株式) from annual reports. Standard+.

        Use for 政策保有株式, 持ち合い株, 保有目的が純投資以外の株式, which listed
        stocks a company holds and their book value. Report holds the filer's
        totals (ListedIss, ListedBookVal, ...) and Spec, the per-issue list
        (IsrName, IsrCode, CurShs, CurBookVal).

        [Supported plans] Standard / Premium

        Args:
            code: Stock code of the holder (e.g. 7203, 72030, 130A). Not with edinet_code.
            edinet_code: EDINET code of the holder (e.g. E02144). Not with code.
            date: Submission date (YYYYMMDD or YYYY-MM-DD). Alone it lists the
                day's filings without the Report detail.
            limit: Newest filings to return (1-100, default 5; one filing can
                list hundreds of issues).
            offset: Filings to skip, newest first (default 0); use next_offset.

        Returns:
            count, total (filings matched), data. truncated=true: more than limit
            matched, continue from next_offset. partial=true: the API page limit cut
            the fetch, total is a lower bound. detail_omitted=true: date-only
            listing without nested detail.
        """
        errors = _validate(code, edinet_code, date, limit, offset)
        if errors:
            return make_validation_error_response(errors)
        try:
            rows, partial = await _fetch("/edinet/cross-shareholdings", code, edinet_code, date)
        except TOOL_API_ERRORS as e:
            return format_api_error(e)
        return _shape(
            rows,
            with_detail=bool(code or edinet_code),
            limit=limit,
            offset=offset,
            partial=partial,
            nested=("Report", "Largest", "SecondLargest"),
        )

    @mcp.tool(annotations=READ_ONLY_API)
    async def get_edinet_large_volume_shareholders(
        code: str = "",
        edinet_code: str = "",
        date: str = "",
        limit: int = 10,
        offset: int = 0,
    ) -> dict[str, Any]:
        """Large-volume holding reports (大量保有報告書・変更報告書, 5% rule). Standard+.

        Use for 大量保有報告書, 変更報告書, 5%ルール, who crossed 5% or changed a
        stake in a stock, activist/fund positions. Top level has TotalShsRatio,
        TotalShsRatioLast, ChgRsn; Hldrs has each holder (HldrName, HldgPurp).
        code/edinet_code identify the ISSUER of the shares, not the holder.
        For top-10 holders from annual reports use get_edinet_major_shareholders.

        [Supported plans] Standard / Premium

        Args:
            code: Stock code of the issuer (e.g. 7203, 72030, 130A). Not with edinet_code.
            edinet_code: EDINET code of the issuer (e.g. E02144). Not with code.
            date: Submission date (YYYYMMDD or YYYY-MM-DD). Alone it lists the
                day's filings with holder names but without the Hldrs detail.
            limit: Newest filings to return (1-100, default 10).
            offset: Filings to skip, newest first (default 0); use next_offset.

        Returns:
            count, total (filings matched), data. truncated=true: more than limit
            matched, continue from next_offset. partial=true: the API page limit cut
            the fetch, total is a lower bound. detail_omitted=true: date-only
            listing without nested detail.
        """
        errors = _validate(code, edinet_code, date, limit, offset)
        if errors:
            return make_validation_error_response(errors)
        try:
            rows, partial = await _fetch(
                "/edinet/large-volume-shareholders", code, edinet_code, date
            )
        except TOOL_API_ERRORS as e:
            return format_api_error(e)
        return _shape(
            rows,
            with_detail=bool(code or edinet_code),
            limit=limit,
            offset=offset,
            partial=partial,
            nested=("Hldrs",),
            summarise=lambda r: {"HldrNames": _holder_names(r)},
        )
