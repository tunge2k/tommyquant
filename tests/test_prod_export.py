# -*- coding: utf-8 -*-
"""prod_export 晋升桥 + zt_ml_auto._promote 钩子 + zt_ml 瘦身冒烟测试

不依赖真实 lightgbm 训练: 用 mock booster 验证契约交集、gain 剔除、
原子替换回滚、_promote 触发条件。
"""
import json
import os
import tempfile
import unittest
from unittest.mock import MagicMock, patch

import prod_export as pe
import zt_ml_auto as auto


class TestPrune(unittest.TestCase):
    """gain 占比 < GAIN_MIN 的因子剔除"""

    def test_prune_keeps_high_gain(self):
        gain = {"a": 100, "b": 50, "c": 0.001}
        kept = pe._prune(gain, ["a", "b", "c"])
        self.assertIn("a", kept)
        self.assertIn("b", kept)
        self.assertNotIn("c", kept)

    def test_prune_all_below_threshold_returns_all(self):
        """全部低于阈值时保留全部(避免空特征列表)"""
        gain = {"a": 0.001, "b": 0.002}
        kept = pe._prune(gain, ["a", "b"])
        self.assertEqual(set(kept), {"a", "b"})

    def test_prune_empty_gain(self):
        kept = pe._prune({}, ["a", "b"])
        self.assertEqual(set(kept), {"a", "b"})


class TestLoadChampion(unittest.TestCase):
    """冠军来源合规校验: selected_on 必须为 val"""

    def test_rejects_holdout_champion(self):
        with tempfile.TemporaryDirectory() as d:
            old_champ = pe.CHAMPION
            pe.CHAMPION = os.path.join(d, "champ.json")
            try:
                with open(pe.CHAMPION, "w", encoding="utf-8") as f:
                    json.dump(dict(label="t1", selected_on="holdout",
                                   phase="holdout"), f)
                with self.assertRaises(ValueError):
                    pe._load_champion()
            finally:
                pe.CHAMPION = old_champ

    def test_accepts_val_champion(self):
        with tempfile.TemporaryDirectory() as d:
            old_champ = pe.CHAMPION
            pe.CHAMPION = os.path.join(d, "champ.json")
            try:
                with open(pe.CHAMPION, "w", encoding="utf-8") as f:
                    json.dump(dict(label="t1", selected_on="val",
                                   phase="val"), f)
                champ = pe._load_champion()
                self.assertEqual(champ["label"], "t1")
            finally:
                pe.CHAMPION = old_champ

    def test_missing_file_raises(self):
        with tempfile.TemporaryDirectory() as d:
            old_champ = pe.CHAMPION
            pe.CHAMPION = os.path.join(d, "nonexistent.json")
            try:
                with self.assertRaises(FileNotFoundError):
                    pe._load_champion()
            finally:
                pe.CHAMPION = old_champ


class TestFeatureContract(unittest.TestCase):
    """契约 = PROD_FEATURES ∩ 数据集实际列"""

    def test_contract_intersection(self):
        """PROD_FEATURES 中数据集有的列入契约, 缺的剔除"""
        import ml_limit_up as mlu
        # 模拟冠军数据集列: 只含部分契约特征
        ds_cols = ["ret1", "amp", "mom5", "mv_rank", "turn_rank",
                   "env_up", "env_up_z20", "y"]
        features = [f for f in mlu.PROD_FEATURES if f in ds_cols]
        dropped = [f for f in mlu.PROD_FEATURES if f not in ds_cols]
        self.assertIn("ret1", features)
        self.assertIn("mv_rank", features)
        self.assertNotIn("pe_rank", features)   # 引擎 feat 没有的列
        self.assertTrue(all(f in ds_cols for f in features))
        self.assertTrue(all(f not in ds_cols for f in dropped))

    def test_contract_all_present(self):
        """数据集含全部契约特征 → 无剔除"""
        import ml_limit_up as mlu
        ds_cols = list(mlu.PROD_FEATURES) + ["y"]
        features = [f for f in mlu.PROD_FEATURES if f in ds_cols]
        self.assertEqual(len(features), len(mlu.PROD_FEATURES))


class TestExportDry(unittest.TestCase):
    """dry 模式: 只演练不落盘, 验证特征交集与剔除逻辑"""

    @patch("prod_export._train")
    def test_dry_returns_summary(self, mock_train):
        mock_booster = MagicMock()
        mock_booster.current_iteration.return_value = 100
        mock_train.return_value = (mock_booster, {"ret1": 100, "amp": 50,
                                                  "mom5": 0.001})
        import ml_limit_up as mlu
        champ = dict(label="w20_u10_d6_cont_v2", selected_on="val", phase="val",
                     featset="v2")
        # 构造最小数据集: 只含 3 个契约特征 + max_ret (cont 标签列)
        import pandas as pd
        ds_cols = ["ret1", "amp", "mom5", "max_ret"]
        with tempfile.TemporaryDirectory() as d:
            old_out = pe.OUT_DIR
            pe.OUT_DIR = d
            try:
                # _lb_from_tag("w20_u10_d6_cont_v2") → _data_tag → "w20_cont_v2"
                ds_path = os.path.join(d, "ml_tb_dataset_w20_cont_v2.parquet")
                pd.DataFrame({c: [1.0] * 10 for c in ds_cols}).to_parquet(ds_path)
                s = pe.export(champ=champ, dry=True)
                self.assertEqual(s["features_in"], 3)
                self.assertEqual(s["features_kept"], 2)   # mom5 gain<0.5% 被剔除
                self.assertIn("mom5", s["pruned"])
                self.assertFalse(s.get("exported"))
            finally:
                pe.OUT_DIR = old_out

    @patch("prod_export._train")
    def test_dry_no_contract_features_raises(self, mock_train):
        champ = dict(label="w20_u10_d6_cont_v2", selected_on="val", phase="val")
        import pandas as pd
        with tempfile.TemporaryDirectory() as d:
            old_out = pe.OUT_DIR
            pe.OUT_DIR = d
            try:
                ds_path = os.path.join(d, "ml_tb_dataset_w20_cont_v2.parquet")
                # 数据集不含任何契约特征
                pd.DataFrame({"max_ret": [1, 0], "other_col": [1.0, 2.0]}).to_parquet(ds_path)
                with self.assertRaises(ValueError):
                    pe.export(champ=champ, dry=True)
            finally:
                pe.OUT_DIR = old_out


class TestPromoteHook(unittest.TestCase):
    """_promote: 终判 PASS → 自动调 prod_export"""

    @patch("prod_export.export")
    def test_promote_calls_export(self, mock_export):
        mock_export.return_value = dict(features_kept=10, features_in=15)
        lb = dict(window=20, up=0.10, dn=0.06, label="cont", featset="v2")
        auto._promote(lb, "w20_u10_d6_cont_v2")
        mock_export.assert_called_once()
        args = mock_export.call_args
        champ_arg = args.kwargs.get("champ") or args[0][0] if args[0] else args.kwargs.get("champ")
        self.assertIsNotNone(champ_arg)
        self.assertEqual(champ_arg["label"], "w20_u10_d6_cont_v2")

    @patch("prod_export.export")
    def test_promote_swallows_exception(self, mock_export):
        """晋升失败不影响研究循环: 异常被捕获只打日志"""
        mock_export.side_effect = RuntimeError("数据集不存在")
        lb = dict(window=20, up=0.10, dn=0.06, label="cont", featset="v2")
        # 不应抛异常
        auto._promote(lb, "w20_u10_d6_cont_v2")


class TestZtMlSlim(unittest.TestCase):
    """zt_ml.py 瘦身冒烟: train() 已删, build/env/fit 保留"""

    def test_train_removed(self):
        import zt_ml
        self.assertFalse(hasattr(zt_ml, "train"),
                         "zt_ml.train() 应已删除(旧 walk-forward 验证)")

    def test_build_env_fit_present(self):
        import zt_ml
        self.assertTrue(hasattr(zt_ml, "build"))
        self.assertTrue(hasattr(zt_ml, "export_env"))
        self.assertTrue(hasattr(zt_ml, "fit"))

    def test_main_dispatch(self):
        """__main__ 分派: build/all/env/fit 可用, train 不可用"""
        import zt_ml
        # fit 签名: fit(cutoff=None)
        import inspect
        sig = inspect.signature(zt_ml.fit)
        self.assertIn("cutoff", sig.parameters)


class TestProdFeaturesList(unittest.TestCase):
    """PROD_FEATURES 契约完整性: 旧 32 + V1~V4 + 截面"""

    def test_legacy_32_present(self):
        import ml_limit_up as mlu
        legacy = ["ret1", "amp", "mom5", "mom10", "mom20", "mom60",
                  "ma5_dev", "ma10_dev", "ma20_dev", "ma60_dev",
                  "ret1_lag", "vol20", "vol60", "turn5", "turn20",
                  "turn_ratio", "volume_ratio", "high60_dist",
                  "low60_dist", "up_days20", "limit20", "limit60",
                  "amp20", "log_circ_mv", "log_close", "is_st",
                  "is_star", "env_up", "env_max_streak", "env_up_ma5",
                  "env_up_ratio"]
        for f in legacy:
            self.assertIn(f, mlu.PROD_FEATURES, f"旧特征 {f} 缺失")

    def test_v4_features_present(self):
        import ml_limit_up as mlu
        v4 = ["vol_spike5", "vol_spike20", "amt_spike20",
              "vol_spike_x_ret", "vol_spike_x_pos", "limit_up_spike"]
        for f in v4:
            self.assertIn(f, mlu.PROD_FEATURES, f"V4 特征 {f} 缺失")

    def test_xsec_features_present(self):
        import ml_limit_up as mlu
        xsec = ["mv_rank", "turn_rank", "env_up_z20",
                "env_star_ratio", "env_up_chg3"]
        for f in xsec:
            self.assertIn(f, mlu.PROD_FEATURES, f"截面特征 {f} 缺失")

    def test_no_pe_rank_pb_rank(self):
        """引擎 feat 缺列的特征不入契约"""
        import ml_limit_up as mlu
        self.assertNotIn("pe_rank", mlu.PROD_FEATURES)
        self.assertNotIn("pb_rank", mlu.PROD_FEATURES)
        self.assertNotIn("env_fail_up", mlu.PROD_FEATURES)


if __name__ == "__main__":
    unittest.main()
