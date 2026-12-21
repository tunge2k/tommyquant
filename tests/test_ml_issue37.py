# -*- coding: utf-8 -*-
"""issue #37 契约测试: v9_ta 候选特征集 + Optuna 超参搜索臂。

覆盖:
1. v9_ta 组合式只追加 6 个 ta_* 字段, 不进 FEATSETS 自动循环 / PROD_FEATURES;
2. 6 个指标值域 (RSI/ADX ∈[0,100])、无 inf、长序列覆盖率≥99%;
3. 逐股计算 (跨股票不串味) + 截断前视检验 (未来数据不进当天值);
4. Optuna 臂记账: ≤50 trials 全落实验行、DSR n_trials 同步增加、
   holdout_consumed / best / 冠军文件不变、未装 optuna 优雅跳过。
"""
import importlib
import os
import unittest
from unittest import mock

import numpy as np
import pandas as pd

import zt_ml_auto as auto
from research.zt_ml_tb import config as cfg
from research.zt_ml_tb import features, optuna_tune

TA_COLS = ["ta_rsi14", "ta_adx14", "ta_cci14", "ta_macd_norm",
           "ta_atr14_ratio", "ta_obv_ratio"]


def _ta_frame(symbols=("sh600000", "sz000001"), n=320, seed=7):
    """构造逐股随机游走行情（含真实高低价与成交量）"""
    rng = np.random.default_rng(seed)
    rows = []
    for s in symbols:
        close = 10.0
        for i in range(n):
            close = max(1.0, close * float(np.exp(rng.normal(0, 0.02))))
            high = close * (1 + abs(float(rng.normal(0, 0.012))))
            low = close * (1 - abs(float(rng.normal(0, 0.012))))
            rows.append(dict(symbol=s, date=f"D{i:04d}", open=close,
                             high=high, low=low, close=close,
                             volume=float(1e6 * (1 + rng.random()))))
    return pd.DataFrame(rows)


class TestV9TaFeatures(unittest.TestCase):
    def test_featset_composition(self):
        """v9_ta 只在末尾追加 6 个 ta_*, 不夹带 v2/v3 等其它集合"""
        with mock.patch.dict(os.environ, {"ZT_ML_FEATSET": "v9_ta"}):
            m = importlib.reload(cfg)
            try:
                self.assertEqual([f for f in m.FEATURES if f.startswith("ta_")],
                                 TA_COLS)
                self.assertEqual([f for f in m.FEATURES_V9 if f.startswith("ta_")],
                                 TA_COLS)
                self.assertTrue(set(m.FEATURES_V1).issubset(set(m.FEATURES)))
                for leaked in ("pe_rank", "streak", "days_since_lu", "rsvr20"):
                    self.assertNotIn(leaked, m.FEATURES)
            finally:
                os.environ.pop("ZT_ML_FEATSET", None)
                importlib.reload(cfg)
        # 默认 featset(v1) 不得含 ta_*: 默认口径与生产模型零影响
        self.assertEqual([f for f in cfg.FEATURES if f.startswith("ta_")], [])

    def test_not_in_auto_cycle_or_prod(self):
        """v9_ta 不进 FEATSETS 自动循环、ta_* 不进 PROD_FEATURES"""
        self.assertNotIn("v9_ta", auto.FEATSETS)
        src = open("ml_limit_up.py", encoding="utf-8").read()
        i = src.index("PROD_FEATURES = [")
        block = src[i:src.index("]", i)]
        for col in TA_COLS:
            self.assertNotIn(col, block)

    def test_values_range_and_coverage(self):
        """RSI/ADX ∈[0,100]; 无 inf; 长序列 6 字段覆盖率≥99%"""
        df = _ta_frame(n=3000)
        out = features._add_v9_ta_features(df)
        for col in TA_COLS:
            v = out[col].to_numpy("float64")
            self.assertEqual(int(np.isinf(v).sum()), 0, f"{col} 含 inf")
            self.assertGreaterEqual(float(out[col].notna().mean()), 0.99, col)
        for col, lo, hi in (("ta_rsi14", 0.0, 100.0), ("ta_adx14", 0.0, 100.0)):
            v = out[col].dropna()
            self.assertGreaterEqual(float(v.min()), lo)
            self.assertLessEqual(float(v.max()), hi)
        # 归一化列量纲: ATR/close 与 MACD/close 必须是小量级, 不能是原始价格
        self.assertLess(float(out["ta_atr14_ratio"].abs().max()), 1.0)
        self.assertLess(float(out["ta_macd_norm"].abs().max()), 1.0)
        self.assertGreater(float(out["ta_atr14_ratio"].dropna().min()), 0.0)

    def test_per_symbol_no_bleed(self):
        """跨股票不串味: 合并帧与逐股单独计算逐位一致"""
        df = _ta_frame(symbols=("sh600000", "sz000001", "sz300750"), n=200)
        merged = features._add_v9_ta_features(df.copy())
        for sym in df["symbol"].unique():
            solo = features._add_v9_ta_features(
                df[df["symbol"] == sym].copy())
            a = merged[merged["symbol"] == sym][TA_COLS].reset_index(drop=True)
            b = solo[TA_COLS].reset_index(drop=True)
            pd.testing.assert_frame_equal(a, b, check_dtype=False)

    def test_no_lookahead(self):
        """截断前视检验: 砍掉尾部 40 行, 共享区间取值逐位不变"""
        df = _ta_frame(n=240, symbols=("sh600000",))
        full = features._add_v9_ta_features(df.copy()).reset_index(drop=True)
        cut = features._add_v9_ta_features(df.iloc[:-40].copy()).reset_index(drop=True)
        pd.testing.assert_frame_equal(full.loc[:len(cut) - 1, TA_COLS],
                                      cut[TA_COLS], check_dtype=False)

    def test_build_call_site(self):
        """build 侧接线: v9_ta 分支调用特征函数并打印覆盖率/inf 检查"""
        src = open(os.path.join("research", "zt_ml_tb", "build.py"),
                   encoding="utf-8").read()
        self.assertIn('if FEATSET == "v9_ta"', src)
        self.assertIn("_add_v9_ta_features(df)", src)
        self.assertIn("FEATURES_V9_EXTRA", src)
        self.assertIn("inf={n_inf}", src)


class TestOptunaArm(unittest.TestCase):
    def test_space_and_budget(self):
        """搜索空间口径来自 issue #37; 预算上限 50, 非正数关闭"""
        self.assertEqual(optuna_tune.SPACE["num_leaves"], ("int", 15, 63))
        self.assertEqual(optuna_tune.SPACE["min_data_in_leaf"], ("int", 400, 1600))
        self.assertEqual(optuna_tune.SPACE["learning_rate"], ("float", 0.01, 0.05))
        self.assertEqual(optuna_tune.clip_trials(50), 50)
        self.assertEqual(optuna_tune.clip_trials(500), 50)
        self.assertEqual(optuna_tune.clip_trials(0), 0)
        self.assertEqual(optuna_tune.clip_trials(-3), 0)
        self.assertEqual(auto._optuna_trials(False), 0)   # 默认关闭
        with mock.patch.dict(os.environ, {"ZT_ML_OPTUNA_TRIALS": "12"}):
            self.assertEqual(auto._optuna_trials(True), 12)
        with mock.patch.dict(os.environ, {"ZT_ML_OPTUNA_TRIALS": "999"}):
            self.assertEqual(auto._optuna_trials(True), 50)

    def test_graceful_skip_when_missing(self):
        """optuna 未安装: 打印提示并跳过, 不抛错、不写实验行"""
        log = dict(experiments=[], best=None, holdout_consumed=0)
        with mock.patch.object(optuna_tune, "available", return_value=False), \
                mock.patch.object(auto, "_save") as save, \
                mock.patch("builtins.print") as pr:
            out = auto._optuna_arm(log, dict(window=5, up=0.10, dn=0.06,
                                             label="triple", featset="v3"),
                                   10, logger=pr)
        self.assertEqual(out, {})
        self.assertEqual(log["experiments"], [])
        self.assertTrue(log["optuna"]["skipped"])
        self.assertIn("未安装", pr.call_args_list[0].args[0])
        save.assert_called_once()

    def test_arm_accounting(self):
        """50 trials 全落实验行 + DSR 分母同步 + 不动 best/holdout/冠军"""
        lb = dict(window=5, up=0.10, dn=0.06, label="triple", featset="v3")
        base_tag = auto._tag(lb)
        log = dict(experiments=list(_seed_rows(6)), best=dict(label="keep_me"),
                   holdout_consumed=0, champion=dict(file="ml_first_board.txt"),
                   dsr_pbo=dict(n_trials=6))
        base_n = log["dsr_pbo"]["n_trials"]
        tmp = os.path.join(os.environ.get("TEMP", "."), "_i37_dsr.json")

        def fake_search(n, score_fn, logger=print):
            trial_rows = []
            for k in range(int(n)):
                p = {"num_leaves": 15 + k % 40, "min_data_in_leaf": 400,
                     "feature_fraction": 0.6, "bagging_fraction": 0.7,
                     "lambda_l2": 5.0, "learning_rate": 0.02}
                trial_rows.append(dict(number=k + 1, params=p,
                                       score=score_fn(p)))
            return dict(trials=trial_rows, best_params=trial_rows[0]["params"],
                        best_score=trial_rows[0]["score"], skipped=None)

        with mock.patch.object(optuna_tune, "available", return_value=True), \
                mock.patch.object(optuna_tune, "search", side_effect=fake_search), \
                mock.patch.object(auto, "_optuna_ensure_data",
                                  return_value="ml_tb_lbl_x.parquet"), \
                mock.patch.object(auto, "_run", return_value=0) as run, \
                mock.patch.object(auto, "_read", side_effect=_fake_read), \
                mock.patch.object(auto, "_metrics", side_effect=_fake_metrics), \
                mock.patch.object(auto, "_save") as save, \
                mock.patch.object(auto, "DSR_PBO_PATH", tmp):
            out = auto._optuna_arm(log, lb, 50)

        rows = [e for e in log["experiments"] if e.get("arm") == "optuna"]
        self.assertEqual(len(rows), 50)
        self.assertEqual([e["label"] for e in rows],
                         [f"{base_tag}__opt{k}" for k in range(1, 51)])
        self.assertEqual([e["file"] for e in rows],
                         [f"ml_tb_result_{base_tag}__opt{k}.json"
                          for k in range(1, 51)])
        self.assertTrue(all(e["kept"] is False for e in rows))
        # DSR 分母与实验行同步增加
        self.assertEqual(log["dsr_pbo"]["n_trials"], base_n + 50)
        # best / 留出段标记 / 冠军不动
        self.assertEqual(log["best"], {"label": "keep_me"})
        self.assertEqual(log["holdout_consumed"], 0)
        self.assertEqual(log["champion"], {"file": "ml_first_board.txt"})
        self.assertEqual(log["optuna"]["n_trials"], 50)
        self.assertEqual(out["best_score"], 0.9)
        self.assertTrue(save.called)
        # 每 trial = train + sim 两条子进程, 且都带超参覆盖 env
        self.assertEqual(run.call_count, 100)
        env = run.call_args_list[0].args[1]
        self.assertEqual(env["ZT_ML_TAG"], f"{base_tag}__opt1")
        self.assertIn("ZT_ML_LGB_PARAMS", env)
        os.path.exists(tmp) and os.remove(tmp)

    @unittest.skipUnless(optuna_tune.available(), "optuna 未安装")
    def test_real_search_budget(self):
        """真实 TPE: n_trials 全跑, 采样值落在搜索空间内"""
        seen = []

        def score(p):
            seen.append(p)
            return float(p["num_leaves"])

        out = optuna_tune.search(5, score)
        self.assertEqual(len(out["trials"]), 5)
        self.assertEqual(len(seen), 5)
        self.assertEqual(set(out["best_params"]), set(optuna_tune.SPACE))
        for p in seen:
            self.assertTrue(15 <= p["num_leaves"] <= 63)
            self.assertTrue(400 <= p["min_data_in_leaf"] <= 1600)
            self.assertTrue(0.01 <= p["learning_rate"] <= 0.05)


def _seed_rows(n):
    """预置 n 行历史实验（含完整年度序列, 供 DSR 报告生成 per_cfg）"""
    wf = {str(2014 + i): dict(annual_return=0.05 + 0.01 * i) for i in range(6)}
    return [dict(round=i + 1, label=f"seed{i}", alpha_score=0.1 + i * 0.01,
                 excess_annual=0.02, max_drawdown=-0.2, wf_report=wf)
            for i in range(n)]


def _fake_read(tag):
    return dict(sim=dict(metrics=dict(alpha_score=0.9)), cost=0.00216,
                cost_source="test", years={})


def _fake_metrics(r):
    wf = {str(2014 + i): dict(annual_return=0.08 + 0.002 * i) for i in range(6)}
    return dict(alpha_score=0.9, excess_annual=0.12,
                max_drawdown=-0.18, wf_report=wf)


if __name__ == "__main__":
    unittest.main()
