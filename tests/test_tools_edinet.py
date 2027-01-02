"""Tests for the EDINET shareholder tools."""

from __future__ import annotations

from unittest.mock import AsyncMock, patch

import pytest

import jquants_mcp.server as server_module
from jquants_mcp.cache.store import CacheStore
from jquants_mcp.client import JQuantsClient, PagedRows
from jquants_mcp.config import Settings
from jquants_mcp.exceptions import APIError

TOOLS = {
    "get_edinet_major_shareholders": "/edinet/major-shareholders",
    "get_edinet_cross_shareholdings": "/edinet/cross-shareholdings",
    "get_edinet_large_volume_shareholders": "/edinet/large-volume-shareholders",
}


@pytest.fixture()
def mock_env(tmp_path):
    settings = Settings(
        jquants_api_key="test-key",
        jquants_plan="standard",
        jquants_cache_dir=str(tmp_path),
        max_retries=1,
        retry_base_delay=0.01,
    )
    client = JQuantsClient(settings)
    cache = CacheStore(tmp_path / "test.db", default_plan=settings.jquants_plan)

    with (
        patch.object(server_module, "_settings", settings),
        patch.object(server_module, "_client", client),
        patch.object(server_module, "_cache", cache),
    ):
        yield {"settings": settings, "client": client, "cache": cache}

    cache.close()


async def _call(tool_name: str, **kwargs) -> dict:
    _, structured = await server_module.mcp.call_tool(tool_name, kwargs)
    return structured


def _filing(doc_id: str, sub_date: str, **extra) -> dict:
    return {
        "DocId": doc_id,
        "Code": "72030",
        "SubDate": sub_date,
        "SubTime": "15:00:00",
        "Hldrs": [
            {"Rank": 1, "HldrName": "Holder A", "ShsRatio": 0.13},
            {"Rank": 2, "HldrName": "Holder B", "ShsRatio": 0.06},
        ],
        **extra,
    }


class TestQueryShape:
    @pytest.mark.parametrize("tool", TOOLS)
    async def test_needs_a_filter(self, mock_env, tool):
        result = await _call(tool)
        assert result["error"] is True

    @pytest.mark.parametrize("tool", TOOLS)
    async def test_code_and_edinet_code_cannot_be_combined(self, mock_env, tool):
        result = await _call(tool, code="7203", edinet_code="E02144")
        assert result["error"] is True

    @pytest.mark.parametrize("bad", ["E2144", "e02144", "02144", "E021445"])
    async def test_rejects_a_malformed_edinet_code(self, mock_env, bad):
        result = await _call("get_edinet_major_shareholders", edinet_code=bad)
        assert result["error"] is True

    @pytest.mark.parametrize("limit", [0, 101])
    async def test_rejects_a_limit_out_of_range(self, mock_env, limit):
        result = await _call("get_edinet_major_shareholders", code="7203", limit=limit)
        assert result["error"] is True

    async def test_rejects_a_negative_offset(self, mock_env):
        result = await _call("get_edinet_major_shareholders", code="7203", offset=-1)
        assert result["error"] is True

    @pytest.mark.parametrize(("tool", "path"), TOOLS.items())
    async def test_sends_the_endpoint_and_a_compact_date(self, mock_env, tool, path):
        mock_fn = AsyncMock(return_value=[])
        with patch.object(mock_env["client"], "get_all_pages", mock_fn):
            result = await _call(tool, edinet_code="E02144", date="2026-06-26")
        assert result["count"] == 0
        mock_fn.assert_awaited_once_with(path, {"edinet_code": "E02144", "date": "20260626"})


class TestAnswerShape:
    async def test_an_issuer_query_keeps_the_detail_newest_first(self, mock_env):
        rows = [_filing("OLD", "2024-06-20"), _filing("NEW", "2026-06-24")]
        with patch.object(
            mock_env["client"], "get_all_pages", new_callable=AsyncMock, return_value=rows
        ):
            result = await _call("get_edinet_major_shareholders", code="7203")
        assert [r["DocId"] for r in result["data"]] == ["NEW", "OLD"]
        assert result["data"][0]["Hldrs"][0]["HldrName"] == "Holder A"
        assert result["total"] == 2
        assert "truncated" not in result
        assert "detail_omitted" not in result

    async def test_limit_cuts_the_oldest_filings(self, mock_env):
        rows = [_filing(f"D{n}", f"2026-06-{n:02d}") for n in range(1, 6)]
        with patch.object(
            mock_env["client"], "get_all_pages", new_callable=AsyncMock, return_value=rows
        ):
            result = await _call("get_edinet_large_volume_shareholders", code="7203", limit=2)
        assert [r["DocId"] for r in result["data"]] == ["D5", "D4"]
        assert result["count"] == 2
        assert result["total"] == 5
        assert result["truncated"] is True

    async def test_offset_pages_through_a_long_listing(self, mock_env):
        rows = [_filing(f"D{n}", f"2026-06-{n:02d}") for n in range(1, 6)]
        with patch.object(
            mock_env["client"], "get_all_pages", new_callable=AsyncMock, return_value=rows
        ):
            first = await _call("get_edinet_major_shareholders", date="20260626", limit=2)
            rest = await _call(
                "get_edinet_major_shareholders",
                date="20260626",
                limit=100,
                offset=first["next_offset"],
            )
        assert [r["DocId"] for r in first["data"]] == ["D5", "D4"]
        assert [r["DocId"] for r in rest["data"]] == ["D3", "D2", "D1"]
        assert "truncated" not in rest
        assert "next_offset" not in rest

    async def test_a_date_only_query_drops_the_nested_detail(self, mock_env):
        rows = [_filing("D1", "2026-06-26", TotalShsRatio=0.051)]
        with patch.object(
            mock_env["client"], "get_all_pages", new_callable=AsyncMock, return_value=rows
        ):
            large = await _call("get_edinet_large_volume_shareholders", date="20260626")
            major = await _call("get_edinet_major_shareholders", date="20260626")
        assert large["detail_omitted"] is True
        assert "Hldrs" not in large["data"][0]
        assert large["data"][0]["HldrNames"] == ["Holder A", "Holder B"]
        assert large["data"][0]["TotalShsRatio"] == 0.051
        assert major["data"][0]["TopHldrNames"] == ["Holder A", "Holder B"]

    async def test_a_date_only_cross_shareholdings_query_drops_the_report(self, mock_env):
        rows = [
            {
                "DocId": "D1",
                "Code": "72030",
                "SubDate": "2026-06-26",
                "Report": {"ListedIss": 34, "Spec": [{"IsrName": "X"}]},
                "Largest": None,
                "SecondLargest": None,
            }
        ]
        with patch.object(
            mock_env["client"], "get_all_pages", new_callable=AsyncMock, return_value=rows
        ):
            by_date = await _call("get_edinet_cross_shareholdings", date="20260626")
            by_code = await _call("get_edinet_cross_shareholdings", code="7203")
        assert set(by_date["data"][0]) == {"DocId", "Code", "SubDate"}
        assert by_code["data"][0]["Report"]["Spec"][0]["IsrName"] == "X"


class TestCacheAndErrors:
    async def test_uses_cache_on_second_call(self, mock_env):
        mock_fn = AsyncMock(return_value=[_filing("D1", "2026-06-26")])
        with patch.object(mock_env["client"], "get_all_pages", mock_fn):
            await _call("get_edinet_major_shareholders", code="7203")
            result = await _call("get_edinet_major_shareholders", code="7203", limit=1)
        assert result["count"] == 1
        assert mock_fn.call_count == 1

    @pytest.mark.parametrize("tool", TOOLS)
    async def test_api_error_returns_error_dict(self, mock_env, tool):
        with patch.object(
            mock_env["client"],
            "get_all_pages",
            new_callable=AsyncMock,
            side_effect=APIError("plan restriction", status_code=403),
        ):
            result = await _call(tool, code="7203")
        assert result["error"] is True

    async def test_a_page_limited_answer_is_marked_and_not_cached(self, mock_env):
        rows = PagedRows([_filing("D1", "2026-06-26")])
        rows.truncated = True
        mock_fn = AsyncMock(return_value=rows)
        with patch.object(mock_env["client"], "get_all_pages", mock_fn):
            first = await _call("get_edinet_major_shareholders", code="7203")
            await _call("get_edinet_major_shareholders", code="7203")
        assert first["partial"] is True
        assert mock_fn.call_count == 2

    async def test_an_empty_answer_is_not_cached(self, mock_env):
        mock_fn = AsyncMock(return_value=[])
        with patch.object(mock_env["client"], "get_all_pages", mock_fn):
            await _call("get_edinet_large_volume_shareholders", code="7203")
            await _call("get_edinet_large_volume_shareholders", code="7203")
        assert mock_fn.call_count == 2

    async def test_todays_listing_is_kept_only_briefly(self, mock_env):
        from datetime import datetime

        from jquants_mcp.cache.publication import JST
        from jquants_mcp.cache.store import TTL_24H
        from jquants_mcp.tools.edinet import _TODAY_TTL_SECONDS

        today = datetime.now(JST).strftime("%Y%m%d")
        mock_fn = AsyncMock(return_value=[_filing("D1", today), _filing("D2", today)])
        with (
            patch.object(mock_env["client"], "get_all_pages", mock_fn),
            patch.object(
                mock_env["cache"], "put_response", wraps=mock_env["cache"].put_response
            ) as put,
        ):
            first = await _call("get_edinet_large_volume_shareholders", date=today, limit=1)
            await _call(
                "get_edinet_large_volume_shareholders",
                date=today,
                limit=1,
                offset=first["next_offset"],
            )
            await _call("get_edinet_large_volume_shareholders", date="20260626")
        # Paging through today's listing reuses one fetch
        assert mock_fn.call_count == 2
        assert [c.kwargs["ttl_seconds"] for c in put.call_args_list] == [
            _TODAY_TTL_SECONDS,
            TTL_24H,
        ]

    async def test_an_issuer_list_is_kept_for_a_shorter_time_than_a_closed_day(self, mock_env):
        from jquants_mcp.cache.store import TTL_6H, TTL_24H

        mock_fn = AsyncMock(return_value=[_filing("D1", "2026-06-26")])
        with (
            patch.object(mock_env["client"], "get_all_pages", mock_fn),
            patch.object(mock_env["cache"], "put_response") as put,
        ):
            await _call("get_edinet_major_shareholders", code="7203")
            await _call("get_edinet_major_shareholders", date="20260626")
        assert [c.kwargs["ttl_seconds"] for c in put.call_args_list] == [TTL_6H, TTL_24H]

    @pytest.mark.parametrize("plan", ["free", "light"])
    async def test_a_plan_below_standard_is_not_answered_from_the_cache(self, mock_env, plan):
        mock_fn = AsyncMock(return_value=[_filing("D1", "2026-06-26")])
        with patch.object(mock_env["client"], "get_all_pages", mock_fn):
            await _call("get_edinet_major_shareholders", code="7203")  # cached as standard
        refused = AsyncMock(side_effect=APIError("plan restriction", status_code=403))
        with (
            patch.object(mock_env["client"], "get_all_pages", refused),
            patch.object(mock_env["cache"], "_effective_plan", return_value=plan),
        ):
            result = await _call("get_edinet_major_shareholders", code="7203")
        assert result["error"] is True
        assert refused.await_count == 1
