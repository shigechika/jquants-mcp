"""Run daily_fetch.py's calls against the real jquants-api-client.

Every other test mocks ``jquantsapi``, so a client release that rejects one of
our calls or changes a return shape stays green there. Here only the network is
stubbed. Opt-in (``JQUANTS_CLIENT_CONTRACT=1``, set by CI's client-contract job)
because the real module must not leak into tests that expect the mock.
"""

from __future__ import annotations

import json
import os
import sqlite3
import sys
from datetime import date
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

import pytest

if not os.environ.get("JQUANTS_CLIENT_CONTRACT"):
    pytest.skip("set JQUANTS_CLIENT_CONTRACT=1 to run", allow_module_level=True)

import jquantsapi
import requests

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "scripts"))

import daily_fetch  # noqa: E402

PATHS = {
    "topix": "/indices/bars/daily/topix",
    "fins_summary": "/fins/summary",
    "earnings_cal": "/fins/earnings-date",
    "investor_types": "/equities/investor-types",
    "short_ratio": "/markets/short-ratio",
    "margin_interest": "/markets/margin-interest",
    "margin_alert": "/markets/margin-alert",
    "short_sale_report": "/markets/short-sale-report",
    "breakdown": "/markets/breakdown",
    "calendar": "/markets/calendar",
    "valuation": "/equities/valuation",
}


@pytest.fixture
def api(monkeypatch):
    """Answer every request with ``api.rows(query)``; record what was asked."""

    class Api:
        asked: list[tuple[str, dict[str, str]]] = []
        rows = staticmethod(lambda query: [])

    api = Api()
    api.asked = []

    def send(self, request, **kwargs):
        url = urlsplit(request.url)
        query = {k: v[0] for k, v in parse_qs(url.query).items()}
        api.asked.append((url.path, query))
        response = requests.Response()
        response.status_code = 200
        response.url = request.url
        response.request = request
        response._content = json.dumps({"data": api.rows(query)}).encode()
        return response

    monkeypatch.setattr(requests.Session, "send", send)
    monkeypatch.setattr(daily_fetch.time, "sleep", lambda seconds: None)
    monkeypatch.setattr(daily_fetch, "_jst_today", lambda: date(2026, 12, 30))
    return api


@pytest.fixture
def conn():
    conn = sqlite3.connect(":memory:")
    daily_fetch._ensure_tables(conn)
    yield conn
    conn.close()


@pytest.fixture
def cli():
    return jquantsapi.ClientV2(api_key="dummy")


def test_every_endpoint_is_covered():
    assert set(PATHS) == set(daily_fetch.FETCH_REGISTRY)


@pytest.mark.parametrize("endpoint", sorted(PATHS))
def test_daily_fetch_call_is_accepted(endpoint, api, conn, cli, capsys):
    daily_fetch.FETCH_REGISTRY[endpoint][1](cli, conn, "premium")
    # Most fetchers print a failed call and return 0 instead of raising
    assert "error" not in capsys.readouterr().out.lower()
    assert any(path.endswith(PATHS[endpoint]) for path, _ in api.asked)


@pytest.mark.parametrize(
    "endpoint",
    sorted({*daily_fetch.BACKFILL_REGISTRY, *daily_fetch.DAILY_BACKFILL_ENDPOINTS}),
)
def test_backfill_call_is_accepted(endpoint, api, conn, cli, capsys):
    assert daily_fetch._run_backfill(cli, conn, [endpoint], 5, "premium") == []
    assert "error" not in capsys.readouterr().out.lower()
    assert any(path.endswith(PATHS[endpoint]) for path, _ in api.asked)


def test_margin_interest_rows_keep_plain_dates(api, conn, cli):
    def rows(query):
        day = query["date"].replace("-", "")
        if day not in ("20261228", "20261229"):
            return []
        row = {"Date": f"2026-12-{day[-2:]}", "Code": "13010", "ShrtVol": 1200, "LongVol": 122600}
        return [{**row, "PubDate": "2026-12-30" if day == "20261229" else None}]

    api.rows = rows
    assert daily_fetch.fetch_margin_interest(cli, conn, "standard") == 2
    stored = [
        json.loads(data)
        for (data,) in conn.execute("SELECT data FROM markets_margin_interest ORDER BY date")
    ]
    assert [(r["Date"], r["PubDate"]) for r in stored] == [
        ("2026-12-28", None),
        ("2026-12-29", "2026-12-30"),
    ]
    assert (stored[1]["ShrtVol"], stored[1]["LongVol"]) == (1200, 122600)
