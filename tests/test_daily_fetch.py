"""Tests for scripts/daily_fetch.py.

daily_fetch.py does not depend on pandas at runtime; tests use a
lightweight DataFrame-compatible mock to simulate API responses.
"""

from __future__ import annotations

import json
import sqlite3
from datetime import datetime, timedelta
from pathlib import Path
from unittest.mock import MagicMock

import pytest
import sys

# daily_fetch.py は jquantsapi に依存するが、jquants-mcp の .venv には入っていない。
# テスト用に mock モジュールを差し込む。
_jquantsapi_mock = MagicMock()
sys.modules.setdefault("jquantsapi", _jquantsapi_mock)

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "scripts"))

import daily_fetch  # noqa: E402  — module object needed for monkeypatch.setattr
from daily_fetch import (  # noqa: E402
    ENDPOINT_MIN_PLAN,
    FETCH_REGISTRY,
    TTL_6H,
    TTL_24H,
    TTL_90D,
    _available_endpoints,
    _detect_plan_from_api,
    _earnings_api_call,
    _ensure_tables,
    _fetch_earnings_calendar_sweep,
    _fetch_markets_tier1,
    _load_plan,
    _map_earnings_record,
    _sanitize_row,
    _store_response_cache,
    _store_tier1,
    fetch_earnings_calendar,
    fetch_fins_summary,
    fetch_investor_types,
    fetch_short_ratio,
    fetch_short_sale_report,
    fetch_topix,
    main,
    migrate_drop_plan,
)


# ============================================================
# Lightweight HTTP error stub — avoids importing ``requests``
# ============================================================


def _raise(exc: Exception):
    """Raise ``exc``; lets a lambda side_effect fail for some arguments."""
    raise exc


class _FakeHTTPError(Exception):
    """Minimal stand-in for requests.exceptions.HTTPError.

    ``_detect_plan_from_api`` uses duck-typing on ``exc.response.status_code``
    so any exception with that attribute works.
    """

    def __init__(self, status_code: int) -> None:
        self.response = MagicMock(status_code=status_code)


class RetryError(Exception):
    """Stand-in for requests.exceptions.RetryError.

    Named ``RetryError`` (not ``_FakeRetryError``) because ``_earnings_api_call``
    duck-types on the class name, mirroring what requests actually raises when
    urllib3's own ``Retry(status_forcelist=[429,...])`` is exhausted: unlike
    ``HTTPError``, ``RetryError.response`` is ``None`` (verified empirically
    against the real requests/urllib3 stack — no HTTP response object survives
    to attach), so callers can't recover a status code from it.
    """

    def __init__(self) -> None:
        self.response = None


# ============================================================
# DataFrame 互換の軽量 mock
# ============================================================


class FakeRow:
    """DataFrame の行を模倣する dict ラッパー。"""

    def __init__(self, data: dict):
        self._data = data

    def to_dict(self) -> dict:
        return dict(self._data)

    def get(self, key, default=None):
        return self._data.get(key, default)

    def __getitem__(self, key):
        return self._data[key]


class FakeDataFrame:
    """pandas.DataFrame の最小互換 mock。iterrows() と len() をサポート。"""

    def __init__(self, rows: list[dict] | None = None):
        self._rows = rows or []

    def __len__(self):
        return len(self._rows)

    def iterrows(self):
        for i, row in enumerate(self._rows):
            yield i, FakeRow(row)


# ============================================================
# Fixtures
# ============================================================


@pytest.fixture()
def db_conn(tmp_path: Path):
    """テスト用 SQLite 接続を提供する。"""
    db_path = tmp_path / "test_cache.db"
    conn = sqlite3.connect(str(db_path))
    conn.execute("PRAGMA journal_mode=WAL")
    _ensure_tables(conn)
    yield conn
    conn.close()


def _mock_cli(**method_returns) -> MagicMock:
    """jquantsapi.ClientV2 の mock を生成する。"""
    cli = MagicMock()
    for method_name, return_value in method_returns.items():
        getattr(cli, method_name).return_value = return_value
    return cli


# ============================================================
# プラン判定
# ============================================================


class TestAvailableEndpoints:
    """_available_endpoints のテスト。"""

    def test_free_plan(self):
        eps = _available_endpoints("free")
        assert "fins_summary" in eps
        assert "earnings_cal" in eps
        assert "topix" not in eps
        assert "short_ratio" not in eps

    def test_light_plan(self):
        eps = _available_endpoints("light")
        assert "fins_summary" in eps
        assert "earnings_cal" in eps
        assert "topix" in eps
        assert "investor_types" in eps
        assert "short_ratio" not in eps
        assert "breakdown" not in eps

    def test_standard_plan(self):
        eps = _available_endpoints("standard")
        assert "short_ratio" in eps
        assert "margin_interest" in eps
        assert "margin_alert" in eps
        assert "short_sale_report" in eps
        assert "breakdown" not in eps

    def test_premium_plan(self):
        eps = _available_endpoints("premium")
        assert "breakdown" in eps
        # 全エンドポイントが含まれる
        assert set(eps) == set(ENDPOINT_MIN_PLAN.keys())

    def test_unknown_plan_defaults_to_free(self):
        eps = _available_endpoints("unknown")
        assert eps == _available_endpoints("free")

    def test_registry_covers_all_endpoints(self):
        """FETCH_REGISTRY が ENDPOINT_MIN_PLAN の全エンドポイントをカバーしていること。"""
        assert set(FETCH_REGISTRY.keys()) == set(ENDPOINT_MIN_PLAN.keys())


# ============================================================
# Plan auto-detection
# ============================================================


class TestLoadPlan:
    """Tests for _load_plan."""

    def test_returns_none_when_not_configured(self, monkeypatch, tmp_path):
        monkeypatch.delenv("JQUANTS_PLAN", raising=False)
        # Patch Path.home() directly — setenv("HOME") is ignored on Windows
        # where Path.home() reads USERPROFILE instead.
        monkeypatch.setattr(Path, "home", staticmethod(lambda: tmp_path))
        assert _load_plan() is None

    def test_env_var_takes_priority(self, monkeypatch, tmp_path):
        monkeypatch.setenv("JQUANTS_PLAN", "Premium")
        monkeypatch.setattr(Path, "home", staticmethod(lambda: tmp_path))
        assert _load_plan() == "premium"

    def test_config_ini_is_used_when_no_env(self, monkeypatch, tmp_path):
        monkeypatch.delenv("JQUANTS_PLAN", raising=False)
        cfg_dir = tmp_path / ".config" / "jquants-mcp"
        cfg_dir.mkdir(parents=True)
        (cfg_dir / "config.ini").write_text("[jquants]\nplan = Standard\n")
        monkeypatch.setattr(Path, "home", staticmethod(lambda: tmp_path))
        assert _load_plan() == "standard"


class TestDetectPlanFromApi:
    """Tests for _detect_plan_from_api."""

    def _make_cli(self, premium_ok: bool, standard_ok: bool, light_ok: bool) -> MagicMock:
        def _raise_403(*args, **kwargs):
            raise _FakeHTTPError(403)

        cli = MagicMock()
        cli.get_fin_details.side_effect = None if premium_ok else _raise_403
        cli.get_mkt_short_ratio.side_effect = None if standard_ok else _raise_403
        cli.get_eq_investor_types.side_effect = None if light_ok else _raise_403
        return cli

    def test_detects_premium(self):
        cli = self._make_cli(premium_ok=True, standard_ok=True, light_ok=True)
        assert _detect_plan_from_api(cli) == "premium"

    def test_detects_standard(self):
        cli = self._make_cli(premium_ok=False, standard_ok=True, light_ok=True)
        assert _detect_plan_from_api(cli) == "standard"

    def test_detects_light(self):
        cli = self._make_cli(premium_ok=False, standard_ok=False, light_ok=True)
        assert _detect_plan_from_api(cli) == "light"

    def test_detects_free_when_all_403(self):
        cli = self._make_cli(premium_ok=False, standard_ok=False, light_ok=False)
        assert _detect_plan_from_api(cli) == "free"

    def test_raises_on_401(self):
        cli = MagicMock()
        cli.get_fin_details.side_effect = _FakeHTTPError(401)
        with pytest.raises(RuntimeError, match="401"):
            _detect_plan_from_api(cli)

    def test_raises_on_unexpected_error(self):
        cli = MagicMock()
        cli.get_fin_details.side_effect = ConnectionError("network down")
        with pytest.raises(RuntimeError, match="Plan auto-detection failed"):
            _detect_plan_from_api(cli)


# ============================================================
# ユーティリティ
# ============================================================


class TestSanitizeRow:
    """_sanitize_row のテスト。"""

    def test_nan_to_none(self):
        result = _sanitize_row({"a": 1, "b": float("nan"), "c": "text"})
        assert result == {"a": 1, "b": None, "c": "text"}

    def test_normal_float_preserved(self):
        result = _sanitize_row({"x": 3.14})
        assert result == {"x": 3.14}


# ============================================================
# Tier 2 キャッシュヘルパー
# ============================================================


class TestStoreResponseCache:
    """_store_response_cache のテスト。"""

    def test_basic_store(self, db_conn):
        records = [{"a": 1}, {"a": 2}]
        n = _store_response_cache(db_conn, "/test/endpoint", records, TTL_24H)
        assert n == 2

        row = db_conn.execute(
            "SELECT data, ttl_seconds FROM response_cache WHERE cache_key=?",
            ("/test/endpoint",),
        ).fetchone()
        assert row is not None
        assert json.loads(row[0]) == records
        assert row[1] == TTL_24H

    def test_empty_records(self, db_conn):
        n = _store_response_cache(db_conn, "/test/empty", [], TTL_6H)
        assert n == 0

    def test_upsert(self, db_conn):
        """同じキーで上書きされること。"""
        _store_response_cache(db_conn, "/test/key", [{"v": 1}], TTL_6H)
        _store_response_cache(db_conn, "/test/key", [{"v": 2}], TTL_24H)

        row = db_conn.execute(
            "SELECT data, ttl_seconds FROM response_cache WHERE cache_key=?",
            ("/test/key",),
        ).fetchone()
        assert json.loads(row[0]) == [{"v": 2}]
        assert row[1] == TTL_24H


# ============================================================
# TOPIX
# ============================================================


class TestFetchTopix:
    """fetch_topix のテスト。"""

    def test_empty_cache_full_fetch(self, db_conn):
        """キャッシュ空 → 全期間取得。"""
        df = FakeDataFrame(
            [
                {"Date": "2026-02-24", "O": 2700, "C": 2750},
                {"Date": "2026-02-25", "O": 2750, "C": 2800},
            ]
        )
        cli = _mock_cli(get_idx_bars_daily_topix=df)

        n = fetch_topix(cli, db_conn, "light")
        assert n == 2
        cli.get_idx_bars_daily_topix.assert_called_once_with()

        count = db_conn.execute("SELECT COUNT(*) FROM indices_bars_daily_topix").fetchone()[0]
        assert count == 2

    def test_incremental_fetch(self, db_conn):
        """キャッシュあり → from_date 指定で差分取得。"""
        db_conn.execute(
            "INSERT INTO indices_bars_daily_topix (date, data, fetched_at) VALUES (?, ?, ?)",
            ("2026-02-24", '{"Date":"2026-02-24"}', 1.0),
        )
        db_conn.commit()

        df = FakeDataFrame([{"Date": "2026-02-25", "O": 2750, "C": 2800}])
        cli = _mock_cli(get_idx_bars_daily_topix=df)

        n = fetch_topix(cli, db_conn, "light")
        assert n == 1
        cli.get_idx_bars_daily_topix.assert_called_once_with(from_yyyymmdd="20260225")

    def test_timestamp_in_date(self, db_conn):
        """日付に時刻部分が含まれる場合でも正常動作すること。"""
        db_conn.execute(
            "INSERT INTO indices_bars_daily_topix (date, data, fetched_at) VALUES (?, ?, ?)",
            ("2026-02-24 00:00:00", '{"Date":"2026-02-24 00:00:00"}', 1.0),
        )
        db_conn.commit()

        cli = _mock_cli(get_idx_bars_daily_topix=FakeDataFrame())
        n = fetch_topix(cli, db_conn, "light")
        assert n == 0
        cli.get_idx_bars_daily_topix.assert_called_once_with(from_yyyymmdd="20260225")

    def test_empty_response(self, db_conn):
        cli = _mock_cli(get_idx_bars_daily_topix=FakeDataFrame())
        n = fetch_topix(cli, db_conn, "light")
        assert n == 0


# ============================================================
# 決算サマリー
# ============================================================


class TestFetchFinsSummary:
    """fetch_fins_summary のテスト。"""

    def test_basic_fetch(self, db_conn):
        df = FakeDataFrame(
            [
                {"Code": "72030", "DiscDate": "2026-02-25", "Revenue": 1000000},
                {"Code": "99830", "DiscDate": "2026-02-25", "Revenue": 2000000},
            ]
        )
        cli = MagicMock()
        cli.get_fin_summary.side_effect = [df] + [FakeDataFrame()] * 6

        n = fetch_fins_summary(cli, db_conn, "light")
        assert n == 2

        count = db_conn.execute("SELECT COUNT(*) FROM fins_summary").fetchone()[0]
        assert count == 2

    def test_api_error_skips(self, db_conn):
        """API エラー時はスキップして続行。"""
        cli = MagicMock()
        cli.get_fin_summary.side_effect = Exception("API Error")

        n = fetch_fins_summary(cli, db_conn, "light")
        assert n == 0

    def test_nxfdivann_preserved_when_revision_row_overwrites(self, db_conn):
        """INSERT OR REPLACE must not lose NxFDivAnn when DividendForecastRevision arrives second.

        Annual results produce two API rows on the same (Code, DiscDate):
          1. FYFinancialStatements  : NxFDivAnn=38 (next-FY forecast), FDivAnn=''
          2. DividendForecastRevision: FDivAnn=180 (trailing actual),   NxFDivAnn=''
        Without the preservation fix, row 2 wins and NxFDivAnn=38 is lost.
        The fix inherits NxFDivAnn from the existing row before the INSERT OR REPLACE.
        """
        # Day 1 call: FYFinancialStatements (NxFDivAnn=38, FDivAnn='')
        df_fy = FakeDataFrame(
            [{"Code": "17980", "DiscDate": "2026-05-12", "NxFDivAnn": 38.0, "FDivAnn": ""}]
        )
        # Day 2 call: DividendForecastRevision (FDivAnn=180, NxFDivAnn='') — same disc_date
        df_rev = FakeDataFrame(
            [{"Code": "17980", "DiscDate": "2026-05-12", "FDivAnn": 180.0, "NxFDivAnn": ""}]
        )
        cli = MagicMock()
        # First daily_fetch run: only FY row arrives
        cli.get_fin_summary.side_effect = [df_fy] + [FakeDataFrame()] * 6
        fetch_fins_summary(cli, db_conn, "light")

        # Second daily_fetch run: revision row arrives for same disc_date
        cli.get_fin_summary.side_effect = [df_rev] + [FakeDataFrame()] * 6
        fetch_fins_summary(cli, db_conn, "light")

        row = db_conn.execute(
            "SELECT data FROM fins_summary WHERE code=? AND disc_date=?",
            ("17980", "2026-05-12"),
        ).fetchone()
        assert row is not None
        stored = json.loads(row[0])
        assert stored.get("NxFDivAnn") == pytest.approx(38.0), (
            f"NxFDivAnn must survive the DividendForecastRevision INSERT OR REPLACE, got {stored}"
        )
        assert stored.get("FDivAnn") == pytest.approx(180.0), (
            f"FDivAnn from revision row must also be preserved, got {stored}"
        )

    def test_nxfdivann_not_overwritten_when_fy_row_arrives_second(self, db_conn):
        """Reverse-order case: Revision first, FYFinancialStatements second — NxFDivAnn still wins.

        When DividendForecastRevision (FDivAnn=180, NxFDivAnn='') arrives before
        FYFinancialStatements (NxFDivAnn=38, FDivAnn=''), the FY row is the second
        INSERT OR REPLACE.  NxFDivAnn=38 is truthy so the preservation branch is
        skipped and the FY row simply overwrites — result is NxFDivAnn=38. ✓
        """
        df_rev = FakeDataFrame(
            [{"Code": "17980", "DiscDate": "2026-05-12", "FDivAnn": 180.0, "NxFDivAnn": ""}]
        )
        df_fy = FakeDataFrame(
            [{"Code": "17980", "DiscDate": "2026-05-12", "NxFDivAnn": 38.0, "FDivAnn": ""}]
        )
        cli = MagicMock()
        # First run: revision arrives first
        cli.get_fin_summary.side_effect = [df_rev] + [FakeDataFrame()] * 6
        fetch_fins_summary(cli, db_conn, "light")

        # Second run: FY row arrives second
        cli.get_fin_summary.side_effect = [df_fy] + [FakeDataFrame()] * 6
        fetch_fins_summary(cli, db_conn, "light")

        row = db_conn.execute(
            "SELECT data FROM fins_summary WHERE code=? AND disc_date=?",
            ("17980", "2026-05-12"),
        ).fetchone()
        assert row is not None
        stored = json.loads(row[0])
        assert stored.get("NxFDivAnn") == pytest.approx(38.0), (
            f"FY row written second must set NxFDivAnn=38, got {stored}"
        )

    def test_disc_date_timestamp_normalized(self, db_conn):
        """DiscDate as pandas Timestamp string ('2026-05-12 00:00:00') is stored as 'YYYY-MM-DD'."""
        df = FakeDataFrame(
            [{"Code": "17980", "DiscDate": "2026-05-12 00:00:00", "NxFDivAnn": 38.0}]
        )
        cli = MagicMock()
        cli.get_fin_summary.side_effect = [df] + [FakeDataFrame()] * 6

        fetch_fins_summary(cli, db_conn, "light")

        row = db_conn.execute(
            "SELECT disc_date FROM fins_summary WHERE code=?", ("17980",)
        ).fetchone()
        assert row is not None
        assert row[0] == "2026-05-12", f"disc_date should be YYYY-MM-DD, got {row[0]}"

    def test_disc_date_timestamp_upserts_existing_date_only_row(self, db_conn):
        """Timestamp DiscDate must UPDATE the existing date-only row, not create a duplicate."""
        # Pre-existing row with date-only disc_date (e.g. from bulk fetch)
        db_conn.execute(
            "INSERT INTO fins_summary (code, disc_date, data, fetched_at) VALUES (?,?,?,?)",
            ("17980", "2026-05-12", '{"NxFDivAnn":"","FDivAnn":180.0}', 1.0),
        )
        db_conn.commit()

        # API returns same row but DiscDate as Timestamp string
        df = FakeDataFrame(
            [
                {
                    "Code": "17980",
                    "DiscDate": "2026-05-12 00:00:00",
                    "NxFDivAnn": "",
                    "FDivAnn": 180.0,
                }
            ]
        )
        cli = MagicMock()
        cli.get_fin_summary.side_effect = [df] + [FakeDataFrame()] * 6

        fetch_fins_summary(cli, db_conn, "light")

        count = db_conn.execute("SELECT COUNT(*) FROM fins_summary WHERE code='17980'").fetchone()[
            0
        ]
        assert count == 1, f"Must not create a duplicate row; got {count} rows"

    def test_disc_date_timestamp_preserves_nxfdivann_from_existing_row(self, db_conn):
        """Combined: Timestamp DiscDate normalization enables NxFDivAnn carry-forward.

        Before the [:10] fix, a Timestamp DiscDate revision row would create a NEW
        row ('2026-05-12 00:00:00') without finding the existing FY row ('2026-05-12'),
        so NxFDivAnn carry-forward would not trigger and NxFDivAnn would be lost.
        After the fix, disc_date is normalized to '2026-05-12', the existing row is
        found, and NxFDivAnn=38 is preserved.
        """
        # Pre-existing FY row (date-only disc_date, as stored by bulk fetch)
        db_conn.execute(
            "INSERT INTO fins_summary (code, disc_date, data, fetched_at) VALUES (?,?,?,?)",
            ("17980", "2026-05-12", '{"NxFDivAnn":38.0,"FDivAnn":""}', 1.0),
        )
        db_conn.commit()

        # Revision row arrives with Timestamp-style DiscDate, NxFDivAnn absent
        df = FakeDataFrame(
            [
                {
                    "Code": "17980",
                    "DiscDate": "2026-05-12 00:00:00",
                    "NxFDivAnn": "",
                    "FDivAnn": 180.0,
                }
            ]
        )
        cli = MagicMock()
        cli.get_fin_summary.side_effect = [df] + [FakeDataFrame()] * 6

        fetch_fins_summary(cli, db_conn, "light")

        count = db_conn.execute("SELECT COUNT(*) FROM fins_summary WHERE code='17980'").fetchone()[
            0
        ]
        assert count == 1, f"Must not create a duplicate row; got {count} rows"

        row = db_conn.execute(
            "SELECT data FROM fins_summary WHERE code=? AND disc_date=?",
            ("17980", "2026-05-12"),
        ).fetchone()
        assert row is not None
        stored = json.loads(row[0])
        assert stored.get("NxFDivAnn") == pytest.approx(38.0), (
            f"NxFDivAnn must survive via carry-forward even when DiscDate is Timestamp, got {stored}"
        )
        assert stored.get("FDivAnn") == pytest.approx(180.0), (
            f"FDivAnn from revision must also be stored, got {stored}"
        )


# ============================================================
# 決算発表予定
# ============================================================


class TestFetchEarningsCalendarLegacyFree:
    """fetch_earnings_calendar の Free プラン経路（legacy /equities/earnings-calendar）。"""

    def test_basic_fetch(self, db_conn):
        df = FakeDataFrame(
            [
                {"Code": "72030", "Date": "2026-03-01"},
                {"Code": "99830", "Date": "2026-03-01"},
            ]
        )
        cli = _mock_cli(get_eq_earnings_cal=df)

        n = fetch_earnings_calendar(cli, db_conn, "free")
        assert n == 2
        cli.get_fin_earnings_date.assert_not_called()

        # パラメータなしキー（最新データ用）
        row = db_conn.execute(
            "SELECT data, ttl_seconds FROM response_cache WHERE cache_key=?",
            ("/equities/earnings-calendar",),
        ).fetchone()
        assert row is not None
        assert row[1] == TTL_90D

        # 日付別キー（蓄積用）
        row_dated = db_conn.execute(
            "SELECT data, ttl_seconds FROM response_cache WHERE cache_key=?",
            ("/equities/earnings-calendar|date=20260301",),
        ).fetchone()
        assert row_dated is not None
        assert row_dated[1] == TTL_90D

    def test_date_key_matches_the_servers_make_cache_key(self):
        """#620: the tool's date branch looks this key up via make_cache_key."""
        from jquants_mcp.cache.store import make_cache_key

        assert daily_fetch._earnings_date_cache_key("20260301") == make_cache_key(
            "/equities/earnings-calendar", {"date": "20260301"}
        )

    def test_tier1_rows_written(self, db_conn):
        """Tier 1 equities_earnings_calendar rows are written alongside Tier 2."""
        df = FakeDataFrame(
            [
                {"Code": "72030", "Date": "2026-03-01", "FQ": "3Q"},
                {"Code": "99830", "Date": "2026-03-01", "FQ": "1Q"},
            ]
        )
        cli = _mock_cli(get_eq_earnings_cal=df)
        fetch_earnings_calendar(cli, db_conn, "free")

        rows = db_conn.execute(
            "SELECT code, date FROM equities_earnings_calendar ORDER BY code"
        ).fetchall()
        assert len(rows) == 2
        assert rows[0][0] == "72030"  # code column
        assert rows[0][1] == "2026-03-01"  # date column
        assert rows[1][0] == "99830"

    def test_tier1_data_json_stored(self, db_conn):
        """Each Tier 1 row stores the full record as JSON in data column."""
        import json

        df = FakeDataFrame([{"Code": "72030", "Date": "2026-03-01", "FQ": "3Q"}])
        cli = _mock_cli(get_eq_earnings_cal=df)
        fetch_earnings_calendar(cli, db_conn, "free")

        row = db_conn.execute(
            "SELECT data FROM equities_earnings_calendar WHERE code=? AND date=?",
            ("72030", "2026-03-01"),
        ).fetchone()
        assert row is not None
        rec = json.loads(row[0])  # data column
        assert rec["FQ"] == "3Q"

    def test_empty_response(self, db_conn):
        cli = _mock_cli(get_eq_earnings_cal=FakeDataFrame())
        n = fetch_earnings_calendar(cli, db_conn, "free")
        assert n == 0


class _FrozenToday(datetime):
    """A fixed, deterministic "today" for the earnings-calendar sweep tests.

    _fetch_earnings_calendar_sweep excludes weekends when building its sweep
    window (see _earnings_sweep_dates), so a test that keys its mock
    responses on the real wall-clock date breaks whenever CI happens to run
    on a Saturday or Sunday: the day the test seeds data for is silently
    dropped from the swept window, every day queried comes back empty, and
    the whole-sweep-empty guard makes the function return 0 rows — not a
    flaky retry, the same deterministic failure every time on those two days
    out of seven (hit in CI 2026-08-22, a Saturday). Freezing "today" to a
    known Wednesday makes the class's result independent of what day it runs.
    """

    @classmethod
    def today(cls):
        return cls(2026, 8, 19)


class TestFetchEarningsCalendarSweep:
    """fetch_earnings_calendar の Light+ プラン経路（/fins/earnings-date スイープ）。"""

    @pytest.fixture(autouse=True)
    def _narrow_window_and_no_sleep(self, monkeypatch):
        # Keep the sweep small (today +/- 2 days = 3-5 weekday dates) and
        # instant so this class runs in milliseconds, not tens of seconds.
        monkeypatch.setattr(daily_fetch, "EARNINGS_SWEEP_BACK_DAYS", 2)
        monkeypatch.setattr(daily_fetch, "EARNINGS_SWEEP_AHEAD_DAYS", 2)
        monkeypatch.setattr(daily_fetch.time, "sleep", lambda *_: None)
        monkeypatch.setattr(daily_fetch, "datetime", _FrozenToday)

    @staticmethod
    def _sweep_cli(day_rows: dict[str, list[dict]]) -> MagicMock:
        """A cli whose get_fin_earnings_date response depends on the swept day."""
        cli = MagicMock()
        cli.get_fin_earnings_date.side_effect = lambda **kw: FakeDataFrame(
            day_rows.get(kw["scheduled_date_yyyymmdd"], [])
        )
        return cli

    def _today_ymd(self) -> str:
        return _FrozenToday.today().strftime("%Y%m%d")

    def test_field_mapping(self, db_conn):
        today = self._today_ymd()
        cli = self._sweep_cli(
            {
                today: [
                    {
                        "Code": "72030",
                        "CoName": "トヨタ自動車",
                        "SchDate": "2026-11-06",
                        "PubDate": "2026-09-30",
                        "FQName": "2Q",
                        "FYE": "0331",
                        "CoNameEn": "TOYOTA MOTOR CORPORATION",
                    },
                    {
                        "Code": "89510",
                        "CoName": "日本ビルファンド投資法人",
                        "SchDate": "2026-11-13",
                        "PubDate": "2026-08-15",
                        "FQName": "FY",
                        "FYE": "0630",
                        "CoNameEn": "",
                    },
                ]
            }
        )
        n = _fetch_earnings_calendar_sweep(cli, db_conn)
        assert n == 2

        rec = json.loads(
            db_conn.execute(
                "SELECT data FROM equities_earnings_calendar WHERE code=?", ("72030",)
            ).fetchone()[0]
        )
        assert rec["Date"] == "2026-11-06"
        assert rec["FQ"] == "第２四半期"
        assert rec["FY"] == "3月31日"
        assert rec["PubDate"] == "2026-09-30"
        assert rec["CoNameEn"] == "TOYOTA MOTOR CORPORATION"
        assert "SectorNm" not in rec
        assert "Section" not in rec

        rec2 = json.loads(
            db_conn.execute(
                "SELECT data FROM equities_earnings_calendar WHERE code=?", ("89510",)
            ).fetchone()[0]
        )
        assert rec2["FQ"] == "本決算"
        assert rec2["FY"] == "6月30日"

    def test_unknown_fq_name_passes_through(self, db_conn):
        today = self._today_ymd()
        cli = self._sweep_cli(
            {today: [{"Code": "72030", "SchDate": "2026-11-06", "FQName": "5Q", "FYE": "0331"}]}
        )
        _fetch_earnings_calendar_sweep(cli, db_conn)
        rec = json.loads(
            db_conn.execute(
                "SELECT data FROM equities_earnings_calendar WHERE code=?", ("72030",)
            ).fetchone()[0]
        )
        assert rec["FQ"] == "5Q"

    def test_per_day_replace_removes_phantom(self, db_conn):
        """A stale row at a swept date is replaced, not merely appended to."""
        today_dt = _FrozenToday.today()
        today = today_dt.strftime("%Y%m%d")
        today_iso = today_dt.strftime("%Y-%m-%d")

        # Seed a phantom row: some other code that a prior run left at today.
        db_conn.execute(
            "INSERT INTO equities_earnings_calendar (code, date, data, fetched_at) "
            "VALUES (?, ?, ?, ?)",
            ("99999", today_iso, json.dumps({"Code": "99999", "Date": today_iso}), 0),
        )
        db_conn.commit()

        cli = self._sweep_cli(
            {today: [{"Code": "72030", "SchDate": today_iso, "FQName": "1Q", "FYE": "0331"}]}
        )
        _fetch_earnings_calendar_sweep(cli, db_conn)

        rows = db_conn.execute(
            "SELECT code FROM equities_earnings_calendar WHERE date=?", (today_iso,)
        ).fetchall()
        codes = {r[0] for r in rows}
        assert codes == {"72030"}
        assert "99999" not in codes

    def test_empty_day_wipes_that_day_when_sweep_total_positive(self, db_conn):
        """A day with zero scheduled announcements wipes prior rows at that
        date, as long as the sweep overall returned something — this is the
        phantom-removal mechanism, not a bug."""
        today_dt = _FrozenToday.today()
        tomorrow_iso = (today_dt + timedelta(days=1)).strftime("%Y-%m-%d")
        today_iso = today_dt.strftime("%Y-%m-%d")
        today = today_dt.strftime("%Y%m%d")

        db_conn.execute(
            "INSERT INTO equities_earnings_calendar (code, date, data, fetched_at) "
            "VALUES (?, ?, ?, ?)",
            ("99999", tomorrow_iso, json.dumps({"Code": "99999", "Date": tomorrow_iso}), 0),
        )
        db_conn.commit()

        # tomorrow's response is empty, but today has a row, so the sweep total > 0.
        cli = self._sweep_cli(
            {today: [{"Code": "72030", "SchDate": today_iso, "FQName": "1Q", "FYE": "0331"}]}
        )
        _fetch_earnings_calendar_sweep(cli, db_conn)

        remaining = db_conn.execute(
            "SELECT code FROM equities_earnings_calendar WHERE date=?", (tomorrow_iso,)
        ).fetchall()
        assert remaining == []

    def test_whole_sweep_empty_leaves_existing_rows_untouched(self, db_conn):
        """Guard against a misdetected plan / entitlement change wiping the
        table on empty 200s: if EVERY swept day is empty, write nothing."""
        today_iso = _FrozenToday.today().strftime("%Y-%m-%d")
        db_conn.execute(
            "INSERT INTO equities_earnings_calendar (code, date, data, fetched_at) "
            "VALUES (?, ?, ?, ?)",
            ("11110", today_iso, json.dumps({"Code": "11110", "Date": today_iso}), 0),
        )
        db_conn.commit()

        cli = self._sweep_cli({})  # every day returns []
        n = _fetch_earnings_calendar_sweep(cli, db_conn)
        assert n == 0

        rows = db_conn.execute(
            "SELECT code FROM equities_earnings_calendar WHERE code=?", ("11110",)
        ).fetchall()
        assert len(rows) == 1

    def test_consecutive_errors_abort(self, db_conn, monkeypatch):
        monkeypatch.setattr(daily_fetch, "EARNINGS_MAX_CONSECUTIVE_ERRORS", 3)
        cli = MagicMock()
        cli.get_fin_earnings_date.side_effect = RuntimeError("boom")
        with pytest.raises(RuntimeError, match="consecutive failures"):
            _fetch_earnings_calendar_sweep(cli, db_conn)

    def test_recovers_after_fewer_than_max_errors(self, db_conn, monkeypatch):
        monkeypatch.setattr(daily_fetch, "EARNINGS_MAX_CONSECUTIVE_ERRORS", 3)
        today = self._today_ymd()
        call_log: list[str] = []

        def _side_effect(**kw):
            date = kw["scheduled_date_yyyymmdd"]
            call_log.append(date)
            if date != today:
                raise RuntimeError("boom")
            return FakeDataFrame(
                [{"Code": "72030", "SchDate": today, "FQName": "1Q", "FYE": "0331"}]
            )

        cli = MagicMock()
        cli.get_fin_earnings_date.side_effect = _side_effect
        n = _fetch_earnings_calendar_sweep(cli, db_conn)
        assert n == 1  # only `today` ever returns rows; the failing days are skipped

    def test_weekend_dates_never_requested(self, db_conn, monkeypatch):
        monkeypatch.setattr(daily_fetch, "EARNINGS_SWEEP_BACK_DAYS", 7)
        monkeypatch.setattr(daily_fetch, "EARNINGS_SWEEP_AHEAD_DAYS", 7)
        cli = self._sweep_cli({})
        _fetch_earnings_calendar_sweep(cli, db_conn)
        requested = [
            call.kwargs["scheduled_date_yyyymmdd"]
            for call in cli.get_fin_earnings_date.call_args_list
        ]
        weekdays = {datetime.strptime(d, "%Y%m%d").weekday() for d in requested}
        assert weekdays.issubset({0, 1, 2, 3, 4})

    def test_both_tier2_keys_written(self, db_conn):
        today_dt = _FrozenToday.today()
        today = today_dt.strftime("%Y%m%d")
        today_iso = today_dt.strftime("%Y-%m-%d")
        cli = self._sweep_cli(
            {today: [{"Code": "72030", "SchDate": today_iso, "FQName": "1Q", "FYE": "0331"}]}
        )
        _fetch_earnings_calendar_sweep(cli, db_conn)

        dated = db_conn.execute(
            "SELECT ttl_seconds FROM response_cache WHERE cache_key=?",
            (f"/equities/earnings-calendar|date={today}",),
        ).fetchone()
        assert dated is not None
        assert dated[0] == TTL_90D

        bare = db_conn.execute(
            "SELECT data, ttl_seconds FROM response_cache WHERE cache_key=?",
            ("/equities/earnings-calendar",),
        ).fetchone()
        assert bare is not None
        assert bare[1] == TTL_90D
        assert len(json.loads(bare[0])) == 1

    def test_return_value_is_total_rows_written(self, db_conn):
        today_dt = _FrozenToday.today()
        today = today_dt.strftime("%Y%m%d")
        tomorrow_dt = today_dt + timedelta(days=1)
        tomorrow = tomorrow_dt.strftime("%Y%m%d")
        cli = self._sweep_cli(
            {
                today: [
                    {
                        "Code": "72030",
                        "SchDate": today_dt.strftime("%Y-%m-%d"),
                        "FQName": "1Q",
                        "FYE": "0331",
                    }
                ],
                tomorrow: [
                    {
                        "Code": "99830",
                        "SchDate": tomorrow_dt.strftime("%Y-%m-%d"),
                        "FQName": "2Q",
                        "FYE": "0930",
                    }
                ],
            }
        )
        n = _fetch_earnings_calendar_sweep(cli, db_conn)
        assert n == 2

    def test_plan_dispatch(self, db_conn):
        legacy_cli = _mock_cli(get_eq_earnings_cal=FakeDataFrame())
        fetch_earnings_calendar(legacy_cli, db_conn, "free")
        legacy_cli.get_fin_earnings_date.assert_not_called()
        legacy_cli.get_eq_earnings_cal.assert_called_once()

        sweep_cli = self._sweep_cli({})
        fetch_earnings_calendar(sweep_cli, db_conn, "standard")
        sweep_cli.get_eq_earnings_cal.assert_not_called()
        assert sweep_cli.get_fin_earnings_date.called

    def test_plan_dispatch_light_boundary(self, db_conn):
        """ "light" itself (the lowest sweep-eligible plan) must use the sweep,
        not just plans strictly above it."""
        sweep_cli = self._sweep_cli({})
        fetch_earnings_calendar(sweep_cli, db_conn, "light")
        sweep_cli.get_eq_earnings_cal.assert_not_called()
        assert sweep_cli.get_fin_earnings_date.called

    def test_bare_key_window_never_exceeds_actual_sweep_coverage(self, db_conn, monkeypatch):
        """The bare Tier2 key's near-term window must be clamped to what the
        sweep actually covers (EARNINGS_SWEEP_BACK_DAYS/AHEAD_DAYS) — a fixed
        -7/+14 window silently drops days when the sweep's own back window is
        narrower, which it is by default (3 < 7)."""
        monkeypatch.setattr(daily_fetch, "EARNINGS_SWEEP_BACK_DAYS", 1)
        monkeypatch.setattr(daily_fetch, "EARNINGS_SWEEP_AHEAD_DAYS", 1)
        today_dt = _FrozenToday.today()
        today = today_dt.strftime("%Y%m%d")
        today_iso = today_dt.strftime("%Y-%m-%d")
        cli = self._sweep_cli(
            {today: [{"Code": "72030", "SchDate": today_iso, "FQName": "1Q", "FYE": "0331"}]}
        )
        _fetch_earnings_calendar_sweep(cli, db_conn)

        bare = db_conn.execute(
            "SELECT data FROM response_cache WHERE cache_key=?",
            ("/equities/earnings-calendar",),
        ).fetchone()
        # Only ever asked the API about a 1-day-back/1-day-ahead window, so
        # the bare key's near-term union can't legitimately hold more than
        # that even though its nominal default is -7/+14.
        requested = {
            call.kwargs["scheduled_date_yyyymmdd"]
            for call in cli.get_fin_earnings_date.call_args_list
        }
        expected = {d.replace("-", "") for d in daily_fetch._earnings_sweep_dates(today_dt, 1, 1)}
        assert requested == expected
        assert len(json.loads(bare[0])) == 1


class TestEarningsApiCall:
    """_earnings_api_call の 429/RetryError リトライ挙動。"""

    @pytest.fixture(autouse=True)
    def _no_sleep(self, monkeypatch):
        monkeypatch.setattr(daily_fetch.time, "sleep", lambda *_: None)

    def test_retries_on_429_http_error(self):
        cli = MagicMock()
        cli.get_fin_earnings_date.side_effect = [
            _FakeHTTPError(429),
            FakeDataFrame([{"Code": "72030"}]),
        ]
        result = _earnings_api_call(cli, "2026-08-20")
        assert result is not None
        assert cli.get_fin_earnings_date.call_count == 2

    def test_retries_on_retry_error_with_no_response(self):
        """When jquantsapi's own urllib3 retry (status_forcelist=[429,...]) is
        exhausted by a sustained 429 storm, requests raises RetryError with
        response=None (verified against the real requests/urllib3 stack) —
        not the HTTPError(response=...) shape the status-code check expects.
        Before the fix, this aborted the sweep immediately instead of backing
        off, defeating the very mechanism this function exists to provide."""
        cli = MagicMock()
        cli.get_fin_earnings_date.side_effect = [
            RetryError(),
            FakeDataFrame([{"Code": "72030"}]),
        ]
        result = _earnings_api_call(cli, "2026-08-20")
        assert result is not None
        assert cli.get_fin_earnings_date.call_count == 2

    def test_non_retryable_error_raises_immediately(self):
        cli = MagicMock()
        cli.get_fin_earnings_date.side_effect = _FakeHTTPError(500)
        with pytest.raises(_FakeHTTPError):
            _earnings_api_call(cli, "2026-08-20")
        assert cli.get_fin_earnings_date.call_count == 1

    def test_exhausts_retries_and_raises(self):
        cli = MagicMock()
        cli.get_fin_earnings_date.side_effect = RetryError()
        with pytest.raises(RetryError):
            _earnings_api_call(cli, "2026-08-20", max_retries=3)
        assert cli.get_fin_earnings_date.call_count == 3

    def test_non_numeric_retry_after_falls_back_to_exponential_backoff(self):
        """Retry-After may be HTTP-date formatted per RFC 9110, not just
        delay-seconds — float() on that raises ValueError, which must not
        propagate out and abort the sweep."""
        err = _FakeHTTPError(429)
        err.response.headers = {"Retry-After": "Wed, 21 Oct 2026 07:28:00 GMT"}
        cli = MagicMock()
        cli.get_fin_earnings_date.side_effect = [err, FakeDataFrame([{"Code": "72030"}])]
        result = _earnings_api_call(cli, "2026-08-20")
        assert result is not None


class TestMapEarningsRecord:
    """_map_earnings_record の Code 欠損ガード。"""

    def test_none_code_is_skipped(self):
        """raw.get('Code') can be None after _sanitize_row's NaN->None
        conversion; str(None) == "None" is truthy, so a naive `if not code`
        check on the stringified value silently accepts a garbage code
        instead of skipping the record as the docstring promises."""
        assert _map_earnings_record({"Code": None, "SchDate": "2026-08-20"}, "2026-08-20") is None

    def test_missing_code_key_is_skipped(self):
        assert _map_earnings_record({"SchDate": "2026-08-20"}, "2026-08-20") is None

    def test_blank_code_is_skipped(self):
        assert _map_earnings_record({"Code": "  ", "SchDate": "2026-08-20"}, "2026-08-20") is None

    def test_valid_code_is_kept(self):
        rec = _map_earnings_record(
            {"Code": "72030", "SchDate": "2026-08-20", "FQName": "1Q", "FYE": "0331"},
            "2026-08-20",
        )
        assert rec is not None
        assert rec["Code"] == "72030"


# ============================================================
# 投資部門別売買動向
# ============================================================


class TestFetchInvestorTypes:
    """fetch_investor_types のテスト。"""

    def test_basic_fetch(self, db_conn):
        df = FakeDataFrame(
            [
                {"PubDate": "2026-02-20", "Section": "TSEPrime", "FrgnBuy": 100},
                {"PubDate": "2026-02-20", "Section": "TSEStandard", "FrgnBuy": 50},
            ]
        )
        cli = _mock_cli(get_eq_investor_types=df)

        n = fetch_investor_types(cli, db_conn, "light")
        assert n == 2

        count = db_conn.execute("SELECT COUNT(*) FROM investor_types").fetchone()[0]
        assert count == 2

    def test_upsert(self, db_conn):
        """同じ pub_date+section で上書きされること。"""
        df1 = FakeDataFrame(
            [
                {"PubDate": "2026-02-20", "Section": "TSEPrime", "FrgnBuy": 100},
            ]
        )
        df2 = FakeDataFrame(
            [
                {"PubDate": "2026-02-20", "Section": "TSEPrime", "FrgnBuy": 999},
            ]
        )

        cli = _mock_cli(get_eq_investor_types=df1)
        fetch_investor_types(cli, db_conn, "light")

        cli = _mock_cli(get_eq_investor_types=df2)
        fetch_investor_types(cli, db_conn, "light")

        count = db_conn.execute("SELECT COUNT(*) FROM investor_types").fetchone()[0]
        assert count == 1

        row = db_conn.execute("SELECT data FROM investor_types").fetchone()
        data = json.loads(row[0])
        assert data["FrgnBuy"] == 999

    def test_empty_response(self, db_conn):
        cli = _mock_cli(get_eq_investor_types=FakeDataFrame())
        n = fetch_investor_types(cli, db_conn, "light")
        assert n == 0

    def test_pub_date_timestamp_normalized(self, db_conn):
        """PubDate as pandas Timestamp string ('2026-02-20 00:00:00') is stored as 'YYYY-MM-DD'."""
        df = FakeDataFrame(
            [{"PubDate": "2026-02-20 00:00:00", "Section": "TSEPrime", "FrgnBuy": 100}]
        )
        cli = _mock_cli(get_eq_investor_types=df)

        fetch_investor_types(cli, db_conn, "light")

        row = db_conn.execute(
            "SELECT pub_date FROM investor_types WHERE section=?", ("TSEPrime",)
        ).fetchone()
        assert row is not None
        assert row[0] == "2026-02-20", f"pub_date should be YYYY-MM-DD, got {row[0]}"


# ============================================================
# _store_tier1（Tier 1 汎用ヘルパー）
# ============================================================


class TestStoreTier1:
    """_store_tier1 のテスト。"""

    def test_basic_store(self, db_conn):
        rows = [
            {"S33": "0050", "Date": "2026-03-10", "Ratio": 0.35},
            {"S33": "0050", "Date": "2026-03-11", "Ratio": 0.40},
        ]
        n = _store_tier1(
            db_conn,
            "markets_short_ratio",
            rows,
            key_mapping=[("S33", "s33"), ("Date", "date")],
        )
        assert n == 2

        count = db_conn.execute("SELECT COUNT(*) FROM markets_short_ratio").fetchone()[0]
        assert count == 2

    def test_upsert(self, db_conn):
        rows1 = [{"Code": "72030", "Date": "2026-03-10", "LoanBalance": 100}]
        rows2 = [{"Code": "72030", "Date": "2026-03-10", "LoanBalance": 999}]

        _store_tier1(
            db_conn,
            "markets_margin_interest",
            rows1,
            [("Code", "code"), ("Date", "date")],
        )
        _store_tier1(
            db_conn,
            "markets_margin_interest",
            rows2,
            [("Code", "code"), ("Date", "date")],
        )

        count = db_conn.execute("SELECT COUNT(*) FROM markets_margin_interest").fetchone()[0]
        assert count == 1

        row = db_conn.execute("SELECT data FROM markets_margin_interest").fetchone()
        data = json.loads(row[0])
        assert data["LoanBalance"] == 999

    def test_empty_rows(self, db_conn):
        n = _store_tier1(db_conn, "markets_calendar", [], [("Date", "date")])
        assert n == 0


# ============================================================
# _fetch_markets_tier1（Markets Tier 1 取得ロジック）
# ============================================================


class TestFetchMarketsTier1:
    """_fetch_markets_tier1 のテスト。"""

    def test_basic_fetch(self, db_conn):
        df = FakeDataFrame([{"S33": "0050", "Date": "2026-03-10", "Ratio": 0.35}])
        method = MagicMock(return_value=df)

        n = _fetch_markets_tier1(
            method,
            db_conn,
            table="markets_short_ratio",
            key_mapping=[("S33", "s33"), ("Date", "date")],
            plan="standard",
        )
        assert n == 1

        count = db_conn.execute("SELECT COUNT(*) FROM markets_short_ratio").fetchone()[0]
        assert count == 1

    def test_incremental_fetch(self, db_conn):
        """キャッシュあり → 差分取得。"""
        _store_tier1(
            db_conn,
            "markets_short_ratio",
            [{"S33": "0050", "Date": "2026-03-09", "Ratio": 0.30}],
            [("S33", "s33"), ("Date", "date")],
        )

        df = FakeDataFrame([{"S33": "0050", "Date": "2026-03-10", "Ratio": 0.35}])
        method = MagicMock(return_value=df)

        n = _fetch_markets_tier1(
            method,
            db_conn,
            table="markets_short_ratio",
            key_mapping=[("S33", "s33"), ("Date", "date")],
            plan="standard",
        )
        assert n == 1
        # 差分取得で from_yyyymmdd が指定されていること
        call_kwargs = method.call_args.kwargs
        assert "from_yyyymmdd" in call_kwargs
        assert call_kwargs["from_yyyymmdd"] == "20260310"

    def test_exception_returns_zero(self, db_conn):
        method = MagicMock(side_effect=Exception("403 Forbidden"))

        n = _fetch_markets_tier1(
            method,
            db_conn,
            table="markets_margin_interest",
            key_mapping=[("Code", "code"), ("Date", "date")],
            plan="standard",
        )
        assert n == 0

    def test_fallback_on_empty(self, db_conn):
        """当日データ空 → パラメータなしでフォールバック。"""
        df = FakeDataFrame([{"Code": "72030", "Date": "2026-03-10", "Val": 42}])
        method = MagicMock(side_effect=[FakeDataFrame(), df])

        n = _fetch_markets_tier1(
            method,
            db_conn,
            table="markets_margin_interest",
            key_mapping=[("Code", "code"), ("Date", "date")],
            plan="standard",
        )
        assert n == 1
        assert method.call_count == 2

    def test_backfill_with_date_range(self, db_conn):
        """バックフィル: from/to 指定で取得。"""
        df = FakeDataFrame(
            [
                {"Code": "72030", "Date": "2026-03-01", "Val": 1},
                {"Code": "72030", "Date": "2026-03-02", "Val": 2},
            ]
        )
        method = MagicMock(return_value=df)

        n = _fetch_markets_tier1(
            method,
            db_conn,
            table="markets_breakdown",
            key_mapping=[("Code", "code"), ("Date", "date")],
            plan="premium",
            from_yyyymmdd="20260301",
            to_yyyymmdd="20260302",
            incremental=False,
        )
        assert n == 2
        call_kwargs = method.call_args.kwargs
        assert call_kwargs["from_yyyymmdd"] == "20260301"
        assert call_kwargs["to_yyyymmdd"] == "20260302"

    def test_nan_sanitized(self, db_conn):
        """NaN が None に変換されて保存されること。"""
        df = FakeDataFrame(
            [{"Code": "72030", "Date": "2026-03-10", "val": float("nan"), "ok": 1.0}]
        )
        method = MagicMock(return_value=df)

        _fetch_markets_tier1(
            method,
            db_conn,
            table="markets_margin_interest",
            key_mapping=[("Code", "code"), ("Date", "date")],
            plan="standard",
        )

        row = db_conn.execute("SELECT data FROM markets_margin_interest").fetchone()
        data = json.loads(row[0])
        assert data["val"] is None
        assert data["ok"] == 1.0


# ============================================================
# fetch_short_ratio（Tier 1 + Tier 2）
# ============================================================


class TestFetchShortRatio:
    """fetch_short_ratio が Tier 1 と Tier 2 の両方に保存すること。"""

    def test_tier1_and_tier2_populated(self, db_conn):
        rows = [
            {"S33": "0050", "Date": "2026-05-17", "Ratio": 0.35},
            {"S33": "0051", "Date": "2026-05-17", "Ratio": 0.40},
        ]
        df = FakeDataFrame(rows)
        cli = MagicMock()
        cli.get_mkt_short_ratio.return_value = df

        count = fetch_short_ratio(cli, db_conn, plan="standard")

        assert count == 2
        assert cli.get_mkt_short_ratio.call_count == 2
        # Tier 1 に保存されていること
        tier1 = db_conn.execute("SELECT COUNT(*) FROM markets_short_ratio").fetchone()[0]
        assert tier1 == 2
        # Tier 2 に {"count": N, "data": [...]} 形式で保存されていること
        row = db_conn.execute(
            "SELECT data FROM response_cache WHERE cache_key = '/markets/short-ratio'"
        ).fetchone()
        assert row is not None
        stored = json.loads(row[0])
        assert stored["count"] == 2
        assert len(stored["data"]) == 2

    def test_tier2_error_does_not_abort(self, db_conn):
        """Tier 2 フェッチ失敗でも Tier 1 の結果を返すこと。"""
        df_tier1 = FakeDataFrame([{"S33": "0050", "Date": "2026-05-17", "Ratio": 0.35}])
        cli = MagicMock()
        # Tier 1 call returns data; Tier 2 (second call) raises
        cli.get_mkt_short_ratio.side_effect = [df_tier1, Exception("timeout")]

        count = fetch_short_ratio(cli, db_conn, plan="standard")
        assert count == 1
        tier1 = db_conn.execute("SELECT COUNT(*) FROM markets_short_ratio").fetchone()[0]
        assert tier1 == 1


# ============================================================
# fetch_short_sale_report（Tier 2 キャッシュキー確認）
# ============================================================


class TestFetchShortSaleReport:
    """fetch_short_sale_report が正しいキーで Tier 2 に保存すること。"""

    def test_tier2_key_and_format(self, db_conn):
        rows = [{"Code": "27800", "DiscDate": "2026-05-17", "ShortBalance": 100}]
        df = FakeDataFrame(rows)
        cli = MagicMock()
        cli.get_mkt_short_sale_report.return_value = df

        fetch_short_sale_report(cli, db_conn, plan="standard")

        # キーに末尾 | がついていないこと
        row = db_conn.execute(
            "SELECT cache_key, data FROM response_cache WHERE cache_key LIKE '/markets/short-sale-report%'"
        ).fetchone()
        assert row is not None
        assert row[0] == "/markets/short-sale-report"
        # {"count": N, "data": [...]} 形式で保存されていること
        stored = json.loads(row[1])
        assert stored["count"] == 1
        assert len(stored["data"]) == 1


# ============================================================
# main() のプロセス終了コード（スケジューラ向けの失敗検知）
# ============================================================


class TestMainExitCode:
    """main() surfaces fetch failures to the scheduler via a non-zero exit code."""

    def _setup_argv(self, monkeypatch, tmp_path):
        # JQUANTS_PLAN set => configured plan, no API auto-detect round trip.
        monkeypatch.setenv("JQUANTS_PLAN", "premium")
        db = tmp_path / "cache.db"
        monkeypatch.setattr(
            sys,
            "argv",
            ["daily_fetch.py", "--fins-summary", "--skip-screener-results", "--db", str(db)],
        )
        return db

    def test_exits_nonzero_when_a_fetch_raises(self, monkeypatch, tmp_path):
        self._setup_argv(monkeypatch, tmp_path)

        def _boom(cli, conn, plan):
            raise RuntimeError("api down")

        monkeypatch.setitem(FETCH_REGISTRY, "fins_summary", ("Financial summaries", _boom))
        with pytest.raises(SystemExit) as exc:
            main()
        assert exc.value.code == 1

    def test_exits_zero_when_all_fetches_succeed(self, monkeypatch, tmp_path):
        self._setup_argv(monkeypatch, tmp_path)

        def _ok(cli, conn, plan):
            return 7

        monkeypatch.setitem(FETCH_REGISTRY, "fins_summary", ("Financial summaries", _ok))
        # No failed step => main returns normally (no SystemExit).
        main()

    def test_earnings_back_ahead_flags_override_sweep_window(self, monkeypatch, tmp_path):
        """--earnings-back/--earnings-ahead widen the sweep for a manual
        backfill run, per the plan's post-merge backfill step."""
        # main() mutates these module globals directly (not via monkeypatch),
        # so pin them here to guarantee pytest restores the pre-test value —
        # otherwise this test would permanently widen the window for every
        # test that runs after it in the same process.
        monkeypatch.setattr(
            daily_fetch, "EARNINGS_SWEEP_BACK_DAYS", daily_fetch.EARNINGS_SWEEP_BACK_DAYS
        )
        monkeypatch.setattr(
            daily_fetch, "EARNINGS_SWEEP_AHEAD_DAYS", daily_fetch.EARNINGS_SWEEP_AHEAD_DAYS
        )
        monkeypatch.setenv("JQUANTS_PLAN", "premium")
        db = tmp_path / "cache.db"
        monkeypatch.setattr(
            sys,
            "argv",
            [
                "daily_fetch.py",
                "--earnings-cal",
                "--earnings-back",
                "365",
                "--earnings-ahead",
                "120",
                "--skip-screener-results",
                "--db",
                str(db),
            ],
        )
        seen: dict[str, int] = {}

        def _capture(cli, conn, plan):
            seen["back"] = daily_fetch.EARNINGS_SWEEP_BACK_DAYS
            seen["ahead"] = daily_fetch.EARNINGS_SWEEP_AHEAD_DAYS
            return 0

        monkeypatch.setitem(FETCH_REGISTRY, "earnings_cal", ("Earnings calendar", _capture))
        main()
        assert seen == {"back": 365, "ahead": 120}

    def test_earnings_back_ahead_flags_omitted_keep_default_window(self, monkeypatch, tmp_path):
        monkeypatch.setenv("JQUANTS_PLAN", "premium")
        db = tmp_path / "cache.db"
        monkeypatch.setattr(
            sys,
            "argv",
            ["daily_fetch.py", "--earnings-cal", "--skip-screener-results", "--db", str(db)],
        )
        default_back = daily_fetch.EARNINGS_SWEEP_BACK_DAYS
        default_ahead = daily_fetch.EARNINGS_SWEEP_AHEAD_DAYS
        seen: dict[str, int] = {}

        def _capture(cli, conn, plan):
            seen["back"] = daily_fetch.EARNINGS_SWEEP_BACK_DAYS
            seen["ahead"] = daily_fetch.EARNINGS_SWEEP_AHEAD_DAYS
            return 0

        monkeypatch.setitem(FETCH_REGISTRY, "earnings_cal", ("Earnings calendar", _capture))
        main()
        assert seen == {"back": default_back, "ahead": default_ahead}


# ============================================================
# Shared plan-drop migration (consolidated into schema.py)
# ============================================================


class TestSharedMigration:
    """daily_fetch and the MCP server run the SAME migrate_drop_plan.

    Regression guard: daily_fetch's old hand-copied migration used
    ``CREATE TABLE ... AS SELECT``, which silently dropped the PRIMARY KEY and
    column types. The shared migration rebuilds from the declared DDL, so the
    PK is preserved.
    """

    def test_daily_fetch_uses_the_schema_migration(self):
        from jquants_mcp.cache.schema import migrate_drop_plan as schema_mig

        import daily_fetch as df

        # Same function object => no second hand-copied implementation.
        assert df.migrate_drop_plan is schema_mig

    def test_migration_preserves_primary_key_and_dedups(self, tmp_path):
        db = tmp_path / "legacy.db"
        conn = sqlite3.connect(str(db))
        # Legacy schema: plan is part of the PRIMARY KEY.
        conn.execute(
            "CREATE TABLE markets_short_ratio "
            "(s33 TEXT NOT NULL, date TEXT NOT NULL, plan TEXT NOT NULL DEFAULT 'free', "
            "data TEXT NOT NULL, fetched_at REAL NOT NULL, PRIMARY KEY (s33, date, plan))"
        )
        conn.execute(
            "INSERT INTO markets_short_ratio VALUES ('0050','2024-01-04','free','{\"v\":1}',0.0)"
        )
        conn.execute(
            "INSERT INTO markets_short_ratio VALUES "
            "('0050','2024-01-04','standard','{\"v\":999}',1.0)"
        )
        conn.execute("PRAGMA user_version = 1")
        conn.commit()

        migrate_drop_plan(conn)

        info = conn.execute("PRAGMA table_info(markets_short_ratio)").fetchall()
        col_names = [c[1] for c in info]
        pk_cols = [c[1] for c in info if c[5] > 0]

        # plan column gone, PRIMARY KEY preserved (the old AS-SELECT path lost it).
        assert "plan" not in col_names
        assert pk_cols == ["s33", "date"]
        # Deduplicated to the highest plan (standard beats free).
        rows = conn.execute("SELECT data FROM markets_short_ratio").fetchall()
        assert len(rows) == 1
        assert json.loads(rows[0][0])["v"] == 999
        assert conn.execute("PRAGMA user_version").fetchone()[0] == 2
        conn.close()


class TestFetchValuation:
    """fetch_valuation: daily /equities/valuation cross-sections (#628)."""

    @pytest.fixture(autouse=True)
    def _frozen_today(self, monkeypatch):
        # Wed 2026-08-19 in JST; one stored row counts as a full day unless a test says not
        monkeypatch.setattr(daily_fetch, "_jst_today", lambda: _FrozenToday.today().date())
        monkeypatch.setattr(daily_fetch, "VALUATION_MIN_DAY_ROWS", 1)
        self.sleeps: list[float] = []
        monkeypatch.setattr(daily_fetch.time, "sleep", self.sleeps.append)

    @staticmethod
    def _cli(by_day: dict[str, list[dict]]) -> MagicMock:
        cli = MagicMock()
        cli.get_eq_valuation.side_effect = lambda date_yyyymmdd: FakeDataFrame(
            by_day.get(date_yyyymmdd, [])
        )
        return cli

    @staticmethod
    def _row(day: str, code: str = "72030") -> dict:
        # jquantsapi returns pandas Timestamps; str() of one carries a time part
        return {"Date": f"{day} 00:00:00", "Code": code, "PER": 9.9, "MktCap": 4.0e7}

    def test_skips_when_the_client_is_too_old(self, db_conn):
        cli = MagicMock(spec=[])  # no get_eq_valuation
        assert daily_fetch.fetch_valuation(cli, db_conn, "light") == 0

    def test_empty_table_starts_a_window_back(self, db_conn):
        # Today is not published yet (an empty answer); yesterday is
        cli = self._cli({"20260818": [self._row("2026-08-18"), self._row("2026-08-18", "67580")]})
        n = daily_fetch.fetch_valuation(cli, db_conn, "light")
        assert n == 2
        asked = [c.kwargs["date_yyyymmdd"] for c in cli.get_eq_valuation.call_args_list]
        # Weekdays of the 10-day window ending today
        assert asked == [
            "20260810",
            "20260811",
            "20260812",
            "20260813",
            "20260814",
            "20260817",
            "20260818",
            "20260819",
        ]
        rows = db_conn.execute("SELECT code, date, data FROM equities_valuation").fetchall()
        assert {r[1] for r in rows} == {"2026-08-18"}  # key has no time part
        assert all(json.loads(r[2])["Date"] == "2026-08-18" for r in rows)

    def test_free_plan_fetches_within_its_delay(self, db_conn):
        cli = self._cli({})
        daily_fetch.fetch_valuation(cli, db_conn, "free")
        asked = [c.kwargs["date_yyyymmdd"] for c in cli.get_eq_valuation.call_args_list]
        # 12 weeks before Wed 2026-08-19 is Wed 2026-05-27
        assert asked[-1] == "20260527"
        assert all(d <= "20260527" for d in asked)
        # Spaced under Free's 5 requests a minute: a pause before every call but the first
        assert self.sleeps == [daily_fetch.FREE_REQUEST_INTERVAL_SECONDS] * (len(asked) - 1)

    def test_paid_plans_are_not_throttled(self, db_conn, capsys):
        daily_fetch.fetch_valuation(self._cli({}), db_conn, "light")
        assert self.sleeps == []
        assert "window: 2026-08-10..2026-08-19" in capsys.readouterr().out

    def test_backfill_failure_is_reported_to_main(self, db_conn):
        cli = MagicMock()
        cli.get_eq_valuation.side_effect = RuntimeError("429 Too Many Requests")
        assert daily_fetch._run_backfill(cli, db_conn, ["valuation"], 3, "light") == ["valuation"]

    def test_asks_window_weekdays_without_a_full_day(self, db_conn):
        daily_fetch._store_tier1(
            db_conn,
            "equities_valuation",
            [self._row("2026-08-13")],  # Thu
            [("Code", "code"), ("Date", "date")],
        )
        cli = self._cli({"20260814": [self._row("2026-08-14")]})
        daily_fetch.fetch_valuation(cli, db_conn, "light")
        asked = [c.kwargs["date_yyyymmdd"] for c in cli.get_eq_valuation.call_args_list]
        # Window weekdays minus the full 13th; the weekend is skipped
        assert asked == [
            "20260810",
            "20260811",
            "20260812",
            "20260814",
            "20260817",
            "20260818",
            "20260819",
        ]

    def test_a_partial_day_is_fetched_again(self, db_conn, monkeypatch):
        # The server stored one code for the 18th; that is not the cross-section
        monkeypatch.setattr(daily_fetch, "VALUATION_MIN_DAY_ROWS", 1000)
        daily_fetch._store_tier1(
            db_conn,
            "equities_valuation",
            [self._row("2026-08-18")],
            [("Code", "code"), ("Date", "date")],
        )
        cli = self._cli({})
        daily_fetch.fetch_valuation(cli, db_conn, "light", backfill_days=2)
        asked = [c.kwargs["date_yyyymmdd"] for c in cli.get_eq_valuation.call_args_list]
        assert asked == ["20260818", "20260819"]

    def test_backfill_asks_only_missing_weekdays(self, db_conn):
        for day in ("2026-08-12", "2026-08-18"):
            daily_fetch._store_tier1(
                db_conn,
                "equities_valuation",
                [self._row(day)],
                [("Code", "code"), ("Date", "date")],
            )
        cli = self._cli({"20260813": [self._row("2026-08-13")]})
        n = daily_fetch.fetch_valuation(cli, db_conn, "light", backfill_days=10)
        asked = [c.kwargs["date_yyyymmdd"] for c in cli.get_eq_valuation.call_args_list]
        # 2026-08-10..19 weekdays minus the cached 12th and 18th
        assert asked == ["20260810", "20260811", "20260813", "20260814", "20260817", "20260819"]
        assert n == 1

    def test_backfill_flag_runs_valuation(self, db_conn):
        cli = self._cli({})
        daily_fetch._run_backfill(cli, db_conn, ["valuation"], 3, "light")
        asked = [c.kwargs["date_yyyymmdd"] for c in cli.get_eq_valuation.call_args_list]
        assert asked == ["20260817", "20260818", "20260819"]

    def test_catch_up_is_capped_and_the_gap_is_logged(self, db_conn, monkeypatch, capsys):
        monkeypatch.setattr(daily_fetch, "VALUATION_CATCHUP_DAYS", 3)
        daily_fetch._store_tier1(
            db_conn,
            "equities_valuation",
            [self._row("2026-07-01")],
            [("Code", "code"), ("Date", "date")],
        )
        cli = self._cli({})
        daily_fetch.fetch_valuation(cli, db_conn, "light")
        asked = [c.kwargs["date_yyyymmdd"] for c in cli.get_eq_valuation.call_args_list]
        assert asked == ["20260817", "20260818", "20260819"]
        assert "gap: nothing full between 2026-07-01 and 2026-08-17" in capsys.readouterr().out

    def test_registered_for_every_plan(self):
        assert daily_fetch.ENDPOINT_MIN_PLAN["valuation"] == "free"
        assert "valuation" in daily_fetch.FETCH_REGISTRY
        assert "equities_valuation" in daily_fetch._DAILY_FETCH_TABLES


class TestFetchMarginInterest:
    """fetch_margin_interest: one date-wide call per missing weekday."""

    @pytest.fixture(autouse=True)
    def _frozen_today(self, monkeypatch):
        # Wed 2026-08-19 in JST; one stored row counts as a full day
        monkeypatch.setattr(daily_fetch, "_jst_today", lambda: _FrozenToday.today().date())
        monkeypatch.setattr(daily_fetch, "MARGIN_MIN_DAY_ROWS", 1)
        self.sleeps: list[float] = []
        monkeypatch.setattr(daily_fetch.time, "sleep", self.sleeps.append)

    @staticmethod
    def _cli(by_day: dict[str, list[dict]] | None = None) -> MagicMock:
        cli = MagicMock()
        cli.get_mkt_margin_interest.side_effect = lambda date_yyyymmdd: FakeDataFrame(
            (by_day or {}).get(date_yyyymmdd, [])
        )
        return cli

    @staticmethod
    def _asked(cli: MagicMock) -> list[str]:
        return [c.kwargs["date_yyyymmdd"] for c in cli.get_mkt_margin_interest.call_args_list]

    @staticmethod
    def _cache(conn, *days: str) -> None:
        rows = [{"Code": "13010", "Date": d} for d in days]
        _store_tier1(conn, "markets_margin_interest", rows, [("Code", "code"), ("Date", "date")])

    def test_asks_only_missing_weekdays(self, db_conn):
        self._cache(db_conn, "2026-08-10", "2026-08-11", "2026-08-13", "2026-08-14", "2026-08-17")
        row = {"Code": "13010", "Date": "2026-08-18 00:00:00", "PubDate": "2026-08-19 00:00:00"}
        cli = self._cli({"20260818": [row]})
        assert daily_fetch.fetch_margin_interest(cli, db_conn, "standard") == 1
        assert self._asked(cli) == ["20260812", "20260818", "20260819"]
        data = db_conn.execute(
            "SELECT data FROM markets_margin_interest WHERE date = '2026-08-18'"
        ).fetchone()[0]
        assert json.loads(data)["PubDate"] == "2026-08-19"

    def test_resumes_after_a_long_outage(self, db_conn):
        self._cache(db_conn, "2026-07-31")
        cli = self._cli()
        daily_fetch.fetch_margin_interest(cli, db_conn, "standard")
        assert self._asked(cli)[0] == "20260803"

    def test_backfill_covers_the_requested_days(self, db_conn):
        self._cache(db_conn, "2026-08-18")
        cli = self._cli()
        assert daily_fetch._run_backfill(cli, db_conn, ["margin_interest"], 6, "standard") == []
        # today - 6 (Thu 13th) through today, minus the cached 18th
        assert self._asked(cli) == ["20260813", "20260814", "20260817", "20260819"]

    def test_a_failing_day_does_not_block_newer_ones(self, db_conn):
        self._cache(db_conn, "2026-08-14")

        def answer(date_yyyymmdd):
            if date_yyyymmdd == "20260817":
                raise RuntimeError("500 Server Error")
            if date_yyyymmdd == "20260818":
                return FakeDataFrame([{"Code": "13010", "Date": "2026-08-18"}])
            return FakeDataFrame([])

        cli = MagicMock()
        cli.get_mkt_margin_interest.side_effect = answer
        with pytest.raises(RuntimeError, match="stored 1 rows, failed for 2026-08-17$"):
            daily_fetch.fetch_margin_interest(cli, db_conn, "standard")
        assert self._asked(cli)[-1] == "20260819"

    def test_a_failing_call_stops_early_and_fails_the_step(self, db_conn):
        cli = MagicMock()
        cli.get_mkt_margin_interest.side_effect = _FakeHTTPError(500)
        failed = daily_fetch._run_backfill(cli, db_conn, ["margin_interest"], 90, "standard")
        assert failed == ["margin_interest"]
        assert len(self._asked(cli)) == daily_fetch.SWEEP_MAX_CONSECUTIVE_ERRORS

    def test_a_403_ends_the_sweep_without_failing_the_step(self, db_conn, capsys):
        # A cache configured for a higher plan than the API key has
        cli = MagicMock()
        cli.get_mkt_margin_interest.side_effect = _FakeHTTPError(403)
        assert daily_fetch.fetch_margin_interest(cli, db_conn, "standard") == 0
        assert len(self._asked(cli)) == 1
        assert "not available on this subscription" in capsys.readouterr().out
        failed = daily_fetch._run_backfill(cli, db_conn, ["margin_interest"], 90, "standard")
        assert failed == []

    def test_a_403_after_an_answered_day_fails_the_step(self, db_conn):
        # The subscription covered the first day, so a later 403 is a real error
        row = {"Code": "13010", "Date": "2026-08-10 00:00:00", "PubDate": "2026-08-11 00:00:00"}
        cli = MagicMock()
        cli.get_mkt_margin_interest.side_effect = lambda date_yyyymmdd: (
            FakeDataFrame([row]) if date_yyyymmdd == "20260810" else _raise(_FakeHTTPError(403))
        )
        with pytest.raises(RuntimeError, match="stored 1 rows, failed for 2026-08-11"):
            daily_fetch.fetch_margin_interest(cli, db_conn, "standard")
        assert len(self._asked(cli)) == 1 + daily_fetch.SWEEP_MAX_CONSECUTIVE_ERRORS

    def test_a_403_on_a_free_endpoint_fails_the_step(self, db_conn):
        cli = MagicMock()
        cli.get_eq_valuation.side_effect = _FakeHTTPError(403)
        with pytest.raises(RuntimeError, match="failed for"):
            daily_fetch.fetch_valuation(cli, db_conn, "standard")

    def test_a_long_backfill_is_paced(self, db_conn):
        cli = self._cli()
        daily_fetch._run_backfill(cli, db_conn, ["margin_interest"], 90, "standard")
        calls = len(self._asked(cli))
        assert calls > 60
        assert self.sleeps == [daily_fetch.SWEEP_INTERVAL_SECONDS] * (calls - 1)

    def test_a_normal_run_is_not_paced(self, db_conn):
        daily_fetch.fetch_margin_interest(self._cli(), db_conn, "standard")
        assert self.sleeps == []

    def test_a_429_is_retried_after_a_wait(self, db_conn):
        self._cache(db_conn, "2026-08-10", "2026-08-11", "2026-08-12", "2026-08-13")
        self._cache(db_conn, "2026-08-14", "2026-08-17", "2026-08-18")
        limited = _FakeHTTPError(429)
        limited.response.headers = {}
        cli = MagicMock()
        cli.get_mkt_margin_interest.side_effect = [limited, limited, FakeDataFrame([])]
        assert daily_fetch.fetch_margin_interest(cli, db_conn, "standard") == 0
        assert self.sleeps == [5, 10]
