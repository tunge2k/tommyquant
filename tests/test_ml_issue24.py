"""issue #24 Step 1 测试: v8_rel 行业相对强弱特征 + 筛选判据收紧。

覆盖:
- FEATURES_V8_EXTRA 定义、FEATSET=v8_rel 组合生效、V1~V7 行为不变（验收 4）
- _add_v8_features 数值口径（rel_strength_w = ret_w − 同日同行业均值, ind_mom_20）
- PIT 无未来函数断言（截断帧重算, 历史行值不变）
- fun_industry / ret_60 缺失 → NaN, 不猜值不报错
- build 财报链路按需加载条件含 v8_rel
- feat() 筛选判据默认值（IC 0.02 / ICIR 0.3 / 共线 0.7, issue #24 Step 1）
- 行业分类变更边界: T0 切换分组 + ann_date PIT 不前视（issue #27 改进 2）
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

from research.zt_ml_tb import build, config, features  # noqa: E402
import research.zt_ml_tb.train as train_mod  # noqa: E402


def _mk(n_days=6, n_per_day=12, seed=7):
    """构造小帧: 每天 n_per_day 只股票, 两个行业, ret_20/ret_60 随机。"""
    rng = np.random.default_rng(seed)
    rows = []
    for d in range(n_days):
        date = f"2020-01-{d + 1:02d}"
        for i in range(n_per_day):
            rows.append(dict(date=date, symbol=f"s{i:03d}",
                             fun_industry=("A" if i < 6 else "B"),
                             ret_20=float(rng.uniform(-0.2, 0.2)),
                             ret_60=float(rng.uniform(-0.3, 0.3))))
    return pd.DataFrame(rows)


class TestConfigV8Rel(unittest.TestCase):
    """验收 4: 新枚举独立, 不改 V1~V7。"""

    def test_v8_extra_defined(self):
        self.assertEqual(config.FEATURES_V8_EXTRA,
                         ["rel_strength_20", "rel_strength_60", "ind_mom_20"])

    def test_v8_rel_featset_composition(self):
        import importlib
        with mock.patch.dict(os.environ, {"ZT_ML_FEATSET": "v8_rel"}):
            cfg = importlib.reload(config)
        fs = cfg.FEATURES
        for col in ("rel_strength_20", "rel_strength_60", "ind_mom_20"):
            self.assertIn(col, fs)
        for col in cfg.FEATURES_V1:
            self.assertIn(col, fs)
        # 不含其他特征集的扩展列
        self.assertNotIn("pe_pct250", fs)
        self.assertNotIn("fun_roe", fs)

    def test_v1_v7_composition_unchanged(self):
        import importlib
        with mock.patch.dict(os.environ, {"ZT_ML_FEATSET": "v1"}):
            cfg = importlib.reload(config)
        self.assertEqual(cfg.FEATURES, cfg.FEATURES_V1)
        with mock.patch.dict(os.environ, {"ZT_ML_FEATSET": "v7_dyn"}):
            cfg = importlib.reload(config)
        self.assertEqual(cfg.FEATURES, cfg.FEATURES_V7)


class TestV8RelFeatures(unittest.TestCase):
    def test_values_are_industry_excess_and_industry_mom(self):
        df = _mk()
        out = features._add_v8_features(df.copy())
        for date, g in out.groupby("date"):
            ind_a = g[g["fun_industry"] == "A"]
            ind_b = g[g["fun_industry"] == "B"]
            for col in ("rel_strength_20", "rel_strength_60"):
                self.assertAlmostEqual(
                    float(ind_a[col].mean()), 0.0, places=6,
                    msg=f"{date} A 行业 {col} 均值应为 0")
                self.assertAlmostEqual(
                    float(ind_b[col].mean()), 0.0, places=6,
                    msg=f"{date} B 行业 {col} 均值应为 0")
            self.assertAlmostEqual(
                float(ind_a["ind_mom_20"].mean()),
                float(ind_a["ret_20"].mean()), places=6)
            self.assertAlmostEqual(
                float(ind_b["ind_mom_20"].mean()),
                float(ind_b["ret_20"].mean()), places=6)

    def test_explicit_numbers(self):
        df = pd.DataFrame([
            dict(date="2020-01-01", symbol="s1", fun_industry="A",
                 ret_20=0.10, ret_60=0.30),
            dict(date="2020-01-01", symbol="s2", fun_industry="A",
                 ret_20=0.30, ret_60=0.50),
            dict(date="2020-01-01", symbol="s3", fun_industry="B",
                 ret_20=-0.10, ret_60=0.10),
        ])
        out = features._add_v8_features(df.copy())
        # A 行业 ret_20 均值 0.20: s1 超额 -0.10, s2 +0.10; B 均值 -0.10: s3 超额 0
        self.assertAlmostEqual(float(out.loc[0, "rel_strength_20"]), -0.10)
        self.assertAlmostEqual(float(out.loc[1, "rel_strength_20"]), 0.10)
        self.assertAlmostEqual(float(out.loc[2, "rel_strength_20"]), 0.0)
        self.assertAlmostEqual(float(out.loc[0, "ind_mom_20"]), 0.20)
        self.assertAlmostEqual(float(out.loc[2, "ind_mom_20"]), -0.10)
        # ret_60: A 均值 0.40 → s1 -0.10, s2 +0.10; B 均值 0.10 → s3 0
        self.assertAlmostEqual(float(out.loc[0, "rel_strength_60"]), -0.10)
        self.assertAlmostEqual(float(out.loc[1, "rel_strength_60"]), 0.10)
        self.assertAlmostEqual(float(out.loc[2, "rel_strength_60"]), 0.0)

    def test_pit_no_lookahead(self):
        """截断未来重算, 历史行三列值完全一致（无未来函数）。"""
        df = _mk(n_days=8)
        full = features._add_v8_features(df.copy())
        keep = ["date", "rel_strength_20", "rel_strength_60", "ind_mom_20"]
        for cut in (2, 4, 6):
            past = df.iloc[:cut * 12].copy()
            part = features._add_v8_features(past)
            pd.testing.assert_frame_equal(
                full.iloc[:cut * 12][keep].reset_index(drop=True),
                part[keep].reset_index(drop=True),
                check_dtype=False)

    def test_missing_industry_nan_not_guessed(self):
        df = _mk()
        df.loc[df.index[:5], "fun_industry"] = np.nan
        out = features._add_v8_features(df.copy())
        self.assertTrue(out.loc[:4, ["rel_strength_20", "rel_strength_60",
                                     "ind_mom_20"]].isna().all().all())

    def test_missing_ret60_only_rel60_nan(self):
        df = _mk().drop(columns=["ret_60"])
        out = features._add_v8_features(df.copy())
        self.assertTrue(out["rel_strength_60"].isna().all())
        self.assertFalse(out["rel_strength_20"].isna().all())
        self.assertFalse(out["ind_mom_20"].isna().all())

    def test_no_fundamentals_columns_nan(self):
        df = _mk().drop(columns=["fun_industry"])
        out = features._add_v8_features(df.copy())
        for col in ("rel_strength_20", "rel_strength_60", "ind_mom_20"):
            self.assertTrue(out[col].isna().all())


class TestBuildFundamentalsLoad(unittest.TestCase):
    def test_v8_rel_triggers_fundamentals_load(self):
        """v8_rel 依赖 fun_industry, 必须触发财报链路加载。"""
        src = open(os.path.join(os.path.dirname(build.__file__),
                                "build.py"), encoding="utf-8").read()
        self.assertIn('FEATSET in ("v6", "v7_dyn", "v8_rel")', src)
        self.assertIn('if FEATSET == "v8_rel"', src)


class TestIndustryChangePIT(unittest.TestCase):
    """issue #27: 行业分类变更边界的 PIT 覆盖（#24 审查改进 2）。

    失败模式: 标的行业在 T0 变更时, 若 build._merge_fundamentals 的 ann_date
    切换与 features._add_v8_features 的截面分组不同步, 会出现新行业提前生效
    （未来函数）或旧行业滞后（口径漂移）。
    """

    def test_add_v8_group_switch_at_industry_change(self):
        """同一标的 T0 行业 A→B: T0−1 按 A 组均值, T0 起按 B 组均值, 三列同步。"""
        df = pd.DataFrame([
            # T0−1 = 2020-01-01: s1 仍属 A 组
            dict(date="2020-01-01", symbol="s1", fun_industry="A",
                 ret_20=0.10, ret_60=0.40),
            dict(date="2020-01-01", symbol="s2", fun_industry="A",
                 ret_20=0.30, ret_60=0.60),
            dict(date="2020-01-01", symbol="s3", fun_industry="B",
                 ret_20=-0.10, ret_60=0.00),
            # T0 = 2020-01-02: s1 变更为 B 组（与 s3 同组）
            dict(date="2020-01-02", symbol="s1", fun_industry="B",
                 ret_20=0.50, ret_60=0.20),
            dict(date="2020-01-02", symbol="s2", fun_industry="A",
                 ret_20=0.20, ret_60=0.30),
            dict(date="2020-01-02", symbol="s3", fun_industry="B",
                 ret_20=-0.30, ret_60=0.00),
        ])
        out = features._add_v8_features(df.copy())
        d1 = out[out["date"] == "2020-01-01"].set_index("symbol")
        d2 = out[out["date"] == "2020-01-02"].set_index("symbol")
        # T0−1: s1 按 A 组均值 ret_20=(0.10+0.30)/2=0.20, ret_60=(0.40+0.60)/2=0.50
        self.assertAlmostEqual(float(d1.loc["s1", "ind_mom_20"]), 0.20, places=5)
        self.assertAlmostEqual(float(d1.loc["s1", "rel_strength_20"]), -0.10, places=5)
        self.assertAlmostEqual(float(d1.loc["s1", "rel_strength_60"]), -0.10, places=5)
        # T0: s1 按 B 组均值 ret_20=(0.50-0.30)/2=0.10, ret_60=(0.20+0.00)/2=0.10
        self.assertAlmostEqual(float(d2.loc["s1", "ind_mom_20"]), 0.10, places=5)
        self.assertAlmostEqual(float(d2.loc["s1", "rel_strength_20"]), 0.40, places=5)
        self.assertAlmostEqual(float(d2.loc["s1", "rel_strength_60"]), 0.10, places=5)
        # 三列同步切换: T0 起 s1 与 s3 同组, ind_mom_20 一致; 且 ≠ s2 所在 A 组均值 0.20
        self.assertAlmostEqual(float(d2.loc["s3", "ind_mom_20"]),
                               float(d2.loc["s1", "ind_mom_20"]), places=6)
        self.assertAlmostEqual(float(d2.loc["s2", "ind_mom_20"]), 0.20, places=5)
        # 截断 T0 重算, T0−1 行三列值不变（新行业不提前生效, 无未来函数）
        part = features._add_v8_features(df.iloc[:3].copy())
        keep = ["date", "rel_strength_20", "rel_strength_60", "ind_mom_20"]
        pd.testing.assert_frame_equal(
            out.iloc[:3][keep].reset_index(drop=True),
            part[keep].reset_index(drop=True), check_dtype=False)

    def test_merge_fundamentals_ann_date_switch_no_lookahead(self):
        """全链路: 行业公告变更按 ann_date 生效, 公告日前不可见新行业。"""
        df = pd.DataFrame({
            "symbol": ["sh600000"] * 4,
            "date": ["2025-06-03", "2025-06-09", "2025-06-10", "2025-06-11"],
        })
        fund = pd.DataFrame({
            "symbol": ["sh600000", "sh600000"],
            "_day": ["2025-06-05", "2025-06-10"],   # T0=06-10 公告行业 A→B
            "industry": ["A", "B"], "roe": [10.0, 11.0],
            "gross_margin": [90.0, 91.0], "debt_ratio": [20.0, 21.0],
            "revenue_yoy": [12.0, 13.0], "profit_yoy": [15.0, 16.0],
            "ocf_to_revenue": [60.0, 61.0], "fun_fcff_rev": [45.0, 46.0],
            "current_ratio": [3.5, 3.6], "quick_ratio": [2.8, 2.9],
            "roic": [25.0, 26.0],
        })
        out = build._merge_fundamentals(df, fund)
        got = dict(zip(out["date"], out["fun_industry"]))
        self.assertTrue(pd.isna(got["2025-06-03"]))      # 首份公告前: NaN 不猜值
        self.assertEqual(got["2025-06-09"], "A")          # ann 06-05 生效
        self.assertEqual(got["2025-06-10"], "B")          # T0 公告日起切换
        self.assertEqual(got["2025-06-11"], "B")
        # 合并结果直接喂 _add_v8_features: 分组行业身份与 ann_date 口径一致
        out["ret_20"] = 0.0
        out["ret_60"] = 0.0
        feat = features._add_v8_features(out)
        self.assertEqual(list(feat["fun_industry"].fillna("NA")),
                         ["NA", "A", "B", "B"])


class TestFeatScreenCriteria(unittest.TestCase):
    """issue #24 Step 1: 共线 0.9→0.7, 补 |ICIR|>=0.3。"""

    def test_defaults_in_code(self):
        src = open(os.path.join(os.path.dirname(train_mod.__file__),
                                "train.py"), encoding="utf-8").read()
        self.assertIn('ZT_ML_FEAT_ICIR_MIN", "0.3"', src)
        self.assertIn('ZT_ML_FEAT_CORR_MAX", "0.7"', src)

    def test_icir_threshold_persisted_in_json(self):
        """issue #27 改进 1: 筛选表落盘必须含 icir_threshold, 事后可还原门槛。"""
        src = open(os.path.join(os.path.dirname(train_mod.__file__),
                                "train.py"), encoding="utf-8").read()
        self.assertIn("icir_threshold=icir_thr", src)
        # 注释同步: 不再出现旧的 0.9 共线标准
        self.assertNotIn("共线剔除标准 >0.9", src)
        self.assertNotIn("与参照因子相关 <= 0.9", src)

    def test_icir_gate_blocks_weak_ir(self):
        """判据链: |IC|>=0.02 & |ICIR|>=0.3 & 方向一致 & 共线<=0.7 才 enabled。"""
        # 复刻 feat() 的判据表达式, 用合成日截面 IC 序列验证门限语义
        ic_r = pd.Series([0.05, -0.05, 0.05, -0.05])   # 均值 0, IR=0
        icir = float(ic_r.mean() / ic_r.std()) if ic_r.std() > 0 else None
        self.assertEqual(icir, 0.0)
        enabled = (abs(0.0) >= 0.02 and (icir is not None and abs(icir) >= 0.3))
        self.assertFalse(enabled)


if __name__ == "__main__":
    unittest.main()
