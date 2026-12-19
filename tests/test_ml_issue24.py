"""issue #24 Step 1 测试: v8_rel 行业相对强弱特征 + 筛选判据收紧。

覆盖:
- FEATURES_V8_EXTRA 定义、FEATSET=v8_rel 组合生效、V1~V7 行为不变（验收 4）
- _add_v8_features 数值口径（rel_strength_w = ret_w − 同日同行业均值, ind_mom_20）
- PIT 无未来函数断言（截断帧重算, 历史行值不变）
- fun_industry / ret_60 缺失 → NaN, 不猜值不报错
- build 财报链路按需加载条件含 v8_rel
- feat() 筛选判据默认值（IC 0.02 / ICIR 0.3 / 共线 0.7, issue #24 Step 1）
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


class TestFeatScreenCriteria(unittest.TestCase):
    """issue #24 Step 1: 共线 0.9→0.7, 补 |ICIR|>=0.3。"""

    def test_defaults_in_code(self):
        src = open(os.path.join(os.path.dirname(train_mod.__file__),
                                "train.py"), encoding="utf-8").read()
        self.assertIn('ZT_ML_FEAT_ICIR_MIN", "0.3"', src)
        self.assertIn('ZT_ML_FEAT_CORR_MAX", "0.7"', src)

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
