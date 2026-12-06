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
                json.dump(dict(window=10, up=0.08, dn=0.05,
                               label="triple", featset="v2"), f)
            self.assertTrue(auto._meta_ok(meta, lb))
            lb["featset"] = "v1"
            self.assertFalse(auto._meta_ok(meta, lb))


if __name__ == "__main__":
    unittest.main()
