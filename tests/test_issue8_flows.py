# -*- coding: utf-8 -*-
"""issue #8 买卖双向流水单测（纯记录, 不参与任何决策）。

覆盖:
  1) 展示层纯函数 flows_summary / flows_table: 配平、总费用、现金流合计、筛选排序;
  2) 合成数据跑一次真实 _sim_ctx（不碰 DB）: 流水字段完整性、买卖配平、
     现金流重放闭合到期末权益、卖出 pnl/ret 与平仓明细一致。
"""
import unittest

import ml_monitor


class TestFlowsSummary(unittest.TestCase):
    """手写 flows（数值可逐项核对）: 10000 股, 买 10.0 卖 11.0, 单边 0.2% 费用"""

    FLOWS = [
        dict(side="buy", sym="sz000001", date="2024-01-03", price=10.0,
             shares=10000, notional=100000.0, fee=200.0, cash_after=899800.0,
             reason="entry", score=1.0),
        dict(side="sell", sym="sz000001", date="2024-01-10", price=11.0,
             shares=10000, notional=110000.0, fee=220.0, cash_after=1009580.0,
             pnl=9580.0, ret=0.095609, hold=5, reason="止盈", score=1.0),
    ]

    def test_summary_numbers(self):
        s = ml_monitor.flows_summary(self.FLOWS)
        self.assertEqual((s["buys"], s["sells"], s["imbalance"]), (1, 1, 0))
        self.assertAlmostEqual(s["fee_total"], 420.0, places=6)
        # 买: -(100000+200); 卖: 110000-220 → 净 9580
        self.assertAlmostEqual(s["cash_flow"], 9580.0, places=6)
        # 重放闭合: 起始 1e6 + 净现金流 == 最后一笔现金余额
        self.assertAlmostEqual(1e6 + s["cash_flow"],
                               self.FLOWS[-1]["cash_after"], places=6)

    def test_empty_and_imbalance(self):
        s = ml_monitor.flows_summary([])
        self.assertEqual((s["buys"], s["sells"], s["imbalance"],
                          s["fee_total"], s["cash_flow"]), (0, 0, 0, 0.0, 0.0))
        s2 = ml_monitor.flows_summary(self.FLOWS[:1])     # 只有买入 → 差额 +1
        self.assertEqual(s2["imbalance"], 1)

    def test_table_filter_and_sort(self):
        rows = self.FLOWS + [dict(
            side="buy", sym="sh600000", date="2024-01-04", price=8.0,
            shares=1000, notional=8000.0, fee=16.0, cash_after=1001564.0,
            reason="entry", score=0.5)]
        t = ml_monitor.flows_table(rows)
        self.assertEqual(len(t), 3)
        self.assertEqual(list(t["date"]), sorted(t["date"]))   # 按 date 升序
        self.assertTrue(set(t["side"]) <= {"buy", "sell"})
        b = ml_monitor.flows_table(rows, "buy")
        self.assertEqual(len(b), 2)
        self.assertTrue((b["side"] == "buy").all())
        s = ml_monitor.flows_table(rows, "sell")
        self.assertEqual(len(s), 1)
        self.assertEqual(s.loc[0, "reason"], "止盈")
        empty = ml_monitor.flows_table([])
        self.assertEqual(list(empty.columns), list(ml_monitor.FLOW_COLS))
        self.assertEqual(len(empty), 0)


class TestSimFlowsRecord(unittest.TestCase):
    """合成数据（单个标的、day0 打分 day1 开盘进场、day6 止盈离场）"""

    DATES = ["2024-01-02", "2024-01-03", "2024-01-04", "2024-01-05",
             "2024-01-08", "2024-01-09", "2024-01-10", "2024-01-11",
             "2024-01-12"]

    @classmethod
    def setUpClass(cls):
        import numpy as np
        import pandas as pd
        import research.zt_ml_tb as tb
        cls.np, cls.pd, cls.tb = np, pd, tb
        cls._bench = tb.sim._benchmark           # 基准走 DB, 合成场景下置空
        tb.sim._benchmark = lambda s, e: pd.Series(dtype=float)

    @classmethod
    def tearDownClass(cls):
        cls.tb.sim._benchmark = cls._bench

    def _mk(self, exit_idx, exit_price, px):
        pd = self.pd
        dates = self.DATES
        rows, oos = [], []
        for i, d in enumerate(dates):
            p = px[i]
            rows.append(dict(date=d, symbol="sz000001", close=p,
                             high=p + 0.2, low=p - 0.2, open=p,
                             entry_open=px[0], entry_date=dates[1],
                             exit_date=dates[exit_idx], exit_price=exit_price,
                             ret_tb=exit_price / px[0] - 1, max_ret=0.2,
                             env_up_ratio=1.0))
            oos.append(dict(date=d, symbol="sz000001",
                            score=1.0 if i == 0 else 0.1))
        return pd.DataFrame(rows), pd.DataFrame(oos)

    def _bars(self, px):
        np = self.np
        closes = self.pd.Series(px).to_numpy("float32")
        return {"sz000001": (np.array(self.DATES), closes, closes * 1.01,
                             closes * 0.99, closes)}

    def _run(self, df, oos, bars, cost=0.002):
        tb = self.tb
        cfg = tb.config
        old = (cfg.ROTATE, cfg.MIN_HOLD, cfg.RANK_BUFFER, cfg.TOP_N,
               cfg.WINDOW, cfg.GATE, cfg.TP_PCT, cfg.COOLDOWN, cfg.ENTRY_RANK,
               cfg.UP_PCT, cfg.DN_PCT, cfg.FILL_MODE, cfg.LIMIT_FILTER,
               cfg.EXIT_MODE)
        cfg.ROTATE, cfg.MIN_HOLD, cfg.RANK_BUFFER = False, 3, 0
        cfg.TOP_N, cfg.WINDOW, cfg.GATE = 1, 5, 0.0
        cfg.TP_PCT, cfg.COOLDOWN, cfg.ENTRY_RANK = 0.0, 0, 0
        cfg.UP_PCT, cfg.DN_PCT = 0.10, 0.06
        cfg.FILL_MODE, cfg.LIMIT_FILTER = "barrier", False
        cfg.EXIT_MODE = "fixed"
        old_lb = tb.sim._load_bars
        tb.sim._load_bars = lambda a, b: bars
        try:
            return tb._sim_once(gate=False, cost=cost, data=df, oos=oos)
        finally:
            (cfg.ROTATE, cfg.MIN_HOLD, cfg.RANK_BUFFER, cfg.TOP_N, cfg.WINDOW,
             cfg.GATE, cfg.TP_PCT, cfg.COOLDOWN, cfg.ENTRY_RANK, cfg.UP_PCT,
             cfg.DN_PCT, cfg.FILL_MODE, cfg.LIMIT_FILTER,
             cfg.EXIT_MODE) = old
            tb.sim._load_bars = old_lb

    def test_recorded_flows_fields_and_closure(self):
        px = [10.0, 10.5, 10.8, 11.0, 10.9, 10.8, 10.7, 10.6, 10.5]
        df, oos = self._mk(6, 11.0, px)
        out, eq, _, tr = self._run(df, oos, self._bars(px))
        flows = out["flows"]
        self.assertEqual(out["flows_count"], len(flows))
        s = ml_monitor.flows_summary(flows)
        self.assertEqual((s["buys"], s["sells"], s["imbalance"]), (1, 1, 0))
        self.assertEqual(s["sells"], out["trades"])       # 卖出一笔配一笔平仓

        buy, sell = flows[0], flows[-1]
        self.assertEqual(buy["side"], "buy")
        self.assertEqual(set(buy), {"side", "sym", "date", "price", "shares",
                                    "notional", "fee", "cash_after", "reason",
                                    "score"})
        self.assertEqual(sell["side"], "sell")
        self.assertEqual(set(sell), {"side", "sym", "date", "price", "shares",
                                     "notional", "fee", "cash_after", "pnl",
                                     "ret", "hold", "reason", "score"})
        self.assertEqual(buy["reason"], "entry")
        self.assertEqual(sell["reason"], "止盈")
        self.assertEqual(buy["date"], self.DATES[1])       # T+1 开盘进场
        self.assertEqual(sell["date"], self.DATES[6])

        # cash_after 必须是现金更新之后的值
        self.assertAlmostEqual(buy["cash_after"],
                               1e6 - (buy["notional"] + buy["fee"]), places=6)
        self.assertAlmostEqual(sell["cash_after"],
                               buy["cash_after"] + sell["notional"] - sell["fee"],
                               places=6)
        # 现金流重放闭合到期末权益（纯旁路记录, 未改资金路径）
        self.assertLessEqual(abs(1e6 + s["cash_flow"] - float(eq[-1])), 1.0)

        # 卖出 pnl/ret 沿用平仓明细结果, 不重算收益口径
        t = tr.to_dict("records")[0]
        self.assertAlmostEqual(sell["pnl"], t["pnl"], places=2)
        self.assertAlmostEqual(sell["ret"], t["ret"], places=6)
        self.assertAlmostEqual(buy["price"], t["entry_px"], places=3)
        self.assertAlmostEqual(sell["price"], t["exit_px"], places=3)


if __name__ == "__main__":
    unittest.main()
