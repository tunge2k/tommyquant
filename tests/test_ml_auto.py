# -*- coding: utf-8 -*-
"""ML 自动研究循环的配置生成与工具函数测试"""
import json
import os
import tempfile
import unittest

import zt_ml_auto as auto


class TestConfigPool(unittest.TestCase):
    def test_pool_size_and_unique_tags(self):
        pool = list(auto.configs(1))
        self.assertEqual(len(pool), len(auto.WINDOWS) * len(auto.LABEL_MODES)
                         * len(auto.FEATSETS) * len(auto.UPDN))
        tags = [auto._tag(x) for x in pool]
        self.assertEqual(len(tags), len(set(tags)))

    def test_cycle_perturbs_thresholds(self):
        a = {auto._tag(x) for x in auto.configs(1)}
        b = {auto._tag(x) for x in auto.configs(2)}
        self.assertFalse(a & b, "不同批次应产出不同标签配置, 保证循环不结束")

    def test_tag_format(self):
        lb = dict(window=5, up=0.1, dn=0.06, label="cont", featset="v2")
        self.assertEqual(auto._tag(lb), "w5_u10_d6_cont_v2")


class TestHelpers(unittest.TestCase):
    def test_annual_equiv_prefers_daily(self):
        v = auto._annual_equiv({"daily_mean_ret": 0.001, "annual_return": 0.5})
        self.assertAlmostEqual(v, (1.001 ** 252) - 1, places=6)

    def test_annual_equiv_fallback(self):
        self.assertAlmostEqual(auto._annual_equiv({"annual_return": 0.25}), 0.25)

    def test_tried_keys(self):
        log = {"experiments": [
            dict(label="w5_u10_d6_v2", gate=0.9, topn=5, minhold=3, buffer=2),
            dict(label="bad"),
        ]}
        self.assertEqual(auto._tried_keys(log), {"w5_u10_d6_v2|0.90|5|3|2"})

    def test_meta_ok(self):
        lb = dict(window=10, up=0.08, dn=0.05, label="triple", featset="v2")
        with tempfile.TemporaryDirectory() as d:
            meta = os.path.join(d, "x.meta.json")
            with open(meta, "w", encoding="utf-8") as f:
                json.dump(dict(window=10, up=0.08, dn=0.05, purge=12,
                               label="triple", featset="v2"), f)
            self.assertTrue(auto._meta_ok(meta, lb))
            lb["featset"] = "v1"
            self.assertFalse(auto._meta_ok(meta, lb))
            # 旧版 meta 无 purge 字段(泄漏数据集) → 一律重建
            with open(meta, "w", encoding="utf-8") as f:
                json.dump(dict(window=10, up=0.08, dn=0.05,
                               label="triple", featset="v1"), f)
            self.assertFalse(auto._meta_ok(meta, lb))
            lb["featset"] = "v2"
            with open(meta, "w", encoding="utf-8") as f:
                json.dump(dict(window=10, up=0.08, dn=0.05, purge=12,
                               label="triple", featset="v2"), f)
            self.assertTrue(auto._meta_ok(meta, lb))

    def test_meta_ok_cont_ignores_updn(self):
        """cont 模式下 up/dn 不影响数据集内容, 6 组共用同一份"""
        lb = dict(window=20, up=0.10, dn=0.06, label="cont", featset="v2")
        with tempfile.TemporaryDirectory() as d:
            meta = os.path.join(d, "x.meta.json")
            with open(meta, "w", encoding="utf-8") as f:
                json.dump(dict(window=20, up=0.10, dn=0.06, purge=20,
                               label="cont", featset="v2"), f)
            self.assertTrue(auto._meta_ok(meta, lb))
            lb2 = dict(lb, up=0.15, dn=0.08)
            self.assertTrue(auto._meta_ok(meta, lb2),
                           "cont 应忽略 up/dn 差异")
            lb3 = dict(lb, window=10)
            self.assertFalse(auto._meta_ok(meta, lb3))


    def test_dataset_path_cont_canonical(self):
        """cont 数据集按 (窗口,特征) 唯一, 不含 up/dn"""
        lb = dict(window=20, up=0.10, dn=0.06, label="cont", featset="v2")
        p = auto._dataset_path(lb)
        self.assertEqual(os.path.basename(p), "ml_tb_dataset_w20_cont_v2.parquet")
        lb2 = dict(lb, up=0.15, dn=0.08)
        self.assertEqual(auto._dataset_path(lb), auto._dataset_path(lb2))
        lb3 = dict(lb, label="triple")
        self.assertIn("u10_d6", auto._dataset_path(lb3))

    def test_data_tag(self):
        """数据标签: cont 不含 up/dn(共用), triple 含(独立), _tag 不受影响"""
        lb = dict(window=20, up=0.10, dn=0.06, label="cont", featset="v2")
        self.assertEqual(auto._data_tag(lb), "w20_cont_v2")
        self.assertEqual(auto._tag(lb), "w20_u10_d6_cont_v2")  # 参数标签不变
        lb2 = dict(lb, label="triple")
        self.assertEqual(auto._data_tag(lb2), auto._tag(lb2))
        lb3 = dict(lb, up=0.15, dn=0.08)
        self.assertEqual(auto._data_tag(lb), auto._data_tag(lb3))
        self.assertNotEqual(auto._data_tag(lb2),
                            auto._data_tag(dict(lb2, up=0.15)))

    def test_is_cont_redundant(self):
        self.assertTrue(auto._is_cont_redundant(
            "/x/ml_tb_dataset_w20_u10_d6_cont_v2.parquet"))
        self.assertFalse(auto._is_cont_redundant(
            "/x/ml_tb_dataset_w20_cont_v2.parquet"))
        self.assertFalse(auto._is_cont_redundant(
            "/x/ml_tb_dataset_w20_u10_d6_triple_v2.parquet"))

    def test_lb_from_tag(self):
        lb = auto._lb_from_tag("w20_u10_d6_cont_v2")
        self.assertEqual(lb["window"], 20)
        self.assertEqual(lb["label"], "cont")
        self.assertEqual(lb["featset"], "v2")
        self.assertAlmostEqual(lb["up"], 0.10)

    def test_pick_pair(self):
        res = dict(sim=dict(excess_annual=0.05), sim_gated=dict(excess_annual=-0.01))
        sim, gated = auto._pick_pair(res)
        self.assertEqual(sim["excess_annual"], 0.05)
        self.assertEqual(gated["excess_annual"], -0.01)

    def test_metrics_three_modes(self):
        res = dict(sim=dict(daily_mean_ret=0.001, excess_annual=0.05,
                            max_drawdown=-0.2),
                   sim_gated=dict(excess_annual=-0.01),
                   years={2021: dict(ic=0.03), 2022: dict(ic=-0.01),
                          2023: dict(ic=0.02), 2024: dict(ic=0.01)})
        m = auto._metrics(res)
        self.assertAlmostEqual(m["daily_mean_ret"], 0.001)
        self.assertAlmostEqual(m["excess_annual"], 0.05)
        self.assertAlmostEqual(m["excess_annual_ungated"], 0.05)
        self.assertAlmostEqual(m["excess_annual_gated"], -0.01)
        self.assertAlmostEqual(m["ic_mean"], 0.0125)
        self.assertAlmostEqual(m["ic_pos_ratio"], 0.75)
        self.assertEqual(m["ic_pos_years"], 3)

    def test_judge_benchmark_excess(self):
        m = dict(excess_annual=0.04, ic_mean=0.015, ic_pos_ratio=0.7,
                 max_drawdown=-0.2)
        self.assertTrue(auto._judge(m)[0])
        m2 = dict(m, excess_annual=0.01)
        passed, reasons = auto._judge(m2)
        self.assertFalse(passed)
        self.assertTrue(any("超额" in r for r in reasons))
        m3 = dict(m, ic_mean=-0.01)
        self.assertFalse(auto._judge(m3)[0])
        m4 = dict(m, max_drawdown=-0.35)
        self.assertFalse(auto._judge(m4)[0])

    def test_judge_daily_mode(self):
        old = auto.TARGET_MODE
        try:
            auto.TARGET_MODE = "daily"
            self.assertTrue(auto._judge(dict(daily_mean_ret=0.02,
                                           max_drawdown=-0.2))[0])
            passed, reasons = auto._judge(dict(daily_mean_ret=0.001,
                                             max_drawdown=-0.2))
            self.assertFalse(passed)
            self.assertTrue(any("日均" in r for r in reasons))
        finally:
            auto.TARGET_MODE = old

    def test_judge_ic_mode_requires_ratio(self):
        old = auto.TARGET_MODE
        try:
            auto.TARGET_MODE = "ic"
            m = dict(excess_annual=0.04, ic_mean=0.03, ic_pos_ratio=0.5,
                     max_drawdown=-0.2)
            self.assertFalse(auto._judge(m)[0])
            m["ic_pos_ratio"] = 0.7
            self.assertTrue(auto._judge(m)[0])
        finally:
            auto.TARGET_MODE = old


class TestAlphaScore(unittest.TestCase):
    """复合 alpha 分数 = mean(top5_excess) × IC_IR × sqrt(有效天数)"""

    def test_basic(self):
        self.assertAlmostEqual(auto._alpha_score(0.002, 0.5, 100), 0.01, places=5)

    def test_missing_returns_none(self):
        self.assertIsNone(auto._alpha_score(None, 0.5, 100))
        self.assertIsNone(auto._alpha_score(0.002, None, 100))
        self.assertIsNone(auto._alpha_score(0.002, 0.5, 0))

    def test_metrics_alpha_fields(self):
        res = dict(
            sim=dict(daily_mean_ret=0.001, excess_annual=0.05, max_drawdown=-0.2),
            overall=dict(ic_mean=0.03, ic_std=0.06, ic_ir=0.5,
                         ic_pos_ratio=0.55, decile_monotonic=0.9,
                         top5_excess=0.004, ls_spread=0.008, days=500),
            years={"2024": dict(ic=0.02, top5_excess=0.004),
                   "2025": dict(ic=0.01, top5_excess=0.002)})
        m = auto._metrics(res)
        self.assertAlmostEqual(m["alpha_score"],
                               auto._alpha_score(0.003, 0.5, 500), places=5)
        self.assertAlmostEqual(m["alpha_ic_ir"], 0.5)
        self.assertAlmostEqual(m["decile_monotonic"], 0.9)
        self.assertAlmostEqual(m["ls_spread"], 0.008)
        self.assertAlmostEqual(m["top5_excess_mean"], 0.003, places=5)
        self.assertEqual(m["days"], 500)


class TestTbAlphaMetrics(unittest.TestCase):
    """zt_ml_tb._alpha_metrics: 合成数据上验证 IC/分层单调性/多空价差"""

    @classmethod
    def setUpClass(cls):
        import zt_ml_tb as tb
        cls.tb = tb

    def _mk(self):
        import numpy as np
        import pandas as pd
        rng = np.random.default_rng(7)
        rows = []
        for d in range(60):
            date = f"2024-{(d // 28) + 1:02d}-{(d % 28) + 1:02d}"
            n = 60
            score = rng.normal(size=n)
            # ret 与 score 强单调相关 + 微噪声 → 逐日 IC 接近 1, 分层单调
            ret = score * 0.01 + rng.normal(scale=0.002, size=n)
            for i in range(n):
                rows.append(dict(date=date, symbol=f"sz{i:06d}",
                                 score=score[i], ret_tb=ret[i]))
        return pd.DataFrame(rows)

    def test_alpha_metrics_values(self):
        df = self._mk()
        out = self.tb._alpha_metrics(df, df["score"].to_numpy())
        self.assertGreater(out["ic_mean"], 0.5)
        self.assertEqual(out["days"], 60)
        self.assertGreater(out["ic_pos_ratio"], 0.9)
        self.assertGreater(out["decile_monotonic"], 0.9)
        self.assertGreater(out["top5_excess"], 0)
        self.assertGreater(out["ls_spread"], 0)
        # ic_ir/各分量均为 4 位舍入值, 用 2% 相对容差校验一致性
        self.assertAlmostEqual(out["ic_ir"], out["ic_mean"] / out["ic_std"],
                               delta=max(abs(out["ic_ir"]) * 0.02, 1e-6))

    def test_alpha_metrics_no_nan(self):
        """样本不足 → 全 None, 不返回 NaN 字面量(JSON 序列化安全)"""
        df = self._mk().head(10)
        out = self.tb._alpha_metrics(df, df["score"].to_numpy())
        self.assertEqual(out["days"], 0)
        for k in ("ic_mean", "ic_ir", "decile_monotonic",
                  "top5_excess", "ls_spread"):
            self.assertIsNone(out[k])


if __name__ == "__main__":
    unittest.main()
