"""Tests for scripts/bulk_fetch_all.py."""

from __future__ import annotations

import json
import sqlite3
import sys
from pathlib import Path


sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "scripts"))
from bulk_fetch_all import ENDPOINTS, BulkFetcher  # noqa: E402

# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _make_fetcher(tmp_path: Path) -> BulkFetcher:
    """Return a BulkFetcher pointed at a temp DB (no real API calls)."""
    from jquants_mcp.config import Settings

    settings = Settings()
    settings.jquants_api_key = "dummy"
    return BulkFetcher(settings, tmp_path / "cache.db", dry_run=False)


def _conn_with_table(tmp_path: Path) -> sqlite3.Connection:
    conn = sqlite3.connect(str(tmp_path / "test.db"))
    conn.row_factory = sqlite3.Row
    conn.execute(
        "CREATE TABLE equities_bars_daily "
        "(code TEXT NOT NULL, date TEXT NOT NULL, adj_factor REAL, "
        "data TEXT, fetched_at REAL, PRIMARY KEY (code, date))"
    )
    return conn


# ---------------------------------------------------------------------------
# Tests for _import_csv_text with numeric_columns
# ---------------------------------------------------------------------------


class TestImportCsvTextNumericColumns:
    def test_adj_factor_stored_as_real(self, tmp_path):
        fetcher = _make_fetcher(tmp_path)
        conn = _conn_with_table(tmp_path)
        csv_text = "Code,Date,AdjFactor,C\n72030,2026-05-01,1.0,1500.0\n"
        fetcher._import_csv_text(
            csv_text,
            conn,
            "equities_bars_daily",
            [("Code", "code"), ("Date", "date")],
            numeric_columns=[("AdjFactor", "adj_factor")],
        )
        row = conn.execute("SELECT adj_factor FROM equities_bars_daily").fetchone()
        assert row is not None
        assert isinstance(row["adj_factor"], float)
        assert abs(row["adj_factor"] - 1.0) < 1e-9

    def test_empty_adj_factor_stored_as_null(self, tmp_path):
        fetcher = _make_fetcher(tmp_path)
        conn = _conn_with_table(tmp_path)
        csv_text = "Code,Date,AdjFactor,C\n72030,2026-05-01,,1500.0\n"
        fetcher._import_csv_text(
            csv_text,
            conn,
            "equities_bars_daily",
            [("Code", "code"), ("Date", "date")],
            numeric_columns=[("AdjFactor", "adj_factor")],
        )
        row = conn.execute("SELECT adj_factor FROM equities_bars_daily").fetchone()
        assert row is not None
        assert row["adj_factor"] is None

    def test_data_json_still_populated(self, tmp_path):
        fetcher = _make_fetcher(tmp_path)
        conn = _conn_with_table(tmp_path)
        csv_text = "Code,Date,AdjFactor,C\n72030,2026-05-01,2.0,3000.0\n"
        fetcher._import_csv_text(
            csv_text,
            conn,
            "equities_bars_daily",
            [("Code", "code"), ("Date", "date")],
            numeric_columns=[("AdjFactor", "adj_factor")],
        )
        row = conn.execute("SELECT data FROM equities_bars_daily").fetchone()
        data = json.loads(row["data"])
        assert data["AdjFactor"] == 2.0
        assert data["C"] == 3000.0

    def test_no_numeric_columns_unchanged_behaviour(self, tmp_path):
        fetcher = _make_fetcher(tmp_path)
        conn = sqlite3.connect(str(tmp_path / "t.db"))
        conn.execute(
            "CREATE TABLE t (code TEXT, date TEXT, data TEXT, fetched_at REAL, PRIMARY KEY (code, date))"
        )
        csv_text = "Code,Date,Val\n99840,2026-05-01,100\n"
        fetcher._import_csv_text(csv_text, conn, "t", [("Code", "code"), ("Date", "date")])
        row = conn.execute("SELECT code, date FROM t").fetchone()
        assert row[0] == "99840"
        assert row[1] == "2026-05-01"


# ---------------------------------------------------------------------------
# markets_short_sale_report: each calculation date is its own key
# ---------------------------------------------------------------------------


class TestShortSaleReportKeepsLatestCalc:
    _HEADER = "Code,DiscDate,CalcDate,SSName,ShrtPosToSO\n"

    def _conn(self, tmp_path: Path) -> sqlite3.Connection:
        from jquants_mcp.cache.schema import BULK_TABLES, generate_ddl

        conn = sqlite3.connect(str(tmp_path / "test.db"))
        conn.execute(
            generate_ddl("markets_short_sale_report", BULK_TABLES["markets_short_sale_report"])
        )
        return conn

    def _import(self, tmp_path: Path, conn: sqlite3.Connection, body: str) -> list[dict]:
        cfg = ENDPOINTS["short_sale_report"]
        _make_fetcher(tmp_path)._import_csv_text(
            self._HEADER + body,
            conn,
            cfg["table"],
            cfg["csv_key_map"],
            keep_latest_calc=cfg["keep_latest_calc"],
        )
        return [
            json.loads(r[0]) for r in conn.execute("SELECT data FROM markets_short_sale_report")
        ]

    def test_every_calc_date_of_a_day_is_kept(self, tmp_path):
        conn = self._conn(tmp_path)
        self._import(
            tmp_path,
            conn,
            "72030,2026-12-02,2026-11-30,A,0.012\n72030,2026-12-02,2026-11-27,A,0.020\n",
        )
        got = conn.execute(
            "SELECT calc_date, json_extract(data, '$.ShrtPosToSO') "
            "FROM markets_short_sale_report ORDER BY calc_date"
        ).fetchall()
        assert got == [("2026-11-27", 0.020), ("2026-11-30", 0.012)]

    def test_calc_date_is_stored_as_its_date_part(self, tmp_path):
        conn = self._conn(tmp_path)
        self._import(tmp_path, conn, "72030,2026-12-02,2026-11-30 00:00:00,A,0.012\n")
        assert conn.execute("SELECT calc_date FROM markets_short_sale_report").fetchall() == [
            ("2026-11-30",)
        ]

    def test_a_calc_date_tie_keeps_the_larger_ratio(self, tmp_path):
        rows = self._import(
            tmp_path,
            self._conn(tmp_path),
            "72030,2026-12-02,2026-11-30,A,0.020\n"
            "72030,2026-12-02,2026-11-30,A,0.012\n"
            "72030,2026-12-02,2026-11-30,A,\n",
        )
        assert [r["ShrtPosToSO"] for r in rows] == [0.020]

    def test_a_time_suffix_is_the_same_calc_date(self, tmp_path):
        """2026-11-30 00:00:00 ties with 2026-11-30, so the larger ratio wins."""
        rows = self._import(
            tmp_path,
            self._conn(tmp_path),
            "72030,2026-12-02,2026-11-30 00:00:00,A,0.012\n72030,2026-12-02,2026-11-30,A,0.020\n",
        )
        assert [r["ShrtPosToSO"] for r in rows] == [0.020]

    def test_a_corrected_reimport_overwrites_the_stored_row(self, tmp_path):
        conn = self._conn(tmp_path)
        self._import(tmp_path, conn, "72030,2026-12-02,2026-11-30,A,0.020\n")
        rows = self._import(tmp_path, conn, "72030,2026-12-02,2026-11-30,A,0.012\n")
        assert [r["ShrtPosToSO"] for r in rows] == [0.012]

    def test_other_endpoints_do_not_dedupe(self):
        assert [n for n, c in ENDPOINTS.items() if c.get("keep_latest_calc")] == [
            "short_sale_report"
        ]


# ---------------------------------------------------------------------------
# Tests for ENDPOINTS config
# ---------------------------------------------------------------------------


class TestEndpointsConfig:
    def test_equities_bars_daily_present(self):
        assert "equities_bars_daily" in ENDPOINTS

    def test_equities_bars_daily_api_path(self):
        assert ENDPOINTS["equities_bars_daily"]["api_path"] == "/equities/bars/daily"

    def test_equities_bars_daily_has_adj_factor_numeric_column(self):
        nc = ENDPOINTS["equities_bars_daily"].get("numeric_columns", [])
        assert ("AdjFactor", "adj_factor") in nc

    def test_all_endpoints_have_required_keys(self):
        for name, cfg in ENDPOINTS.items():
            assert "api_path" in cfg, f"{name} missing api_path"
            assert "table" in cfg, f"{name} missing table"
            assert "csv_key_map" in cfg, f"{name} missing csv_key_map"


def test_short_sale_endpoint_skips_a_table_with_the_old_primary_key(tmp_path, caplog):
    """bulk_fetch_all does not migrate; an old-PK table is left for the server to rebuild."""
    conn = sqlite3.connect(str(tmp_path / "old.db"))
    conn.execute(
        "CREATE TABLE markets_short_sale_report ("
        " code TEXT NOT NULL, disc_date TEXT NOT NULL, reporter_name TEXT NOT NULL,"
        " data TEXT NOT NULL, fetched_at REAL NOT NULL,"
        " PRIMARY KEY (code, disc_date, reporter_name))"
    )
    with caplog.at_level("ERROR"):
        assert _make_fetcher(tmp_path).fetch_endpoint("short_sale_report", conn) == -1
    assert "old primary key" in caplog.text
    cols = [c[1] for c in conn.execute("PRAGMA table_info(markets_short_sale_report)")]
    assert "calc_date" not in cols


def test_dry_run_lists_short_sale_files_even_on_the_old_primary_key(tmp_path):
    from jquants_mcp.config import Settings

    conn = sqlite3.connect(str(tmp_path / "old.db"))
    conn.execute(
        "CREATE TABLE markets_short_sale_report ("
        " code TEXT NOT NULL, disc_date TEXT NOT NULL, reporter_name TEXT NOT NULL,"
        " data TEXT NOT NULL, fetched_at REAL NOT NULL,"
        " PRIMARY KEY (code, disc_date, reporter_name))"
    )
    settings = Settings()
    settings.jquants_api_key = "dummy"
    fetcher = BulkFetcher(settings, tmp_path / "cache.db", dry_run=True)
    calls = []
    fetcher._api_get = lambda client, path, params: calls.append(path) or {"data": []}
    assert fetcher.fetch_endpoint("short_sale_report", conn) == 0
    assert calls == ["/bulk/list"]
