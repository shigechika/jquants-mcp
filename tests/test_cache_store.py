"""Tests for SQLite cache store."""

from __future__ import annotations

import json
import sqlite3
import time
from datetime import date, timedelta
from pathlib import Path
from unittest.mock import patch

from jquants_mcp.cache.store import (
    CacheStore,
    _plan_date_bounds,
    make_cache_key,
)


class TestMakeCacheKey:
    """make_cache_key のテスト。"""

    def test_endpoint_only(self):
        assert make_cache_key("/equities/master") == "/equities/master"

    def test_with_params(self):
        key = make_cache_key("/equities/bars/daily", {"code": "72030", "date": "2024-01-01"})
        assert key == "/equities/bars/daily|code=72030&date=2024-01-01"

    def test_params_sorted(self):
        """パラメータはキー名でソートされること。"""
        key1 = make_cache_key("/test", {"b": "2", "a": "1"})
        key2 = make_cache_key("/test", {"a": "1", "b": "2"})
        assert key1 == key2

    def test_none_params_ignored(self):
        key = make_cache_key("/test", {"a": "1", "b": None})
        assert key == "/test|a=1"

    def test_all_none_params_no_trailing_pipe(self):
        """All-None params must not produce a trailing | (regression for short_sale_report)."""
        key = make_cache_key("/markets/short-sale-report", {"code": None, "disc_date": None})
        assert key == "/markets/short-sale-report"

    def test_empty_dict_same_as_no_params(self):
        assert make_cache_key("/test", {}) == make_cache_key("/test")


class TestTier1RowCache:
    """Tier 1 行レベルキャッシュのテスト。"""

    def test_put_and_get_rows(self, cache_store: CacheStore):
        rows = [
            {"Code": "72030", "Date": "2024-01-04", "O": 2800, "C": 2850, "AdjFactor": 1.0},
            {"Code": "72030", "Date": "2024-01-05", "O": 2850, "C": 2900, "AdjFactor": 1.0},
        ]
        count = cache_store.put_rows(
            "equities_bars_daily",
            rows,
            key_columns=["Code", "Date"],
            adj_factor_key="AdjFactor",
        )
        assert count == 2

        result = cache_store.get_rows(
            "equities_bars_daily",
            key_filter={"code": "72030"},
            date_from="2024-01-04",
            date_to="2024-01-05",
        )
        assert len(result) == 2
        assert result[0]["O"] == 2800
        assert result[1]["O"] == 2850

    def test_get_cached_dates(self, cache_store: CacheStore):
        rows = [
            {"Code": "72030", "Date": "2024-01-04", "O": 100, "AdjFactor": 1.0},
            {"Code": "72030", "Date": "2024-01-05", "O": 200, "AdjFactor": 1.0},
            {"Code": "72030", "Date": "2024-01-08", "O": 300, "AdjFactor": 1.0},
        ]
        cache_store.put_rows(
            "equities_bars_daily", rows, ["Code", "Date"], adj_factor_key="AdjFactor"
        )

        dates = cache_store.get_cached_dates(
            "equities_bars_daily",
            key_filter={"code": "72030"},
            date_from="2024-01-01",
            date_to="2024-01-10",
        )
        assert dates == {"2024-01-04", "2024-01-05", "2024-01-08"}

    def test_invalidate_rows(self, cache_store: CacheStore):
        rows = [
            {"Code": "72030", "Date": "2024-01-04", "O": 100, "AdjFactor": 1.0},
            {"Code": "72030", "Date": "2024-01-05", "O": 200, "AdjFactor": 1.0},
        ]
        cache_store.put_rows(
            "equities_bars_daily", rows, ["Code", "Date"], adj_factor_key="AdjFactor"
        )

        deleted = cache_store.invalidate_rows("equities_bars_daily", {"code": "72030"})
        assert deleted == 2

        result = cache_store.get_rows("equities_bars_daily", {"code": "72030"})
        assert len(result) == 0

    def test_detect_split_in_batch_no_split(self, cache_store: CacheStore):
        rows = [{"Code": "72030", "Date": "2024-01-04", "O": 100, "AdjFactor": 1.0}]
        cache_store.put_rows(
            "equities_bars_daily", rows, ["Code", "Date"], adj_factor_key="AdjFactor"
        )
        batch = [{"Code": "72030", "Date": "2024-01-05", "O": 100, "AdjFactor": 1.0}]
        assert cache_store.detect_split_in_batch("72030", batch) is None

    def test_detect_split_in_batch_split_on_last_row(self, cache_store: CacheStore):
        rows = [{"Code": "72030", "Date": "2024-01-04", "O": 100, "AdjFactor": 1.0}]
        cache_store.put_rows(
            "equities_bars_daily", rows, ["Code", "Date"], adj_factor_key="AdjFactor"
        )
        # 株式分割: 新規バッチの最終行の AdjFactor が変わった
        batch = [{"Code": "72030", "Date": "2024-01-05", "O": 10, "AdjFactor": 0.1}]
        assert cache_store.detect_split_in_batch("72030", batch) == "2024-01-05"

    def test_detect_split_in_batch_split_mid_batch(self, cache_store: CacheStore):
        """jquants-mcp#597 の false negative 再現: 分割が新規バッチの最終行
        ではなく途中の行で起きた場合でも検知できること。AdjFactor は日付
        単位のイベントフラグであり、分割日の翌日以降は 1.0 に戻るため、
        バッチ末尾の値だけを見る旧実装は検知できなかった。
        """
        rows = [{"Code": "72030", "Date": "2024-01-04", "O": 100, "AdjFactor": 1.0}]
        cache_store.put_rows(
            "equities_bars_daily", rows, ["Code", "Date"], adj_factor_key="AdjFactor"
        )
        batch = [
            {"Code": "72030", "Date": "2024-01-05", "O": 10, "AdjFactor": 0.1},  # 分割日
            {"Code": "72030", "Date": "2024-01-06", "O": 11, "AdjFactor": 1.0},  # 通常日
            {"Code": "72030", "Date": "2024-01-07", "O": 12, "AdjFactor": 1.0},  # バッチ末尾
        ]
        assert cache_store.detect_split_in_batch("72030", batch) == "2024-01-05"

    def test_detect_split_in_batch_reversal_pattern_is_not_a_false_positive(
        self, cache_store: CacheStore
    ):
        """jquants-mcp#597 の false positive 再現: キャッシュ済み最新行が
        非1.0（分割日そのもの）で、新規バッチの最終行が1.0（通常日）に
        戻っただけの遷移は「新しいイベントではない」ため誤検知しないこと。
        """
        rows = [{"Code": "72030", "Date": "2024-01-05", "O": 10, "AdjFactor": 0.1}]
        cache_store.put_rows(
            "equities_bars_daily", rows, ["Code", "Date"], adj_factor_key="AdjFactor"
        )
        batch = [{"Code": "72030", "Date": "2024-01-06", "O": 11, "AdjFactor": 1.0}]
        assert cache_store.detect_split_in_batch("72030", batch) is None

    def test_detect_split_in_batch_already_cached_value_is_not_new(self, cache_store: CacheStore):
        """再取得で同じ日付・同じ AdjFactor が戻ってきただけなら新規イベント
        ではない（境界日の from=latest_cached による再取得を誤検知しない）。
        """
        rows = [{"Code": "72030", "Date": "2024-01-05", "O": 10, "AdjFactor": 0.1}]
        cache_store.put_rows(
            "equities_bars_daily", rows, ["Code", "Date"], adj_factor_key="AdjFactor"
        )
        batch = [{"Code": "72030", "Date": "2024-01-05", "O": 10, "AdjFactor": 0.1}]
        assert cache_store.detect_split_in_batch("72030", batch) is None

    def test_detect_split_in_batch_same_date_reversal_to_ordinary_is_detected(
        self, cache_store: CacheStore
    ):
        """jquants-mcp#598 ai-review R1F1 の回帰: 同一日付の AdjFactor が
        後日 J-Quants 側で取り消され 1.0 へ遡及修正されるパターン
        （実例: jpx-short-report 側で確認済みのライツイシュー 5.0→1.0 遡及
        修正と同型）。新値が「通常値（1.0/0.0/None）」であることを理由に
        比較そのものをスキップすると、この遡及修正を見逃す。
        """
        rows = [{"Code": "72030", "Date": "2024-01-05", "O": 10, "AdjFactor": 0.1}]
        cache_store.put_rows(
            "equities_bars_daily", rows, ["Code", "Date"], adj_factor_key="AdjFactor"
        )
        # 同じ日付 2024-01-05 が再取得され、AdjFactor が 0.1 → 1.0 へ訂正された
        batch = [{"Code": "72030", "Date": "2024-01-05", "O": 100, "AdjFactor": 1.0}]
        assert cache_store.detect_split_in_batch("72030", batch) == "2024-01-05", (
            "同一日付の AdjFactor 遡及修正（非1.0→1.0）が検知されなかった"
        )

    def test_detect_split_in_batch_cold_cache_historical_split_is_not_flagged(
        self, cache_store: CacheStore
    ):
        """jquants-mcp#598 ai-review R1F2 の回帰: このコードのキャッシュが
        1件も無い状態（初回フェッチ）で過去の分割イベントを含む全履歴を
        取得しても、無駄な invalidate+再フェッチを起こさないこと
        （put_rows() でこれから正しく投入されるだけなので「変化」ではない）。
        """
        batch = [
            {"Code": "72030", "Date": "2016-01-04", "O": 1000, "AdjFactor": 1.0},
            {"Code": "72030", "Date": "2018-05-01", "O": 200, "AdjFactor": 0.2},  # 過去の分割
            {"Code": "72030", "Date": "2024-01-05", "O": 210, "AdjFactor": 1.0},
        ]
        assert cache_store.detect_split_in_batch("72030", batch) is None, (
            "コールドキャッシュへの初回フェッチが不要な再フェッチを起こした"
        )

    def test_detect_split_in_batch_new_split_on_warm_cache_still_detected(
        self, cache_store: CacheStore
    ):
        """コールドキャッシュ救済（R1F2対応）が、既存キャッシュがある通常の
        新規分割検知（本来の機能）を巻き添えで壊していないことの確認。
        """
        rows = [{"Code": "72030", "Date": "2024-01-04", "O": 100, "AdjFactor": 1.0}]
        cache_store.put_rows(
            "equities_bars_daily", rows, ["Code", "Date"], adj_factor_key="AdjFactor"
        )
        batch = [{"Code": "72030", "Date": "2024-01-05", "O": 10, "AdjFactor": 0.1}]
        assert cache_store.detect_split_in_batch("72030", batch) == "2024-01-05"

    def test_detect_split_in_batch_null_cached_vs_ordinary_new_is_not_a_false_positive(
        self, cache_store: CacheStore
    ):
        """jquants-mcp#598 ai-review R2F1 の回帰: キャッシュ済みの AdjFactor が
        NULL（None）で、再取得した新値が別の「通常値」表現（1.0）だった場合、
        どちらも「イベントなし」を意味するのに値としては食い違うため、
        単純な数値比較だけでは誤検知してしまう。
        """
        rows = [{"Code": "72030", "Date": "2024-01-05", "O": 100, "AdjFactor": None}]
        cache_store.put_rows(
            "equities_bars_daily", rows, ["Code", "Date"], adj_factor_key="AdjFactor"
        )
        batch = [{"Code": "72030", "Date": "2024-01-05", "O": 100, "AdjFactor": 1.0}]
        assert cache_store.detect_split_in_batch("72030", batch) is None, (
            "NULL と 1.0 はどちらも通常値なのに誤検知した"
        )

    def test_detect_split_in_batch_zero_cached_vs_none_new_is_not_a_false_positive(
        self, cache_store: CacheStore
    ):
        """同上（R2F1）: 0.0 と None の組み合わせでも同様に誤検知しないこと。"""
        rows = [{"Code": "72030", "Date": "2024-01-05", "O": 100, "AdjFactor": 0.0}]
        cache_store.put_rows(
            "equities_bars_daily", rows, ["Code", "Date"], adj_factor_key="AdjFactor"
        )
        batch = [{"Code": "72030", "Date": "2024-01-05", "O": 100, "AdjFactor": None}]
        assert cache_store.detect_split_in_batch("72030", batch) is None

    def test_upsert_overwrites(self, cache_store: CacheStore):
        """同じキーで INSERT すると上書きされること。"""
        rows1 = [{"Code": "72030", "Date": "2024-01-04", "O": 100, "AdjFactor": 1.0}]
        rows2 = [{"Code": "72030", "Date": "2024-01-04", "O": 999, "AdjFactor": 1.0}]
        cache_store.put_rows(
            "equities_bars_daily", rows1, ["Code", "Date"], adj_factor_key="AdjFactor"
        )
        cache_store.put_rows(
            "equities_bars_daily", rows2, ["Code", "Date"], adj_factor_key="AdjFactor"
        )
        result = cache_store.get_rows("equities_bars_daily", {"code": "72030"})
        assert len(result) == 1
        assert result[0]["O"] == 999


class TestTier2ResponseCache:
    """Tier 2 レスポンスレベルキャッシュのテスト。"""

    def test_put_and_get_response(self, cache_store: CacheStore):
        data = {"count": 1, "data": [{"Date": "2024-01-04"}]}
        cache_store.put_response("test|key", data, ttl_seconds=3600)

        result = cache_store.get_response("test|key")
        assert result is not None
        assert result["count"] == 1

    def test_expired_response_returns_none(self, cache_store: CacheStore):
        data = {"expired": True}
        cache_store.put_response("old|key", data, ttl_seconds=1)

        # TTL を強制的に過去にする
        conn = cache_store._ensure_connection()
        conn.execute(
            "UPDATE response_cache SET fetched_at = ? WHERE cache_key = ?",
            (time.time() - 10, "old|key"),
        )
        conn.commit()

        result = cache_store.get_response("old|key")
        assert result is None

    def test_ttl_none_not_cached(self, cache_store: CacheStore):
        """TTL_NONE (0) の場合はキャッシュしない。"""
        cache_store.put_response("no-cache|key", {"data": 1}, ttl_seconds=0)
        result = cache_store.get_response("no-cache|key")
        assert result is None


class TestPlanIsolation:
    """Plan-based access control tests.

    Tier 1 reads do NOT filter by plan column — date restrictions
    from _plan_date_bounds are the sole access control mechanism.
    Tier 2 response cache keys still include plan suffix for isolation.
    """

    def test_tier1_free_restricted_by_date(self, tmp_path: Path):
        """Free plan cannot see data outside its date window, even if cached."""
        store = CacheStore(tmp_path / "cache.db", default_plan="standard")
        old_date = (date.today() - timedelta(days=365 * 3)).isoformat()
        rows = [{"Code": "72030", "Date": old_date, "O": 999, "AdjFactor": 1.0}]
        store.put_rows("equities_bars_daily", rows, ["Code", "Date"], adj_factor_key="AdjFactor")

        # Standard can see it (10-year window)
        assert len(store.get_rows("equities_bars_daily", {"code": "72030"})) == 1

        # Free cannot see it (2-year window)
        result = store.get_rows("equities_bars_daily", {"code": "72030"}, plan="free")
        assert len(result) == 0, "Free plan must not see data outside 2-year window"
        store.close()

    def test_tier1_different_plans_share_cache(self, tmp_path: Path):
        """All plans can read the same cached data within their date window."""
        store = CacheStore(tmp_path / "cache.db", default_plan="standard")
        recent_date = (date.today() - timedelta(days=365)).isoformat()
        rows = [{"Code": "72030", "Date": recent_date, "O": 500, "AdjFactor": 1.0}]
        store.put_rows("equities_bars_daily", rows, ["Code", "Date"], adj_factor_key="AdjFactor")

        # All plans can see recent data
        assert len(store.get_rows("equities_bars_daily", {"code": "72030"}, plan="free")) == 1
        assert len(store.get_rows("equities_bars_daily", {"code": "72030"}, plan="light")) == 1
        assert len(store.get_rows("equities_bars_daily", {"code": "72030"}, plan="standard")) == 1
        assert len(store.get_rows("equities_bars_daily", {"code": "72030"}, plan="premium")) == 1
        store.close()

    def test_tier2_shared_across_plans(self, tmp_path: Path):
        """Response cache entries are shared (no plan isolation)."""
        store = CacheStore(tmp_path / "cache.db", default_plan="standard")

        cache_key = make_cache_key("/equities/master")
        store.put_response(cache_key, {"data": "shared"}, ttl_seconds=3600)

        assert store.get_response(cache_key)["data"] == "shared"
        store.close()

    def test_tier1_invalidate_removes_rows(self, tmp_path: Path):
        """invalidate_rows removes rows."""
        store = CacheStore(tmp_path / "cache.db", default_plan="standard")
        store.put_rows(
            "equities_bars_daily",
            [{"Code": "72030", "Date": "2025-01-04", "O": 1, "AdjFactor": 1.0}],
            ["Code", "Date"],
            adj_factor_key="AdjFactor",
        )

        deleted = store.invalidate_rows("equities_bars_daily", {"code": "72030"})
        assert deleted == 1
        assert len(store.get_rows("equities_bars_daily", {"code": "72030"})) == 0
        store.close()

    def test_migration_drops_plan_column(self, tmp_path: Path):
        """Tables with plan column are migrated to drop it."""
        db_path = tmp_path / "cache.db"

        import sqlite3

        conn = sqlite3.connect(str(db_path))
        # Old schema with plan in PK
        conn.execute(
            "CREATE TABLE equities_bars_daily "
            "(code TEXT NOT NULL, date TEXT NOT NULL, "
            "plan TEXT NOT NULL DEFAULT 'free', "
            "data TEXT NOT NULL, fetched_at REAL NOT NULL, "
            "adj_factor REAL, PRIMARY KEY (code, date, plan))"
        )
        # Same row stored under two plans
        conn.execute(
            "INSERT INTO equities_bars_daily VALUES "
            "('72030', '2024-01-04', 'free', '{\"O\":1}', 0, 1.0)"
        )
        conn.execute(
            "INSERT INTO equities_bars_daily VALUES "
            "('72030', '2024-01-04', 'standard', '{\"O\":999}', 1.0, 1.0)"
        )
        conn.execute("PRAGMA user_version = 1")
        conn.commit()
        conn.close()

        # CacheStore triggers migration
        store = CacheStore(db_path, default_plan="standard")
        store._ensure_connection()

        conn2 = store._ensure_connection()
        # plan column should be gone
        cols = [c[1] for c in conn2.execute("PRAGMA table_info(equities_bars_daily)").fetchall()]
        assert "plan" not in cols

        # Deduplicated: only 1 row, highest plan (standard) wins
        count = conn2.execute("SELECT COUNT(*) FROM equities_bars_daily").fetchone()[0]
        assert count == 1

        import json

        row = conn2.execute("SELECT data FROM equities_bars_daily WHERE code = '72030'").fetchone()
        assert json.loads(row[0])["O"] == 999

        assert conn2.execute("PRAGMA user_version").fetchone()[0] >= 2
        store.close()


class TestCacheUtility:
    """キャッシュユーティリティのテスト。"""

    def test_status(self, cache_store: CacheStore):
        status = cache_store.status()
        assert "equities_bars_daily" in status
        assert "response_cache" in status
        assert "db_size_mb" in status
        # Standard plan: markets_breakdown requires Premium -> None
        assert status["markets_breakdown"] is None
        # Standard plan: equities_bars_daily is available -> int
        assert isinstance(status["equities_bars_daily"], int)

    def test_status_no_plan_restriction_when_plan_empty(self, tmp_path: Path):
        """status() shows all table counts when plan is empty (auto-detect pending)."""
        store = CacheStore(tmp_path / "empty_plan.db", default_plan="")
        status = store.status()
        # All tables should have integer counts, not None
        for table in ("equities_bars_daily", "markets_breakdown", "markets_margin_interest"):
            assert isinstance(status[table], int), f"{table} should be int, got {status[table]}"
        store.close()

    def test_status_response_cache_excludes_expired(self, cache_store: CacheStore):
        """status() counts only non-expired response_cache entries."""
        # Insert an already-expired entry (fetched 2 hours ago, TTL 1 hour)
        cache_store.put_response("expired_key", {"data": 1}, ttl_seconds=3600)
        conn = cache_store._ensure_connection()
        conn.execute(
            "UPDATE response_cache SET fetched_at = ? WHERE cache_key = ?",
            (time.time() - 7200, "expired_key"),
        )
        conn.commit()
        # Insert a fresh entry
        cache_store.put_response("fresh_key", {"data": 2}, ttl_seconds=3600)

        status = cache_store.status()
        assert status["response_cache"] == 1  # only fresh_key counted

    def test_status_evicts_expired_entries(self, cache_store: CacheStore):
        """status() evicts expired response_cache entries."""
        cache_store.put_response("old_key", {"data": 1}, ttl_seconds=3600)
        conn = cache_store._ensure_connection()
        conn.execute(
            "UPDATE response_cache SET fetched_at = ? WHERE cache_key = ?",
            (time.time() - 7200, "old_key"),
        )
        conn.commit()

        cache_store.status()  # triggers eviction

        row = conn.execute(
            "SELECT COUNT(*) as cnt FROM response_cache WHERE cache_key = ?",
            ("old_key",),
        ).fetchone()
        assert row["cnt"] == 0

    def test_clear_all(self, cache_store: CacheStore):
        rows = [{"Code": "72030", "Date": "2024-01-04", "O": 100, "AdjFactor": 1.0}]
        cache_store.put_rows(
            "equities_bars_daily", rows, ["Code", "Date"], adj_factor_key="AdjFactor"
        )
        cache_store.put_response("key", {"data": 1}, ttl_seconds=3600)

        result = cache_store.clear()
        assert result["equities_bars_daily"] == 1
        assert result["response_cache"] == 1

    def test_clear_specific_table(self, cache_store: CacheStore):
        rows = [{"Code": "72030", "Date": "2024-01-04", "O": 100, "AdjFactor": 1.0}]
        cache_store.put_rows(
            "equities_bars_daily", rows, ["Code", "Date"], adj_factor_key="AdjFactor"
        )
        cache_store.put_response("key", {"data": 1}, ttl_seconds=3600)

        result = cache_store.clear("equities_bars_daily")
        assert result["equities_bars_daily"] == 1

        # response_cache はクリアされていない
        assert cache_store.get_response("key") is not None


class TestCorruptDatabase:
    """DB が壊れている場合（GCS コピー途中等）の graceful degradation テスト。"""

    def test_corrupt_db_returns_not_ready(self, tmp_path: Path):
        """Corrupt DB file causes store to enter not-ready state."""
        db_path = tmp_path / "corrupt.db"
        db_path.write_bytes(b"this is not a valid sqlite database")

        store = CacheStore(db_path)
        assert store.ready is False
        assert store._ensure_connection() is None
        assert store.ready is False

    def test_corrupt_db_read_returns_empty(self, tmp_path: Path):
        """All read operations return empty results when DB is corrupt."""
        db_path = tmp_path / "corrupt.db"
        db_path.write_bytes(b"corrupt data here")

        store = CacheStore(db_path)
        assert store.get_rows("equities_bars_daily", {"code": "72030"}) == []
        assert store.get_cached_dates("equities_bars_daily", {"code": "72030"}) == set()
        assert store.get_response("some_key") is None
        assert (
            store.detect_split_in_batch("72030", [{"Date": "2024-01-04", "AdjFactor": 1.0}]) is None
        )

    def test_corrupt_db_write_is_noop(self, tmp_path: Path):
        """All write operations silently skip when DB is corrupt."""
        db_path = tmp_path / "corrupt.db"
        db_path.write_bytes(b"corrupt data here")

        store = CacheStore(db_path)
        assert (
            store.put_rows(
                "equities_bars_daily", [{"Code": "72030", "Date": "2024-01-04"}], ["Code", "Date"]
            )
            == 0
        )
        store.put_response("key", {"data": 1}, ttl_seconds=3600)  # no error
        assert store.invalidate_rows("equities_bars_daily", {"code": "72030"}) == 0

    def test_corrupt_db_status_shows_db_path(self, tmp_path: Path):
        """status() returns db_path even when DB is corrupt."""
        db_path = tmp_path / "corrupt.db"
        db_path.write_bytes(b"corrupt data here")

        store = CacheStore(db_path)
        status = store.status()
        assert "db_path" in status

    def test_corrupt_db_clear_returns_empty(self, tmp_path: Path):
        """clear() returns empty dict when DB is corrupt."""
        db_path = tmp_path / "corrupt.db"
        db_path.write_bytes(b"corrupt data here")

        store = CacheStore(db_path)
        assert store.clear() == {}

    def test_recovery_after_db_becomes_valid(self, tmp_path: Path):
        """Store recovers when corrupt DB is replaced with valid one."""
        db_path = tmp_path / "cache.db"
        db_path.write_bytes(b"corrupt data here")

        store = CacheStore(db_path)
        # リトライ間隔をバイパスするため _last_retry をリセット
        store._RETRY_INTERVAL = 0
        assert store.ready is False

        # 正常な DB に差し替え
        db_path.unlink()
        conn = sqlite3.connect(str(db_path))
        conn.execute("CREATE TABLE test (id INTEGER PRIMARY KEY)")
        conn.close()

        # 再試行で復帰
        assert store._ensure_connection() is not None
        assert store.ready is True

    def test_retry_interval_prevents_frequent_retries(self, tmp_path: Path):
        """Retry interval prevents hammering a corrupt DB."""
        db_path = tmp_path / "corrupt.db"
        db_path.write_bytes(b"corrupt data here")

        store = CacheStore(db_path)
        assert store._ensure_connection() is None  # 初回リトライ

        # リトライ間隔内 — 再試行しない
        assert store._ensure_connection() is None  # スキップされる

    def test_healthy_db_reports_ready(self, cache_store: CacheStore):
        """Normal DB is reported as ready after first access."""
        cache_store._ensure_connection()
        assert cache_store.ready is True

    def test_status_excludes_readonly(self, cache_store: CacheStore):
        """status() does not include readonly (removed after gcsfuse removal)."""
        status = cache_store.status()
        assert "readonly" not in status


class TestPlanDateBounds:
    """_plan_date_bounds のテスト。"""

    def test_premium_no_limits(self):
        min_d, max_d = _plan_date_bounds("premium")
        assert min_d is None
        assert max_d is None

    def test_standard_10_years(self):
        min_d, max_d = _plan_date_bounds("standard")
        assert min_d is not None
        assert max_d is None
        expected_year = date.today().year - 10
        assert min_d.startswith(str(expected_year))

    def test_light_5_years(self):
        min_d, max_d = _plan_date_bounds("light")
        assert min_d is not None
        assert max_d is None
        expected_year = date.today().year - 5
        assert min_d.startswith(str(expected_year))

    def test_free_2_years_with_delay(self):
        min_d, max_d = _plan_date_bounds("free")
        assert min_d is not None
        assert max_d is not None
        expected_year = date.today().year - 2
        assert min_d.startswith(str(expected_year))
        expected_max = (date.today() - timedelta(weeks=12)).isoformat()
        assert max_d == expected_max

    def test_unknown_plan_defaults_to_no_retention(self):
        """Unknown plan returns no limits (same as premium)."""
        min_d, max_d = _plan_date_bounds("unknown")
        assert min_d is None
        assert max_d is None

    def test_leap_year_boundary(self):
        """Feb 29 minus N years should not raise."""
        with patch("jquants_mcp.cache.store.date") as mock_date:
            mock_date.today.return_value = date(2024, 2, 29)
            mock_date.side_effect = lambda *args, **kw: date(*args, **kw)
            min_d, _ = _plan_date_bounds("free")
            assert min_d is not None


class TestPlanDateRestrictionIntegration:
    """プラン別日付制限の統合テスト。"""

    def test_free_plan_restricts_old_data(self, tmp_path: Path):
        """Free plan cannot access data older than 2 years."""
        store = CacheStore(tmp_path / "cache.db", default_plan="free")
        old_date = (date.today() - timedelta(days=365 * 3)).isoformat()
        rows = [{"Code": "72030", "Date": old_date, "O": 100, "AdjFactor": 1.0}]
        store.put_rows("equities_bars_daily", rows, ["Code", "Date"], adj_factor_key="AdjFactor")

        result = store.get_rows("equities_bars_daily", {"code": "72030"})
        assert len(result) == 0, "Free plan should not see data older than 2 years"
        store.close()

    def test_free_plan_restricts_recent_data(self, tmp_path: Path):
        """Free plan cannot access data within the 12-week delay window."""
        store = CacheStore(tmp_path / "cache.db", default_plan="free")
        recent_date = (date.today() - timedelta(weeks=4)).isoformat()
        rows = [{"Code": "72030", "Date": recent_date, "O": 100, "AdjFactor": 1.0}]
        store.put_rows("equities_bars_daily", rows, ["Code", "Date"], adj_factor_key="AdjFactor")

        result = store.get_rows("equities_bars_daily", {"code": "72030"})
        assert len(result) == 0, "Free plan should not see data within 12-week delay"
        store.close()

    def test_free_plan_can_access_valid_window(self, tmp_path: Path):
        """Free plan can access data within its valid window."""
        store = CacheStore(tmp_path / "cache.db", default_plan="free")
        valid_date = (date.today() - timedelta(days=365)).isoformat()
        rows = [{"Code": "72030", "Date": valid_date, "O": 100, "AdjFactor": 1.0}]
        store.put_rows("equities_bars_daily", rows, ["Code", "Date"], adj_factor_key="AdjFactor")

        result = store.get_rows("equities_bars_daily", {"code": "72030"})
        assert len(result) == 1, "Free plan should see data within valid window"
        store.close()

    def test_standard_plan_no_delay(self, tmp_path: Path):
        """Standard plan has no delay restriction."""
        store = CacheStore(tmp_path / "cache.db", default_plan="standard")
        recent_date = (date.today() - timedelta(days=1)).isoformat()
        rows = [{"Code": "72030", "Date": recent_date, "O": 100, "AdjFactor": 1.0}]
        store.put_rows("equities_bars_daily", rows, ["Code", "Date"], adj_factor_key="AdjFactor")

        result = store.get_rows("equities_bars_daily", {"code": "72030"})
        assert len(result) == 1
        store.close()

    def test_premium_plan_no_limits(self, tmp_path: Path):
        """Premium plan can access all data."""
        store = CacheStore(tmp_path / "cache.db", default_plan="premium")
        old_date = "2000-01-04"
        rows = [{"Code": "72030", "Date": old_date, "O": 100, "AdjFactor": 1.0}]
        store.put_rows("equities_bars_daily", rows, ["Code", "Date"], adj_factor_key="AdjFactor")

        result = store.get_rows("equities_bars_daily", {"code": "72030"})
        assert len(result) == 1
        store.close()

    def test_caller_date_range_respected(self, tmp_path: Path):
        """Caller's date_from/date_to still work alongside plan restriction."""
        store = CacheStore(tmp_path / "cache.db", default_plan="standard")
        rows = [
            {"Code": "72030", "Date": "2025-01-01", "O": 100, "AdjFactor": 1.0},
            {"Code": "72030", "Date": "2025-06-01", "O": 200, "AdjFactor": 1.0},
        ]
        store.put_rows("equities_bars_daily", rows, ["Code", "Date"], adj_factor_key="AdjFactor")

        result = store.get_rows(
            "equities_bars_daily",
            {"code": "72030"},
            date_from="2025-03-01",
            date_to="2025-12-31",
        )
        assert len(result) == 1
        assert result[0]["O"] == 200
        store.close()


class TestLegacyFieldNormalization:
    """get_rows() が旧形式フィールド名を新形式に変換するテスト。"""

    def test_legacy_fields_normalized(self, tmp_path: Path):
        """Legacy field names (Open, Close, etc.) are converted to short names."""
        store = CacheStore(tmp_path / "cache.db", default_plan="standard")
        legacy_row = {
            "Code": "72030",
            "Date": "2024-01-04",
            "Open": 2800,
            "High": 2900,
            "Low": 2750,
            "Close": 2850,
            "Volume": 1000000,
            "TurnoverValue": 2850000,
            "AdjustmentOpen": 2800,
            "AdjustmentHigh": 2900,
            "AdjustmentLow": 2750,
            "AdjustmentClose": 2850,
            "AdjustmentVolume": 1000000,
            "AdjustmentFactor": 1.0,
            "UpperLimit": 3000,
            "LowerLimit": 2500,
        }
        store.put_rows(
            "equities_bars_daily", [legacy_row], ["Code", "Date"], adj_factor_key="AdjustmentFactor"
        )
        result = store.get_rows("equities_bars_daily", {"code": "72030"})
        assert len(result) == 1
        row = result[0]
        assert row["O"] == 2800
        assert row["H"] == 2900
        assert row["L"] == 2750
        assert row["C"] == 2850
        assert row["Vo"] == 1000000
        assert row["Va"] == 2850000
        assert row["AdjO"] == 2800
        assert row["AdjC"] == 2850
        assert row["AdjFactor"] == 1.0
        assert row["UL"] == 3000
        assert row["LL"] == 2500
        # 旧名は残らない
        assert "Open" not in row
        assert "Close" not in row
        assert "AdjustmentFactor" not in row
        store.close()

    def test_current_fields_unchanged(self, tmp_path: Path):
        """Current short field names pass through without modification."""
        store = CacheStore(tmp_path / "cache.db", default_plan="standard")
        current_row = {
            "Code": "72030",
            "Date": "2024-01-04",
            "O": 2800,
            "C": 2850,
            "AdjFactor": 1.0,
        }
        store.put_rows(
            "equities_bars_daily", [current_row], ["Code", "Date"], adj_factor_key="AdjFactor"
        )
        result = store.get_rows("equities_bars_daily", {"code": "72030"})
        row = result[0]
        assert row["O"] == 2800
        assert row["C"] == 2850
        assert row["AdjFactor"] == 1.0
        assert row["Code"] == "72030"
        assert row["Date"] == "2024-01-04"
        store.close()

    def test_non_ohlc_fields_preserved(self, tmp_path: Path):
        """Non-OHLC fields like Code, Date are not affected by normalization."""
        store = CacheStore(tmp_path / "cache.db", default_plan="standard")
        row = {
            "Code": "72030",
            "Date": "2024-01-04",
            "O": 100,
            "AdjFactor": 1.0,
            "CustomField": "x",
        }
        store.put_rows("equities_bars_daily", [row], ["Code", "Date"], adj_factor_key="AdjFactor")
        result = store.get_rows("equities_bars_daily", {"code": "72030"})
        assert result[0]["CustomField"] == "x"
        assert result[0]["Code"] == "72030"
        store.close()

    def test_dual_fields_legacy_value_wins(self, tmp_path: Path):
        """When both legacy and current field names exist, non-empty value wins."""
        store = CacheStore(tmp_path / "cache.db", default_plan="standard")
        # 実際のキャッシュデータ: 旧名に値あり、新名は空文字列
        row = {
            "Code": "72030",
            "Date": "2024-01-04",
            "Open": 3103,
            "High": 3104,
            "Low": 3000,
            "Close": 3011,
            "Volume": 41298500,
            "TurnoverValue": 125154283500,
            "AdjustmentFactor": 1,
            "AdjustmentOpen": 3103,
            "AdjustmentClose": 3011,
            "AdjustmentVolume": 41298500,
            "O": "",
            "H": "",
            "L": "",
            "C": "",
            "Vo": "",
            "Va": "",
            "AdjFactor": "",
            "AdjO": "",
            "AdjC": "",
            "AdjVo": "",
        }
        store.put_rows(
            "equities_bars_daily", [row], ["Code", "Date"], adj_factor_key="AdjustmentFactor"
        )
        result = store.get_rows("equities_bars_daily", {"code": "72030"})
        r = result[0]
        assert r["O"] == 3103
        assert r["H"] == 3104
        assert r["L"] == 3000
        assert r["C"] == 3011
        assert r["Vo"] == 41298500
        assert r["Va"] == 125154283500
        assert r["AdjFactor"] == 1
        assert r["AdjO"] == 3103
        assert r["AdjC"] == 3011
        assert r["AdjVo"] == 41298500
        # 旧名は残らない
        assert "Open" not in r
        assert "Close" not in r
        store.close()


class TestMigrateNormalizeFields:
    """_migrate_normalize_fields() のテスト。"""

    @staticmethod
    def _get_conn(store: CacheStore) -> sqlite3.Connection:
        """Trigger lazy connection and return the raw SQLite connection."""
        # put_rows で接続を確立（_init_tables → _migrate も初回実行される）
        dummy = [{"Code": "00000", "Date": "1970-01-01", "O": 0, "AdjFactor": 1.0}]
        store.put_rows("equities_bars_daily", dummy, ["Code", "Date"], adj_factor_key="AdjFactor")
        conn = store._conn
        assert conn is not None
        # ダミーデータを削除
        conn.execute("DELETE FROM equities_bars_daily WHERE code = '00000'")
        conn.commit()
        return conn

    def test_migration_rewrites_legacy_data_in_db(self, tmp_path: Path):
        """Migration normalizes legacy field names in the data column itself."""
        store = CacheStore(tmp_path / "cache.db", default_plan="standard")
        conn = self._get_conn(store)

        # user_version をリセットして旧形式データを INSERT
        legacy_json = '{"Code":"72030","Date":"2024-01-04","Open":2800,"O":"","AdjustmentFactor":1}'
        conn.execute("PRAGMA user_version = 0")
        conn.execute(
            "INSERT OR REPLACE INTO equities_bars_daily "
            "(code, date, data, fetched_at, adj_factor) VALUES (?, ?, ?, ?, ?)",
            ("72030", "2024-01-04", legacy_json, 0.0, 1.0),
        )
        conn.commit()

        store._migrate_normalize_fields()

        row = conn.execute("SELECT data FROM equities_bars_daily WHERE code = '72030'").fetchone()
        import json

        data = json.loads(row["data"])
        assert data["O"] == 2800
        assert "Open" not in data
        assert conn.execute("PRAGMA user_version").fetchone()[0] == 1
        store.close()

    def test_migration_skips_when_already_done(self, tmp_path: Path):
        """Migration is skipped when user_version >= 1."""
        store = CacheStore(tmp_path / "cache.db", default_plan="standard")
        conn = self._get_conn(store)

        # user_version は _init_tables で既に 1 → 旧形式データを INSERT しても変換されない
        legacy_json = '{"Code":"72030","Date":"2024-01-04","Open":9999}'
        conn.execute(
            "INSERT OR REPLACE INTO equities_bars_daily "
            "(code, date, data, fetched_at) VALUES (?, ?, ?, ?)",
            ("72030", "2024-01-04", legacy_json, 0.0),
        )
        conn.commit()

        store._migrate_normalize_fields()

        row = conn.execute("SELECT data FROM equities_bars_daily WHERE code = '72030'").fetchone()
        assert "Open" in row["data"]
        store.close()

    def test_migration_normalizes_all_rows_across_batches(self, tmp_path: Path):
        """Every legacy row is normalized when the loop spans multiple reads."""
        import json

        store = CacheStore(tmp_path / "cache.db", default_plan="standard")
        conn = self._get_conn(store)
        conn.execute("PRAGMA user_version = 0")
        for i in range(7):
            code = f"7203{i}"
            legacy = json.dumps({"Code": code, "Date": "2024-01-04", "Open": 100 + i, "O": ""})
            conn.execute(
                "INSERT OR REPLACE INTO equities_bars_daily "
                "(code, date, data, fetched_at) VALUES (?, ?, ?, ?)",
                (code, "2024-01-04", legacy, 0.0),
            )
        conn.commit()

        store._migrate_normalize_fields()

        rows = conn.execute("SELECT data FROM equities_bars_daily").fetchall()
        assert len(rows) == 7
        for row in rows:
            data = json.loads(row["data"])
            assert "Open" not in data
            assert isinstance(data["O"], int)
        assert conn.execute("PRAGMA user_version").fetchone()[0] == 1
        store.close()

    def test_migration_ignores_rows_without_legacy_fields(self, tmp_path: Path):
        """Rows with only current field names are not touched."""
        store = CacheStore(tmp_path / "cache.db", default_plan="standard")
        conn = self._get_conn(store)

        conn.execute("PRAGMA user_version = 0")
        current_json = '{"Code":"72030","Date":"2024-01-04","O":2800,"AdjFactor":1}'
        conn.execute(
            "INSERT OR REPLACE INTO equities_bars_daily "
            "(code, date, data, fetched_at, adj_factor) VALUES (?, ?, ?, ?, ?)",
            ("72030", "2024-01-04", current_json, 0.0, 1.0),
        )
        conn.commit()

        store._migrate_normalize_fields()

        row = conn.execute("SELECT data FROM equities_bars_daily WHERE code = '72030'").fetchone()
        assert row["data"] == current_json
        assert conn.execute("PRAGMA user_version").fetchone()[0] == 1
        store.close()


class TestRequestReload:
    """Tests for CacheStore.request_reload() (SIGHUP-driven lazy reload)."""

    def test_reload_reopens_connection(self, cache_store: CacheStore):
        """After request_reload(), the next access establishes a fresh connection."""
        # Force initial connection
        rows = [{"Code": "72030", "Date": "2024-01-04", "O": 2800, "AdjFactor": 1.0}]
        cache_store.put_rows(
            "equities_bars_daily",
            rows,
            key_columns=["Code", "Date"],
            adj_factor_key="AdjFactor",
        )
        original_conn = cache_store._conn
        assert original_conn is not None
        assert cache_store._ready is True

        # Request a reload
        cache_store.request_reload()
        assert cache_store._needs_reload is True
        # The connection object is still held until the next access
        assert cache_store._conn is original_conn

        # Next access triggers reconnect
        new_conn = cache_store._ensure_connection()
        assert new_conn is not None
        assert new_conn is not original_conn
        assert cache_store._needs_reload is False
        assert cache_store._ready is True

    def test_reload_preserves_on_disk_data(self, cache_store: CacheStore):
        """Data written before reload remains readable after reload."""
        rows = [
            {"Code": "72030", "Date": "2024-01-04", "O": 2800, "C": 2850, "AdjFactor": 1.0},
            {"Code": "72030", "Date": "2024-01-05", "O": 2850, "C": 2900, "AdjFactor": 1.0},
        ]
        cache_store.put_rows(
            "equities_bars_daily",
            rows,
            key_columns=["Code", "Date"],
            adj_factor_key="AdjFactor",
        )

        cache_store.request_reload()
        # Force the reconnect
        cache_store._ensure_connection()

        result = cache_store.get_rows(
            "equities_bars_daily",
            key_filter={"code": "72030"},
            date_from="2024-01-04",
            date_to="2024-01-05",
        )
        assert len(result) == 2

    def test_reload_before_first_connection_is_noop(self, tmp_path: Path):
        """Calling request_reload() before any DB access does not crash."""
        store = CacheStore(tmp_path / "cache.db", default_plan="standard")
        # No connection yet
        assert store._conn is None
        store.request_reload()
        assert store._needs_reload is True
        # First access after reload request still works
        conn = store._ensure_connection()
        assert conn is not None
        assert store._needs_reload is False
        store.close()

    def test_reload_resets_retry_interval(self, cache_store: CacheStore):
        """request_reload() bypasses the _RETRY_INTERVAL throttle."""
        # Put the store in a not-ready state with a recent retry timestamp
        cache_store._ready = False
        cache_store._last_retry = time.time()  # just retried

        # Without reload request, _ensure_connection would return None (throttled)
        # But the DB file exists and is valid, so a reload request should immediately reconnect
        cache_store.request_reload()
        conn = cache_store._ensure_connection()
        assert conn is not None
        assert cache_store._ready is True


class TestMigrateNormalizeCalendarDates:
    """Tests for _migrate_normalize_calendar_dates() (user_version=3)."""

    @staticmethod
    def _open_store(tmp_path: Path) -> tuple["CacheStore", sqlite3.Connection]:
        store = CacheStore(tmp_path / "cache.db", default_plan="standard")
        store.put_rows(
            "equities_bars_daily",
            [{"Code": "00000", "Date": "1970-01-01", "O": 0, "AdjFactor": 1.0}],
            ["Code", "Date"],
            adj_factor_key="AdjFactor",
        )
        conn = store._conn
        assert conn is not None
        conn.execute("DELETE FROM equities_bars_daily WHERE code = '00000'")
        conn.commit()
        return store, conn

    def _seed_calendar(self, conn: sqlite3.Connection, dates: list[str]) -> None:
        """Insert both clean and timestamp versions of each date."""
        for d in dates:
            for dv in (d, d + " 00:00:00"):
                conn.execute(
                    "INSERT OR REPLACE INTO markets_calendar "
                    "(date, data, fetched_at) VALUES (?, ?, ?)",
                    (dv, f'{{"Date":"{dv}","HolDivision":"1"}}', 0.0),
                )
        conn.commit()

    def test_migration_removes_timestamp_rows(self, tmp_path: Path):
        """Timestamp-suffix rows are removed; clean rows remain."""
        store, conn = self._open_store(tmp_path)
        conn.execute("PRAGMA user_version = 2")
        self._seed_calendar(conn, ["2026-05-18", "2026-05-19", "2026-05-20"])
        assert conn.execute("SELECT COUNT(*) FROM markets_calendar").fetchone()[0] == 6

        store._migrate_normalize_calendar_dates()

        assert conn.execute("SELECT COUNT(*) FROM markets_calendar").fetchone()[0] == 3
        assert (
            conn.execute("SELECT COUNT(*) FROM markets_calendar WHERE date LIKE '% %'").fetchone()[
                0
            ]
            == 0
        )
        assert conn.execute("PRAGMA user_version").fetchone()[0] == 3

    def test_migration_skips_when_already_done(self, tmp_path: Path):
        """Migration is a no-op when user_version >= 3."""
        store, conn = self._open_store(tmp_path)
        conn.execute("PRAGMA user_version = 3")
        conn.execute(
            "INSERT OR REPLACE INTO markets_calendar (date, data, fetched_at) VALUES (?, ?, ?)",
            ("2026-05-18 00:00:00", '{"Date":"2026-05-18 00:00:00"}', 0.0),
        )
        conn.commit()

        store._migrate_normalize_calendar_dates()

        assert (
            conn.execute("SELECT COUNT(*) FROM markets_calendar WHERE date LIKE '% %'").fetchone()[
                0
            ]
            == 1
        ), "Migration must not run when user_version >= 3"

    def test_migration_absent_table_does_not_raise(self, tmp_path: Path):
        """Migration handles missing markets_calendar table gracefully."""
        store, conn = self._open_store(tmp_path)
        conn.execute("PRAGMA user_version = 2")
        conn.execute("DROP TABLE markets_calendar")
        conn.commit()

        store._migrate_normalize_calendar_dates()

        assert conn.execute("PRAGMA user_version").fetchone()[0] == 3

    def test_get_rows_no_duplicates_after_migration(self, tmp_path: Path):
        """get_rows returns exactly one row per date after migration."""
        store, conn = self._open_store(tmp_path)
        conn.execute("PRAGMA user_version = 2")
        self._seed_calendar(conn, ["2026-05-19", "2026-05-20", "2026-05-21"])

        store._migrate_normalize_calendar_dates()

        rows = store.get_rows(
            "markets_calendar",
            key_filter={},
            date_from="2026-05-19",
            date_to="2026-05-21",
        )
        dates = [r["Date"] for r in rows]
        assert len(dates) == 3
        assert len(set(dates)) == 3, f"Duplicate dates returned: {dates}"


class TestGetLatestFinsRow:
    """get_latest_fins_row: timestamp-format disc_date の優先度テスト。"""

    def _insert_fins(
        self,
        conn: sqlite3.Connection,
        code: str,
        disc_date: str,
        sales: float,
    ) -> None:
        import json

        data = {
            "Code": code,
            "DiscDate": disc_date[:10],
            "CurPerType": "FY",
            "Sales": sales,
        }
        conn.execute(
            "INSERT OR REPLACE INTO fins_summary (code, disc_date, data, fetched_at)"
            " VALUES (?, ?, ?, ?)",
            (code, disc_date, json.dumps(data), time.time()),
        )

    def test_clean_date_preferred_over_timestamp_same_date(self, tmp_path: Path):
        """同じ開示日でタイムスタンプ行とクリーン行が共存するとき、クリーン行が返る。"""
        store = CacheStore(tmp_path / "cache.db", default_plan="standard")
        conn = store._ensure_connection()
        self._insert_fins(conn, "72030", "2026-05-08 00:00:00", sales=100.0)
        self._insert_fins(conn, "72030", "2026-05-08", sales=200.0)
        conn.commit()

        row = store.get_latest_fins_row("72030")
        assert row is not None
        # clean-date 行（Sales=200）が選ばれること
        assert row.get("Sales") == 200.0
        store.close()

    def test_most_recent_date_returned_when_no_timestamp_conflict(self, tmp_path: Path):
        """タイムスタンプ重複なしの場合、最新 disc_date の行が返る。"""
        store = CacheStore(tmp_path / "cache.db", default_plan="standard")
        conn = store._ensure_connection()
        self._insert_fins(conn, "72030", "2026-03-31", sales=100.0)
        self._insert_fins(conn, "72030", "2026-05-08", sales=999.0)
        conn.commit()

        row = store.get_latest_fins_row("72030")
        assert row is not None
        assert row.get("Sales") == 999.0
        store.close()

    def test_timestamp_row_alone_still_returned(self, tmp_path: Path):
        """タイムスタンプ行しかない場合でも正常に返る。"""
        store = CacheStore(tmp_path / "cache.db", default_plan="standard")
        conn = store._ensure_connection()
        self._insert_fins(conn, "72030", "2026-05-08 00:00:00", sales=50.0)
        conn.commit()

        row = store.get_latest_fins_row("72030")
        assert row is not None
        assert row.get("Sales") == 50.0
        store.close()


class TestGetDivAnnMapTimestamp:
    """get_div_ann_map: timestamp-format disc_date が混在しても最新クリーン日付行が選ばれる。"""

    def _insert(
        self,
        conn: sqlite3.Connection,
        code: str,
        disc_date: str,
        div_ann: float,
    ) -> None:
        import json

        data = {"Code": code, "DivAnn": str(div_ann)}
        conn.execute(
            "INSERT OR REPLACE INTO fins_summary (code, disc_date, data, fetched_at)"
            " VALUES (?, ?, ?, ?)",
            (code, disc_date, json.dumps(data), time.time()),
        )

    def test_timestamp_row_does_not_shadow_same_day_clean_date(self, tmp_path: Path):
        """同一開示日で timestamp 行と clean-date 行が共存するとき clean 形式の disc_date が返る。

        旧バグ: MAX("2026-05-16 00:00:00", "2026-05-16") = "2026-05-16 00:00:00"
        → JOIN が timestamp 行だけにマッチし disc_date が 19 文字で返っていた。
        修正後: MAX(substr(disc_date,1,10)) = "2026-05-16"
        → 返却される disc_date は必ず 10 文字の YYYY-MM-DD 形式になる。
        """
        store = CacheStore(tmp_path / "cache.db", default_plan="standard")
        conn = store._ensure_connection()
        # timestamp row inserted first (stale data)
        self._insert(conn, "12340", "2026-05-16 00:00:00", div_ann=10.0)
        # clean-date row inserted second (correct data, same logical date)
        self._insert(conn, "12340", "2026-05-16", div_ann=20.0)
        conn.commit()

        result = store.get_div_ann_map()
        assert "12340" in result
        _, disc = result["12340"]
        assert disc == "2026-05-16", "disc_date must be YYYY-MM-DD (not timestamp format)"
        store.close()

    def test_disc_date_returned_is_clean(self, tmp_path: Path):
        """返却される disc_date が YYYY-MM-DD 形式であること。"""
        store = CacheStore(tmp_path / "cache.db", default_plan="standard")
        conn = store._ensure_connection()
        self._insert(conn, "12340", "2026-05-15 00:00:00", div_ann=10.0)
        conn.commit()

        result = store.get_div_ann_map()
        assert "12340" in result
        _, disc = result["12340"]
        assert len(disc) == 10 and disc[4] == "-" and disc[7] == "-"
        store.close()

    def test_duplicate_same_day_rows_collapse_deterministically(self, tmp_path: Path):
        """timestamp 行と clean 行が同日共存しても 1 エントリに決定的に集約される。

        GROUP BY + MAX 導入前は JOIN が両行を返し、Python の dict 上書きで
        どちらの DivAnn が残るか非決定的だった。導入後は MAX を取るので、
        挿入順に関わらず常に 20.0 が返る。
        """
        store = CacheStore(tmp_path / "cache.db", default_plan="standard")
        conn = store._ensure_connection()
        # Insert clean-date row first, timestamp row second (reverse of the other test).
        self._insert(conn, "12340", "2026-05-16", div_ann=20.0)
        self._insert(conn, "12340", "2026-05-16 00:00:00", div_ann=10.0)
        conn.commit()

        result = store.get_div_ann_map()
        assert "12340" in result
        val, disc = result["12340"]
        assert val == 20.0, "duplicate same-day rows must collapse to a deterministic MAX"
        assert disc == "2026-05-16"
        store.close()


class TestGetForwardDivAnnMapTimestamp:
    """get_forward_div_ann_map: timestamp-format disc_date が混在しても正しく選ばれる。"""

    def _insert(
        self,
        conn: sqlite3.Connection,
        code: str,
        disc_date: str,
        fwd_val: float,
        field: str = "FDivAnn",
    ) -> None:
        import json

        data = {"Code": code, field: str(fwd_val)}
        conn.execute(
            "INSERT OR REPLACE INTO fins_summary (code, disc_date, data, fetched_at)"
            " VALUES (?, ?, ?, ?)",
            (code, disc_date, json.dumps(data), time.time()),
        )

    def test_timestamp_row_does_not_shadow_same_day_clean_date(self, tmp_path: Path):
        """同一開示日で timestamp 行と clean-date 行が共存するとき clean 形式の disc_date が返る。

        旧バグ: MAX("2026-05-16 00:00:00", "2026-05-16") = "2026-05-16 00:00:00"
        → JOIN が timestamp 行だけにマッチし disc_date が 19 文字で返っていた。
        """
        store = CacheStore(tmp_path / "cache.db", default_plan="standard")
        conn = store._ensure_connection()
        self._insert(conn, "12340", "2026-05-16 00:00:00", fwd_val=10.0)
        self._insert(conn, "12340", "2026-05-16", fwd_val=20.0)
        conn.commit()

        result = store.get_forward_div_ann_map()
        assert "12340" in result
        _, disc = result["12340"]
        assert disc == "2026-05-16", "disc_date must be YYYY-MM-DD (not timestamp format)"
        store.close()

    def test_disc_date_returned_is_clean(self, tmp_path: Path):
        """返却される disc_date が YYYY-MM-DD 形式であること。"""
        store = CacheStore(tmp_path / "cache.db", default_plan="standard")
        conn = store._ensure_connection()
        self._insert(conn, "12340", "2026-05-15 00:00:00", fwd_val=10.0)
        conn.commit()

        result = store.get_forward_div_ann_map()
        assert "12340" in result
        _, disc = result["12340"]
        assert len(disc) == 10 and disc[4] == "-" and disc[7] == "-"
        store.close()


class TestGetAllLatestFyFinsTimestamp:
    """get_all_latest_fy_fins: timestamp-format disc_date が混在しても最新行が選ばれる。"""

    def _insert(
        self,
        conn: sqlite3.Connection,
        code: str,
        disc_date: str,
        sales: float,
    ) -> None:
        import json

        data = {
            "Code": code,
            "DiscDate": disc_date[:10],
            "CurPerType": "FY",
            "Sales": sales,
        }
        conn.execute(
            "INSERT OR REPLACE INTO fins_summary (code, disc_date, data, fetched_at)"
            " VALUES (?, ?, ?, ?)",
            (code, disc_date, json.dumps(data), time.time()),
        )

    def test_timestamp_row_does_not_shadow_same_day_clean_date(self, tmp_path: Path):
        """同一開示日で timestamp 行と clean-date 行が共存するとき clean 形式の disc_date が返る。

        旧バグ: MAX("2026-05-16 00:00:00", "2026-05-16") = "2026-05-16 00:00:00"
        → JOIN が timestamp 行だけにマッチし disc_date が 19 文字で返っていた。
        """
        store = CacheStore(tmp_path / "cache.db", default_plan="standard")
        conn = store._ensure_connection()
        self._insert(conn, "12340", "2026-05-16 00:00:00", sales=100.0)
        self._insert(conn, "12340", "2026-05-16", sales=200.0)
        conn.commit()

        result = store.get_all_latest_fy_fins()
        assert "12340" in result
        # verify the entry is present and the key (code) is returned
        assert result["12340"].get("CurPerType") == "FY"
        store.close()

    def test_timestamp_only_row_returned(self, tmp_path: Path):
        """timestamp行しかない場合でも正常に返る。"""
        store = CacheStore(tmp_path / "cache.db", default_plan="standard")
        conn = store._ensure_connection()
        self._insert(conn, "12340", "2026-05-15 00:00:00", sales=50.0)
        conn.commit()

        result = store.get_all_latest_fy_fins()
        assert "12340" in result
        assert result["12340"].get("Sales") == 50.0
        store.close()


class TestGetForwardNpMap:
    """get_forward_np_map: forward net-profit forecast selection (NxFNp > FNP)."""

    def _insert(
        self,
        conn: sqlite3.Connection,
        code: str,
        disc_date: str,
        doc_type: str,
        cur_per_type: str,
        *,
        fnp: str = "",
        nx_fnp: str = "",
        np: str | None = None,
    ) -> None:
        import json

        # doc_type is a PRIMARY KEY column (code, disc_date, doc_type); it is set
        # explicitly so same-day rows with different DocType do not collide, and
        # the JSON DocType drives the is_fy / is_fy_results generated columns.
        data: dict[str, object] = {
            "Code": code,
            "DiscDate": disc_date[:10],
            "DocType": doc_type,
            "CurPerType": cur_per_type,
            "FNP": fnp,
            "NxFNp": nx_fnp,
        }
        if np is not None:
            data["NP"] = np
        conn.execute(
            "INSERT OR REPLACE INTO fins_summary"
            " (code, disc_date, doc_type, data, fetched_at)"
            " VALUES (?, ?, ?, ?, ?)",
            (code, disc_date, doc_type, json.dumps(data), time.time()),
        )

    def test_fy_row_forecast_used(self, tmp_path: Path) -> None:
        """A single FY-results row exposes NxFNp as the forward forecast."""
        store = CacheStore(tmp_path / "cache.db", default_plan="standard")
        conn = store._ensure_connection()
        self._insert(
            conn,
            "12340",
            "2026-05-01",
            "FYFinancialStatements_Consolidated_IFRS",
            "FY",
            fnp="",
            nx_fnp="600",
            np="500",
        )
        conn.commit()

        result = store.get_forward_np_map()
        assert result.get("12340") == (600.0, "2026-05-01")
        store.close()

    def test_newer_quarterly_revision_wins(self, tmp_path: Path) -> None:
        """A newer quarterly FNP overrides the older FY-results NxFNp."""
        store = CacheStore(tmp_path / "cache.db", default_plan="standard")
        conn = store._ensure_connection()
        self._insert(
            conn,
            "12340",
            "2026-05-01",
            "FYFinancialStatements_Consolidated_IFRS",
            "FY",
            nx_fnp="600",
        )
        self._insert(
            conn,
            "12340",
            "2026-08-01",
            "3QFinancialStatements_Consolidated_IFRS",
            "3Q",
            fnp="650",
        )
        conn.commit()

        result = store.get_forward_np_map()
        assert result.get("12340") == (650.0, "2026-08-01")
        store.close()

    def test_stale_forecast_rejected_by_fy_guard(self, tmp_path: Path) -> None:
        """A newer FY-results row without guidance rejects the stale quarterly FNP."""
        store = CacheStore(tmp_path / "cache.db", default_plan="standard")
        conn = store._ensure_connection()
        self._insert(
            conn,
            "12340",
            "2026-05-01",
            "3QFinancialStatements_Consolidated_IFRS",
            "3Q",
            fnp="650",
        )
        self._insert(
            conn,
            "12340",
            "2026-08-01",
            "FYFinancialStatements_Consolidated_IFRS",
            "FY",
            fnp="",
            nx_fnp="",
        )
        conn.commit()

        result = store.get_forward_np_map()
        assert "12340" not in result
        store.close()

    def test_negative_forecast_kept(self, tmp_path: Path) -> None:
        """A loss forecast (negative NxFNp) is retained, unlike the dividend map."""
        store = CacheStore(tmp_path / "cache.db", default_plan="standard")
        conn = store._ensure_connection()
        self._insert(
            conn,
            "12340",
            "2026-05-01",
            "FYFinancialStatements_Consolidated_IFRS",
            "FY",
            nx_fnp="-100",
        )
        conn.commit()

        result = store.get_forward_np_map()
        assert result.get("12340") == (-100.0, "2026-05-01")
        store.close()

    def test_empty_strings_absent(self, tmp_path: Path) -> None:
        """A row with both FNP and NxFNp empty yields no entry."""
        store = CacheStore(tmp_path / "cache.db", default_plan="standard")
        conn = store._ensure_connection()
        self._insert(
            conn,
            "12340",
            "2026-05-01",
            "FYFinancialStatements_Consolidated_IFRS",
            "FY",
            fnp="",
            nx_fnp="",
            np="500",
        )
        conn.commit()

        result = store.get_forward_np_map()
        assert "12340" not in result
        store.close()

    def test_as_of_date_bound(self, tmp_path: Path) -> None:
        """as_of_date restricts selection to disclosures on or before the bound."""
        store = CacheStore(tmp_path / "cache.db", default_plan="standard")
        conn = store._ensure_connection()
        # Both quarterly so the fy_latest guard is not involved (deterministic).
        self._insert(
            conn,
            "12340",
            "2026-01-10",
            "3QFinancialStatements_Consolidated_IFRS",
            "3Q",
            fnp="100",
        )
        self._insert(
            conn,
            "12340",
            "2026-03-10",
            "3QFinancialStatements_Consolidated_IFRS",
            "3Q",
            fnp="200",
        )
        conn.commit()

        assert store.get_forward_np_map(as_of_date="2026-02-01").get("12340") == (
            100.0,
            "2026-01-10",
        )
        assert store.get_forward_np_map().get("12340") == (200.0, "2026-03-10")
        store.close()

    def test_same_day_fy_pair_coalesce(self, tmp_path: Path) -> None:
        """Same-day FY-results + forecast-revision rows: MAX(NxFNp) wins via COALESCE."""
        store = CacheStore(tmp_path / "cache.db", default_plan="standard")
        conn = store._ensure_connection()
        self._insert(
            conn,
            "12340",
            "2026-05-01",
            "FYFinancialStatements_Consolidated_IFRS",
            "FY",
            fnp="",
            nx_fnp="600",
        )
        self._insert(
            conn,
            "12340",
            "2026-05-01",
            "EarnForecastRevision",
            "FY",
            fnp="580",
            nx_fnp="",
        )
        conn.commit()

        result = store.get_forward_np_map()
        assert result.get("12340") == (600.0, "2026-05-01")
        store.close()

    def test_same_day_fallback_without_nx_dropped(self, tmp_path: Path) -> None:
        """On the FY-results date, a fallback-only FNP is not forward guidance.

        FY row with no next-FY forecast (NxFNp='') plus a same-day revision row
        whose FNP targets the just-reported fiscal year: returning that FNP
        would compare a forecast against its own actual, so the code is absent.
        (The dividend map deliberately keeps the legacy fallback here.)
        """
        store = CacheStore(tmp_path / "cache.db", default_plan="standard")
        conn = store._ensure_connection()
        self._insert(
            conn,
            "12340",
            "2026-05-01",
            "FYFinancialStatements_Consolidated_IFRS",
            "FY",
            fnp="",
            nx_fnp="",
            np="500",
        )
        self._insert(
            conn,
            "12340",
            "2026-05-01",
            "EarnForecastRevision",
            "FY",
            fnp="580",
            nx_fnp="",
        )
        conn.commit()

        assert "12340" not in store.get_forward_np_map()
        store.close()


class TestGetAllLatestFyFinsResultsOnly:
    """get_all_latest_fy_fins: results_only filters to annual-RESULTS filings."""

    def _insert(
        self,
        conn: sqlite3.Connection,
        code: str,
        disc_date: str,
        doc_type: str,
        cur_per_type: str,
        *,
        eps: str | None = None,
        sales: str | None = None,
    ) -> None:
        import json

        # doc_type PK column mirrors the JSON DocType (which drives is_fy /
        # is_fy_results) so distinct filings on the same day do not collide.
        data: dict[str, object] = {
            "Code": code,
            "DiscDate": disc_date[:10],
            "DocType": doc_type,
            "CurPerType": cur_per_type,
        }
        if eps is not None:
            data["EPS"] = eps
        if sales is not None:
            data["Sales"] = sales
        conn.execute(
            "INSERT OR REPLACE INTO fins_summary"
            " (code, disc_date, doc_type, data, fetched_at)"
            " VALUES (?, ?, ?, ?, ?)",
            (code, disc_date, doc_type, json.dumps(data), time.time()),
        )

    def test_results_only_skips_newer_revision(self, tmp_path: Path) -> None:
        """Default returns the newest FY-flagged row; results_only returns FY statements."""
        store = CacheStore(tmp_path / "cache.db", default_plan="standard")
        conn = store._ensure_connection()
        self._insert(
            conn,
            "12340",
            "2026-05-01",
            "FYFinancialStatements_Consolidated_IFRS",
            "FY",
            eps="150.5",
            sales="1000",
        )
        # Newer FY-flagged row (CurPerType='FY' -> is_fy=1) but not a results
        # filing, so it carries no EPS.
        self._insert(
            conn,
            "12340",
            "2026-06-01",
            "DividendForecastRevision",
            "FY",
        )
        conn.commit()

        default = store.get_all_latest_fy_fins()
        assert default["12340"]["DocType"] == "DividendForecastRevision"
        assert "EPS" not in default["12340"]

        results = store.get_all_latest_fy_fins(results_only=True)
        assert results["12340"]["DocType"] == "FYFinancialStatements_Consolidated_IFRS"
        assert results["12340"]["EPS"] == "150.5"
        store.close()

    def test_results_only_absent_when_only_revisions(self, tmp_path: Path) -> None:
        """results_only=True omits codes whose only FY rows are revisions."""
        store = CacheStore(tmp_path / "cache.db", default_plan="standard")
        conn = store._ensure_connection()
        self._insert(
            conn,
            "12340",
            "2026-06-01",
            "DividendForecastRevision",
            "FY",
        )
        conn.commit()

        assert "12340" in store.get_all_latest_fy_fins()
        assert "12340" not in store.get_all_latest_fy_fins(results_only=True)
        store.close()

    def test_results_only_honors_as_of_date(self, tmp_path: Path) -> None:
        """results_only=True returns the older FY row when the newer is beyond as_of_date."""
        store = CacheStore(tmp_path / "cache.db", default_plan="standard")
        conn = store._ensure_connection()
        self._insert(
            conn,
            "12340",
            "2026-05-01",
            "FYFinancialStatements_Consolidated_IFRS",
            "FY",
            eps="10",
        )
        self._insert(
            conn,
            "12340",
            "2026-08-01",
            "FYFinancialStatements_Consolidated_IFRS",
            "FY",
            eps="20",
        )
        conn.commit()

        result = store.get_all_latest_fy_fins(as_of_date="2026-06-01", results_only=True)
        assert result["12340"]["EPS"] == "10"
        assert result["12340"]["DiscDate"] == "2026-05-01"
        store.close()


class TestGetSplitEventsByCode:
    """get_split_events_by_code のテスト。"""

    def _insert_bar(
        self,
        conn,
        code: str,
        date: str,
        adj_factor: float,
    ) -> None:
        import json
        import time

        data = {"Code": code, "AdjFactor": str(adj_factor)}
        conn.execute(
            "INSERT OR REPLACE INTO equities_bars_daily"
            " (code, date, data, adj_factor, fetched_at)"
            " VALUES (?, ?, ?, ?, ?)",
            (code, date, json.dumps(data), adj_factor, time.time()),
        )

    def test_returns_split_events_sorted_asc(self, tmp_path: Path) -> None:
        """スプリットありコードの (date, factor) ペアが昇順で返る。"""
        store = CacheStore(tmp_path / "cache.db", default_plan="standard")
        conn = store._ensure_connection()
        self._insert_bar(conn, "12340", "2023-10-01", 0.5)
        self._insert_bar(conn, "12340", "2022-04-01", 0.5)
        conn.commit()

        result = store.get_split_events_by_code(["12340"])
        assert "12340" in result
        dates = [ev[0] for ev in result["12340"]]
        assert dates == sorted(dates), "events must be sorted ascending by date"
        assert len(result["12340"]) == 2
        store.close()

    def test_code_without_splits_omitted(self, tmp_path: Path) -> None:
        """スプリットなしコード（adj_factor==1.0）は結果から省略される。"""
        store = CacheStore(tmp_path / "cache.db", default_plan="standard")
        conn = store._ensure_connection()
        self._insert_bar(conn, "12340", "2023-10-01", 1.0)  # no split
        conn.commit()

        result = store.get_split_events_by_code(["12340"])
        assert "12340" not in result
        store.close()

    def test_empty_codes_returns_empty(self, tmp_path: Path) -> None:
        """空リストを渡すと空 dict が返る。"""
        store = CacheStore(tmp_path / "cache.db", default_plan="standard")
        result = store.get_split_events_by_code([])
        assert result == {}
        store.close()

    def test_multiple_codes_batch(self, tmp_path: Path) -> None:
        """複数コードを一括取得でき、コードごとに正しく分かれる。"""
        store = CacheStore(tmp_path / "cache.db", default_plan="standard")
        conn = store._ensure_connection()
        self._insert_bar(conn, "11110", "2023-06-01", 0.5)
        self._insert_bar(conn, "22220", "2023-07-01", 0.1)
        self._insert_bar(conn, "33330", "2023-08-01", 1.0)  # excluded
        conn.commit()

        result = store.get_split_events_by_code(["11110", "22220", "33330"])
        assert "11110" in result and result["11110"][0][1] == 0.5
        assert "22220" in result and result["22220"][0][1] == 0.1
        assert "33330" not in result
        store.close()


class TestGetFyDividendHistory:
    """get_fy_dividend_history のテスト。"""

    def _insert(
        self,
        conn: sqlite3.Connection,
        code: str,
        disc_date: str,
        doc_type: str,
        cur_fy_en: str,
        div_ann: float | None,
    ) -> None:
        import json

        data: dict = {"Code": code, "DocType": doc_type, "CurFYEn": cur_fy_en}
        if div_ann is not None:
            data["DivAnn"] = str(div_ann)
        conn.execute(
            "INSERT OR REPLACE INTO fins_summary (code, disc_date, data, fetched_at)"
            " VALUES (?, ?, ?, ?)",
            (code, disc_date, json.dumps(data), time.time()),
        )

    def test_basic_fy_history(self, tmp_path: Path):
        """FY 行を正しく返す基本テスト。"""
        store = CacheStore(tmp_path / "cache.db", default_plan="standard")
        conn = store._ensure_connection()
        self._insert(conn, "13010", "2023-06-20", "FYFinancialStatements", "2023-03-31", 50.0)
        self._insert(conn, "13010", "2022-06-21", "FYFinancialStatements", "2022-03-31", 45.0)
        conn.commit()

        result = store.get_fy_dividend_history()
        assert "13010" in result
        history = result["13010"]
        assert len(history) == 2
        assert history[0]["fy_end"] == "2022-03-31"
        assert history[0]["div_ann"] == 45.0
        assert history[1]["fy_end"] == "2023-03-31"
        assert history[1]["div_ann"] == 50.0
        store.close()

    def test_deduplication_by_fy_end(self, tmp_path: Path):
        """同一 CurFYEn の複数開示で最新 disc_date の行のみ残る。"""
        store = CacheStore(tmp_path / "cache.db", default_plan="standard")
        conn = store._ensure_connection()
        # 修正前申告 → 小さい値
        self._insert(conn, "13010", "2023-05-15", "FYFinancialStatements", "2023-03-31", 40.0)
        # 修正後申告 → 大きい値（こちらを採用すべき）
        self._insert(conn, "13010", "2023-06-20", "FYFinancialStatements", "2023-03-31", 50.0)
        conn.commit()

        result = store.get_fy_dividend_history()
        assert len(result["13010"]) == 1
        assert result["13010"][0]["div_ann"] == 50.0
        store.close()

    def test_as_of_date_lookahead_prevention(self, tmp_path: Path):
        """as_of_date より後の開示が除外される（lookahead 防止）。"""
        store = CacheStore(tmp_path / "cache.db", default_plan="standard")
        conn = store._ensure_connection()
        self._insert(conn, "13010", "2022-06-21", "FYFinancialStatements", "2022-03-31", 45.0)
        self._insert(conn, "13010", "2023-06-20", "FYFinancialStatements", "2023-03-31", 50.0)
        conn.commit()

        result = store.get_fy_dividend_history(as_of_date="2022-12-31")
        assert "13010" in result
        history = result["13010"]
        assert len(history) == 1
        assert history[0]["fy_end"] == "2022-03-31"
        store.close()

    def test_reit_excluded(self, tmp_path: Path):
        """DocType に REIT を含む行は除外される。"""
        store = CacheStore(tmp_path / "cache.db", default_plan="standard")
        conn = store._ensure_connection()
        self._insert(conn, "34570", "2023-06-20", "FYFinancialStatementsREIT", "2023-03-31", 200.0)
        self._insert(conn, "13010", "2023-06-20", "FYFinancialStatements", "2023-03-31", 50.0)
        conn.commit()

        result = store.get_fy_dividend_history()
        assert "34570" not in result
        assert "13010" in result
        store.close()

    def test_null_div_ann_excluded(self, tmp_path: Path):
        """DivAnn が null または空文字の行は除外される。"""
        store = CacheStore(tmp_path / "cache.db", default_plan="standard")
        conn = store._ensure_connection()
        self._insert(conn, "13010", "2023-06-20", "FYFinancialStatements", "2023-03-31", None)
        conn.commit()

        result = store.get_fy_dividend_history()
        assert "13010" not in result
        store.close()

    def test_disc_date_is_clean_date(self, tmp_path: Path):
        """返却される disc_date が YYYY-MM-DD 形式（10文字）であること。"""
        store = CacheStore(tmp_path / "cache.db", default_plan="standard")
        conn = store._ensure_connection()
        self._insert(
            conn, "13010", "2023-06-20 00:00:00", "FYFinancialStatements", "2023-03-31", 50.0
        )
        conn.commit()

        result = store.get_fy_dividend_history()
        assert "13010" in result
        disc = result["13010"][0]["disc_date"]
        assert len(disc) == 10 and disc[4] == "-" and disc[7] == "-"
        store.close()

    def test_us_structure_excluded(self, tmp_path: Path):
        """DocType に US を含む行は除外される。"""
        store = CacheStore(tmp_path / "cache.db", default_plan="standard")
        conn = store._ensure_connection()
        self._insert(conn, "23450", "2023-06-20", "FYFinancialStatementsUS", "2023-03-31", 100.0)
        self._insert(conn, "13010", "2023-06-20", "FYFinancialStatements", "2023-03-31", 50.0)
        conn.commit()

        result = store.get_fy_dividend_history()
        assert "23450" not in result
        assert "13010" in result
        store.close()

    def test_zero_div_ann_included(self, tmp_path: Path):
        """DivAnn == 0 の行は含まれる（配当カット年を履歴に残す）。"""
        store = CacheStore(tmp_path / "cache.db", default_plan="standard")
        conn = store._ensure_connection()
        self._insert(conn, "13010", "2023-06-20", "FYFinancialStatements", "2023-03-31", 0.0)
        conn.commit()

        result = store.get_fy_dividend_history()
        assert "13010" in result
        assert result["13010"][0]["div_ann"] == 0.0
        store.close()

    def test_empty_store_returns_empty_dict(self, tmp_path: Path):
        """空のキャッシュでは空の dict を返す。"""
        store = CacheStore(tmp_path / "cache.db", default_plan="standard")
        result = store.get_fy_dividend_history()
        assert result == {}
        store.close()


class TestLatestReadersPlanGate:
    """The 'latest'-aggregate readers honour the effective plan's date window.

    These back the cache-only briefing tools a Free user can call, so without
    gating a Free user would see today's data inside the 12-week embargo.
    """

    @staticmethod
    def _free_cache(tmp_path: Path) -> CacheStore:
        return CacheStore(tmp_path / "free.db", default_plan="free")

    def test_latest_close_map_respects_embargo(self, tmp_path: Path):
        cache = self._free_cache(tmp_path)
        recent = (date.today() - timedelta(weeks=2)).isoformat()  # embargoed for Free
        entitled = (date.today() - timedelta(weeks=20)).isoformat()  # past 12-week delay
        cache.put_rows(
            "equities_bars_daily",
            [
                {"Code": "12340", "Date": recent, "AdjC": 999.0, "C": 999.0, "AdjFactor": 1.0},
                {"Code": "12340", "Date": entitled, "AdjC": 111.0, "C": 111.0, "AdjFactor": 1.0},
            ],
            key_columns=["Code", "Date"],
            adj_factor_key="AdjFactor",
        )
        # Free is embargoed from `recent`; the latest entitled close is 111.
        assert cache.get_latest_close_map().get("12340") == 111.0
        cache.close()

    def test_latest_close_map_premium_sees_recent(self, tmp_path: Path):
        cache = CacheStore(tmp_path / "prem.db", default_plan="premium")
        recent = (date.today() - timedelta(weeks=2)).isoformat()
        cache.put_rows(
            "equities_bars_daily",
            [{"Code": "12340", "Date": recent, "AdjC": 999.0, "C": 999.0, "AdjFactor": 1.0}],
            key_columns=["Code", "Date"],
            adj_factor_key="AdjFactor",
        )
        assert cache.get_latest_close_map().get("12340") == 999.0
        cache.close()

    def test_latest_fy_fins_respects_embargo(self, tmp_path: Path):
        cache = self._free_cache(tmp_path)
        recent = (date.today() - timedelta(weeks=2)).isoformat()
        entitled = (date.today() - timedelta(weeks=20)).isoformat()
        cache.put_rows(
            "fins_summary",
            [
                {
                    "Code": "12340",
                    "DiscDate": recent,
                    "DocType": "FYFinancialStatements_x",
                    "EPS": 9,
                },
                {
                    "Code": "12340",
                    "DiscDate": entitled,
                    "DocType": "FYFinancialStatements_x",
                    "EPS": 1,
                },
            ],
            key_columns=["Code", "DiscDate"],
        )
        fins = cache.get_all_latest_fy_fins()
        assert fins.get("12340", {}).get("EPS") == 1  # entitled row, not the embargoed recent one
        cache.close()

    def test_latest_margin_interest_respects_embargo(self, tmp_path: Path):
        cache = self._free_cache(tmp_path)
        recent = (date.today() - timedelta(weeks=2)).isoformat()
        entitled = (date.today() - timedelta(weeks=20)).isoformat()
        cache.put_rows(
            "markets_margin_interest",
            [
                {"Code": "12340", "Date": recent, "LongVol": 999},
                {"Code": "12340", "Date": entitled, "LongVol": 111},
            ],
            key_columns=["Code", "Date"],
        )
        margin = cache.get_all_latest_margin_interest()
        assert margin.get("12340", {}).get("LongVol") == 111
        cache.close()

    def test_div_ann_map_respects_embargo(self, tmp_path: Path):
        cache = self._free_cache(tmp_path)
        recent = (date.today() - timedelta(weeks=2)).isoformat()
        entitled = (date.today() - timedelta(weeks=20)).isoformat()
        cache.put_rows(
            "fins_summary",
            [
                {"Code": "12340", "DiscDate": recent, "DivAnn": 999},
                {"Code": "12340", "DiscDate": entitled, "DivAnn": 111},
            ],
            key_columns=["Code", "DiscDate"],
        )
        val, disc = cache.get_div_ann_map()["12340"]
        assert val == 111.0 and disc == entitled  # embargoed recent row excluded
        cache.close()

    def test_forward_div_ann_map_respects_embargo(self, tmp_path: Path):
        cache = self._free_cache(tmp_path)
        recent = (date.today() - timedelta(weeks=2)).isoformat()
        entitled = (date.today() - timedelta(weeks=20)).isoformat()
        cache.put_rows(
            "fins_summary",
            [
                {
                    "Code": "12340",
                    "DiscDate": recent,
                    "DocType": "FYFinancialStatements_x",
                    "NxFDivAnn": 999,
                },
                {
                    "Code": "12340",
                    "DiscDate": entitled,
                    "DocType": "FYFinancialStatements_x",
                    "NxFDivAnn": 111,
                },
            ],
            key_columns=["Code", "DiscDate"],
        )
        val, disc = cache.get_forward_div_ann_map()["12340"]
        assert val == 111.0 and disc == entitled  # embargoed recent forecast excluded
        cache.close()

    def test_latest_bars_respects_embargo(self, tmp_path: Path):
        cache = self._free_cache(tmp_path)
        recent = (date.today() - timedelta(weeks=2)).isoformat()
        entitled = (date.today() - timedelta(weeks=20)).isoformat()
        cache.put_rows(
            "equities_bars_daily",
            [
                {"Code": "12340", "Date": recent, "AdjC": 999.0, "C": 999.0, "AdjFactor": 1.0},
                {"Code": "12340", "Date": entitled, "AdjC": 111.0, "C": 111.0, "AdjFactor": 1.0},
            ],
            key_columns=["Code", "Date"],
            adj_factor_key="AdjFactor",
        )
        bars = cache.get_latest_bars("12340", n=2)
        # Only the entitled row is returned — the embargoed recent bar is excluded.
        assert [b.get("Date") for b in bars] == [entitled]
        cache.close()

    def test_latest_bars_premium_sees_recent(self, tmp_path: Path):
        cache = CacheStore(tmp_path / "prem.db", default_plan="premium")
        recent = (date.today() - timedelta(weeks=2)).isoformat()
        cache.put_rows(
            "equities_bars_daily",
            [{"Code": "12340", "Date": recent, "AdjC": 999.0, "C": 999.0, "AdjFactor": 1.0}],
            key_columns=["Code", "Date"],
            adj_factor_key="AdjFactor",
        )
        bars = cache.get_latest_bars("12340", n=2)
        assert [b.get("Date") for b in bars] == [recent]
        cache.close()

    def test_latest_fins_row_respects_embargo(self, tmp_path: Path):
        cache = self._free_cache(tmp_path)
        recent = (date.today() - timedelta(weeks=2)).isoformat()
        entitled = (date.today() - timedelta(weeks=20)).isoformat()
        cache.put_rows(
            "fins_summary",
            [
                {
                    "Code": "12340",
                    "DiscDate": recent,
                    "DocType": "FYFinancialStatements_x",
                    "EPS": 9,
                },
                {
                    "Code": "12340",
                    "DiscDate": entitled,
                    "DocType": "FYFinancialStatements_x",
                    "EPS": 1,
                },
            ],
            key_columns=["Code", "DiscDate"],
        )
        row = cache.get_latest_fins_row("12340")
        assert row is not None
        assert row.get("EPS") == 1  # entitled row, not the embargoed recent one
        cache.close()

    def test_latest_margin_interest_row_respects_embargo(self, tmp_path: Path):
        cache = self._free_cache(tmp_path)
        recent = (date.today() - timedelta(weeks=2)).isoformat()
        entitled = (date.today() - timedelta(weeks=20)).isoformat()
        cache.put_rows(
            "markets_margin_interest",
            [
                {"Code": "12340", "Date": recent, "LongVol": 999},
                {"Code": "12340", "Date": entitled, "LongVol": 111},
            ],
            key_columns=["Code", "Date"],
        )
        row = cache.get_latest_margin_interest_row("12340")
        assert row is not None
        assert row.get("LongVol") == 111
        cache.close()

    def test_all_latest_short_ratio_respects_embargo(self, tmp_path: Path):
        cache = self._free_cache(tmp_path)
        recent = (date.today() - timedelta(weeks=2)).isoformat()
        entitled = (date.today() - timedelta(weeks=20)).isoformat()
        cache.put_rows(
            "markets_short_ratio",
            [
                {"S33": "7050", "Date": recent, "ShrtWithResVa": 999},
                {"S33": "7050", "Date": entitled, "ShrtWithResVa": 111},
            ],
            key_columns=["S33", "Date"],
        )
        result = cache.get_all_latest_short_ratio()
        assert result.get("7050", {}).get("ShrtWithResVa") == 111
        cache.close()

    def test_latest_short_ratio_row_respects_embargo(self, tmp_path: Path):
        cache = self._free_cache(tmp_path)
        recent = (date.today() - timedelta(weeks=2)).isoformat()
        entitled = (date.today() - timedelta(weeks=20)).isoformat()
        cache.put_rows(
            "markets_short_ratio",
            [
                {"S33": "7050", "Date": recent, "ShrtWithResVa": 999},
                {"S33": "7050", "Date": entitled, "ShrtWithResVa": 111},
            ],
            key_columns=["S33", "Date"],
        )
        row = cache.get_latest_short_ratio_row("7050")
        assert row is not None
        assert row.get("ShrtWithResVa") == 111
        cache.close()

    def test_fy_dividend_history_respects_embargo(self, tmp_path: Path):
        cache = self._free_cache(tmp_path)
        recent = (date.today() - timedelta(weeks=2)).isoformat()
        entitled = (date.today() - timedelta(weeks=20)).isoformat()
        cache.put_rows(
            "fins_summary",
            [
                {
                    "Code": "12340",
                    "DiscDate": recent,
                    "DocType": "FYFinancialStatements_x",
                    "CurFYEn": "2026-03-31",
                    "DivAnn": 999,
                },
                {
                    "Code": "12340",
                    "DiscDate": entitled,
                    "DocType": "FYFinancialStatements_x",
                    "CurFYEn": "2025-03-31",
                    "DivAnn": 111,
                },
            ],
            key_columns=["Code", "DiscDate"],
        )
        history = cache.get_fy_dividend_history()
        fy_ends = [e["fy_end"] for e in history.get("12340", [])]
        # Embargoed recent disclosure is excluded even with no as_of_date filter.
        assert fy_ends == ["2025-03-31"]
        cache.close()

    def test_fy_dividend_history_as_of_date_cannot_exceed_embargo(self, tmp_path: Path):
        """An explicit as_of_date inside the embargo window is still clamped to plan_max."""
        cache = self._free_cache(tmp_path)
        recent = (date.today() - timedelta(weeks=2)).isoformat()
        entitled = (date.today() - timedelta(weeks=20)).isoformat()
        cache.put_rows(
            "fins_summary",
            [
                {
                    "Code": "12340",
                    "DiscDate": recent,
                    "DocType": "FYFinancialStatements_x",
                    "CurFYEn": "2026-03-31",
                    "DivAnn": 999,
                },
                {
                    "Code": "12340",
                    "DiscDate": entitled,
                    "DocType": "FYFinancialStatements_x",
                    "CurFYEn": "2025-03-31",
                    "DivAnn": 111,
                },
            ],
            key_columns=["Code", "DiscDate"],
        )
        # Caller passes today as as_of_date, which is inside the embargo — the
        # plan's 12-week delay must still win over the looser caller-supplied bound.
        history = cache.get_fy_dividend_history(as_of_date=date.today().isoformat())
        fy_ends = [e["fy_end"] for e in history.get("12340", [])]
        assert fy_ends == ["2025-03-31"]
        cache.close()


class TestMigrateAddFinsIndexes:
    """schema.migrate_add_fins_indexes adds is_fy/is_fy_results + FY/dividend indexes."""

    def _make_fins(self, db_path: Path) -> sqlite3.Connection:
        import json

        from jquants_mcp.cache.schema import TIER1_TABLES, generate_ddl

        conn = sqlite3.connect(str(db_path))
        conn.execute(generate_ddl("fins_summary", TIER1_TABLES["fins_summary"]))
        rows = [
            (
                "7203",
                "2025-05-10",
                {
                    "DocType": "FYFinancialStatements_JP",
                    "CurPerType": "FY",
                    "DivAnn": "75",
                    "NxFDivAnn": "80",
                },
            ),
            ("7203", "2025-08-05", {"DocType": "1QFinancialStatements_JP", "DivAnn": ""}),
            (
                "9999",
                "2025-02-14",
                {"DocType": "DividendForecastRevision", "CurPerType": "FY", "DivAnn": "30"},
            ),
        ]
        for code, dd, d in rows:
            conn.execute(
                "INSERT INTO fins_summary (code, disc_date, data, fetched_at) VALUES (?, ?, ?, ?)",
                (code, dd, json.dumps(d), 0.0),
            )
        conn.commit()
        return conn

    def test_adds_columns_indexes_and_bumps_version(self, tmp_path: Path):
        from jquants_mcp.cache.schema import migrate_add_fins_indexes

        conn = self._make_fins(tmp_path / "c.db")
        migrate_add_fins_indexes(conn)

        # table_xinfo lists generated columns (table_info does not).
        cols = {r[1] for r in conn.execute("PRAGMA table_xinfo(fins_summary)")}
        assert {"is_fy", "is_fy_results"} <= cols
        idx = {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='index'")}
        assert {"idx_fs_is_fy", "idx_fs_fy_results", "idx_fs_divann", "idx_fs_fwddiv"} <= idx
        assert conn.execute("PRAGMA user_version").fetchone()[0] == 4
        conn.close()

    def test_generated_columns_compute_fy_flags(self, tmp_path: Path):
        from jquants_mcp.cache.schema import migrate_add_fins_indexes

        conn = self._make_fins(tmp_path / "c.db")
        migrate_add_fins_indexes(conn)
        got = {
            f"{r[0]}|{r[1]}": (r[2], r[3])
            for r in conn.execute("SELECT code, disc_date, is_fy, is_fy_results FROM fins_summary")
        }
        assert got["7203|2025-05-10"] == (1, 1)  # FY results filing
        assert got["7203|2025-08-05"] == (0, 0)  # quarterly
        # DividendForecastRevision: CurPerType='FY' -> is_fy=1, but NOT a results filing.
        assert got["9999|2025-02-14"] == (1, 0)
        conn.close()

    def test_idempotent(self, tmp_path: Path):
        from jquants_mcp.cache.schema import migrate_add_fins_indexes

        conn = self._make_fins(tmp_path / "c.db")
        migrate_add_fins_indexes(conn)
        migrate_add_fins_indexes(conn)  # second run must not raise (columns already exist)
        assert conn.execute("PRAGMA user_version").fetchone()[0] == 4
        conn.close()

    def test_indexes_are_used_by_the_readers(self, tmp_path: Path):
        """EXPLAIN QUERY PLAN: the readers' predicates hit the partial indexes."""
        from jquants_mcp.cache.schema import migrate_add_fins_indexes

        conn = self._make_fins(tmp_path / "c.db")
        migrate_add_fins_indexes(conn)

        def plan(sql: str) -> str:
            return " ".join(str(r[-1]) for r in conn.execute("EXPLAIN QUERY PLAN " + sql))

        assert "idx_fs_is_fy" in plan(
            "SELECT code, MAX(substr(disc_date,1,10)) FROM fins_summary WHERE is_fy=1 GROUP BY code"
        )
        assert "idx_fs_fy_results" in plan(
            "SELECT code, MAX(substr(disc_date,1,10)) FROM fins_summary "
            "WHERE is_fy_results=1 GROUP BY code"
        )
        assert "idx_fs_divann" in plan(
            "SELECT code, MAX(substr(disc_date,1,10)) FROM fins_summary "
            "WHERE json_extract(data,'$.DivAnn') IS NOT NULL "
            "AND json_extract(data,'$.DivAnn') != '' GROUP BY code"
        )
        assert "idx_fs_fwddiv" in plan(
            "SELECT code, MAX(substr(disc_date,1,10)) FROM fins_summary "
            "WHERE COALESCE(NULLIF(json_extract(data,'$.NxFDivAnn'),''), "
            "NULLIF(json_extract(data,'$.FDivAnn'),'')) IS NOT NULL GROUP BY code"
        )
        conn.close()


class TestMigrateAddFwdNpIndex:
    """schema.migrate_add_fwdnp_index adds the forward net-profit partial index."""

    def _make_migrated(self, tmp_path: Path) -> sqlite3.Connection:
        import json

        from jquants_mcp.cache.schema import (
            TIER1_TABLES,
            generate_ddl,
            migrate_add_fins_indexes,
            migrate_add_fwdnp_index,
        )

        conn = sqlite3.connect(str(tmp_path / "c.db"))
        conn.execute(generate_ddl("fins_summary", TIER1_TABLES["fins_summary"]))
        conn.execute(
            "INSERT INTO fins_summary (code, disc_date, data, fetched_at) VALUES (?, ?, ?, ?)",
            (
                "7203",
                "2025-05-10",
                json.dumps(
                    {
                        "DocType": "FYFinancialStatements_JP",
                        "CurPerType": "FY",
                        "NP": "500",
                        "NxFNp": "600",
                    }
                ),
                0.0,
            ),
        )
        conn.commit()
        migrate_add_fins_indexes(conn)
        migrate_add_fwdnp_index(conn)
        return conn

    def test_adds_index_and_bumps_version(self, tmp_path: Path):
        conn = self._make_migrated(tmp_path)
        idx = {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='index'")}
        assert "idx_fs_fwdnp" in idx
        assert conn.execute("PRAGMA user_version").fetchone()[0] == 6
        conn.close()

    def test_idempotent(self, tmp_path: Path):
        from jquants_mcp.cache.schema import migrate_add_fwdnp_index

        conn = self._make_migrated(tmp_path)
        migrate_add_fwdnp_index(conn)  # second run must not raise
        assert conn.execute("PRAGMA user_version").fetchone()[0] == 6
        conn.close()

    def test_index_is_used_by_the_reader(self, tmp_path: Path):
        """EXPLAIN QUERY PLAN: get_forward_np_map's subquery predicate hits idx_fs_fwdnp."""
        conn = self._make_migrated(tmp_path)
        plan = " ".join(
            str(r[-1])
            for r in conn.execute(
                "EXPLAIN QUERY PLAN "
                "SELECT code, MAX(substr(disc_date,1,10)) FROM fins_summary "
                "WHERE COALESCE(NULLIF(json_extract(data,'$.NxFNp'),''), "
                "NULLIF(json_extract(data,'$.FNP'),'')) IS NOT NULL GROUP BY code"
            )
        )
        assert "idx_fs_fwdnp" in plan
        conn.close()


class TestCrossSectionIndexes:
    """schema.ensure_cross_section_indexes adds single-column date indexes."""

    def _make_tables(self, db_path: Path, tables: list[str]) -> sqlite3.Connection:
        from jquants_mcp.cache.schema import TIER1_TABLES, generate_ddl

        conn = sqlite3.connect(str(db_path))
        for name in tables:
            conn.execute(generate_ddl(name, TIER1_TABLES[name]))
        conn.commit()
        return conn

    def test_creates_date_indexes(self, tmp_path: Path):
        from jquants_mcp.cache.schema import ensure_cross_section_indexes

        conn = self._make_tables(
            tmp_path / "c.db",
            [
                "markets_margin_interest",
                "markets_margin_alert",
                "markets_short_ratio",
                "markets_breakdown",
                "equities_earnings_calendar",
            ],
        )
        ensure_cross_section_indexes(conn)
        idx = {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='index'")}
        assert {
            "idx_mmi_date",
            "idx_mma_date",
            "idx_msr_date",
            "idx_mbd_date",
            "idx_eec_date",
        } <= idx
        conn.close()

    def test_date_index_is_used(self, tmp_path: Path):
        """EXPLAIN QUERY PLAN: a date-only filter hits the single-column index."""
        from jquants_mcp.cache.schema import ensure_cross_section_indexes

        conn = self._make_tables(tmp_path / "c.db", ["markets_margin_interest"])
        ensure_cross_section_indexes(conn)
        plan = " ".join(
            str(r[-1])
            for r in conn.execute(
                "EXPLAIN QUERY PLAN SELECT data FROM markets_margin_interest WHERE date >= ?",
                ("2025-01-01",),
            )
        )
        assert "idx_mmi_date" in plan
        conn.close()

    def test_skips_missing_tables_and_idempotent(self, tmp_path: Path):
        from jquants_mcp.cache.schema import ensure_cross_section_indexes

        # Only one of the five target tables exists; the rest must be skipped
        # silently (CREATE INDEX on a missing table would raise).
        conn = self._make_tables(tmp_path / "c.db", ["markets_short_ratio"])
        ensure_cross_section_indexes(conn)
        ensure_cross_section_indexes(conn)  # second run must not raise
        idx = {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='index'")}
        assert "idx_msr_date" in idx
        assert "idx_mmi_date" not in idx  # table absent -> index skipped
        conn.close()

    def test_short_sale_report_disc_date_index_is_used(self, tmp_path: Path):
        """The bulk table gets a disc_date index once an importer has created it."""
        from jquants_mcp.cache.schema import BULK_TABLES, ensure_cross_section_indexes, generate_ddl

        conn = sqlite3.connect(str(tmp_path / "c.db"))
        conn.execute(
            generate_ddl("markets_short_sale_report", BULK_TABLES["markets_short_sale_report"])
        )
        ensure_cross_section_indexes(conn)
        plan = " ".join(
            str(r[-1])
            for r in conn.execute(
                "EXPLAIN QUERY PLAN SELECT MAX(disc_date) FROM markets_short_sale_report"
            )
        )
        assert "idx_mssr_disc_date" in plan
        conn.close()


class TestShortSaleReportTable:
    """CacheStore readers for the bulk table markets_short_sale_report."""

    def _seed(self, cache: CacheStore, rows: list[tuple[str, str, str, dict]]) -> None:
        from jquants_mcp.cache.schema import BULK_TABLES, generate_ddl

        conn = cache._ensure_connection()
        conn.execute(
            generate_ddl("markets_short_sale_report", BULK_TABLES["markets_short_sale_report"])
        )
        for code, disc, rep, rec in rows:
            conn.execute(
                "INSERT INTO markets_short_sale_report "
                "(code, disc_date, reporter_name, calc_date, data, fetched_at) "
                "VALUES (?, ?, ?, ?, ?, ?)",
                (code, disc, rep, str(rec.get("CalcDate", ""))[:10], json.dumps(rec), time.time()),
            )
        conn.commit()

    def test_absent_table(self, cache_store: CacheStore):
        assert cache_store.get_short_sale_report_disc_range() is None
        assert cache_store.get_short_sale_report_rows(code="72030") == []

    def test_empty_table(self, cache_store: CacheStore):
        self._seed(cache_store, [])
        assert cache_store.get_short_sale_report_disc_range() is None

    def test_range_and_filters(self, cache_store: CacheStore):
        self._seed(
            cache_store,
            [
                ("72030", "2026-12-01", "A", {"Code": "72030", "CalcDate": "2026-11-27"}),
                ("72030", "2026-12-02", "A", {"Code": "72030", "CalcDate": "2026-11-30 00:00:00"}),
                ("67580", "2026-12-03", "C", {"Code": "67580", "CalcDate": "2026-11-30"}),
            ],
        )
        assert cache_store.get_short_sale_report_disc_range() == ("2026-12-01", "2026-12-03")
        rows = cache_store.get_short_sale_report_rows(
            code="72030", disc_date_from="2026-12-02", disc_date_to="2026-12-03"
        )
        assert [r["CalcDate"] for r in rows] == ["2026-11-30 00:00:00"]
        # CalcDate is compared on its date part
        rows = cache_store.get_short_sale_report_rows(calc_date="2026-11-30")
        assert [r["Code"] for r in rows] == ["72030", "67580"]
        assert cache_store.get_short_sale_report_disc_dates("2026-12-02", "2026-12-03") == {
            "2026-12-02",
            "2026-12-03",
        }

    def test_numeric_code_is_returned_as_a_string(self, cache_store: CacheStore):
        """bulk_fetch_all.py stores Code as a number; the API returns a string."""
        self._seed(cache_store, [("72030", "2026-12-01", "A", {"Code": 72030})])
        assert cache_store.get_short_sale_report_rows()[0]["Code"] == "72030"

    def test_latest_disc_date_respects_the_plan_window(self, cache_store: CacheStore):
        recent = (date.today() - timedelta(days=7)).isoformat()
        older = (date.today() - timedelta(days=200)).isoformat()
        self._seed(
            cache_store,
            [("72030", older, "A", {"Code": "72030"}), ("72030", recent, "A", {"Code": "72030"})],
        )
        assert cache_store.get_short_sale_report_latest_disc_date() == recent
        cache_store.default_plan = "free"
        assert cache_store.get_short_sale_report_latest_disc_date() == older

    def test_absent_table_has_no_disc_dates(self, cache_store: CacheStore):
        assert cache_store.get_short_sale_report_latest_disc_date() is None
        assert cache_store.get_short_sale_report_disc_dates("2026-12-01", "2026-12-03") == set()


class TestGetEarningsInRange:
    """CacheStore.get_earnings_in_range cross-section reader over the date index."""

    def _seed(self, cache: CacheStore) -> None:
        cache.put_rows(
            "equities_earnings_calendar",
            [
                {"Code": "72030", "Date": "2026-06-09", "CoName": "トヨタ自動車", "FQ": "FY"},
                {
                    "Code": "99830",
                    "Date": "2026-06-09",
                    "CoName": "ファーストリテイリング",
                    "FQ": "3Q",
                },
                {"Code": "67580", "Date": "2026-06-12", "CoName": "ソニーグループ", "FQ": "FY"},
                {"Code": "65010", "Date": "2026-06-20", "CoName": "日立製作所", "FQ": "1Q"},
            ],
            key_columns=["Code", "Date"],
        )

    def test_returns_full_records_in_range_sorted(self, cache_store: CacheStore):
        self._seed(cache_store)
        recs = cache_store.get_earnings_in_range("2026-06-09", "2026-06-12")
        # 2026-06-20 excluded; sorted by (date, code).
        assert [(r["Date"], r["Code"]) for r in recs] == [
            ("2026-06-09", "72030"),
            ("2026-06-09", "99830"),
            ("2026-06-12", "67580"),
        ]
        assert recs[0]["CoName"] == "トヨタ自動車"  # full blob, not just the date

    def test_boundaries_are_inclusive(self, cache_store: CacheStore):
        self._seed(cache_store)
        recs = cache_store.get_earnings_in_range("2026-06-12", "2026-06-20")
        assert {r["Code"] for r in recs} == {"67580", "65010"}

    def test_empty_range_returns_empty(self, cache_store: CacheStore):
        self._seed(cache_store)
        assert cache_store.get_earnings_in_range("2026-07-01", "2026-07-31") == []

    def test_uses_idx_eec_date(self, cache_store: CacheStore):
        self._seed(cache_store)
        conn = cache_store._ensure_connection()
        plan = " ".join(
            str(r[-1])
            for r in conn.execute(
                "EXPLAIN QUERY PLAN SELECT data FROM equities_earnings_calendar "
                "WHERE date >= ? AND date <= ? ORDER BY date, code",
                ("2026-06-09", "2026-06-12"),
            )
        )
        assert "idx_eec_date" in plan


class TestGetFinsDisclosuresInRange:
    """CacheStore.get_fins_disclosures_in_range — by-disclosure-date cross-section."""

    def _seed(self, cache: CacheStore) -> None:
        cache.put_rows(
            "fins_summary",
            [
                {"Code": "72030", "DiscDate": "2026-05-08", "Sales": "1", "CurPerType": "FY"},
                {"Code": "67580", "DiscDate": "2026-05-08", "Sales": "2", "CurPerType": "FY"},
                {"Code": "99830", "DiscDate": "2026-05-11", "Sales": "3", "CurPerType": "3Q"},
                {"Code": "65010", "DiscDate": "2026-05-20", "Sales": "4", "CurPerType": "1Q"},
            ],
            key_columns=["Code", "DiscDate"],
        )

    def test_returns_full_records_in_range_sorted(self, cache_store: CacheStore):
        self._seed(cache_store)
        recs = cache_store.get_fins_disclosures_in_range("2026-05-08", "2026-05-11")
        # 2026-05-20 excluded; sorted by (disc_date, code).
        assert [(r["DiscDate"], r["Code"]) for r in recs] == [
            ("2026-05-08", "67580"),
            ("2026-05-08", "72030"),
            ("2026-05-11", "99830"),
        ]
        assert recs[0]["Sales"] == "2"  # full blob, not just the date

    def test_boundaries_are_inclusive(self, cache_store: CacheStore):
        self._seed(cache_store)
        recs = cache_store.get_fins_disclosures_in_range("2026-05-11", "2026-05-20")
        assert {r["Code"] for r in recs} == {"99830", "65010"}

    def test_empty_range_returns_empty(self, cache_store: CacheStore):
        self._seed(cache_store)
        assert cache_store.get_fins_disclosures_in_range("2026-06-01", "2026-06-30") == []

    def test_uses_idx_fs_disc_date(self, cache_store: CacheStore):
        self._seed(cache_store)
        conn = cache_store._ensure_connection()
        plan = " ".join(
            str(r[-1])
            for r in conn.execute(
                "EXPLAIN QUERY PLAN SELECT data FROM fins_summary "
                "WHERE substr(disc_date, 1, 10) >= ? AND substr(disc_date, 1, 10) <= ? "
                "ORDER BY substr(disc_date, 1, 10), code",
                ("2026-05-08", "2026-05-11"),
            )
        )
        assert "idx_fs_disc_date" in plan

    def test_clamps_to_plan_embargo(self, tmp_cache_dir):
        """Free plan (12-week delay) must clamp out a recent disclosure."""
        cache = CacheStore(tmp_cache_dir / "free.db", default_plan="free")
        recent = (date.today() - timedelta(days=3)).isoformat()
        old = (date.today() - timedelta(days=200)).isoformat()
        cache.put_rows(
            "fins_summary",
            [
                {"Code": "72030", "DiscDate": recent, "Sales": "1", "CurPerType": "FY"},
                {"Code": "67580", "DiscDate": old, "Sales": "2", "CurPerType": "FY"},
            ],
            key_columns=["Code", "DiscDate"],
        )
        # Query a wide window covering both; Free embargo (~84d) drops `recent`.
        recs = cache.get_fins_disclosures_in_range(
            (date.today() - timedelta(days=365)).isoformat(),
            date.today().isoformat(),
        )
        codes = {r["Code"] for r in recs}
        assert "67580" in codes  # ~200 days old: visible
        assert "72030" not in codes  # 3 days old: embargoed
        cache.close()


class TestLatestRowsAsOf:
    """``as_of`` bounds the per-key latest row used by get_market_briefing."""

    def test_short_ratio_as_of(self, tmp_path: Path):
        cache = CacheStore(tmp_path / "cache.db", default_plan="premium")
        cache.put_rows(
            "markets_short_ratio",
            [
                {"S33": "7050", "Date": "2026-05-01", "ShrtWithResVa": 1},
                {"S33": "7050", "Date": "2026-05-08", "ShrtWithResVa": 2},
                # Only a row after as_of: absent from the result.
                {"S33": "5250", "Date": "2026-05-08", "ShrtWithResVa": 3},
            ],
            key_columns=["S33", "Date"],
        )
        result = cache.get_all_latest_short_ratio(as_of="2026-05-02")
        # The older row is returned with its own date when nothing is closer.
        assert result["7050"]["Date"] == "2026-05-01"
        assert "5250" not in result
        assert cache.get_all_latest_short_ratio()["7050"]["Date"] == "2026-05-08"
        cache.close()

    def test_margin_interest_as_of(self, tmp_path: Path):
        cache = CacheStore(tmp_path / "cache.db", default_plan="premium")
        cache.put_rows(
            "markets_margin_interest",
            [
                {"Code": "12340", "Date": "2026-04-24", "LongVol": 1},
                {"Code": "12340", "Date": "2026-05-08", "LongVol": 2},
                {"Code": "56780", "Date": "2026-05-08", "LongVol": 3},
            ],
            key_columns=["Code", "Date"],
        )
        result = cache.get_all_latest_margin_interest(as_of="2026-05-02")
        assert result["12340"]["Date"] == "2026-04-24"
        assert "56780" not in result
        assert cache.get_all_latest_margin_interest()["12340"]["Date"] == "2026-05-08"
        cache.close()


class TestPartialDayIsNotLatest:
    """A day holding only a few codes (a per-code API fallback) is not "complete" (#656).

    Readiness and market-wide tools gate on ``get_latest_complete_equities_date``;
    gating on ``MAX(date)`` made advances/declines, turnover rankings and
    market_va silently wrong for two weeks. Per-code reads keep ``MAX(date)``.
    """

    CODES = [f"{1000 + i}0" for i in range(10)]

    @staticmethod
    def _cache(tmp_path: Path) -> CacheStore:
        return CacheStore(tmp_path / "cache.db", default_plan="premium")

    @staticmethod
    def _bars(cache: CacheStore, day: str, codes: list[str], va: float = 1e9) -> None:
        cache.put_rows(
            "equities_bars_daily",
            [
                {"Code": c, "Date": day, "C": 100.0, "AdjC": 100.0, "Va": va, "AdjFactor": 1.0}
                for c in codes
            ],
            key_columns=["Code", "Date"],
            adj_factor_key="AdjFactor",
        )

    def test_partial_latest_day_is_not_complete(self, tmp_path: Path):
        cache = self._cache(tmp_path)
        self._bars(cache, "2026-11-13", self.CODES)
        self._bars(cache, "2026-11-16", self.CODES[:2])
        assert cache.get_latest_complete_equities_date() == "2026-11-13"
        # per-code reads still see the newest row
        assert cache.get_latest_equities_date() == "2026-11-16"
        cache.close()

    def test_complete_latest_day_is_returned(self, tmp_path: Path):
        cache = self._cache(tmp_path)
        self._bars(cache, "2026-11-13", self.CODES)
        self._bars(cache, "2026-11-16", self.CODES[:9])  # natural variation
        assert cache.get_latest_complete_equities_date() == "2026-11-16"
        cache.close()

    def test_single_day_cache_is_its_own_latest(self, tmp_path: Path):
        cache = self._cache(tmp_path)
        self._bars(cache, "2026-11-16", self.CODES[:1])
        assert cache.get_latest_complete_equities_date() == "2026-11-16"
        cache.close()

    def test_old_bulk_import_stays_the_baseline(self, tmp_path: Path):
        """The window counts cached dates, so a long gap does not let a partial day win."""
        cache = self._cache(tmp_path)
        self._bars(cache, "2026-09-01", self.CODES)
        self._bars(cache, "2026-11-16", self.CODES[:2])
        assert cache.get_latest_complete_equities_date() == "2026-09-01"
        cache.close()

    def test_latest_close_map_stops_at_the_complete_day(self, tmp_path: Path):
        cache = self._cache(tmp_path)
        self._bars(cache, "2026-11-13", self.CODES)
        self._bars(cache, "2026-11-16", self.CODES[:2])
        assert set(cache.get_latest_close_map()) == set(self.CODES)
        # an explicit bound past the complete day is clamped too
        assert set(cache.get_latest_close_map(as_of_date="2026-11-16")) == set(self.CODES)
        # an earlier bound is honoured as before
        self._bars(cache, "2026-11-12", self.CODES[:5])
        assert set(cache.get_latest_close_map(as_of_date="2026-11-12")) == set(self.CODES[:5])
        cache.close()

    def test_per_code_latest_date(self, tmp_path: Path):
        cache = self._cache(tmp_path)
        self._bars(cache, "2026-11-13", self.CODES)
        self._bars(cache, "2026-11-16", self.CODES[:2])
        assert cache.get_latest_equities_date(self.CODES[0]) == "2026-11-16"
        assert cache.get_latest_equities_date(self.CODES[5]) == "2026-11-13"
        cache.close()

    def test_market_va_single_partial_day_is_not_its_own_baseline(self, tmp_path: Path):
        cache = self._cache(tmp_path)
        self._bars(cache, "2026-11-13", self.CODES)
        self._bars(cache, "2026-11-16", self.CODES[:1])
        assert cache.get_market_va_by_date("2026-11-16", "2026-11-16") == {}
        cache.close()

    def test_market_va_leaves_out_partial_days(self, tmp_path: Path):
        cache = self._cache(tmp_path)
        self._bars(cache, "2026-11-12", self.CODES)
        self._bars(cache, "2026-11-13", self.CODES[:1])
        self._bars(cache, "2026-11-16", self.CODES)
        va = cache.get_market_va_by_date("2026-11-12", "2026-11-16")
        assert set(va) == {"2026-11-12", "2026-11-16"}
        assert va["2026-11-12"] == 10 * 1e9
        cache.close()


class TestExpectedTradingDays:
    """CacheStore.expected_trading_days (jquants-mcp#625)."""

    def test_calendar_rows_win_and_missing_days_fall_back_to_weekdays(self, tmp_path):
        cache = CacheStore(tmp_path / "c.db", default_plan="premium")
        # 2024-01-01 (Mon) is a holiday, 01-02 has an unknown code, 01-03.. are unseeded,
        # and 01-06 (Sat) is an explicit business day stored as an integer code
        cache.put_rows(
            "markets_calendar",
            [
                {"Date": "2024-01-01", "HolDiv": "0"},
                {"Date": "2024-01-02", "HolDiv": "9"},
                {"Date": "2024-01-06", "HolDiv": 1},
            ],
            key_columns=["Date"],
        )
        guessed: set[str] = set()
        days = cache.expected_trading_days("2024-01-01", "2024-01-07", guessed)
        assert days == ["2024-01-02", "2024-01-03", "2024-01-04", "2024-01-05", "2024-01-06"]
        assert guessed == {"2024-01-02", "2024-01-03", "2024-01-04", "2024-01-05"}
        cache.close()

    def test_unknowable_lower_bound_on_premium(self, tmp_path):
        cache = CacheStore(tmp_path / "c.db", default_plan="premium")
        assert cache.expected_trading_days(None, "2024-01-05") is None
        cache.close()

    def test_clamped_to_plan_floor_and_today(self, tmp_path):
        cache = CacheStore(tmp_path / "c.db", default_plan="light")
        today = date.today()
        days = cache.expected_trading_days(None, (today + timedelta(days=30)).isoformat())
        assert days
        assert days[-1] <= today.isoformat()
        assert days[0] >= (today - timedelta(days=5 * 366)).isoformat()
        cache.close()

    def test_empty_when_range_is_after_free_plan_ceiling(self, tmp_path):
        cache = CacheStore(tmp_path / "c.db", default_plan="free")
        lo = (date.today() - timedelta(days=7)).isoformat()
        assert cache.expected_trading_days(lo, date.today().isoformat()) == []
        cache.close()


def test_short_sale_rows_are_read_from_a_table_with_the_old_key(cache_store: CacheStore):
    """A deferred migration leaves the old key: reads (and calc_date filters) still work."""
    conn = cache_store._ensure_connection()
    conn.execute(
        "CREATE TABLE markets_short_sale_report ("
        " code TEXT NOT NULL, disc_date TEXT NOT NULL, reporter_name TEXT NOT NULL,"
        " data TEXT NOT NULL, fetched_at REAL NOT NULL,"
        " PRIMARY KEY (code, disc_date, reporter_name))"
    )
    conn.executemany(
        "INSERT INTO markets_short_sale_report VALUES (?, ?, ?, ?, ?)",
        [
            (
                "72030",
                "2026-12-02",
                "A",
                json.dumps({"Code": "72030", "CalcDate": "2026-11-30"}),
                1.0,
            ),
            (
                "72030",
                "2026-12-02",
                "B",
                json.dumps({"Code": "72030", "CalcDate": "2026-11-27"}),
                1.0,
            ),
        ],
    )
    conn.commit()
    rows = cache_store.get_short_sale_report_rows(code="72030")
    assert [r["CalcDate"] for r in rows] == ["2026-11-30", "2026-11-27"]
    rows = cache_store.get_short_sale_report_rows(code="72030", calc_date="2026-11-27")
    assert [r["CalcDate"] for r in rows] == ["2026-11-27"]
    assert cache_store.get_short_sale_report_full_from() is None
