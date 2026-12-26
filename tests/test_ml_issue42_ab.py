# -*- coding: utf-8 -*-
"""issue #42 Step 2: fundamental_ext L1 增量 A/B 研究态开关测试。

覆盖:
- config: FUND_EXT 组合 / v6i42 featset / FEATURE_SUBSET 裁剪与校验;
- build._merge_fund_ext: PIT 门 + T 日横截面秩标准化 + 源列缺失优雅跳过;
- build._load_fund_ext: 表不存在时优雅跳过返回空帧。
"""
import importlib
import os
import sqlite3
import unittest
from unittest import mock

import numpy as np
import pandas as pd

from research.zt_ml_tb import config
from research.zt_ml_tb import build as bld


def _reload_cfg(env_extra):
    old = {k: os.environ.pop(k) for k in
           ("ZT_ML_FEATSET", "ZT_ML_FUND_EXT", "ZT_ML_FEATURE_SUBSET")
           if k in os.environ}
    try:
        os.environ.update({k: v for k, v in env_extra.items() if v is not None})
        return importlib.reload(config)
    finally:
        for k in env_extra:
            os.environ.pop(k, None)
        os.environ.update(old)


class TestFundExtConfig(unittest.TestCase):
    """FUND_EXT / FEATURE_SUBSET / v6i42 组合开关"""

    def test_default_unchanged(self):
        cfg = _reload_cfg({})
        self.assertEqual(cfg.FEATURES, cfg.FEATURES_V1)
        self.assertEqual(cfg.FUND_EXT, "")
        self.assertEqual(cfg.FEATURE_SUBSET, "")

    def test_v6i42_compose_g2g1(self):
        cfg = _reload_cfg({"ZT_ML_FEATSET": "v6i42",
                           "ZT_ML_FUND_EXT": "g2,g1"})
        self.assertEqual(cfg.FEATURES,
                         cfg.FEATURES_V1 + cfg.FEATURES_V6_EXTRA
                         + cfg.FEATURES_FUND_EXT["g2"] + cfg.FEATURES_FUND_EXT["g1"])

    def test_fund_ext_g2_only(self):
        cfg = _reload_cfg({"ZT_ML_FEATSET": "v6", "ZT_ML_FUND_EXT": "g2"})
        self.assertEqual(cfg.FEATURES,
                         cfg.FEATURES_V1 + cfg.FEATURES_V6_EXTRA
                         + cfg.FEATURES_FUND_EXT["g2"])

    def test_fund_ext_invalid_group_raises(self):
        with self.assertRaises(ValueError):
            _reload_cfg({"ZT_ML_FUND_EXT": "g9"})

    def test_feature_subset_filter(self):
        cfg = _reload_cfg({"ZT_ML_FEATSET": "v6i42", "ZT_ML_FUND_EXT": "g2,g1",
                           "ZT_ML_FEATURE_SUBSET": "pct,ret_5,fun_q_dtprofit"})
        self.assertEqual(cfg.FEATURES, ["pct", "ret_5", "fun_q_dtprofit"])

    def test_feature_subset_missing_raises(self):
        with self.assertRaises(RuntimeError):
            _reload_cfg({"ZT_ML_FEATURE_SUBSET": "pct,not_a_feature"})


class TestMergeFundExt(unittest.TestCase):
    """PIT 门 + T 日横截面秩标准化 + 优雅跳过"""

    def _mk_df(self):
        return pd.DataFrame({
            "symbol": ["sh600519", "sz000001", "sh600519", "sz000001"],
            "date": ["2025-10-27", "2025-10-27", "2025-10-29", "2025-10-29"],
        })

    def _mk_ext(self):
        # sh600519: ann 10-28 可见; sz000001: ann 10-29 可见
        return pd.DataFrame({
            "symbol": ["sh600519", "sz000001"],
            "_day": ["2025-10-28", "2025-10-29"],
            "q_dtprofit": [1e8, 3e8],
            "profit_dedt": [5e7, 2e8],
            "extra_item": [np.nan, 1e6],        # sh600519 无数据 → NaN 保留
            "q_roe": [12.0, 3.0],
            "q_sales_qoq": [8.0, -4.0],
        })

    def test_pit_gate_and_rank(self):
        df = bld._merge_fund_ext(self._mk_df(), self._mk_ext())
        d27 = df[df["date"] == "2025-10-27"]
        d29 = df[df["date"] == "2025-10-29"]
        # 10-27: 两只均无公告 → 全 NaN（不前视）
        for col in ("fun_q_dtprofit", "fun_q_roe"):
            self.assertTrue(d27[col].isna().all(), col)
        # 10-29: sh600519 可见(ann 10-28), sz000001 可见(ann 10-29)
        got = dict(zip(d29["symbol"], d29["fun_q_dtprofit"]))
        # 2 只横截面 rank(pct)-0.5: 1e8→-0.0, 3e8→+0.5（原始金额尺度被秩消去）
        self.assertAlmostEqual(got["sh600519"], -0.0, places=6)
        self.assertAlmostEqual(got["sz000001"], 0.5, places=6)
        got_roe = dict(zip(d29["symbol"], d29["fun_q_roe"]))
        self.assertAlmostEqual(got_roe["sh600519"], 0.5, places=6)
        self.assertAlmostEqual(got_roe["sz000001"], -0.0, places=6)
        # extra_item: sh600519 源值 NaN → 秩后仍 NaN; sz000001 → 0.5
        got_ex = dict(zip(d29["symbol"], d29["fun_extra_item"]))
        self.assertTrue(pd.isna(got_ex["sh600519"]))
        self.assertAlmostEqual(got_ex["sz000001"], 0.5, places=6)

    def test_empty_ext_graceful(self):
        df = bld._merge_fund_ext(self._mk_df(), self._mk_ext().iloc[:0])
        for col in ("fun_q_dtprofit", "fun_profit_dedt", "fun_extra_item",
                    "fun_q_roe", "fun_q_sales_qoq"):
            self.assertTrue(df[col].isna().all(), col)

    def test_partial_source_cols(self):
        ext = self._mk_ext()[["symbol", "_day", "q_roe"]]
        df = bld._merge_fund_ext(self._mk_df(), ext)
        self.assertFalse(df["fun_q_roe"].isna().all())
        self.assertTrue(df["fun_q_dtprofit"].isna().all())


class TestLoadFundExtGraceful(unittest.TestCase):
    """fundamental_ext 表不存在 → 空帧不报错"""

    def test_missing_table_returns_empty(self):
        with mock.patch.object(bld, "conn",
                               lambda: sqlite3.connect(":memory:")):
            t = bld._load_fund_ext()
        self.assertEqual(len(t), 0)
        self.assertIn("q_dtprofit", t.columns)


if __name__ == "__main__":
    unittest.main()
