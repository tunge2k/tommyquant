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

import data_store as ds
import downloaders
import db          # noqa: E402
import data_manager as dm        # noqa: E402


class _TempDB(unittest.TestCase):
    """把 data_store 的 DB_PATH 指向临时库, 避免污染真实数据"""

    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="gm_store_test_")
        self.db = os.path.join(self.tmp, "test.db")
        self._orig = db.DB_PATH
        db.DB_PATH = self.db
        ds.init_db()

    def tearDown(self):
        db.DB_PATH = self._orig
        ds.invalidate_stats()
        shutil.rmtree(self.tmp, ignore_errors=True)


class TestSchema(_TempDB):
    def test_gm_adj_factor_table_exists(self):
        conn = ds.get_conn()
        cols = [r[1] for r in conn.execute("PRAGMA table_info(gm_adj_factor)")]
        conn.close()
        self.assertEqual(cols, ["symbol", "adj_factor", "sec_type", "updated_at"])

    def test_gm_dividend_tables_exist(self):
        conn = ds.get_conn()
        ev_cols = [r[1] for r in conn.execute("PRAGMA table_info(gm_dividend_event)")]
        sync_cols = [r[1] for r in conn.execute("PRAGMA table_info(gm_dividend_sync)")]
        alert_cols = [r[1] for r in conn.execute("PRAGMA table_info(gm_split_alert)")]
        conn.close()
        self.assertEqual(ev_cols, ["symbol", "date", "cash_div", "share_ratio", "updated_at"])
        self.assertEqual(sync_cols, ["symbol", "events", "updated_at"])
        self.assertEqual(alert_cols, ["symbol", "date", "kind", "detail", "updated_at"])

    def test_adj_factor_map_empty(self):
        self.assertEqual(ds.gm_adj_factor_map(), {})


class TestGmUpdateBars(_TempDB):
    def _rows(self, sym, date, close=10.0):
        return [{"symbol": sym, "date": date, "open": 9.0, "high": 11.0,
                 "low": 8.5, "close": close, "volume": 1000.0, "amount": 10000.0}]

    def test_write_and_read(self):
        with mock.patch.object(downloaders, "_gm_source") as m:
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
        with mock.patch.object(downloaders, "_gm_source") as m:
            m.return_value.available.return_value = False
            got = ds.gm_update_bars(["sh600519"], "stock", "2026-11-18", "2026-11-18")
        self.assertEqual(got, {})

    def test_exception_returns_empty(self):
        """取数异常不得抛出, 由上层降级"""
        with mock.patch.object(downloaders, "_gm_source") as m:
            m.return_value.available.return_value = True
            m.return_value.fetch_daily_bars_bulk.side_effect = RuntimeError("boom")
            got = ds.gm_update_bars(["sh600519"], "stock", "2026-11-18", "2026-11-18")
        self.assertEqual(got, {})

    def test_coverage_updated(self):
        with mock.patch.object(downloaders, "_gm_source") as m:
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
        with mock.patch.object(downloaders, "_gm_source") as m:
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
    @staticmethod
    def _ev(sym, date, cash=0.0, sdr=0.0):
        return {"symbol": sym, "date": date, "cash_div": cash, "share_div_ratio": sdr}

    def test_cum_div_accumulation(self):
        """批量 snapshot 给单次每股分红 → 按日期升序累加成库内累计分红口径"""
        events = [self._ev("sh510300", "2020-01-15", 0.033),
                  self._ev("sh510300", "2020-07-15", 0.048),
                  self._ev("sh510300", "2021-01-15", 0.035)]
        with mock.patch.object(downloaders, "_gm_source") as m:
            m.return_value.available.return_value = True
            m.return_value.fetch_dividends_snapshot.return_value = events
            n = ds.gm_update_dividends(["sh510300"])
        self.assertEqual(n, 3)
        conn = ds.get_conn()
        rows = conn.execute(
            "SELECT date, cum_div FROM etf_dividend WHERE symbol='sh510300' "
            "ORDER BY date").fetchall()
        conn.close()
        self.assertEqual(rows, [("2020-01-15", 0.033), ("2020-07-15", 0.081),
                                ("2021-01-15", 0.116)])

    def test_add_only_never_overwrites(self):
        """只补不覆盖: 库内已有日期的 cum 原值不动, 只插缺失日期"""
        conn = ds.get_conn()
        conn.execute("INSERT INTO etf_dividend (symbol, date, cum_div, updated_at) "
                     "VALUES ('sh510300','2020-01-15',0.033,'2026-01-01')")
        conn.commit()
        conn.close()
        events = [self._ev("sh510300", "2020-01-15", 0.999),   # 同日不同金额 → 不得覆盖
                  self._ev("sh510300", "2020-07-15", 0.048),
                  self._ev("sh510300", "2026-12-02", 0.052)]
        with mock.patch.object(downloaders, "_gm_source") as m:
            m.return_value.available.return_value = True
            m.return_value.fetch_dividends_snapshot.return_value = events
            n = ds.gm_update_dividends(["sh510300"])
        self.assertEqual(n, 2)                      # 只新增 2 行
        conn = ds.get_conn()
        rows = conn.execute(
            "SELECT date, cum_div FROM etf_dividend WHERE symbol='sh510300' "
            "ORDER BY date").fetchall()
        conn.close()
        self.assertEqual(rows, [("2020-01-15", 0.033),    # 原值保留
                                ("2020-07-15", 0.081),    # 0.033 + 0.048
                                ("2026-12-02", 0.133)])   # 0.081 + 0.052

    def test_event_table_and_freshness(self):
        """权威事件落 gm_dividend_event; 新鲜度写独立 gm_dividend_sync (不碰新浪表)"""
        events = [self._ev("sh510300", "2020-01-15", 0.033, 2.0)]
        with mock.patch.object(downloaders, "_gm_source") as m:
            m.return_value.available.return_value = True
            m.return_value.fetch_dividends_snapshot.return_value = events
            # sh510500 无事件也要留新鲜度痕, 否则每天重复全量对账
            ds.gm_update_dividends(["sh510300", "sh510500"])
        conn = ds.get_conn()
        ev = conn.execute("SELECT symbol, date, cash_div, share_ratio "
                          "FROM gm_dividend_event").fetchall()
        sync = dict(conn.execute("SELECT symbol, events FROM gm_dividend_sync").fetchall())
        sina = conn.execute("SELECT COUNT(*) FROM etf_dividend_sync").fetchone()[0]
        conn.close()
        self.assertEqual(ev, [("sh510300", "2020-01-15", 0.033, 2.0)])
        self.assertEqual(sync, {"sh510300": 1, "sh510500": 0})
        self.assertEqual(sina, 0)   # 不得写新浪新鲜度表, 避免互斥「喂饱」

    def test_snapshot_failure_returns_zero(self):
        with mock.patch.object(downloaders, "_gm_source") as m:
            m.return_value.available.return_value = True
            m.return_value.fetch_dividends_snapshot.side_effect = RuntimeError("boom")
            self.assertEqual(ds.gm_update_dividends(["sh510300"]), 0)

    def test_unavailable_returns_zero(self):
        with mock.patch.object(downloaders, "_gm_source") as m:
            m.return_value.available.return_value = False
            self.assertEqual(ds.gm_update_dividends(["sh510300"]), 0)


class TestMergeDivEvents(unittest.TestCase):
    """_merge_div_events: 只补不覆盖 + 累计口径推进"""

    def test_lib_rows_untouched(self):
        lib = [("2020-01-15", 0.033)]
        gm = [("2020-01-15", 0.999, 0.0), ("2020-07-15", 0.048, 0.0)]
        self.assertEqual(ds._merge_div_events(lib, gm), [("2020-07-15", 0.081)])

    def test_accumulates_from_zero_without_lib(self):
        gm = [("2020-01-15", 0.033, 0.0), ("2020-07-15", 0.048, 0.0)]
        self.assertEqual(ds._merge_div_events([], gm),
                         [("2020-01-15", 0.033), ("2020-07-15", 0.081)])

    def test_split_marker_keeps_cum(self):
        """折算日无现金 → 记 cum 不变的 marker 行, 后续现金继续累加"""
        lib = [("2020-01-15", 0.5)]
        gm = [("2021-03-11", 0.0, 2.0), ("2022-01-15", 0.1, 0.0)]
        self.assertEqual(ds._merge_div_events(lib, gm),
                         [("2021-03-11", 0.5), ("2022-01-15", 0.6)])

    def test_event_before_lib_first_date(self):
        """库前历史事件先补, 走到库内首行时累计同步为库内权威值"""
        lib = [("2015-04-15", 0.0)]
        gm = [("2010-06-15", 0.12, 0.0)]
        self.assertEqual(ds._merge_div_events(lib, gm), [("2010-06-15", 0.12)])


class TestGmSplitCheck(_TempDB):
    """份额折算校验: 启发式 vs 权威 share_ratio → gm_split_alert"""

    def _bars(self, sym, pairs):
        conn = ds.get_conn()
        for d, c in pairs:
            conn.execute(
                "INSERT INTO daily_bar (symbol, date, open, high, low, close, "
                "volume, amount, asset_type) VALUES (?,?,?,?,?,?,?,?,'etf')",
                (sym, d, c, c, c, c, 1000.0, 10000.0))
        conn.commit()
        conn.close()

    def _auth(self, sym, d, sr):
        conn = ds.get_conn()
        conn.execute("INSERT INTO gm_dividend_event (symbol, date, cash_div, "
                     "share_ratio, updated_at) VALUES (?,?,0,?,?)",
                     (sym, d, sr, "2026-12-03"))
        conn.commit()
        conn.close()

    def test_missed_extra_mismatch(self):
        # extra: 价格跳变但权威无折算事件
        self._bars("sz159901", [("2026-01-05", 1.0), ("2026-01-06", 0.4)])
        # missed: 权威大幅折算 (sr=2 → 期望 0.5) 但价格无跳变
        self._bars("sz159902", [("2026-01-05", 1.0), ("2026-01-06", 1.0)])
        self._auth("sz159902", "2026-01-06", 2.0)
        # mismatch: 检出 0.7 vs 期望 0.5 (偏差 40% > 25%)
        self._bars("sz159903", [("2026-01-05", 1.0), ("2026-01-06", 0.7)])
        self._auth("sz159903", "2026-01-06", 2.0)
        # 事件日无行情 (未覆盖) → 不算漏检
        self._auth("sz159904", "2020-01-06", 2.0)
        # 小幅折算 (sr=1.02 → 期望 0.98 在阈值带内) → 不算漏检
        self._bars("sz159905", [("2026-01-05", 1.0), ("2026-01-06", 1.0)])
        self._auth("sz159905", "2026-01-06", 1.02)

        res = ds.gm_split_check()
        self.assertEqual(res["missed"], 1)
        self.assertEqual(res["extra"], 1)
        self.assertEqual(res["mismatch"], 1)
        self.assertEqual(res["events"], 4)

        conn = ds.get_conn()
        rows = conn.execute(
            "SELECT symbol, date, kind FROM gm_split_alert ORDER BY symbol").fetchall()
        conn.close()
        self.assertEqual(rows, [
            ("sz159901", "2026-01-06", "extra_by_heuristic"),
            ("sz159902", "2026-01-06", "missed_by_heuristic"),
            ("sz159903", "2026-01-06", "ratio_mismatch")])

        # 重复执行: 全量重写, 结果稳定
        self.assertEqual(ds.gm_split_check(), res)


class TestGmUpdateAdjFactors(_TempDB):
    def test_write_and_map(self):
        items = [{"symbol": "sh600519", "adj_factor": 1.23, "sec_type": 1},
                 {"symbol": "sh510300", "adj_factor": 0.98, "sec_type": 2}]
        with mock.patch.object(downloaders, "_gm_source") as m:
            m.return_value.available.return_value = True
            m.return_value.fetch_instruments.return_value = items
            n = ds.gm_update_adj_factors()
        self.assertEqual(n, 2)
        mp = ds.gm_adj_factor_map()
        self.assertAlmostEqual(mp["sh600519"], 1.23)
        self.assertAlmostEqual(mp["sh510300"], 0.98)

    def test_idempotent(self):
        items = [{"symbol": "sh600519", "adj_factor": 1.23, "sec_type": 1}]
        with mock.patch.object(downloaders, "_gm_source") as m:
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
        with mock.patch.object(downloaders, "find_bar_holes", return_value=holes), \
                mock.patch.object(downloaders, "gm_update_bars", side_effect=fake_update_bars):
            rows = dm._gm_fill_holes("etf", ["2026-11-02", "2026-11-03", "2026-11-04"])
        self.assertEqual(rows, 3)
        self.assertEqual(len(captured), 2)
        by_syms = {tuple(c[0]): c for c in captured}
        self.assertIn(("sh510300", "sh510500"), by_syms)
        self.assertIn(("sh510600",), by_syms)
        self.assertEqual(by_syms[("sh510300", "sh510500")][2], "2026-11-03")
        self.assertEqual(by_syms[("sh510300", "sh510500")][3], "2026-11-03")

    def test_no_holes_no_call(self):
        with mock.patch.object(downloaders, "find_bar_holes", return_value={}), \
                mock.patch.object(downloaders, "gm_update_bars") as m:
            self.assertEqual(dm._gm_fill_holes("etf", ["2026-11-02"]), 0)
        m.assert_not_called()

    def test_empty_days(self):
        with mock.patch.object(downloaders, "find_bar_holes") as m:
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

        with mock.patch.object(downloaders, "gm_update_bars", side_effect=fake_update_bars):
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

        with mock.patch.object(downloaders, "gm_update_bars", side_effect=fake_update_bars):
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
