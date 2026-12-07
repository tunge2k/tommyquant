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


if __name__ == "__main__":
    unittest.main()
