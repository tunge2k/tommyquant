# -*- coding: utf-8 -*-
"""issue #14: 回测口径校准测试 — 成本对齐系统真实费率 + 不完整年度排除"""
import importlib
import os
import sqlite3
import sys
import tempfile
import unittest
from unittest import mock

import pandas as pd

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)

from research.zt_ml_tb import config  # noqa: E402
from research.zt_ml_tb import train  # noqa: E402


def _wf_df(last_date: str):
    """构造跨越多个年度的最小数据帧（_wf_test_years 只用 year/date 列）"""
    dates = pd.date_range("2025-01-01", last_date, freq="D")
    return pd.DataFrame({"date": dates.strftime("%Y-%m-%d"),
                         "year": dates.year})


class TestWfIncompleteYear(unittest.TestCase):
    """改动二: walk-forward 排除数据内最大年份（不完整年度）"""

    def test_last_year_excluded(self):
        df = _wf_df("2026-12-14")     # 数据只到 2026 年中 → 2026 须排除
        years, ex = train._wf_test_years(df)
        self.assertNotIn(2026, years)
        self.assertIn(2025, years)
        self.assertEqual(set(ex), {"2026"})
        e = ex["2026"]
        self.assertEqual(e["last_date"], "2026-12-14")
        self.assertEqual(e["bars"], int((df["year"] == 2026).sum()))
        self.assertIn("不完整", e["reason"])

    def test_first_year_only_not_excluded(self):
        """数据过短（max_year == FIRST_TEST_YEAR）时保留, 避免年度段清空"""
        df = pd.DataFrame({"date": ["2014-06-30"], "year": [2014]})
        years, ex = train._wf_test_years(df)
        self.assertEqual(years, [2014])
        self.assertEqual(ex, {})

    def test_excluded_year_would_pollute_ic_gate(self):
        """排除后的年份序列不再包含数据末端年份（wf_report 门槛输入一致性）"""
        years, _ = train._wf_test_years(_wf_df("2026-12-14"))
        self.assertTrue(all(y < 2026 for y in years))


class TestRealCost(unittest.TestCase):
    """改动一: COST 默认读系统真实费率, ZT_ML_COST 显式覆盖回退旧口径"""

    def _reload(self, env_extra):
        env = {"ZT_ML_COST": "", "ZT_SYS_DB": os.path.join(
            tempfile.gettempdir(), "_no_such_stock_db_xyz")}
        env.update(env_extra)
        with mock.patch.dict(os.environ, env):
            importlib.reload(config)

    def tearDown(self):
        self._reload({})   # 恢复: 干净 env 下重新加载, 保持其余测试口径一致

    def test_real_single_side_value(self):
        self.assertAlmostEqual(config._real_single_side_cost(), 0.001375, places=9)

    def test_system_fees_from_db(self):
        with tempfile.TemporaryDirectory() as d:
            db = os.path.join(d, "stock.db")
            conn = sqlite3.connect(db)
            conn.execute("CREATE TABLE app_settings (key TEXT, value TEXT)")
            conn.executemany("INSERT INTO app_settings VALUES (?,?)", [
                ("cost_commission_rate", "0.00025"),
                ("cost_stamp_tax_rate", "0.0006"),
                ("cost_transfer_fee_rate", "0.00002"),
                ("cost_slippage_rate", "0.0015")])
            conn.commit()
            conn.close()
            with mock.patch.dict(os.environ, {"ZT_SYS_DB": db}):
                f = config._system_fees()
                self.assertEqual(f["commission"], 0.00025)
                self.assertEqual(f["stamp"], 0.0006)
                self.assertEqual(f["transfer"], 0.00002)
                self.assertEqual(f["slip"], 0.0015)
                # 买入 = 佣金+过户+滑点; 卖出 = 佣金+印花+过户+滑点; COST 取均值
                buy = 0.00025 + 0.00002 + 0.0015
                sell = 0.00025 + 0.0006 + 0.00002 + 0.0015
                self.assertAlmostEqual(config._real_single_side_cost(),
                                       (buy + sell) / 2, places=12)

    def test_system_fees_missing_key_falls_back(self):
        with tempfile.TemporaryDirectory() as d:
            db = os.path.join(d, "stock.db")
            conn = sqlite3.connect(db)
            conn.execute("CREATE TABLE app_settings (key TEXT, value TEXT)")
            conn.execute("INSERT INTO app_settings VALUES ('cost_commission_rate','0.0003')")
            conn.commit()
            conn.close()
            with mock.patch.dict(os.environ, {"ZT_SYS_DB": db}):
                f = config._system_fees()
            self.assertEqual(f["commission"], 0.0003)
            self.assertEqual(f["stamp"], config._REAL_FEES_DEFAULT["stamp"])

    def test_missing_db_falls_back(self):
        self._reload({})
        self.assertEqual(config.COST_SOURCE, "系统真实费率(app_settings)")
        self.assertAlmostEqual(config.COST, 0.001375, places=9)

    def test_env_override_legacy(self):
        """ZT_ML_COST=0.002 → 旧口径对照（双边 0.4%）"""
        self._reload({"ZT_ML_COST": "0.002"})
        self.assertEqual(config.COST, 0.002)
        self.assertIn("旧口径", config.COST_SOURCE)

    def test_source_printed_by_sim_convention(self):
        """sim 的成本口径打印引用 COST_SOURCE（口径来源可见）"""
        import inspect
        from research.zt_ml_tb import sim
        src = inspect.getsource(sim)
        self.assertIn("COST_SOURCE", src)


if __name__ == "__main__":
    unittest.main()
