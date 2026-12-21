# -*- coding: utf-8 -*-
"""issue #34: 换手/市值数据同源对齐 + 写库不被覆盖 的单元测试。"""
import os
import sqlite3
import tempfile
import unittest

import numpy as np
import pandas as pd


class TestAlignMarketCols(unittest.TestCase):
    """align_market_cols: 研究库覆盖 / 生产库兜底 / 双缺失计数"""

    def _df(self):
        return pd.DataFrame({
            "date": ["2026-12-01", "2026-12-02", "2026-12-03"],
            "close": [10.0, 11.0, 12.0],
            "turnover_pct": [1.0, np.nan, np.nan],
            "cap_yi": [50.0, np.nan, np.nan],
        })

    def test_research_overrides_and_fills(self):
        import ml_limit_up as m
        mkt = {"sh600000": pd.DataFrame({
            "date": ["2026-12-01", "2026-12-02"],
            "turn": [2.0, 3.0], "circ_mv": [100000.0, 200000.0]})}
        st = {"filled": 0, "stock": 0, "missing": 0}
        out, st = m.align_market_cols("sh600000", self._df(), mkt, st)
        self.assertAlmostEqual(out["turnover_pct"].iloc[0], 2.0)   # 研究库优先
        self.assertAlmostEqual(out["turnover_pct"].iloc[1], 3.0)   # 缺失补齐
        self.assertAlmostEqual(out["cap_yi"].iloc[1], 20.0)        # 万元→亿元
        self.assertTrue(np.isnan(out["turnover_pct"].iloc[2]))     # 两边都无 → 保持 NaN
        self.assertEqual(st["filled"], 2)                          # 研究库提供换手的行数
        self.assertEqual(st["missing"], 1)                         # 换算手仍缺的行数

    def test_stock_fallback_kept(self):
        import ml_limit_up as m
        out, st = m.align_market_cols("sh600001", self._df(), {}, {"filled": 0,
                                                                  "stock": 0, "missing": 0})
        self.assertAlmostEqual(out["turnover_pct"].iloc[0], 1.0)   # 生产库值保留
        self.assertEqual(st["stock"], 1)                           # 换算手命中生产库
        self.assertEqual(st["missing"], 2)                         # 生产库也缺 2 行

    def test_empty_df_no_raise(self):
        import ml_limit_up as m
        out, st = m.align_market_cols("x", pd.DataFrame(), {}, None)
        self.assertTrue(out.empty)
        self.assertEqual(st["missing"], 0)

    def test_missing_research_db_returns_empty(self):
        import ml_limit_up as m
        got = m.research_market_map("2026-01-01", "2026-01-02",
                                    path=os.path.join(tempfile.gettempdir(), "no_such.db"))
        self.assertEqual(got, {})


class TestDailyBarUpsert(unittest.TestCase):
    """写库 SQL: 换手/股本用 COALESCE 保留旧值, 其它列按新值覆盖"""

    def test_sql_coalesce_only_keep_cols(self):
        import data_store
        sql = data_store._DailyBarUpsert.SQL
        self.assertIn("ON CONFLICT(symbol, date) DO UPDATE", sql)
        self.assertIn("turnover = COALESCE(excluded.turnover, daily_bar.turnover)", sql)
        self.assertIn("outstanding_share = COALESCE(excluded.outstanding_share, "
                      "daily_bar.outstanding_share)", sql)
        self.assertIn("close = excluded.close", sql)

    def test_clean_rejects_out_of_range(self):
        import data_store
        rows = [["sh600000", "2026-12-01", 1, 2, 0.5, 1.0, 100, 1000,
                 5e8, 0.002, "stock"],
                ["sh600001", "2026-12-01", 1, 2, 0.5, 1.0, 100, 1000,
                 -1, 12.0, "stock"]]
        bad = data_store._DailyBarUpsert.clean(rows)
        self.assertEqual(bad, 2)
        self.assertAlmostEqual(rows[0][9], 0.002)
        self.assertIsNone(rows[1][8])
        self.assertIsNone(rows[1][9])

    def test_upsert_keeps_old_turnover(self):
        """同一 (symbol,date) 二次写入无换手 → 旧换手/股本保留 (回归 issue #34)"""
        import data_store
        p = os.path.join(tempfile.mkdtemp(), "t.db")
        c = sqlite3.connect(p)
        c.execute("CREATE TABLE daily_bar (symbol TEXT, date TEXT, open REAL, high REAL, "
                  "low REAL, close REAL, volume REAL, amount REAL, "
                  "outstanding_share REAL, turnover REAL, asset_type TEXT, "
                  "PRIMARY KEY(symbol, date))")
        cols = ",".join(data_store._DailyBarUpsert.COLS)
        ph = ",".join(["?"] * len(data_store._DailyBarUpsert.COLS))
        c.execute(f"INSERT INTO daily_bar ({cols}) VALUES ({ph})",
                  ["sh600000", "2026-12-01", 1, 2, 0.5, 1.0, 100, 1000, 5e8, 0.002, "stock"])
        c.execute(data_store._DailyBarUpsert.SQL,
                  ["sh600000", "2026-12-01", 1, 2, 0.5, 1.5, 100, 1000, None, None, "stock"])
        r = c.execute("SELECT close, outstanding_share, turnover FROM daily_bar").fetchone()
        c.close()
        self.assertAlmostEqual(r[0], 1.5)      # 行情按新值覆盖
        self.assertAlmostEqual(r[1], 5e8)      # 股本保留
        self.assertAlmostEqual(r[2], 0.002)    # 换手保留


class TestFillTurnoverSql(unittest.TestCase):
    """日更落库后自动补齐: 股本取最近非空值, 换手=volume/股本"""

    def test_fill_semantics(self):
        import data_store
        p = os.path.join(tempfile.mkdtemp(), "f.db")
        c = sqlite3.connect(p)
        c.execute("CREATE TABLE daily_bar (symbol TEXT, date TEXT, open REAL, high REAL, "
                  "low REAL, close REAL, volume REAL, amount REAL, outstanding_share "
                  "REAL, turnover REAL, asset_type TEXT, PRIMARY KEY(symbol, date))")
        ins = ("INSERT INTO daily_bar (symbol,date,open,high,low,close,volume,amount,"
               "outstanding_share,turnover,asset_type) VALUES (?,?,?,?,?,?,?,?,?,?,?)")
        c.execute(ins, ["sh600000", "2026-12-18", 1, 2, .5, 10, 1000, 1, 1e8, 0.001, "stock"])
        c.execute(ins, ["sh600000", "2026-12-21", 1, 2, .5, 10, 2500, 1, None, None, "stock"])
        c.execute(data_store._FILL_SHARES_SQL, ("2026-12-21",))
        c.execute(data_store._FILL_TURN_SQL, ("2026-12-21",))
        r = c.execute("SELECT outstanding_share, turnover FROM daily_bar "
                      "WHERE date='2026-12-21'").fetchone()
        c.close()
        self.assertAlmostEqual(r[0], 1e8)       # 股本沿用最近非空
        self.assertAlmostEqual(r[1], 2500 / 1e8)  # 换手按当日成交量计算


if __name__ == "__main__":
    unittest.main()