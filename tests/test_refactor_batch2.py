# -*- coding: utf-8 -*-
"""第二批技术债重构回归测试

覆盖:
1. ma30 helpers (ma30_slope_up / ma30_rising_weeks / ma30_price_above)
   正常 / 数据不足 / 边界单测 (小型合成 DataFrame 构造 feat)
2. universe dict 回退路径与 build_ma30_cache 等价性
   (统一后回退路径不再手工 resample, 防回归关键测试)
3. constants 引用一致性抽查

运行: py -3.13 -m unittest discover -s tests -p "test_refactor_batch2.py" -v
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
import engine.constants as C  # noqa: E402
import engine.factors as F  # noqa: E402
import engine.universe as U  # noqa: E402
import gm_source  # noqa: E402
import htbr_source  # noqa: E402


# ==================== 合成数据构造 ====================

def make_feat(closes, start="2023-01-03", codes=("sh600000",)):
    """日线 closes 序列 → feat dict (date/close 两列)"""
    df = pd.DataFrame({
        "date": pd.date_range(start, periods=len(closes), freq="B"),
        "close": np.asarray(closes, dtype="float64"),
    })
    return {c: df for c in codes}


def rising(n, base=10.0, step=0.2):
    return [base + step * i for i in range(n)]


def falling(n, base=100.0, step=0.05):
    return [base - step * i for i in range(n)]


def last_date(feat, code="sh600000"):
    """feat: dict → 取 code 的最后一根日K日期; DataFrame → 直接取末行"""
    df = feat[code] if isinstance(feat, dict) else feat
    return str(df["date"].iloc[-1].date())


# ==================== 1. ma30 helpers 单测 ====================

class TestMa30Helpers(unittest.TestCase):
    """统一回退路径后, helpers 必须保持 None=放行 / True / False 语义"""

    def test_slope_up_rising(self):
        feat = make_feat(rising(400))       # ~2 年日线, 周线远超 35 周
        cache = be.build_ma30_cache(feat, 5)
        self.assertTrue(be.ma30_slope_up(cache, "sh600000", last_date(feat)))

    def test_slope_up_falling(self):
        feat = make_feat(falling(400))
        cache = be.build_ma30_cache(feat, 5)
        self.assertFalse(be.ma30_slope_up(cache, "sh600000", last_date(feat)))

    def test_slope_up_insufficient_daily(self):
        feat = make_feat(rising(30))        # 日线不足 60 根 → 不入 cache
        cache = be.build_ma30_cache(feat, 5)
        self.assertIsNone(be.ma30_slope_up(cache, "sh600000", last_date(feat)))

    def test_slope_up_insufficient_weekly(self):
        feat = make_feat(rising(100))       # 100 交易日 ≈ 20 周, 不足 30+5
        cache = be.build_ma30_cache(feat, 5)
        self.assertIsNone(be.ma30_slope_up(cache, "sh600000", last_date(feat)))

    def test_slope_up_missing_code_or_date(self):
        feat = make_feat(rising(400))
        cache = be.build_ma30_cache(feat, 5)
        self.assertIsNone(be.ma30_slope_up(cache, "sz000001", last_date(feat)))
        self.assertIsNone(be.ma30_slope_up(cache, "sh600000", None))

    def test_rising_weeks_true_when_consecutive(self):
        feat = make_feat(rising(400))
        cache = be.build_ma30_cache(feat, 5)
        self.assertTrue(be.ma30_rising_weeks(
            cache, "sh600000", last_date(feat), 2))

    def test_rising_weeks_false_when_declining(self):
        feat = make_feat(falling(400))
        cache = be.build_ma30_cache(feat, 5)
        self.assertFalse(be.ma30_rising_weeks(
            cache, "sh600000", last_date(feat), 2))

    def test_rising_weeks_disabled_returns_none(self):
        feat = make_feat(rising(400))
        cache = be.build_ma30_cache(feat, 5)
        self.assertIsNone(be.ma30_rising_weeks(
            cache, "sh600000", last_date(feat), 0))

    def test_rising_weeks_insufficient_returns_none(self):
        feat = make_feat(rising(100))       # 周数不足 29+2
        cache = be.build_ma30_cache(feat, 5)
        self.assertIsNone(be.ma30_rising_weeks(
            cache, "sh600000", last_date(feat), 2))

    def test_price_above_true(self):
        feat = make_feat(rising(400))
        cache = be.build_ma30_cache(feat, 5)
        self.assertTrue(be.ma30_price_above(cache, "sh600000", last_date(feat)))

    def test_price_above_false_when_below(self):
        # 温和下跌后最后一根砸到半价: 当日收盘远低于当周 MA30
        closes = falling(399) + [falling(399)[-1] * 0.5]
        feat = make_feat(closes)
        cache = be.build_ma30_cache(feat, 5)
        self.assertFalse(be.ma30_price_above(cache, "sh600000", last_date(feat)))

    def test_price_above_insufficient_returns_none(self):
        feat = make_feat(rising(100))
        cache = be.build_ma30_cache(feat, 5)
        self.assertIsNone(be.ma30_price_above(cache, "sh600000", last_date(feat)))


# ==================== 2. universe dict 路径等价性 ====================

def _old_manual_ma30_block(feat, code, date, lookback):
    """重构前 universe dict 回退路径的手工实现 (仅作对照基准)"""
    df = feat[code]
    close_col = "close" if "close" in df.columns else "adj_close"
    sub = df[["date", close_col]].dropna().copy()
    sub["date"] = pd.to_datetime(sub["date"])
    sub = sub[sub["date"] <= pd.Timestamp(date)]
    if len(sub) >= 5:
        wk = sub.sort_values("date").set_index("date")[close_col] \
                 .resample("W-FRI").last().dropna().values
        if len(wk) >= 30 + lookback:
            ma30_now = wk[-30:].mean()
            ma30_past = wk[-30 - lookback:-lookback].mean()
            if ma30_now <= ma30_past:
                return False
    return True


class TestUniverseDictPathEquivalence(unittest.TestCase):
    """统一后: dict 回退路径 (内部 build_ma30_cache + helpers) 与
    外部预构建 cache 路径结果一致; 且与重构前手工算法判定一致。"""

    def _snap(self):
        return {
            "sh600001": {"cap_yi": 50.0},
            "sh600002": {"cap_yi": 50.0},
            "sh600003": {"cap_yi": 50.0},
        }

    def _feat(self):
        return {
            "sh600001": make_feat(rising(400), codes=("sh600001",))["sh600001"],
            "sh600002": make_feat(falling(400), codes=("sh600002",))["sh600002"],
            # sh600003: 数据不足 → 两种实现都应放行
            "sh600003": make_feat(rising(100), codes=("sh600003",))["sh600003"],
        }

    def _base_kw(self, feat, date):
        return dict(feat=feat, date=date, cap_min=0, cap_max=1e6,
                    min_listed_years=0, exclude_st=False,
                    exclude_ocf_diverge=False, exclude_nonop_profit=False,
                    exclude_no_dividend=False, ma30_up_only=True,
                    ma30_lookback=5, ma30_entry_weeks=0)

    def test_internal_cache_matches_external_cache(self):
        feat = self._feat()
        date = last_date(feat, "sh600001")
        kw = self._base_kw(feat, date)
        out_auto = be._filter_market_cap_universe(self._snap(), **kw)
        kw2 = dict(kw, ma30_cache=be.build_ma30_cache(feat, 5))
        out_pre = be._filter_market_cap_universe(self._snap(), **kw2)
        self.assertEqual(out_auto, out_pre)

    def test_matches_old_manual_algorithm(self):
        feat = self._feat()
        date = last_date(feat, "sh600001")
        kw = self._base_kw(feat, date)
        out = be._filter_market_cap_universe(self._snap(), **kw)
        # sh600001 上升保留 / sh600002 下降剔除 / sh600003 数据不足放行
        self.assertEqual(out, ["sh600001", "sh600003"])
        for code in ("sh600001", "sh600002", "sh600003"):
            old_pass = _old_manual_ma30_block(feat, code, date, 5)
            new_pass = code in out
            self.assertEqual(new_pass, old_pass,
                             f"{code}: 新旧 MA30 判定不一致")


# ==================== 3. constants 引用一致性 ====================

class TestConstantsConsistency(unittest.TestCase):
    def test_factors_module_constants(self):
        self.assertEqual(F.FUND_SPLIT_UP_RATIO, 1.25)
        self.assertEqual(F.FUND_SPLIT_DOWN_RATIO, 0.80)
        self.assertEqual(F.CAP_YI_DIVISOR, 1e8)
        self.assertEqual(F.VOL_EXPAND_RATIO, 1.5)
        self.assertEqual(F.LIMIT_UP_THRESHOLD_FALLBACK, 9.5)

    def test_gm_source_default_hosts(self):
        self.assertEqual(gm_source.DEFAULT_HOSTS, C.GM_DEFAULT_HOSTS)
        self.assertEqual(gm_source.DEFAULT_HOSTS,
                         ["47.106.123.34:7521", "112.74.194.96:7071"])

    def test_htbr_source_safe_limit(self):
        self.assertEqual(htbr_source.SAFE_LIMIT, C.HTBR_SAFE_LIMIT)
        self.assertEqual(htbr_source.SAFE_LIMIT, 450)

    def test_market_cap_strategy_defaults(self):
        strat = be.MarketCapStrategy(top_n=3)
        self.assertEqual(strat.cap_min, C.MARKET_CAP_MIN_DEFAULT)
        self.assertEqual(strat.cap_max, C.MARKET_CAP_MAX_DEFAULT)
        self.assertEqual(strat.cap_change_threshold, C.CAP_CHANGE_THRESHOLD)
        self.assertEqual(strat.rebalance_threshold, C.REBALANCE_THRESHOLD)

    def test_universe_module_imports_constants(self):
        # universe 引用的是同一批常量对象 (非各自硬编码副本)
        self.assertIs(U.DAYS_PER_YEAR, C.DAYS_PER_YEAR)
        self.assertIs(U.TRADING_DAYS_PER_YEAR, C.TRADING_DAYS_PER_YEAR)
        self.assertIs(U.CALENDAR_TO_TRADING_DAYS, C.CALENDAR_TO_TRADING_DAYS)
        self.assertIs(U.WEEKLY_RESAMPLE_FREQ, C.WEEKLY_RESAMPLE_FREQ)
        self.assertIs(U.AMOUNT_YI_DIVISOR, C.AMOUNT_YI_DIVISOR)

    def test_constants_values_sane(self):
        self.assertEqual(C.WEEKLY_RESAMPLE_FREQ, "W-FRI")
        self.assertAlmostEqual(C.CALENDAR_TO_TRADING_DAYS, 250.0 / 365.0)
        self.assertEqual(C.IMPACT_COST_EXPONENT, 1.5)


if __name__ == "__main__":
    unittest.main()
