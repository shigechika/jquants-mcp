"""Tests for cache schema consistency.

Ensures the single-source-of-truth schema (schema.py) is valid,
covers all consumers, and forbids legacy columns like 'plan'.
"""

from __future__ import annotations

import sqlite3
import sys
from pathlib import Path
from unittest.mock import MagicMock

from jquants_mcp.cache.schema import (
    ALL_TABLE_NAMES,
    BULK_TABLES,
    RESPONSE_CACHE_DDL,
    TIER1_KEY_COLUMNS,
    TIER1_TABLES,
    all_ddl,
    generate_ddl,
)
from jquants_mcp.cache.store import CacheStore

# daily_fetch.py depends on jquantsapi (not in this venv) — mock it
sys.modules.setdefault("jquantsapi", MagicMock())

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "scripts"))
from daily_fetch import _DAILY_FETCH_TABLES, _ensure_tables as df_ensure_tables  # noqa: E402


# ============================================================
# Forbidden column check
# ============================================================

_FORBIDDEN_COLUMNS = {"plan"}


class TestForbiddenColumns:
    """Ensure legacy columns like 'plan' never appear in schema definitions."""

    def test_no_plan_in_tier1_tables(self):
        for name, schema in TIER1_TABLES.items():
            col_names = {part.strip().split()[0] for part in schema["key_columns"].split(",")}
            assert not col_names & _FORBIDDEN_COLUMNS, (
                f"TIER1_TABLES[{name!r}] key_columns contains forbidden column(s): "
                f"{col_names & _FORBIDDEN_COLUMNS}"
            )
            if schema.get("extra_columns"):
                extra_names = {
                    part.strip().split()[0] for part in schema["extra_columns"].split(",")
                }
                assert not extra_names & _FORBIDDEN_COLUMNS, (
                    f"TIER1_TABLES[{name!r}] extra_columns contains forbidden column(s)"
                )

    def test_no_plan_in_bulk_tables(self):
        for name, schema in BULK_TABLES.items():
            col_names = {part.strip().split()[0] for part in schema["key_columns"].split(",")}
            assert not col_names & _FORBIDDEN_COLUMNS, (
                f"BULK_TABLES[{name!r}] key_columns contains forbidden column(s)"
            )

    def test_no_plan_in_generated_ddl(self):
        """Generated DDL must not contain 'plan' column."""
        for name, ddl in all_ddl().items():
            assert "plan " not in ddl.lower(), f"DDL for {name!r} contains 'plan'"

    def test_no_plan_in_actual_tables(self, tmp_path: Path):
        """Tables created by CacheStore must not have a 'plan' column."""
        store = CacheStore(tmp_path / "test.db", default_plan="standard")
        conn = store._ensure_connection()
        assert conn is not None

        for table_name in TIER1_TABLES:
            cols = conn.execute(f"PRAGMA table_info({table_name})").fetchall()
            col_names = {c[1] for c in cols}
            assert "plan" not in col_names, f"Table {table_name!r} has forbidden 'plan' column"
        store.close()


# ============================================================
# DDL validity
# ============================================================


class TestDDLValidity:
    """Ensure all generated DDL is valid SQLite."""

    def test_all_ddl_is_valid_sql(self):
        conn = sqlite3.connect(":memory:")
        for name, ddl in all_ddl().items():
            conn.execute(ddl)
            rows = conn.execute(
                "SELECT name FROM sqlite_master WHERE type='table' AND name=?",
                (name,),
            ).fetchall()
            assert len(rows) == 1, f"Table {name!r} was not created"

    def test_response_cache_ddl_is_valid(self):
        conn = sqlite3.connect(":memory:")
        conn.execute(RESPONSE_CACHE_DDL)
        rows = conn.execute(
            "SELECT name FROM sqlite_master WHERE type='table' AND name='response_cache'"
        ).fetchall()
        assert len(rows) == 1


# ============================================================
# Schema consistency across entry points
# ============================================================


def _get_table_schema(conn: sqlite3.Connection, table: str) -> list[tuple]:
    """Return column schema as [(name, type, notnull, pk_index), ...]."""
    info = conn.execute(f"PRAGMA table_info({table})").fetchall()
    return [(r[1], r[2], r[3], r[5]) for r in info]


class TestSchemaConsistency:
    """Tables created by different entry points must have identical schemas."""

    def test_store_matches_schema_py(self, tmp_path: Path):
        """CacheStore creates tables identical to generate_ddl() output."""
        # Reference: create via generate_ddl
        ref_conn = sqlite3.connect(":memory:")
        for name, schema in TIER1_TABLES.items():
            ref_conn.execute(generate_ddl(name, schema))

        # Actual: create via CacheStore
        store = CacheStore(tmp_path / "test.db", default_plan="free")
        store_conn = store._ensure_connection()
        assert store_conn is not None

        for name in TIER1_TABLES:
            expected = _get_table_schema(ref_conn, name)
            actual = _get_table_schema(store_conn, name)
            assert actual == expected, (
                f"Schema mismatch for {name!r}: expected {expected}, got {actual}"
            )
        store.close()

    def test_daily_fetch_matches_schema_py(self, tmp_path: Path):
        """daily_fetch._ensure_tables creates tables identical to schema.py."""
        ref_conn = sqlite3.connect(":memory:")
        for name in _DAILY_FETCH_TABLES:
            ref_conn.execute(generate_ddl(name, TIER1_TABLES[name]))

        test_conn = sqlite3.connect(str(tmp_path / "df_test.db"))
        test_conn.execute("PRAGMA journal_mode=WAL")
        df_ensure_tables(test_conn)

        for name in _DAILY_FETCH_TABLES:
            expected = _get_table_schema(ref_conn, name)
            actual = _get_table_schema(test_conn, name)
            assert actual == expected, f"daily_fetch schema mismatch for {name!r}"
        test_conn.close()


# ============================================================
# Coverage checks
# ============================================================


class TestCoverage:
    """Ensure schema.py covers all consumers."""

    def test_daily_fetch_tables_are_in_tier1(self):
        """All tables used by daily_fetch.py exist in TIER1_TABLES."""
        for t in _DAILY_FETCH_TABLES:
            assert t in TIER1_TABLES, f"{t!r} not found in TIER1_TABLES"

    def test_bulk_ddl_covers_all_endpoints(self):
        """all_ddl() covers every table referenced by bulk_fetch_all.py."""
        from bulk_fetch_all import ENDPOINTS

        ddl_keys = set(all_ddl().keys())
        for ep_info in ENDPOINTS.values():
            table = ep_info["table"]
            assert table in ddl_keys, f"Missing DDL for bulk table {table!r}"

    def test_tier1_key_columns_consistent(self):
        """TIER1_KEY_COLUMNS matches TIER1_TABLES."""
        for table, expected_keys in TIER1_KEY_COLUMNS.items():
            actual_keys = frozenset(
                part.strip().split()[0] for part in TIER1_TABLES[table]["key_columns"].split(",")
            )
            assert actual_keys == expected_keys

    def test_all_table_names_complete(self):
        """ALL_TABLE_NAMES includes all Tier 1 tables + response_cache + screener_results."""
        expected = frozenset(TIER1_TABLES.keys()) | {"response_cache", "screener_results"}
        assert ALL_TABLE_NAMES == expected


# ---------------------------------------------------------------------------
# migrate_short_sale_calc_date_pk (user_version 7)
# ---------------------------------------------------------------------------


class TestMigrateShortSaleCalcDatePk:
    _OLD_DDL = (
        "CREATE TABLE markets_short_sale_report ("
        " code TEXT NOT NULL, disc_date TEXT NOT NULL, reporter_name TEXT NOT NULL,"
        " data TEXT NOT NULL, fetched_at REAL NOT NULL,"
        " PRIMARY KEY (code, disc_date, reporter_name))"
    )

    def _old_table(self, version: int = 6):
        import json
        import sqlite3

        conn = sqlite3.connect(":memory:")
        conn.execute(self._OLD_DDL)
        conn.executemany(
            "INSERT INTO markets_short_sale_report VALUES (?, ?, ?, ?, ?)",
            [
                ("72030", "2026-12-02", "A", json.dumps({"CalcDate": "2026-11-30"}), 1.0),
                ("72030", "2026-12-02", "B", json.dumps({"CalcDate": "2026-11-30 00:00:00"}), 2.0),
                ("67580", "2021-12-28", "C", json.dumps({}), 3.0),
            ],
        )
        conn.execute(f"PRAGMA user_version = {version}")
        conn.commit()
        return conn

    @staticmethod
    def _pk(conn) -> list[str]:
        cols = conn.execute("PRAGMA table_info(markets_short_sale_report)").fetchall()
        return [c[1] for c in sorted((c for c in cols if c[5] > 0), key=lambda c: c[5])]

    def test_old_pk_is_rebuilt_with_calc_date(self):
        from jquants_mcp.cache.schema import migrate_short_sale_calc_date_pk

        conn = self._old_table()
        migrate_short_sale_calc_date_pk(conn)
        assert self._pk(conn) == ["code", "disc_date", "reporter_name", "calc_date"]
        rows = conn.execute(
            "SELECT code, reporter_name, calc_date, fetched_at FROM markets_short_sale_report "
            "ORDER BY code, reporter_name"
        ).fetchall()
        assert rows == [
            ("67580", "C", "", 3.0),
            ("72030", "A", "2026-11-30", 1.0),
            ("72030", "B", "2026-11-30", 2.0),
        ]
        assert conn.execute("PRAGMA user_version").fetchone()[0] == 7
        indexes = {r[1] for r in conn.execute("PRAGMA index_list(markets_short_sale_report)")}
        assert "idx_mssr_disc_date" in indexes
        # a second calculation date of the same day now fits
        conn.execute(
            "INSERT INTO markets_short_sale_report VALUES (?, ?, ?, ?, ?, ?)",
            ("72030", "2026-12-02", "A", "2026-11-27", "{}", 4.0),
        )

    def test_is_idempotent(self):
        from jquants_mcp.cache.schema import migrate_short_sale_calc_date_pk

        conn = self._old_table()
        migrate_short_sale_calc_date_pk(conn)
        migrate_short_sale_calc_date_pk(conn)
        assert conn.execute("SELECT COUNT(*) FROM markets_short_sale_report").fetchone()[0] == 3
        assert conn.execute("PRAGMA user_version").fetchone()[0] == 7

    def test_runs_on_an_old_table_even_at_version_7(self):
        """The PK decides, not user_version: an old-DDL table re-created later is migrated."""
        from jquants_mcp.cache.schema import migrate_short_sale_calc_date_pk

        conn = self._old_table(version=7)
        migrate_short_sale_calc_date_pk(conn)
        assert "calc_date" in self._pk(conn)
        assert conn.execute("PRAGMA user_version").fetchone()[0] == 7

    def test_new_table_only_bumps_the_version(self):
        import sqlite3

        from jquants_mcp.cache.schema import (
            BULK_TABLES,
            generate_ddl,
            migrate_short_sale_calc_date_pk,
        )

        conn = sqlite3.connect(":memory:")
        conn.execute(
            generate_ddl("markets_short_sale_report", BULK_TABLES["markets_short_sale_report"])
        )
        conn.execute("PRAGMA user_version = 6")
        migrate_short_sale_calc_date_pk(conn)
        assert "calc_date" in self._pk(conn)
        assert conn.execute("PRAGMA user_version").fetchone()[0] == 7

    def test_absent_table_stays_absent(self):
        import sqlite3

        from jquants_mcp.cache.schema import migrate_short_sale_calc_date_pk

        conn = sqlite3.connect(":memory:")
        conn.execute("PRAGMA user_version = 6")
        migrate_short_sale_calc_date_pk(conn)
        tables = {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        assert "markets_short_sale_report" not in tables
        assert conn.execute("PRAGMA user_version").fetchone()[0] == 7

    def test_version_is_never_lowered(self):
        from jquants_mcp.cache.schema import migrate_short_sale_calc_date_pk

        conn = self._old_table(version=9)
        migrate_short_sale_calc_date_pk(conn)
        assert conn.execute("PRAGMA user_version").fetchone()[0] == 9

    def test_version_is_not_raised_past_pending_fins_migrations(self):
        """At version < 6 the fins migrations have not run; stamping 7 would skip them."""
        from jquants_mcp.cache.schema import migrate_short_sale_calc_date_pk

        conn = self._old_table(version=2)
        migrate_short_sale_calc_date_pk(conn)
        assert "calc_date" in self._pk(conn)
        assert conn.execute("PRAGMA user_version").fetchone()[0] == 2

    def test_a_failed_rebuild_is_rolled_back_without_raising(self, monkeypatch, caplog):
        from jquants_mcp.cache import schema

        conn = self._old_table()
        monkeypatch.setattr(schema, "SHORT_SALE_DISC_DATE_INDEX_DDL", "CREATE INDEX broken")
        with caplog.at_level("WARNING"):
            schema.migrate_short_sale_calc_date_pk(conn)
        assert "calc_date PK failed" in caplog.text
        assert self._pk(conn) == ["code", "disc_date", "reporter_name"]
        assert conn.execute("SELECT COUNT(*) FROM markets_short_sale_report").fetchone()[0] == 3
        assert conn.execute("PRAGMA user_version").fetchone()[0] == 6


def test_short_sale_migration_returns_when_another_process_holds_the_lock(tmp_path, caplog):
    import json

    from jquants_mcp.cache.schema import migrate_short_sale_calc_date_pk

    db = tmp_path / "c.db"
    setup = sqlite3.connect(str(db))
    setup.execute(TestMigrateShortSaleCalcDatePk._OLD_DDL)
    setup.execute(
        "INSERT INTO markets_short_sale_report VALUES (?, ?, ?, ?, ?)",
        ("72030", "2026-12-02", "A", json.dumps({"CalcDate": "2026-11-30"}), 1.0),
    )
    setup.execute("PRAGMA user_version = 6")
    setup.commit()
    holder = sqlite3.connect(str(db))
    holder.execute("BEGIN IMMEDIATE")
    try:
        conn = sqlite3.connect(str(db), timeout=0.1)
        with caplog.at_level("WARNING"):
            migrate_short_sale_calc_date_pk(conn)
        assert "skipped for now" in caplog.text
        pk = [c[1] for c in conn.execute("PRAGMA table_info(markets_short_sale_report)") if c[5]]
        assert "calc_date" not in pk
    finally:
        holder.rollback()
    migrate_short_sale_calc_date_pk(conn)
    pk = [c[1] for c in conn.execute("PRAGMA table_info(markets_short_sale_report)") if c[5]]
    assert "calc_date" in pk


class TestShortSaleFullHistoryMark:
    def test_set_and_get(self):
        from jquants_mcp.cache.schema import (
            BULK_TABLES,
            generate_ddl,
            get_short_sale_full_history_from,
            set_short_sale_full_history_from,
        )

        conn = sqlite3.connect(":memory:")
        assert get_short_sale_full_history_from(conn) is None
        conn.execute(
            generate_ddl("markets_short_sale_report", BULK_TABLES["markets_short_sale_report"])
        )
        set_short_sale_full_history_from(conn, "2022-01-04 00:00:00")
        conn.commit()
        assert get_short_sale_full_history_from(conn) == "2022-01-04"

    def test_refused_on_the_old_key(self):
        import pytest

        from jquants_mcp.cache.schema import set_short_sale_full_history_from

        conn = sqlite3.connect(":memory:")
        conn.execute(TestMigrateShortSaleCalcDatePk._OLD_DDL)
        with pytest.raises(ValueError):
            set_short_sale_full_history_from(conn, "2022-01-04")

    def test_migration_clears_a_stale_mark(self):
        from jquants_mcp.cache.schema import (
            CACHE_META_DDL,
            SHORT_SALE_FULL_FROM_KEY,
            get_short_sale_full_history_from,
            migrate_short_sale_calc_date_pk,
        )

        conn = TestMigrateShortSaleCalcDatePk()._old_table()
        conn.execute(CACHE_META_DDL)
        conn.execute(
            "INSERT INTO cache_meta VALUES (?, ?)", (SHORT_SALE_FULL_FROM_KEY, "2022-01-04")
        )
        conn.commit()
        migrate_short_sale_calc_date_pk(conn)
        assert get_short_sale_full_history_from(conn) is None


def test_a_mark_on_an_old_key_table_is_not_trusted():
    from jquants_mcp.cache.schema import (
        CACHE_META_DDL,
        SHORT_SALE_FULL_FROM_KEY,
        get_short_sale_full_history_from,
    )

    conn = sqlite3.connect(":memory:")
    conn.execute(TestMigrateShortSaleCalcDatePk._OLD_DDL)
    conn.execute(CACHE_META_DDL)
    conn.execute("INSERT INTO cache_meta VALUES (?, ?)", (SHORT_SALE_FULL_FROM_KEY, "2022-01-04"))
    assert get_short_sale_full_history_from(conn) is None
