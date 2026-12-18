"""ml_limit_up 生产契约打分器结构回归测试。

背景: commit 5a6ddb6「ML链路瘦身」把 compute_series 提为模块级函数时,
误将其插在 class Scorer 的 _series 与 prepare_batch/score 之间——顶格 def
使类体提前结束, prepare_batch/score 沦为 compute_series 内 return 之后的
死代码, Scorer 实际只剩 _series。旧镜像 pyc 掩盖了该损坏, 镜像重建重编译后
「今日选股」报 'Scorer' object has no attribute 'score'。本测试直接守卫类结构,
杜绝同类「pyc 掩盖的结构损坏」回归。
"""
import inspect
import os
import sys
import unittest

import numpy as np
import pandas as pd

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)

import ml_limit_up  # noqa: E402


class ScorerStructureTest(unittest.TestCase):
    def test_scorer_has_contract_methods(self):
        """Scorer 必须暴露 score / prepare_batch (今日选股调用链依赖)"""
        self.assertTrue(hasattr(ml_limit_up.Scorer, "score"),
                        "Scorer.score 缺失: 疑被移出类体 (结构回归)")
        self.assertTrue(hasattr(ml_limit_up.Scorer, "prepare_batch"),
                        "Scorer.prepare_batch 缺失: 疑被移出类体 (结构回归)")
        self.assertTrue(hasattr(ml_limit_up.Scorer, "_series"))

    def test_compute_series_not_swallowing_methods(self):
        """compute_series 为模块级函数, 且其源码内不得嵌套 score/prepare_batch"""
        self.assertTrue(callable(ml_limit_up.compute_series))
        src = inspect.getsource(ml_limit_up.compute_series)
        self.assertNotIn("self.", src,
                         "compute_series 残留 self. 引用 (方法提为模块函数时漏改)")
        self.assertNotIn("def score", src,
                         "score 被嵌进 compute_series (return 之后的死代码)")
        self.assertNotIn("def prepare_batch", src,
                         "prepare_batch 被嵌进 compute_series (return 之后的死代码)")

    def test_scorer_src_excludes_compute_series(self):
        """class Scorer 源码应含两方法、不含 compute_series 定义"""
        src = inspect.getsource(ml_limit_up.Scorer)
        self.assertIn("def score", src)
        self.assertIn("def prepare_batch", src)
        self.assertNotIn("def compute_series", src)


class ComputeSeriesFuncTest(unittest.TestCase):
    def test_returns_feature_dict_and_dates(self):
        """合成 80 日行情: compute_series 返回 ({特征:Series}, dates) 且含关键列"""
        n = 80
        dates = pd.date_range("2024-01-01", periods=n, freq="D")
        close = pd.Series(10.0 + np.arange(n) * 0.05).astype(float)
        df = pd.DataFrame({
            "date": dates, "close": close, "high": close * 1.02,
            "low": close * 0.98, "open": close.shift(1).fillna(close.iloc[0]),
            "volume": np.linspace(1e6, 2e6, n), "amount": close * np.linspace(1e6, 2e6, n),
            "turnover_pct": np.linspace(1.0, 3.0, n),
            "cap_yi": np.linspace(50.0, 60.0, n),
            "limit_up": [0] * n, "pct": [2.0] * n,
        })
        for w in (5, 10, 20, 60):
            df[f"ma{w}"] = df["close"].rolling(w, min_periods=1).mean()
        out = ml_limit_up.compute_series(df, float(np.log(1e4)))
        self.assertIsInstance(out, tuple)
        self.assertEqual(len(out), 2)
        feats, _dates = out
        self.assertIsInstance(feats, dict)
        self.assertTrue(feats, "特征字典为空")
        for key in ("vr5", "vp_state", "pos60", "log_circ_mv", "turn20"):
            self.assertIn(key, feats, f"缺少契约特征列 {key}")
            self.assertIsInstance(feats[key], pd.Series)

    def test_insufficient_data_returns_none(self):
        """数据不足 (<70 行) 或缺列 → None, 不抛异常"""
        self.assertIsNone(ml_limit_up.compute_series(pd.DataFrame(), 1.0))
        short = pd.DataFrame({"date": pd.date_range("2024-01-01", periods=10)})
        self.assertIsNone(ml_limit_up.compute_series(short, 1.0))


if __name__ == "__main__":
    unittest.main()
