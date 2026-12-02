# -*- coding: utf-8 -*-
"""掘金数据落库测试（不访问网络 / 用临时库）

运行: py -3.13 -m unittest discover -s tests
"""
import os
import shutil
import sqlite3
import sys
import tempfile
import unittest
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import data_store as ds          # noqa: E402
import data_manager as dm        # noqa: E402


class _TempDB(unittest.TestCase):
    """把 data_store 的 DB_PATH 指向临时库, 避免污染真实数据"""

    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="gm_store_test_")
        self.db = os.path.join(self.tmp, "test.db")
        self._orig = ds.DB_PATH
        ds.DB_PATH = self.db
        ds.init_db()

    def tearDown(self):
        ds.DB_PATH = self._orig
        ds.invalidate_stats()
        shutil.rmtree(self.tmp, ignore_errors=True)


class TestSchema(_TempDB):
    def test_gm_adj_factor_table_exists(self):
        conn = ds.get_conn()
        cols = [r[1] for r in conn.execute("PRAGMA table_info(gm_adj_factor)")]
        conn.close()
        self.assertEqual(cols, ["symbol", "adj_factor", "sec_type", "updated_at"])

    def test_adj_factor_map_empty(self):
        self.assertEqual(ds.gm_adj_factor_map(), {})


class TestGmUpdateBars(_TempDB):
    def _rows(self, sym, date, close=10.0):
        return [{"symbol": sym, "date": date, "open": 9.0, "high": 11.0,
                 "low": 8.5, "close": close, "volume": 1000.0, "amount": 10000.0}]

    def test_write_and_read(self):
        with mock.patch.object(ds, "_gm_source") as m:
            m.return_value.available.return_value = True
            m.return_value.fetch_daily_bars_bulk.return_value = self._rows("sh600519", "2026-11-18")
            got = ds.gm_update_bars(["sh600519"], "stock", "2026-11-18", "2026-11-18")
        self.assertEqual(got, {"sh600519": 1})
        conn = ds.get_conn()
        row = conn.execute(
            "SELECT date, close, volume, amount, asset_type FROM daily_bar "
            "WHERE symbol='sh600519'").fetchone()
        conn.close()
        self.assertEqual(row[0], "2026-11-18")
        self.assertEqual(row[1], 10.0)
        self.assertEqual(row[2], 1000.0)
        self.assertEqual(row[3], 10000.0)
        self.assertEqual(row[4], "stock")

    def test_unavailable_source_returns_empty(self):
        with mock.patch.object(ds, "_gm_source") as m:
            m.return_value.available.return_value = False
            got = ds.gm_update_bars(["sh600519"], "stock", "2026-11-18", "2026-11-18")
        self.assertEqual(got, {})

    def test_exception_returns_empty(self):
        """取数异常不得抛出, 由上层降级"""
        with mock.patch.object(ds, "_gm_source") as m:
            m.return_value.available.return_value = True
            m.return_value.fetch_daily_bars_bulk.side_effect = RuntimeError("boom")
            got = ds.gm_update_bars(["sh600519"], "stock", "2026-11-18", "2026-11-18")
        self.assertEqual(got, {})

    def test_coverage_updated(self):
        with mock.patch.object(ds, "_gm_source") as m:
            m.return_value.available.return_value = True
            m.return_value.fetch_daily_bars_bulk.return_value = self._rows("sh600519", "2026-11-18")
            ds.gm_update_bars(["sh600519"], "stock", "2026-11-18", "2026-11-18")
        cov = ds.get_all_coverage("daily_bar")
        self.assertIn("sh600519", cov)
        self.assertEqual(cov["sh600519"][0], "2026-11-18")
        self.assertEqual(cov["sh600519"][1], "2026-11-18")

    def test_existing_row_not_overwritten(self):
        """D2 决策「历史不动」: 库内已有日期不得被 gm 覆盖

        库内旧行来自 akshare/新浪 (2 位小数、整百成交量), gm 是 3 位小数、
        精确成交量; 若覆盖会改变历史成交额口径 → 影响 amt_ma20 门槛与回测结论。
        """
        ds.upsert_bars_batch({"sh600519": [
            {"date": "2026-11-18", "open": 1400.0, "high": 1420.0, "low": 1390.0,
             "close": 1410.0, "volume": 100.0, "amount": 141000.0}]},
            asset_type="stock")
        gm_rows = [{"symbol": "sh600519", "date": "2026-11-18", "open": 1400.5,
                    "high": 1420.5, "low": 1390.5, "close": 1410.5,
                    "volume": 999.0, "amount": 999999.0},
                   {"symbol": "sh600519", "date": "2026-12-02", "open": 1500.0,
                    "high": 1510.0, "low": 1490.0, "close": 1505.0,
                    "volume": 500.0, "amount": 750000.0}]
        with mock.patch.object(ds, "_gm_source") as m:
            m.return_value.available.return_value = True
            m.return_value.fetch_daily_bars_bulk.return_value = gm_rows
            got = ds.gm_update_bars(["sh600519"], "stock", "2026-11-18", "2026-12-02")
        self.assertEqual(got, {"sh600519": 1})       # 只写了缺口那 1 行
        conn = ds.get_conn()
        old = conn.execute(
            "SELECT close, volume FROM daily_bar WHERE symbol='sh600519' "
            "AND date='2026-11-18'").fetchone()
        new = conn.execute(
            "SELECT close FROM daily_bar WHERE symbol='sh600519' "
            "AND date='2026-12-02'").fetchone()
        conn.close()
        self.assertEqual(old, (1410.0, 100.0))       # 历史行原值不变
        self.assertEqual(new, (1505.0,))            # 缺口行写入 gm 值


class TestGmUpdateDividends(_TempDB):
    def test_cum_div_accumulation(self):
        """掘金给单次每股分红 → 按日期升序累加成库内累计分红口径"""
        events = [{"date": "2020-01-15", "cash_div": 0.033},
                  {"date": "2020-07-15", "cash_div": 0.048},
                  {"date": "2021-01-15", "cash_div": 0.035}]
        with mock.patch.object(ds, "_gm_source") as m:
            m.return_value.available.return_value = True
            m.return_value.fetch_dividends.return_value = events
            n = ds.gm_update_dividends(["sh510300"])
        self.assertEqual(n, 3)
        conn = ds.get_conn()
        rows = conn.execute(
            "SELECT date, cum_div FROM etf_dividend WHERE symbol='sh510300' "
            "ORDER BY date").fetchall()
        conn.close()
        self.assertEqual(rows, [("2020-01-15", 0.033), ("2020-07-15", 0.081),
                                ("2021-01-15", 0.116)])

    def test_sync_progress_written(self):
        """无分红标的也要留痕, 否则每天重复请求"""
        with mock.patch.object(ds, "_gm_source") as m:
            m.return_value.available.return_value = True
            m.return_value.fetch_dividends.return_value = []
            ds.gm_update_dividends(["sh510300"])
        conn = ds.get_conn()
        row = conn.execute(
            "SELECT symbol FROM etf_dividend_sync WHERE symbol='sh510300'").fetchone()
        conn.close()
        self.assertIsNotNone(row)

    def test_symbol_failure_skipped(self):
        with mock.patch.object(ds, "_gm_source") as m:
            m.return_value.available.return_value = True

            def boom(sym):
                raise RuntimeError("boom")

            m.return_value.fetch_dividends.side_effect = boom
            self.assertEqual(ds.gm_update_dividends(["sh510300"]), 0)


class TestGmUpdateAdjFactors(_TempDB):
    def test_write_and_map(self):
        items = [{"symbol": "sh600519", "adj_factor": 1.23, "sec_type": 1},
                 {"symbol": "sh510300", "adj_factor": 0.98, "sec_type": 2}]
        with mock.patch.object(ds, "_gm_source") as m:
            m.return_value.available.return_value = True
            m.return_value.fetch_instruments.return_value = items
            n = ds.gm_update_adj_factors()
        self.assertEqual(n, 2)
        mp = ds.gm_adj_factor_map()
        self.assertAlmostEqual(mp["sh600519"], 1.23)
        self.assertAlmostEqual(mp["sh510300"], 0.98)

    def test_idempotent(self):
        items = [{"symbol": "sh600519", "adj_factor": 1.23, "sec_type": 1}]
        with mock.patch.object(ds, "_gm_source") as m:
            m.return_value.available.return_value = True
            m.return_value.fetch_instruments.return_value = items
            ds.gm_update_adj_factors()
            ds.gm_update_adj_factors()
        conn = ds.get_conn()
        n = conn.execute("SELECT COUNT(*) FROM gm_adj_factor").fetchone()[0]
        conn.close()
        self.assertEqual(n, 1)


class TestFindBarHoles(_TempDB):
    """库内「中间空洞」检测"""

    def test_detect_middle_hole(self):
        ds.upsert_bars_batch({"sh510300": [
            {"date": "2026-11-02", "open": 4.0, "high": 4.1, "low": 3.9,
             "close": 4.0, "volume": 100.0, "amount": 400.0},
            {"date": "2026-11-04", "open": 4.0, "high": 4.1, "low": 3.9,
             "close": 4.05, "volume": 100.0, "amount": 405.0}]}, asset_type="etf")
        days = ["2026-11-02", "2026-11-03", "2026-11-04"]
        holes = ds.find_bar_holes("etf", days)
        self.assertEqual(holes, {"sh510300": ["2026-11-03"]})

    def test_no_hole(self):
        ds.upsert_bars_batch({"sh510300": [
            {"date": "2026-11-02", "open": 4.0, "high": 4.1, "low": 3.9,
             "close": 4.0, "volume": 100.0, "amount": 400.0},
            {"date": "2026-11-03", "open": 4.0, "high": 4.1, "low": 3.9,
             "close": 4.0, "volume": 100.0, "amount": 400.0}]}, asset_type="etf")
        days = ["2026-11-02", "2026-11-03"]
        self.assertEqual(ds.find_bar_holes("etf", days), {})

    def test_prelisting_not_counted(self):
        """上市前的空白不算空洞 (没有历史记录的标的直接忽略)"""
        ds.upsert_bars_batch({"sh510300": [
            {"date": "2026-11-04", "open": 4.0, "high": 4.1, "low": 3.9,
             "close": 4.0, "volume": 100.0, "amount": 400.0}]}, asset_type="etf")
        days = ["2026-11-02", "2026-11-03", "2026-11-04"]
        # 11-02/03 是上市前, 不算洞
        self.assertEqual(ds.find_bar_holes("etf", days), {})

    def test_kind_isolated(self):
        ds.upsert_bars_batch({"sh600519": [
            {"date": "2026-11-02", "open": 1.0, "high": 1.1, "low": 0.9,
             "close": 1.0, "volume": 10.0, "amount": 10.0}]}, asset_type="stock")
        days = ["2026-11-02", "2026-11-03"]
        self.assertEqual(ds.find_bar_holes("etf", days), {})


class TestGmFillHoles(unittest.TestCase):
    """data_manager 空洞修补"""

    def test_groups_by_missing_dates(self):
        """相同缺失日期集合的标的合并成一次区间请求"""
        captured = []

        def fake_update_bars(symbols, kind, start, end):
            captured.append((sorted(symbols), kind, start, end))
            return {s: 1 for s in symbols}

        holes = {"sh510300": ["2026-11-03"], "sh510500": ["2026-11-03"],
                 "sh510600": ["2026-11-04"]}
        with mock.patch.object(ds, "find_bar_holes", return_value=holes), \
                mock.patch.object(ds, "gm_update_bars", side_effect=fake_update_bars):
            rows = dm._gm_fill_holes("etf", ["2026-11-02", "2026-11-03", "2026-11-04"])
        self.assertEqual(rows, 3)
        self.assertEqual(len(captured), 2)
        by_syms = {tuple(c[0]): c for c in captured}
        self.assertIn(("sh510300", "sh510500"), by_syms)
        self.assertIn(("sh510600",), by_syms)
        self.assertEqual(by_syms[("sh510300", "sh510500")][2], "2026-11-03")
        self.assertEqual(by_syms[("sh510300", "sh510500")][3], "2026-11-03")

    def test_no_holes_no_call(self):
        with mock.patch.object(ds, "find_bar_holes", return_value={}), \
                mock.patch.object(ds, "gm_update_bars") as m:
            self.assertEqual(dm._gm_fill_holes("etf", ["2026-11-02"]), 0)
        m.assert_not_called()

    def test_empty_days(self):
        with mock.patch.object(ds, "find_bar_holes") as m:
            self.assertEqual(dm._gm_fill_holes("etf", []), 0)
        m.assert_not_called()


class TestManagerIntegration(unittest.TestCase):
    """data_manager 梯队接入"""

    def test_split_kind(self):
        etf, stock = dm._split_kind(["sh510300", "sh600519", "sz159919", "sz300750"])
        self.assertEqual(sorted(etf), ["sh510300", "sz159919"])
        self.assertEqual(sorted(stock), ["sh600519", "sz300750"])

    def test_gm_fill_gaps_uses_range(self):
        """掘金梯队必须用精确区间取数 (不按日全市场)"""
        captured = []

        def fake_update_bars(symbols, kind, start, end):
            captured.append((list(symbols), kind, start, end))
            return {s: 1 for s in symbols}

        with mock.patch.object(ds, "gm_update_bars", side_effect=fake_update_bars):
            rows, remain = dm._gm_fill_gaps({("2026-11-10", "2026-11-12"): ["sh510300", "sh600519"]})
        self.assertEqual(rows, 2)
        self.assertEqual(remain, {})
        self.assertTrue(captured)
        for _syms, _kind, start, end in captured:
            self.assertEqual(start, "2026-11-10")
            self.assertEqual(end, "2026-11-12")

    def test_gm_fill_gaps_returns_remainder(self):
        """未补上的缺口交回后续梯队 (自动降级)"""
        def fake_update_bars(symbols, kind, start, end):
            # ETF 成功, 个股失败
            if kind == "etf":
                return {s: 1 for s in symbols}
            return {}

        with mock.patch.object(ds, "gm_update_bars", side_effect=fake_update_bars):
            rows, remain = dm._gm_fill_gaps({("2026-11-10", "2026-11-12"): ["sh510300", "sh600519"]})
        self.assertEqual(rows, 1)
        self.assertEqual(remain[("2026-11-10", "2026-11-12")], ["sh600519"])

    def test_gm_unavailable_noop(self):
        with mock.patch.dict(os.environ, {"GM_ENABLED": "0"}):
            rows, remain = dm._gm_fill_gaps({("2026-11-10", "2026-11-12"): ["sh510300"]})
        self.assertEqual(rows, 0)
        self.assertIn(("2026-11-10", "2026-11-12"), remain)


if __name__ == "__main__":
    unittest.main()
