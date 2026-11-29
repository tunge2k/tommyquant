"""ETF 纯价格网格回归测试（合成数据，离线运行）。"""
import os
import sys
import unittest
from unittest import mock

import numpy as np
import pandas as pd

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)

import etf_grid as er  # noqa: E402

NAMES = {
    "sh513100": "国泰纳斯达克100ETF",
    "sh513500": "博时标普500ETF",
    "sh513030": "华安德国30ETF",
}
ZERO_COST = {
    "commission_rate": 0.0, "commission_min": 0.0,
    "etf_commission_rate": 0.0, "etf_commission_min": 0.0,
    "stamp_tax_rate": 0.0, "transfer_fee_rate": 0.0, "slippage_rate": 0.0,
}


def make_feat(prices, amounts=None):
    """构造只含网格所需字段的数据；amount_ma20 直接给出以避免暖机差异。"""
    amounts = amounts or {}
    n = len(next(iter(prices.values())))
    dates = pd.bdate_range("2020-01-01", periods=n)
    feat = {}
    for code, values in prices.items():
        close = np.asarray(values, dtype=float)
        amount = float(amounts.get(code, 5e8))
        feat[code] = pd.DataFrame({
            "date": dates, "close": close,
            "amount": np.full(n, amount), "amount_ma20": np.full(n, amount),
            # 极端派生指标用于确认引擎不会把它们当作交易信号。
            "ret_20": np.linspace(-1e6, 1e6, n),
            "ma30": np.linspace(1e6, -1e6, n),
        })
    return feat


class GridTest(unittest.TestCase):

    def setUp(self):
        self._name_patch = mock.patch.object(er, "_etf_name_map", return_value=NAMES)
        self._name_patch.start()

    def tearDown(self):
        self._name_patch.stop()

    def run_grid(self, prices, **over):
        params = dict(
            top_n=1, initial_capital=10000, base_weight=0.50,
            grid_size=0.04, safety_k=2.0, n0=3,
            min_history=1, min_amount=0.0, cost=ZERO_COST,
        )
        params.update(over)
        amounts = params.pop("amounts", None)
        return er.run_etf_grid(make_feat(prices, amounts), params), params

    def test_fill_missing_slots_on_later_days(self):
        feat = make_feat({"sh513100": [1.0] * 6, "sh513500": [1.0] * 6})
        feat["sh513500"] = feat["sh513500"].iloc[-3:].reset_index(drop=True)
        params = dict(top_n=2, initial_capital=10000, base_weight=0.5,
                      grid_size=0.04, safety_k=2.0, n0=3, min_history=3,
                      min_amount=0.0, cost=ZERO_COST)
        r = er.run_etf_grid(feat, params)
        entries = [t for t in r["trades"] if t["reason"] == "底仓建仓"]
        self.assertEqual([t["code"] for t in entries], ["sh513100", "sh513500"])
        self.assertEqual(entries[0]["date"], pd.Timestamp("2020-01-03"))
        self.assertEqual(entries[1]["date"], pd.Timestamp("2020-01-08"))
        self.assertEqual([t["quantity"] for t in entries], [2500, 2500])
        self.assertEqual(r["meta"]["selected_codes"], ["sh513100", "sh513500"])

    def test_defaults_and_parameter_validation(self):
        p = er.default_grid_params()
        self.assertEqual((p["top_n"], p["base_weight"], p["grid_size"],
                          p["safety_k"], p["n0"]), (2, 0.50, 0.04, 2.0, 3))
        for key, value in (("grid_size", 0), ("safety_k", 1),
                           ("n0", 0), ("base_weight", 0)):
            with self.subTest(key=key), self.assertRaises(ValueError):
                er.run_etf_grid(make_feat({"sh513100": [1, 1]}),
                                     {key: value, "min_history": 1})

    def test_liquidity_entry_and_never_swap(self):
        prices = {
            "sh513100": [1, 1, 1, 1],
            "sh513500": [1, 1, 1, 1],
            "sh513030": [1, 1, 1, 2],
        }
        r, _ = self.run_grid(
            prices, top_n=2, initial_capital=100000,
            amounts={"sh513100": 5e8, "sh513500": 3e8, "sh513030": 2e8})
        self.assertEqual(r["meta"]["selected_codes"], ["sh513100", "sh513500"])
        self.assertEqual(len(r["trades"]), 2)
        self.assertTrue(all(t["reason"] == "底仓建仓" for t in r["trades"]))
        self.assertAlmostEqual(r["meta"]["initial_position_ratio"], 0.50, places=3)
        self.assertFalse(any(t["code"] == "sh513030" for t in r["trades"]))

    def test_sell_formula_and_reversal_preserves_other_counter(self):
        p2 = 1.04 * 1.04
        r, _ = self.run_grid(
            {"sh513100": [1.0, 1.04, p2, p2 * 0.96]}, initial_capital=2000)
        self.assertEqual([t["reason"] for t in r["trades"]],
                         ["底仓建仓", "网格卖出", "网格卖出", "网格买入"])
        entry, sell1, sell2, buy = r["trades"]
        self.assertEqual(entry["quantity"], 1000)
        self.assertEqual((sell1["quantity"], sell1["ms"], sell1["denominator"]),
                         (100, 1, 6.0))       # ceil(1000/6)=167 再按整手向下取整
        self.assertEqual((sell2["quantity"], sell2["ms"], sell2["denominator"]),
                         (100, 2, 5.0))       # ceil(900/5)=180 再按整手向下取整
        self.assertEqual((buy["mb"], buy["ms"], buy["denominator"]), (1, 2, 6.0))
        self.assertEqual(buy["quantity"], 200)  # 理论股数再按 100 股向上取整
        self.assertEqual([t["quantity"] % 100 for t in (sell1, sell2)], [0, 0])
        last = r["holdings_log"][-1]
        self.assertEqual(last["qty"], 1000)     # 1000 - 100 - 100 + 200
        state = r["meta"]["final_grid_state"]["sh513100"]
        self.assertEqual((state["mb"], state["ms"], state["last_dir"]),
                         (1, 2, "BUY"))
        self.assertAlmostEqual(state["ref_price"], round(p2 * 0.96, 4))

    def test_consecutive_buys_and_lot_rounding(self):
        r, _ = self.run_grid({"sh513100": [1.0, 0.96, 0.9216]})
        buys = [t for t in r["trades"] if t["reason"] == "网格买入"]
        self.assertEqual(len(buys), 2)
        self.assertEqual([(t["mb"], t["denominator"], t["quantity"]) for t in buys],
                         [(2, 5.0, 1100), (3, 4.0, 1100)])
        self.assertTrue(all(t["quantity"] % 100 == 0 for t in buys))
        self.assertEqual(r["meta"]["final_grid_state"]["sh513100"]["ms"], 0)

    def test_unaffordable_rounded_lot_decrements_by_100(self):
        r, _ = self.run_grid({"sh513100": [1.0, 0.96]},
                             initial_capital=1050, n0=1, safety_k=2.0)
        buy = r["trades"][-1]
        self.assertEqual(buy["reason"], "网格买入")
        self.assertEqual(buy["denominator"], 1.0)
        self.assertEqual(buy["planned_qty"], 600)
        self.assertEqual(buy["quantity"], 500)
        self.assertAlmostEqual(r["curve"]["cash"].iloc[-1], 70.0)
        self.assertGreaterEqual(min(f["cash_after"] for f in r["fills"]), 0.0)

    def test_zero_cash_skips_without_state_update(self):
        r, _ = self.run_grid({"sh513100": [1.0, 0.96]},
                             initial_capital=1000, base_weight=1.0)
        self.assertEqual(len(r["trades"]), 1)
        self.assertEqual(r["meta"]["cash_short_skips"], 1)
        state = r["meta"]["final_grid_state"]["sh513100"]
        self.assertEqual((state["ref_price"], state["mb"], state["last_dir"]),
                         (1.0, 1, "BUY"))

    def test_rebuild_after_liquidation_uses_cash_ratio(self):
        p3 = 1.04 * 1.04
        r, _ = self.run_grid({"sh513100": [1.0, 1.04, p3, p3 * 0.96]},
                             initial_capital=1000, n0=1, safety_k=1.1)
        self.assertEqual([t["reason"] for t in r["trades"]],
                         ["底仓建仓", "网格卖出", "网格卖出", "底仓建仓"])
        self.assertEqual([t["quantity"] for t in r["trades"]], [500, 400, 100, 400])
        self.assertAlmostEqual(r["trades"][-1]["trigger_change"], -0.04, places=6)
        state = r["meta"]["final_grid_state"]["sh513100"]
        self.assertEqual((state["mb"], state["ms"], state["last_dir"]), (1, 0, "BUY"))
        self.assertAlmostEqual(state["ref_price"], round(p3 * 0.96, 4))

    def test_non_positive_denominator_skips(self):
        # 正常历史中 nb>=mb，k>1 时分母恒正；直接构造异常状态验证防御分支。
        engine = object.__new__(er._GridEngine)
        engine.states = {"sh513100": {
            "last_dir": "BUY", "mb": 4, "ms": 0, "ref_price": 1.0}}
        engine.limits = {"sh513100": (1, 1)}
        engine.n0, engine.k, engine.cash = 1, 1.1, 1000.0
        engine.positions = {"sh513100": {"qty": 100, "cost": 1.0,
                                         "entry_date": pd.Timestamp("2020-01-02"),
                                         "entry_fee": 0.0}}
        engine.denominator_skips = 0
        engine._grid_buy("sh513100", pd.Timestamp("2020-01-02"), 0.9, -0.1)
        self.assertEqual(engine.denominator_skips, 1)
        self.assertEqual(engine.cash, 1000.0)
        self.assertEqual(engine.states["sh513100"]["mb"], 4)

    def test_limits_are_longest_runs_available_before_each_day(self):
        p = 1.0
        prices = [p]
        for _ in range(3):
            p *= 0.96
            prices.append(p)
        for _ in range(3):
            p *= 1.04
            prices.append(p)
        prices.append(p)  # 额外一天盘前刷新，但不触发交易
        r, _ = self.run_grid({"sh513100": prices}, n0=1, safety_k=10.0)
        grid = [t for t in r["trades"] if t["reason"] != "底仓建仓"]
        self.assertEqual([t["direction"] for t in grid],
                         ["buy", "buy", "buy", "sell", "sell", "sell"])
        self.assertEqual([t["nb"] for t in grid[:3]], [1, 2, 3])
        self.assertEqual(grid[3]["nb"], 4)  # 底仓 + 三次连续买入
        state = r["meta"]["final_grid_state"]["sh513100"]
        self.assertEqual((state["nb"], state["ns"]), (4, 3))

    def test_multi_symbol_sells_before_buys_with_shared_cash(self):
        r, _ = self.run_grid(
            {"sh513100": [1.0, 1.04], "sh513500": [1.0, 0.96]},
            top_n=2, initial_capital=12000)
        self.assertEqual([t["reason"] for t in r["trades"][-2:]],
                         ["网格卖出", "网格买入"])
        self.assertEqual(r["trades"][-2]["code"], "sh513100")
        self.assertEqual(r["trades"][-1]["code"], "sh513500")
        self.assertGreaterEqual(r["curve"]["cash"].min(), 0.0)

    def test_no_stop_loss_or_indicator_signal(self):
        r, _ = self.run_grid({"sh513100": [1.0, 0.50, 0.50, 0.50]})
        self.assertTrue(any(t["reason"] == "网格买入" for t in r["trades"]))
        self.assertTrue(all(t["reason"] in ("底仓建仓", "网格买入", "网格卖出")
                            for t in r["trades"]))

    def test_split_does_not_create_fake_grid_signal(self):
        r, _ = self.run_grid({"sh513100": [2.0] * 20 + [0.5] * 20},
                             initial_capital=100000)
        self.assertEqual(r["meta"]["grid_trades"], 0)
        self.assertTrue(np.allclose(r["curve"]["value"], 100000.0))

    def test_ten_year_curve_and_builtin_validation(self):
        n = 2900
        prices = 1.0 + 0.08 * np.sin(np.arange(n) / 5.0)
        r, params = self.run_grid({"sh513100": prices}, initial_capital=100000)
        self.assertGreaterEqual(r["meta"]["years"], 10.0)
        self.assertGreater(r["meta"]["grid_buys"], 0)
        self.assertGreater(r["meta"]["grid_sells"], 0)
        self.assertTrue(r["curve"]["date"].is_monotonic_increasing)
        self.assertFalse(r["curve"][["value", "cash"]].isna().any().any())
        failed = [c for c in er.validate_grid_result(r, params) if not c["passed"]]
        self.assertEqual(failed, [])


if __name__ == "__main__":
    unittest.main()
