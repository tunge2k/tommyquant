"""ETF 策略回归测试

覆盖:
  1. ETF 池按动量降序排名, 且只保留场内基金
  2. 成交额流动性门槛 / 数据长度门槛生效
  3. 股票池显式排除 ETF (cap_yi=0 不会再混进小市值排序)
  4. MarketCapStrategy(pool_type="etf") 的选股参数不加载财务/分红上下文
  5. ETF 代码归一化 (东财/新浪两种写法)

运行: py -3.13 -m unittest discover -s tests -v
"""
import os
import sys
import unittest
from unittest import mock

import numpy as np
import pandas as pd

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)

import backtest_engine as be  # noqa: E402
import data_store  # noqa: E402
from backtest_engine import BarIndex, MarketCapStrategy  # noqa: E402


def _make_feat(n=160):
    """构造 3 只标的的日线因子: 高动量 ETF / 低动量 ETF / 高动量股票"""
    dates = pd.bdate_range("2024-01-02", periods=n)

    def frame(daily_ret, amount):
        close = 1.0 * np.cumprod(np.full(n, 1.0 + daily_ret))
        return pd.DataFrame({
            "date": dates, "open": close, "high": close * 1.01,
            "low": close * 0.99, "close": close,
            "volume": amount / close, "amount": amount,
            "turnover": 0.01, "outstanding_share": 1e9,
        })

    feat = {}
    for code, ret, amt in (("sh510300", 0.0010, 5e8),    # 60日涨幅约 +6%
                           ("sz159915", 0.0030, 2e8),    # 60日涨幅约 +20%
                           ("sh600000", 0.0040, 9e8)):   # 股票, 不应进 ETF 池
        feat[code] = be.add_factors(frame(ret, amt), code=code)
    return feat, dates[-1]


class TestEtfFilters(unittest.TestCase):
    def test_dict_path_ranks_by_momentum(self):
        snap = {
            "sh510300": {"amount_ma20": 5e8, "ret_60": 6.0},
            "sz159915": {"amount_ma20": 2e8, "ret_60": 20.0},
            "sh588000": {"amount_ma20": 1e7, "ret_60": 40.0},   # 成交额不足
            "sh600000": {"amount_ma20": 9e8, "ret_60": 99.0},   # 股票
        }
        out = be._filter_etf_universe(snap, mom_days=60, min_amount=0.5,
                                      ma30_up_only=False)
        self.assertEqual(out, ["sz159915", "sh510300"])

    def test_dict_path_min_history(self):
        feat = {"sh510300": pd.DataFrame({"date": pd.bdate_range("2024-01-02", periods=50)})}
        snap = {"sh510300": {"amount_ma20": 5e8, "ret_60": 10.0}}
        out = be._filter_etf_universe(snap, feat=feat, date="2024-03-15",
                                      min_amount=0.5, min_history=120,
                                      ma30_up_only=False)
        self.assertEqual(out, [])

    def test_crosssection_path(self):
        feat, last = _make_feat()
        cs = BarIndex(feat).snapshot(last)
        out = be._filter_etf_universe(cs, feat=feat, date=last, mom_days=60,
                                      min_amount=0.5, min_history=120,
                                      ma30_up_only=False)
        self.assertEqual(out, ["sz159915", "sh510300"])

    def test_crosssection_allows_insufficient_ma30_history(self):
        feat, last = _make_feat(n=160)  # 满足120根日K, 但不足35根周K
        cs = BarIndex(feat).snapshot(last)
        cache = be.build_ma30_cache(feat, 5)
        out = be._filter_etf_universe(
            cs, feat=feat, date=last, min_amount=0.5, min_history=120,
            ma30_up_only=True, ma30_entry_weeks=2, ma30_cache=cache)
        self.assertEqual(out, ["sz159915", "sh510300"])

    def test_multi_period_momentum_prefers_long_term_strength(self):
        snap = {
            "sh510300": {"amount_ma20": 5e8, "ret_60": 30.0,
                         "ret_120": 5.0, "ret_250": 5.0},
            "sh513100": {"amount_ma20": 5e8, "ret_60": 10.0,
                         "ret_120": 20.0, "ret_250": 30.0},
        }
        out = be._filter_etf_universe(snap, mom_days=60, min_amount=0.5,
                                      ma30_up_only=False)
        self.assertEqual(out, ["sh513100", "sh510300"])

    def test_stopped_etf_can_reenter_without_new_entry_gates(self):
        snap = {
            "sh513100": {"amount_ma20": 5e8, "ret_20": -5.0, "ret_60": -10.0,
                         "above_ma60": 0, "ma60_slope": -0.01, "max_dd_250": -0.4},
            "sh513500": {"amount_ma20": 5e8, "ret_20": 5.0, "ret_60": 8.0,
                         "above_ma60": 1, "ma60_slope": 0.01, "max_dd_250": -0.1},
        }
        cache = {"sh513100": object(), "sh513500": object()}
        with (mock.patch.object(be, "ma30_slope_up", return_value=True),
              mock.patch.object(be, "ma30_rising_weeks", return_value=False),
              mock.patch.object(be, "_entry_confirm_ok", return_value=False)):
            out = be._filter_etf_universe(
                snap, date="2026-11-26", ma30_cache=cache, ma30_entry_weeks=2,
                reentry_codes={"sh513100"}, min_amount=0.5)
        self.assertEqual(out, ["sh513100"])

    def test_stock_pool_excludes_etf(self):
        snap = {
            "sh510300": {"cap_yi": 10.0},
            "sh600000": {"cap_yi": 20.0},
        }
        out = be._filter_market_cap_universe(
            snap, feat=None, date=None, cap_min=0, cap_max=1e6,
            min_listed_years=0, exclude_st=False, exclude_ocf_diverge=False,
            exclude_nonop_profit=False, exclude_no_dividend=False,
            ma30_up_only=False)
        self.assertEqual(out, ["sh600000"])

    def test_stock_crosssection_path_excludes_etf(self):
        feat, last = _make_feat()
        cs = BarIndex(feat).snapshot(last)
        out = be._filter_market_cap_universe(
            cs, feat=feat, date=last, cap_min=0, cap_max=1e6,
            min_listed_years=0, exclude_st=False, exclude_ocf_diverge=False,
            exclude_nonop_profit=False, exclude_no_dividend=False,
            ma30_up_only=False)
        self.assertIn("sh600000", out)
        self.assertNotIn("sh510300", out)
        self.assertNotIn("sz159915", out)


class TestEtfStrategyParams(unittest.TestCase):
    def test_selection_kwargs_skip_fundamentals(self):
        s = MarketCapStrategy(top_n=3, pool_type="etf", etf_mom_days=20,
                              etf_min_amount=1.5, etf_min_history=200)
        kw = s._selection_kwargs("2024-06-03")
        self.assertEqual(kw["pool_type"], "etf")
        self.assertEqual(kw["etf_mom_days"], 20)
        self.assertEqual(kw["etf_min_amount"], 1.5)
        self.assertEqual(kw["etf_min_history"], 200)
        self.assertNotIn("f_map", kw)
        self.assertNotIn("div_map", kw)

    def test_stock_pool_type_default(self):
        s = MarketCapStrategy(top_n=3)
        self.assertEqual(s.pool_type, "stock")
        kw = s._selection_kwargs("2024-06-03")
        self.assertIn("cap_min", kw)
        self.assertNotIn("etf_mom_days", kw)


class TestEtfSymbolNorm(unittest.TestCase):
    def test_norm(self):
        self.assertEqual(data_store._to_etf_symbol("510300"), "sh510300")
        self.assertEqual(data_store._to_etf_symbol("sh510300"), "sh510300")
        self.assertEqual(data_store._to_etf_symbol("159915"), "sz159915")
        self.assertEqual(data_store._to_etf_symbol("sz159915"), "sz159915")
        self.assertIsNone(data_store._to_etf_symbol("600000"))
        self.assertIsNone(data_store._to_etf_symbol(""))


class TestFundSplitAdjust(unittest.TestCase):
    def test_split_is_back_adjusted(self):
        """1拆4: 4.0 → 1.0, 之前的 4.0 应回填为 1.0, 成交量反向放大"""
        n = 40
        close = [4.0] * (n - 1) + [1.0, 1.02, 1.01, 1.03]
        vol = [1e6] * (n - 1) + [4e6, 4e6, 4e6, 4e6]
        df = pd.DataFrame({"open": close, "high": close, "low": close,
                           "close": close, "volume": vol,
                           "amount": [4e6] * (n - 1) + [4e6] * 4})
        out = be._adjust_fund_splits(df)
        self.assertAlmostEqual(out["close"].iloc[0], 1.0, places=6)
        self.assertAlmostEqual(out["close"].iloc[-1], 1.03, places=6)
        self.assertAlmostEqual(out["volume"].iloc[0], 4e6, places=0)
        # 调整后无 -70% 级别的跳变
        pct = out["close"].pct_change().dropna()
        self.assertLess(pct.abs().max(), 0.25)

    def test_no_split_untouched(self):
        close = [1.0 + i * 0.001 for i in range(30)]
        df = pd.DataFrame({"open": close, "high": close, "low": close,
                           "close": close, "volume": [1e6] * 30})
        out = be._adjust_fund_splits(df)
        self.assertAlmostEqual(out["close"].iloc[0], close[0], places=9)

    def test_large_cash_dividend_not_double_counted(self):
        """大额现金分红(跌>25%)不能被当成份额折算以后再叠一次分红因子

        实测 sh512690 2021-12-31: 1.323 → 0.965 (-27%), 分红 0.358。
        旧顺序(先折算后分红)会复权出 +57% 的假涨; 新顺序应保持连续。
        """
        dates = [d.strftime("%Y-%m-%d") for d in pd.bdate_range("2021-12-01", periods=40)]
        close = [1.323] * 30 + [0.965] * 10
        df = pd.DataFrame({"date": dates, "open": close, "high": close, "low": close,
                           "close": close, "volume": [1e6] * 40})
        out = be._adjust_fund_dividends(df, [(dates[30], 0.358)])
        out = be._adjust_fund_splits(out)   # 与 add_factors 同顺序
        pct = out["close"].pct_change().dropna()
        self.assertLess(float(pct.abs().max()), 0.05)


class TestMa30ExitConfirm(unittest.TestCase):
    """v15: 趋势止损确认周数 (默认 2, 1=原单周口径)"""

    @staticmethod
    def _strategy(confirm):
        s = MarketCapStrategy(pool_type="etf",
                              ma30_exit_confirm_weeks=confirm)
        return s

    def test_single_weak_week_not_confirmed(self):
        """只有本周走弱 → 确认 2 周时不清仓"""
        s = self._strategy(2)
        weak = {pd.Timestamp("2024-06-07")}
        s._ma30_weak_at = lambda code, d: pd.Timestamp(d).normalize() in weak
        self.assertFalse(s._ma30_is_decreasing("sh513100", pd.Timestamp("2024-06-07")))

    def test_two_consecutive_weeks_confirmed(self):
        """连续两周走弱 → 清仓"""
        s = self._strategy(2)
        weak = {pd.Timestamp("2024-06-07"), pd.Timestamp("2024-06-14")}
        s._ma30_weak_at = lambda code, d: pd.Timestamp(d).normalize() in weak
        self.assertTrue(s._ma30_is_decreasing("sh513100", pd.Timestamp("2024-06-14")))

    def test_confirm_one_keeps_v14_behavior(self):
        """确认 1 周 = 原行为: 本周走弱即清仓"""
        s = self._strategy(1)
        weak = {pd.Timestamp("2024-06-07")}
        s._ma30_weak_at = lambda code, d: pd.Timestamp(d).normalize() in weak
        self.assertTrue(s._ma30_is_decreasing("sh513100", pd.Timestamp("2024-06-07")))

    def test_interrupted_week_breaks_confirmation(self):
        """中间某周未走弱 → 不确认 (只认连续)"""
        s = self._strategy(3)
        weak = {pd.Timestamp("2024-06-14"), pd.Timestamp("2024-05-31")}
        s._ma30_weak_at = lambda code, d: pd.Timestamp(d).normalize() in weak
        self.assertFalse(s._ma30_is_decreasing("sh513100", pd.Timestamp("2024-06-14")))


class TestMa30ExitBelow(unittest.TestCase):
    """v16: 止损还要求收盘跌破周 MA30 (价格未失守趋势线不清仓)"""

    @staticmethod
    def _strategy(below):
        s = MarketCapStrategy(pool_type="etf", ma30_exit_below=below)
        s.feat = {"sh513100": pd.DataFrame(
            {"date": pd.bdate_range("2024-01-02", periods=5)})}
        return s

    def test_price_above_ma30_blocks_exit(self):
        """MA30 走弱但价格仍在 MA30 上方 → 不清仓"""
        s = self._strategy(True)
        with mock.patch.object(be, "ma30_slope_up", return_value=False), \
                mock.patch.object(be, "ma30_close_below", return_value=False):
            self.assertFalse(s._ma30_weak_at("sh513100", pd.Timestamp("2024-06-07")))

    def test_price_below_ma30_confirms_exit(self):
        s = self._strategy(True)
        with mock.patch.object(be, "ma30_slope_up", return_value=False), \
                mock.patch.object(be, "ma30_close_below", return_value=True):
            self.assertTrue(s._ma30_weak_at("sh513100", pd.Timestamp("2024-06-07")))

    def test_default_ignores_price(self):
        """未开启时只看 MA30 斜率 (旧行为)"""
        s = self._strategy(False)
        with mock.patch.object(be, "ma30_slope_up", return_value=False):
            self.assertTrue(s._ma30_weak_at("sh513100", pd.Timestamp("2024-06-07")))


def _weekly_cache(closes):
    """构造 build_ma30_cache 同结构的周线缓存 (completed_only 只用到这几个字段)"""
    n = len(closes)
    idx = pd.date_range("2020-01-03", periods=n, freq="W-FRI")
    vals = np.asarray(closes, dtype=float)
    ma30 = pd.Series(vals).rolling(30).mean().to_numpy()
    return {"X": {"wk_idx": idx.values, "ma30": ma30, "w_close": vals,
                  "prefix": np.concatenate(([0.0], np.cumsum(vals))),
                  "dates": idx.values, "closes": vals, "lb": 5}}


class TestMa30PriceAbove(unittest.TestCase):
    """v16: 周K收盘 vs 周 MA30 的判定 (再入场价格口径)"""

    def test_close_above_ma30(self):
        cache = _weekly_cache([1.0] * 31 + [2.0])
        last = pd.Timestamp(cache["X"]["wk_idx"][-1])
        self.assertTrue(be.ma30_price_above(cache, "X", last, completed_only=True))
        self.assertFalse(be.ma30_close_below(cache, "X", last, completed_only=True))

    def test_close_below_ma30(self):
        cache = _weekly_cache([1.0] * 31 + [0.5])
        last = pd.Timestamp(cache["X"]["wk_idx"][-1])
        self.assertFalse(be.ma30_price_above(cache, "X", last, completed_only=True))
        self.assertTrue(be.ma30_close_below(cache, "X", last, completed_only=True))

    def test_insufficient_history_returns_none(self):
        cache = _weekly_cache([1.0] * 20)
        last = pd.Timestamp(cache["X"]["wk_idx"][-1])
        self.assertIsNone(be.ma30_price_above(cache, "X", last, completed_only=True))


class TestReentryPriority(unittest.TestCase):
    """v16: 止损后再入场优先回补原标的 / 不买替代标的"""

    def test_reentry_codes_moved_to_front(self):
        s = MarketCapStrategy(pool_type="etf", etf_reentry_priority=True)
        s._reentry_codes = {"sh513100"}
        out = s._prioritize_reentry(["sh513500", "sh513100", "sz159612"])
        self.assertEqual(out, ["sh513100", "sh513500", "sz159612"])

    def test_priority_disabled_keeps_order(self):
        s = MarketCapStrategy(pool_type="etf", etf_reentry_priority=False)
        s._reentry_codes = {"sh513100"}
        codes = ["sh513500", "sh513100"]
        self.assertEqual(s._prioritize_reentry(codes), codes)

    def test_no_standin_blocks_other_targets(self):
        """etf_standin=False: 待回补原标的期间, 只允许买入原标的"""
        s = MarketCapStrategy(pool_type="etf", etf_standin=False)
        self.assertTrue(s._allow_candidate("sh513100"))   # 无待回补 → 允许
        s._reentry_codes = {"sh513100"}
        self.assertTrue(s._allow_candidate("sh513100"))
        self.assertFalse(s._allow_candidate("sh513500"))

    def test_standin_allows_other_targets(self):
        s = MarketCapStrategy(pool_type="etf", etf_standin=True)
        s._reentry_codes = {"sh513100"}
        self.assertTrue(s._allow_candidate("sh513500"))


if __name__ == "__main__":
    unittest.main()
