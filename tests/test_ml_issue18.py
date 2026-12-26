"""issue #18 测试: ML 信号侧研究态改造。

覆盖:
- 默认配置与改前逐字段一致（TARGET_MODE=demean / LABEL_WEIGHT=0 / EMBARGO=WINDOW /
  FIN_RISK=0 / NEUTRAL=none / FEATSETS 不含 v7_dyn）
- embargo: _train_cutoff 隔离带外扩（WINDOW+EMBARGO_DAYS）与排除日期口径
- 训练目标变体 _make_target（demean 基线等值 / cs_rank / cs_sign / industry_rank 回退）
- 标签重叠加权 _label_weights（[1/W, 1]）
- 动态因子 _rolling_rank_np 与 _add_v7_features（并列/窗口不足/PIT 不变性）
- 财务排雷 _fin_risk_flags 判据 + sim 侧 hard/soft 过滤
- 特征中性化 _neutralize_col（size 残差正交 / industry 组内去均值）
- DSR/PBO 报告（N_trials 取实验行实际条数, PBO 不足 20 条 = insufficient_trials）
"""
import os
import subprocess
import sys
import unittest
from unittest import mock

import numpy as np
import pandas as pd

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)

import zt_ml_auto as auto  # noqa: E402
from research.zt_ml_tb import config  # noqa: E402
from research.zt_ml_tb import build  # noqa: E402
from research.zt_ml_tb import features  # noqa: E402
from research.zt_ml_tb import train  # noqa: E402
from research.zt_ml_tb import sim  # noqa: E402


class TestDefaults(unittest.TestCase):
    """验收 3: 默认配置与改前逐字段一致"""

    def test_switch_defaults(self):
        self.assertEqual(config.TARGET_MODE, "demean")
        self.assertFalse(config.LABEL_WEIGHT)
        self.assertEqual(config.EMBARGO_DAYS, config.WINDOW)
        self.assertFalse(config.FIN_RISK)
        self.assertEqual(config.FIN_RISK_MODE, "hard")
        self.assertEqual(config.NEUTRAL, "none")

    def test_auto_loop_grid_unchanged(self):
        # v7_dyn 不进自动循环; 执行网格维度不变
        self.assertEqual(auto.FEATSETS, ["v3", "v2", "v1"])
        self.assertEqual(len(auto.EXEC_GRID), 16)

    def test_v1_features_unchanged(self):
        with mock.patch.dict(os.environ, {"ZT_ML_FEATSET": "v1"}):
            import importlib
            cfg = importlib.reload(config)
            self.assertEqual(cfg.FEATURES, cfg.FEATURES_V1)
        import importlib
        importlib.reload(config)

    def test_v7_features_composition(self):
        with mock.patch.dict(os.environ, {"ZT_ML_FEATSET": "v7_dyn"}):
            import importlib
            cfg = importlib.reload(config)
            self.assertEqual(cfg.FEATURES, cfg.FEATURES_V1 + cfg.FEATURES_V7_EXTRA)
            self.assertIn("cap_pct250", cfg.FEATURES)
            self.assertIn("fun_roe_chg", cfg.FEATURES)
            self.assertNotIn("mvr", cfg.FEATURES)      # 市现率黑名单
        import importlib
        importlib.reload(config)

    def test_v7_dyn_fresh_process_import(self):
        # 全新进程以 ZT_ML_FEATSET=v7_dyn 启动必须可导入（reload 会复用模块
        # 命名空间而漏掉定义顺序错误, 容器构建启动时才暴露, 见 issue #18）
        env = {k: v for k, v in os.environ.items()
               if not k.startswith("ZT_ML_")}
        env["ZT_ML_FEATSET"] = "v7_dyn"
        r = subprocess.run(
            [sys.executable, "-c", "import research.zt_ml_tb.config as c; "
             "print(len(c.FEATURES))"],
            env=env, capture_output=True, text=True, timeout=120, cwd=ROOT)
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(int(r.stdout.strip()),
                         len(config.FEATURES_V1) + len(config.FEATURES_V7_EXTRA))


class TestTrainCutoffEmbargo(unittest.TestCase):
    def _dates(self, n=400):
        return pd.date_range("2012-01-02", periods=n, freq="B") \
            .strftime("%Y-%m-%d").to_numpy()

    def test_gap_equals_window_plus_embargo(self):
        dates = self._dates()
        with mock.patch.object(config, "WINDOW", 5), \
             mock.patch.object(config, "EMBARGO_DAYS", 5):
            cutoff, gap = build._train_cutoff(dates, 2014)
        # issue #19: horizon 扩到 WINDOW+1 → 排除日期数 = WINDOW+1+EMBARGO-1
        # （cutoff 行自身不排除, 其标签止于段前）
        self.assertEqual(gap, 5 + 1 + 5 - 1)
        idx = int(np.searchsorted(dates, cutoff))
        # cutoff 行的标签覆盖其后 WINDOW+1 个交易日, 距年度 OOS 段开始留 EMBARGO 天
        self.assertEqual(dates[idx + 6], dates[-5])

    def test_embargo_zero_recovers_old_behavior(self):
        dates = self._dates()
        with mock.patch.object(config, "WINDOW", 5), \
             mock.patch.object(config, "EMBARGO_DAYS", 0):
            c0, g0 = build._train_cutoff(dates, 2014)
        with mock.patch.object(config, "WINDOW", 5), \
             mock.patch.object(config, "EMBARGO_DAYS", 3):
            c1, g1 = build._train_cutoff(dates, 2014)
        self.assertEqual(g1, g0 + 3)
        self.assertLess(c1, c0)

    def test_short_history_protected(self):
        dates = self._dates(3)
        with mock.patch.object(config, "WINDOW", 5), \
             mock.patch.object(config, "EMBARGO_DAYS", 5):
            cutoff, gap = build._train_cutoff(dates, 2014)
        self.assertEqual(cutoff, dates[0])
        self.assertEqual(gap, 2)          # 全部排除(除 cutoff 行自身)


class TestMakeTarget(unittest.TestCase):
    def _df(self):
        rows = []
        for d_i in range(3):
            date = f"2020-0{d_i + 1}-01"
            for i in range(40):
                rows.append(dict(date=date, symbol=f"s{i:03d}",
                                 label_ret=float(i) / 100,
                                 fun_industry=("A" if i < 20 else "B")))
        return pd.DataFrame(rows)

    def test_demean_matches_baseline(self):
        df = self._df()
        t, info = train._make_target(df)
        base = df["label_ret"] - df.groupby("date")["label_ret"].transform("mean")
        pd.testing.assert_series_equal(t, base, check_names=False)
        self.assertEqual(info["rows_nan_target"], 0)

    def test_cs_rank_centered(self):
        df = self._df()
        with mock.patch.object(config, "TARGET_MODE", "cs_rank"):
            t, info = train._make_target(df)
        g = t[df["date"] == "2020-01-01"]
        self.assertAlmostEqual(float(g.max()), 0.5, places=9)
        self.assertAlmostEqual(float(g.min()), 1 / 40 - 0.5, places=9)
        self.assertEqual(info["rows_nan_target"], 0)

    def test_small_day_nan_for_new_modes(self):
        df = self._df()
        df.loc[df["date"] == "2020-01-01", "label_ret"] = np.nan  # dropna 影响行数
        df = df[df["label_ret"].notna()]
        df.loc[df.index[:10], "date"] = "2020-01-01"
        # 2020-01-01 只有 10+40=50 行? 直接构造一个 10 行的日期
        small = df[df["date"] == "2020-03-01"].head(10).copy()
        small["date"] = "2020-04-01"
        df = pd.concat([df, small], ignore_index=True)
        with mock.patch.object(config, "TARGET_MODE", "cs_rank"):
            t, _ = train._make_target(df)
        self.assertTrue(t[df["date"] == "2020-04-01"].isna().all())

    def test_cs_sign(self):
        df = self._df()
        with mock.patch.object(config, "TARGET_MODE", "cs_sign"):
            t, _ = train._make_target(df)
        day = t[df["date"] == "2020-01-01"]
        self.assertEqual(int((day == 1).sum()), 13)    # pct>=0.7: rank 28..40
        self.assertEqual(int((day == -1).sum()), 12)   # pct<=0.3: rank 1..12
        self.assertEqual(int((day == 0).sum()), 15)

    def test_industry_rank_group_fallback(self):
        df = self._df()
        # A/B 行业组各 20 行 < 30 → 回退当日 cs_rank
        with mock.patch.object(config, "TARGET_MODE", "industry_rank"):
            t, _ = train._make_target(df)
        with mock.patch.object(config, "TARGET_MODE", "cs_rank"):
            cs, _ = train._make_target(df)
        day = t[df["date"] == "2020-01-01"].sort_index()
        cs_day = cs[df["date"] == "2020-01-01"].sort_index()
        pd.testing.assert_series_equal(day, cs_day, check_names=False)

    def test_industry_rank_within_group_when_big(self):
        rows = []
        for i in range(60):
            ind = "A" if i < 40 else "B"      # A 组 40 行 ≥ 30
            rows.append(dict(date="2020-01-01", symbol=f"s{i:03d}",
                             label_ret=float(i) / 100, fun_industry=ind))
        df = pd.DataFrame(rows)
        with mock.patch.object(config, "TARGET_MODE", "industry_rank"):
            t, _ = train._make_target(df)
        a = t[df["fun_industry"] == "A"]
        # 组内 rank: A 组 40 行, 最小者 1/40 − 0.5, 最大者 0.5
        self.assertAlmostEqual(float(a[df.loc[a.index, "label_ret"].idxmax()]), 0.5)
        self.assertAlmostEqual(float(a[df.loc[a.index, "label_ret"].idxmin()]),
                               1 / 40 - 0.5)

    def test_industry_missing_not_guessed(self):
        df = self._df()
        df.loc[df.index[:5], "fun_industry"] = np.nan
        with mock.patch.object(config, "TARGET_MODE", "industry_rank"):
            t, _ = train._make_target(df)
        self.assertTrue(t.loc[df.index[:5]].isna().all())


class TestLabelWeights(unittest.TestCase):
    def test_range_and_shape(self):
        tr = pd.DataFrame({"symbol": ["s"] * 10 + ["t"] * 3,
                           "date": [f"2020-01-{i + 1:02d}" for i in range(10)]
                                   + [f"2020-02-0{i + 1}" for i in range(3)]})
        with mock.patch.object(config, "LABEL_WEIGHT", True):
            w = build._label_weights(tr)
        self.assertEqual(len(w), len(tr))
        self.assertGreaterEqual(float(w.min()), 1.0 / config.WINDOW - 1e-6)
        self.assertLessEqual(float(w.max()), 1.0 + 1e-6)
        # 同标的第 1 行权重 1.0, 第 W 行起 1/W
        self.assertAlmostEqual(float(w.iloc[0]), 1.0)
        self.assertAlmostEqual(float(w.iloc[config.WINDOW - 1]), 1.0 / config.WINDOW)

    def test_off_returns_none(self):
        with mock.patch.object(config, "LABEL_WEIGHT", False):
            self.assertIsNone(build._label_weights(
                pd.DataFrame({"symbol": ["s"], "date": ["2020-01-01"]})))


class TestRollingRankPIT(unittest.TestCase):
    def test_rank_with_ties(self):
        x = np.array([1.0, 2.0, 2.0, 3.0, 2.0, np.nan, 4.0])
        r = features._rolling_rank_np(x, 5)
        self.assertTrue(np.isnan(r[:4]).all())
        # 第 5 个窗口 [1,2,2,3,2], 当前值 2: less=1, eq=2 → (1+1)/4
        self.assertAlmostEqual(r[4], 0.5)
        # 第 7 个窗口 [2,3,2,nan,4] 只有 4 个有效值 < 5 → NaN
        self.assertTrue(np.isnan(r[6]))

    def test_v7_pit_invariance(self):
        """T 日特征值不受 T 日之后行情扰动影响（严格 PIT）"""
        n = 260
        def mk(scale=1.0):
            rng = np.random.default_rng(7)
            return pd.DataFrame({
                "symbol": ["s"] * n,
                "date": [f"d{i:04d}" for i in range(n)],
                "log_cap": np.log(100 + np.arange(n) * scale),
                "turn": np.abs(rng.normal(3, 1, n)) * scale,
                "log_amount20": np.log(5e7 + rng.normal(0, 1e6, n).cumsum() * scale),
                "vol20": np.abs(rng.normal(0.02, 0.005, n)) * scale,
                "limit20": rng.integers(0, 3, n).astype(float),
                "limit60": rng.integers(0, 5, n).astype(float),
                "pe_ttm": rng.normal(30, 5, n) * scale,
                "pb": rng.normal(3, 0.5, n) * scale,
            })
        df0 = features._add_v7_features(mk())
        df1 = features._add_v7_features(mk(scale=1.7))   # 只改未来不可知 → 实际改全部
        # 正确的 PIT 检验: 扰动 T 日之后的行, T 日特征必须不变
        df1 = mk()
        df1.loc[df1.index[-10:], ["log_cap", "turn", "pe_ttm", "pb"]] = 999.0
        df1 = features._add_v7_features(df1)
        t_idx = df0.index[-50]
        for col in config.FEATURES_V7_EXTRA[:10]:
            np.testing.assert_allclose(df0.loc[t_idx, col], df1.loc[t_idx, col],
                                       rtol=1e-6, err_msg=col)


class TestFinRiskFlags(unittest.TestCase):
    def _df(self, **over):
        base = dict(fun_roe=10.0, fun_gross_margin=30.0, fun_debt_ratio=50.0,
                    fun_revenue_yoy=10.0, fun_profit_yoy=10.0,
                    fun_ocf_rev=15.0, fun_fcff_rev=2.0,
                    fun_current_ratio=2.0, fun_quick_ratio=1.5, fun_roic=8.0,
                    fun_debt_chg=0.0, fun_roe_chg=0.0, fun_fcff_rev_chg=0.0,
                    fun_gm_chg=0.0, fun_has=1.0, fun_industry="白酒")
        base.update(over)
        return pd.DataFrame([base])

    def _flags(self, **over):
        return build._fin_risk_flags(self._df(**over)).iloc[0]

    def test_healthy_no_flag(self):
        r = self._flags()
        self.assertEqual(r["fin_risk_flag"], 0)
        self.assertEqual(r["fin_risk_reason"], "")

    def test_roe_negative(self):
        r = self._flags(fun_roe=-1.0)
        self.assertEqual(r["fin_risk_flag"], 1)
        self.assertIn("roe_neg", r["fin_risk_reason"])

    def test_profit_rev_down(self):
        r = self._flags(fun_profit_yoy=-60.0, fun_revenue_yoy=-5.0)
        self.assertEqual(r["fin_risk_flag"], 1)
        self.assertIn("profit_rev_down", r["fin_risk_reason"])

    def test_debt_high_nonfinancial(self):
        r = self._flags(fun_debt_ratio=71.0)
        self.assertEqual(r["fin_risk_flag"], 1)
        self.assertIn("debt_high", r["fin_risk_reason"])

    def test_debt_bank_relaxed(self):
        r = self._flags(fun_debt_ratio=80.0, fun_industry="银行")
        self.assertEqual(r["fin_risk_flag"], 0)
        r = self._flags(fun_debt_ratio=91.0, fun_industry="银行")
        self.assertEqual(r["fin_risk_flag"], 1)

    def test_liquidity_and_cashflow(self):
        r = self._flags(fun_current_ratio=0.9, fun_quick_ratio=0.7)
        self.assertEqual(r["fin_risk_flag"], 1)
        r = self._flags(fun_ocf_rev=-1.0)
        self.assertEqual(r["fin_risk_flag"], 1)
        r = self._flags(fun_fcff_rev=-11.0)
        self.assertEqual(r["fin_risk_flag"], 1)

    def test_divergence_mark_only(self):
        r = self._flags(fun_profit_yoy=50.0, fun_ocf_rev=-1.0)
        self.assertEqual(r["fin_risk_flag"], 1)   # ocf<0 本身是硬风险
        self.assertIn("profit_ocf_diverge", r["fin_risk_reason"])
        r = self._flags(fun_profit_yoy=50.0, fun_ocf_rev=5.0, fun_gm_chg=25.0)
        self.assertEqual(r["fin_risk_flag"], 0)   # 背离只标记不剔除
        self.assertIn("gm_jump", r["fin_risk_reason"])

    def test_no_fin_data_marked(self):
        r = self._flags(fun_roe=np.nan, fun_debt_ratio=np.nan, fun_ocf_rev=np.nan,
                        fun_fcff_rev=np.nan, fun_current_ratio=np.nan,
                        fun_quick_ratio=np.nan, fun_profit_yoy=np.nan,
                        fun_revenue_yoy=np.nan, fun_has=0.0)
        self.assertEqual(r["fin_risk_flag"], 0)
        self.assertIn("fun_missing", r["fin_risk_reason"])


def _sim_df(n_per_day=6, days=3, flag=None):
    """数据集帧不带 score（score 由 OOS 打分侧提供, 与真实链路一致）"""
    rows = []
    for di in range(days):
        date = f"2020-01-0{di + 1}"
        for i in range(n_per_day):
            sym = f"s{i:03d}"
            r = dict(date=date, symbol=sym, close=10.0 + i,
                     env_up_ratio=1.0, entry_open=10.0, exit_price=11.0,
                     ret_tb=0.05, max_ret=0.2,
                     entry_date=f"2020-01-0{di + 2}",
                     exit_date=f"2020-01-0{min(di + 7, 9)}")
            if flag is not None:
                r["fin_risk_flag"] = flag[i]
            rows.append(r)
    return pd.DataFrame(rows)


def _oos_df(df):
    """OOS 打分帧: score 与 fin_risk_flag 同序（分数越高 flag=0 候选越优先）"""
    o = df[["date", "symbol"]].copy()
    o["score"] = -df.groupby("date").cumcount().astype(float)  # 每日内唯一分数
    return o


class TestFinRiskSimFilter(unittest.TestCase):
    """sim 侧 hard/soft 过滤: 只动买入候选池, 默认关时不做任何事"""

    def _ctx(self, df, oos):
        return sim._load_ctx(data=df, oos=oos, bars={})

    def test_off_no_filter(self):
        df = _sim_df(flag=[0, 0, 0, 1, 1, 0])
        with mock.patch.object(config, "FIN_RISK", False):
            ctx = self._ctx(df, _oos_df(df))
        self.assertIsNone(ctx["fin_risk"])
        day0 = [r[1] for r in ctx["pending"]["2020-01-02"]]
        self.assertEqual(len(day0), 6)          # 全部候选都在池内

    def test_hard_excludes_risky(self):
        df = _sim_df(flag=[0, 0, 0, 1, 1, 0])
        with mock.patch.object(config, "FIN_RISK", True), \
             mock.patch.object(config, "FIN_RISK_MODE", "hard"):
            ctx = self._ctx(df, _oos_df(df))
        self.assertEqual(ctx["fin_risk"]["mode"], "hard")
        self.assertEqual(ctx["fin_risk"]["hard_excluded_rows"], 3 * 2)
        day0 = [r[1] for r in ctx["pending"]["2020-01-02"]]
        self.assertNotIn("s003", day0)
        self.assertNotIn("s004", day0)
        self.assertIn("s000", day0)

    def test_soft_backfill_only_when_short(self):
        df = _sim_df(flag=[0, 0, 0, 1, 1, 1])
        with mock.patch.object(config, "FIN_RISK", True), \
             mock.patch.object(config, "FIN_RISK_MODE", "soft"):
            ctx = self._ctx(df, _oos_df(df))
        # pool_n = max(5+2+5,14)=14 > 6 → 非风险候选 3 个不够, 3 个风险候选补位
        self.assertEqual(ctx["fin_risk"].get("soft_backfill_rows"), 3 * 3)
        day0 = [r[1] for r in ctx["pending"]["2020-01-02"]]
        self.assertEqual(len(day0), 6)


class TestNeutralize(unittest.TestCase):
    def _df(self):
        rng = np.random.default_rng(3)
        n = 5 * 40
        return pd.DataFrame({
            "date": np.repeat([f"d{i}" for i in range(5)], 40),
            "symbol": [f"s{i:03d}" for i in range(40)] * 5,
            "log_cap": rng.normal(5, 1, n),
            "fun_industry": (["A", "B"] * (n // 2)),
            "target": rng.normal(0, 0.02, n),
            "f": rng.normal(0, 1, n) + 0.5 * rng.normal(5, 1, n),
        })

    def test_size_residual_orthogonal_to_log_cap(self):
        df = self._df()
        with mock.patch.object(config, "NEUTRAL", "size"):
            resid = train._neutralize_col(df, "f")
        for d, g in resid.groupby(df["date"]):
            dx = df.loc[g.index, "log_cap"] - df.loc[g.index, "log_cap"].mean()
            c = np.corrcoef(g.fillna(0), dx)[0, 1]
            self.assertAlmostEqual(c, 0.0, places=8)

    def test_industry_group_mean_zero(self):
        df = self._df()
        with mock.patch.object(config, "NEUTRAL", "industry"):
            resid = train._neutralize_col(df, "f")
        for (d, ind), g in resid.groupby([df["date"], df["fun_industry"]]):
            self.assertAlmostEqual(float(g.mean()), 0.0, places=8)

    def test_none_returns_unchanged(self):
        df = self._df()
        with mock.patch.object(config, "NEUTRAL", "none"):
            pd.testing.assert_series_equal(train._neutralize_col(df, "f"), df["f"],
                                           check_names=False)

    def test_both_size_then_industry(self):
        # 回归: both 路径 y 经 size 残差化后 Series name 会丢（None），
        # 行业去均值必须直接对 y 分组（曾 KeyError: 'Column not found: None'）
        df = self._df()
        with mock.patch.object(config, "NEUTRAL", "both"):
            resid = train._neutralize_col(df, "f")
        for (d, ind), g in resid.groupby([df["date"], df["fun_industry"]]):
            self.assertAlmostEqual(float(g.mean()), 0.0, places=8)


class TestDsrPbo(unittest.TestCase):
    def test_dsr_monotonic_in_sr(self):
        d_low = auto._dsr(0.1, 0.0, 3.0, 10, sr0=0.0)
        d_high = auto._dsr(0.5, 0.0, 3.0, 10, sr0=0.0)
        self.assertTrue(0 <= d_low < d_high <= 1)

    def test_dsr_penalized_by_trials(self):
        # 同离散度下试验次数越多 → SR0 越高 → 同一 SR 的 DSR 越低
        rng = np.random.default_rng(5)
        few = rng.normal(0.10, 0.038, 5)
        many = rng.normal(0.10, 0.038, 100)
        d_few = auto._dsr(0.3, 0.0, 3.0, 10, sr0=auto._expected_max_sharpe(few))
        d_many = auto._dsr(0.3, 0.0, 3.0, 10, sr0=auto._expected_max_sharpe(many))
        self.assertGreater(d_few, d_many)

    def test_min_backtest_years(self):
        n = auto._min_backtest_years(0.5, 0.0, 3.0, 0.0)
        self.assertIsNotNone(n)
        self.assertGreaterEqual(n, 2)
        self.assertIsNone(auto._min_backtest_years(0.1, 0.0, 3.0, 0.5))

    def test_pbo_cscv_range(self):
        rng = np.random.default_rng(11)
        ym = {f"c{i}": {str(y): float(rng.normal(0.1, 0.3))
                        for y in range(2014, 2026)}
              for i in range(25)}
        r = auto._pbo_cscv(ym)
        self.assertIsNotNone(r)
        pbo, combos, cfgs, years = r
        self.assertTrue(0 <= pbo <= 1)
        self.assertEqual(cfgs, 25)
        self.assertEqual(years, 12)
        self.assertGreater(combos, 0)

    def test_report_insufficient_trials(self):
        log = {"experiments": [
            dict(label="t", round=i + 1, alpha_score=0.5 + i / 100,
                 excess_annual=0.03, max_drawdown=-0.2,
                 cost=0.00216, turnover_annual=20.0,  # issue #41 门禁: 须通过才进 top
                 wf_report={"2014": dict(annual_return=0.1 + i / 1000),
                            "2015": dict(annual_return=0.05)})
            for i in range(5)]}
        rep = auto._dsr_pbo_report(log)
        self.assertEqual(rep["n_trials"], 5)          # N_trials = 实验行实际条数
        self.assertEqual(rep["pbo"], "insufficient_trials")
        self.assertEqual(log["dsr_pbo"]["n_trials"], 5)
        self.assertEqual(len(rep["top"]), 5)

    def test_report_n_trials_from_rows_not_handfilled(self):
        rows = [dict(label="t", round=i + 1, alpha_score=0.5 + (i % 5) / 100,
                     excess_annual=0.03, max_drawdown=-0.2,
                     cost=0.00216, turnover_annual=20.0,
                     wf_report={str(y): dict(annual_return=0.10
                                             + ((i * 7 + y) % 5 - 2) / 200)
                                for y in range(2014, 2018)})
                for i in range(25)]
        rep = auto._dsr_pbo_report({"experiments": rows})
        self.assertEqual(rep["n_trials"], 25)
        self.assertTrue(isinstance(rep["pbo"], dict))
        self.assertLessEqual(rep["pbo"]["pbo"], 1.0)


class TestSimFinRiskReport(unittest.TestCase):
    """回归: sim() 报告块此前引用未定义的 ctx（NameError）—— FIN_RISK=1 时
    sim 第 3 次容器实跑才炸。sim() 须自载 ctx 并把 fin_risk 统计写进结果。"""

    def _fake_net(self):
        return dict(annual_return=0.10, excess_annual=0.05, max_drawdown=-0.10,
                    sharpe=1.0, daily_mean_ret=0.0004, total_return=1.20,
                    per_trade_avg=0.01, win_rate=0.55, payoff=1.10, trades=100,
                    benchmark_annual=0.05, per_year={}, turnover_annual=3.2)

    def _run_sim(self, ctx):
        import json
        import tempfile
        tmp = tempfile.mkdtemp()
        result = os.path.join(tmp, "result.json")
        with open(result, "w", encoding="utf-8") as f:
            json.dump({}, f)
        dates = ["2020-01-02", "2020-12-31"]
        eq = pd.Series([1.0, 1.1], index=dates)
        with mock.patch.object(config, "FIN_RISK", True), \
             mock.patch.object(sim, "_load_ctx", return_value=ctx), \
             mock.patch.object(sim, "_sim_ctx",
                               return_value=(self._fake_net(), eq, dates,
                                             pd.DataFrame())), \
             mock.patch.object(sim, "_sim_once",
                               return_value=(self._fake_net(), eq, dates,
                                             pd.DataFrame())), \
             mock.patch.object(sim, "_benchmark_etf", return_value=0.05), \
             mock.patch.object(sim, "_status"), \
             mock.patch.object(sim, "RESULT", result), \
             mock.patch.object(sim, "EQUITY", os.path.join(tmp, "eq.csv")), \
             mock.patch.object(sim, "TRADES", os.path.join(tmp, "tr.csv")):
            sim.sim(True)
        with open(result, encoding="utf-8") as f:
            res = json.load(f)
        return res["sim_gated"]

    def test_sim_reports_fin_risk(self):
        out = self._run_sim({"fin_risk": {"mode": "hard",
                                          "hard_excluded_rows": 7}})
        self.assertEqual(out["fin_risk"]["hard_excluded_rows"], 7)
        self.assertEqual(out["fin_risk_mode"], config.FIN_RISK_MODE)

    def test_sim_without_fin_risk_col_notes(self):
        out = self._run_sim({"fin_risk": None})
        self.assertIn("note", out["fin_risk"])


class TestTargetValidRowsGuard(unittest.TestCase):
    """回归: industry_rank 在行业覆盖不足的年份(训练集目标大面积 NaN)会
    以 LightGBM 空数据崩溃——train() 年度循环须先跳过该年度。"""

    def test_year_skipped_when_target_rows_insufficient(self):
        import io
        import json as _json
        import tempfile
        from contextlib import redirect_stdout
        from research.zt_ml_tb import config as cfg
        from research.zt_ml_tb import train as train_mod
        from research.zt_ml_tb.config import FEATURES
        rows = []
        for i in range(6000):                        # te 年度样本充足
            rows.append(dict(date="2014-01-02", symbol=f"0{i:06d}", year=2014,
                             label_ret=0.01, fun_industry="银行",
                             **{f: 0.1 for f in FEATURES}))
        for i in range(6000):                        # tr: 行业缺失 → 目标 NaN
            rows.append(dict(date="2013-01-02", symbol=f"1{i:06d}", year=2013,
                             label_ret=0.01, fun_industry=None,
                             target=float("nan"),
                             **{f: 0.1 for f in FEATURES}))
        tmp = tempfile.mkdtemp()
        pq = os.path.join(tmp, "tiny.parquet")
        pd.DataFrame(rows).to_parquet(pq)
        buf = io.StringIO()
        with mock.patch.object(train_mod.config, "TARGET_MODE", "industry_rank"), \
             mock.patch.object(train_mod.config, "DATA_PARQ", pq), \
             mock.patch.object(train_mod, "MIN_TEST_ROWS", 0), \
             mock.patch.object(train_mod, "MIN_TRAIN_ROWS", 0), \
             mock.patch.object(train_mod, "_lgb_train_valid",
                              side_effect=AssertionError("不应训练")), \
             mock.patch.object(train_mod, "_event_study", return_value=[]), \
             mock.patch.object(train_mod, "_wf_test_years",
                              return_value=([2014], {})), \
             mock.patch.object(train_mod, "_status"), \
             redirect_stdout(buf):
            try:
                train_mod.train()          # 小数据下其余守卫也会跳过年度
            except ValueError:
                pass                      # oos_parts 为空的 concat 副作用
        self.assertIn("截面目标有效行不足", buf.getvalue())


if __name__ == "__main__":
    unittest.main()
