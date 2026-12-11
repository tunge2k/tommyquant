# -*- coding: utf-8 -*-
"""双引擎回归红线装置（任务 #6②）

复用掘金 A/B 零差异装置思路：同一份因子数据分别跑事件驱动引擎
(run_backtest) 与向量化引擎 (run_fast)，断言：
  1. selection_dates 集合完全一致（选股口径红线）
  2. trade_dates 集合一致
  3. 绩效核心指标一致（total_return / max_drawdown / trades_count 容差内）
  4. fill_blocks 涨跌停拦截计数一致（撮合层单点维护的回归保障）

任一漂移即红。选股函数选 select_momentum（双引擎均有实现）。
"""
import os
import sys
import unittest

import numpy as np
import pandas as pd

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)

import backtest_engine as be  # noqa: E402
import fast_backtest as fb  # noqa: E402


def _make_feat(n=320, seeds=None):
    """构造 5 只标的日线: 动量有差异, 保证选股日有实际轮换"""
    dates = pd.bdate_range("2023-01-03", periods=n)
    feat = {}
    for i, code in enumerate(("sh510300", "sz159915", "sh512760",
                              "sz159949", "sh588000")):
        ret = 0.0002 + 0.0004 * i + 0.0005 * np.sin(np.arange(n) / 18 + i)
        close = 1.0 * np.cumprod(1 + ret)
        feat[code] = pd.DataFrame({
            "date": dates, "open": close, "high": close * 1.01,
            "low": close * 0.99, "close": close,
            "volume": 1e6 / close, "amount": 1e8,
            "turnover": 0.01, "outstanding_share": 1e9,
        })
    for code, df in feat.items():
        feat[code] = be.add_factors(df, code=code)
    return feat


class DualEngineParityTest(unittest.TestCase):
    """事件驱动 vs 向量化: 选股日/成交日/绩效/撮合拦截 零差异红线"""

    def test_parity_on_same_data(self):
        feat = _make_feat()
        common = dict(
            initial_capital=1_000_000, top_n=3, hold_days=10,
            start_date="2023-06-01", end_date="2024-06-28",
        )
        r_ev = be.run_backtest(feat, be.select_momentum,
                               strategy_params={}, **common)
        r_fast = fb.run_fast(feat, be.select_momentum,
                             strategy_params={}, **common)

        # 1) 选股日集合一致 (红线)
        self.assertEqual(set(map(str, r_ev["selection_dates"])),
                         set(map(str, r_fast["selection_dates"])),
                         "选股日集合漂移: 双引擎选股口径不一致")

        # 2) 成交日集合一致
        self.assertEqual(set(map(str, r_ev["trade_dates"])),
                         set(map(str, r_fast["trade_dates"])),
                         "成交日集合漂移: 撮合口径不一致")

        # 3) 绩效核心指标一致 (向量化仅换选股实现, 撮合复用同层)
        p_ev, p_fast = r_ev["performance"], r_fast["performance"]
        for k in ("total_return", "max_drawdown"):
            self.assertAlmostEqual(float(p_ev[k]), float(p_fast[k]),
                                  delta=0.01,
                                  msg=f"{k} 双引擎不一致: "
                                      f"{p_ev[k]} vs {p_fast[k]}")
        self.assertEqual(int(p_ev["trades_count"]), int(p_fast["trades_count"]),
                         "交易笔数漂移")

        # 4) 撮合拦截计数一致 (涨跌停/停牌规则单点维护的回归保障)
        self.assertEqual(r_ev["fill_blocks"], r_fast["fill_blocks"],
                         "撮合拦截计数漂移: matching.py 单点维护失效")

    def test_fast_rejected_buys_field_present(self):
        """fast 引擎返回结构与事件引擎对齐 (rejected_buys/cash_floor_hits)"""
        feat = _make_feat(n=200)
        r = fb.run_fast(feat, be.select_momentum, strategy_params={},
                        initial_capital=1_000_000, top_n=3, hold_days=10,
                        start_date="2023-06-01", end_date="2023-12-29")
        self.assertIn("rejected_buys", r)
        self.assertIn("cash_floor_hits", r)


if __name__ == "__main__":
    unittest.main()
