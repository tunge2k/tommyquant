# -*- coding: utf-8 -*-
"""issue #39 P0/P2: 终判前置体检、工程失败记账、runtime 路由单测"""
import os
import shutil
import tempfile
import unittest
from unittest import mock

import zt_ml_auto as auto

TAG = "w10_u21_d11_triple_v3"


class TestFinalPreflight(unittest.TestCase):
    """P0.3: 磁盘/落盘/输入 三判据在消耗留出段之前生效"""

    def setUp(self):
        self._d = tempfile.mkdtemp()
        self._old = (auto.OUT_DIR, auto.AUTO_LOG, auto.AUTO_STDOUT,
                     auto.FINAL_MIN_DISK_GB)
        auto.OUT_DIR = self._d
        auto.AUTO_LOG = os.path.join(self._d, "ml_tb_auto.json")
        auto.AUTO_STDOUT = os.path.join(self._d, "ml_auto.log")
        auto.FINAL_MIN_DISK_GB = 2.0

    def tearDown(self):
        (auto.OUT_DIR, auto.AUTO_LOG, auto.AUTO_STDOUT,
         auto.FINAL_MIN_DISK_GB) = self._old
        shutil.rmtree(self._d, ignore_errors=True)

    def test_disk_below_threshold(self):
        with mock.patch.object(auto, "_disk_free_gb", return_value=1.2):
            self.assertIn("磁盘余量", auto._final_preflight(dict(label=TAG)))

    def test_result_not_writable(self):
        with mock.patch.object(auto, "_disk_free_gb", return_value=9.0), \
             mock.patch.object(auto, "_result_writable", return_value=False):
            self.assertIn("结果文件不可写", auto._final_preflight(dict(label=TAG)))

    def test_train_input_missing(self):
        with mock.patch.object(auto, "_disk_free_gb", return_value=9.0), \
             mock.patch.object(auto, "_result_writable", return_value=True):
            r = auto._final_preflight(dict(label=TAG, data="/x/不存在.parquet"))
            self.assertIn("train 输入不存在或为空", r)

    def test_pass_when_all_ok(self):
        data = os.path.join(self._d, "d.parquet")
        with open(data, "wb") as f:
            f.write(b"x")
        with mock.patch.object(auto, "_disk_free_gb", return_value=9.0):
            self.assertEqual(auto._final_preflight(dict(label=TAG, data=data)), "")


class TestFinalJudgeBookkeeping(unittest.TestCase):
    """P0.1/P0.4/P2.1: 工程失败落 final_cache.failed、不伪造 final、驱动谱系"""

    def setUp(self):
        self._d = tempfile.mkdtemp()
        self._old = (auto.OUT_DIR, auto.AUTO_LOG, auto.AUTO_STDOUT,
                     auto.FINAL_MIN_DISK_GB)
        auto.OUT_DIR = self._d
        auto.AUTO_LOG = os.path.join(self._d, "ml_tb_auto.json")
        auto.AUTO_STDOUT = os.path.join(self._d, "ml_auto.log")
        auto.FINAL_MIN_DISK_GB = 2.0
        self.data = os.path.join(self._d, "d.parquet")
        with open(self.data, "wb") as f:
            f.write(b"x")
        self.best = dict(label=TAG, data=self.data, topn=5, gate=0.9, minhold=3,
                         buffer=2, alpha_score=0.20, max_drawdown=-0.11,
                         daily_mean_ret=0.001,
                         cost=0.00216, excess_annual=0.05,
                         turnover_annual=20.0)  # issue #41: 须过门禁才走终判原路径

    def tearDown(self):
        (auto.OUT_DIR, auto.AUTO_LOG, auto.AUTO_STDOUT,
         auto.FINAL_MIN_DISK_GB) = self._old
        shutil.rmtree(self._d, ignore_errors=True)

    def _sync_run(self, rc, text):
        def _fake(args, env):
            with open(auto.AUTO_STDOUT, "a", encoding="utf-8") as f:
                f.write(text)
            return rc
        return _fake

    def test_train_failure_records_failed_cache(self):
        log = {"round": 7, "experiments": []}
        with mock.patch.object(auto, "_disk_free_gb", return_value=9.0), \
             mock.patch.object(auto, "_run",
                               side_effect=self._sync_run(
                                   1, "\nTraceback (most recent call last):\n"
                                      "ValueError: 缺列 close\n")):
            st = auto._final_judge(log, auto._lb_from_tag(TAG), self.best, {})
        self.assertEqual(st, "error")
        self.assertIsNone(log["final"])
        rec = log["final_cache"][TAG]
        self.assertTrue(rec["failed"])
        self.assertEqual(rec["stage"], "train")
        self.assertIn("ValueError", rec["error_tail"])
        self.assertIn(TAG, log["holdout_consumed"])
        self.assertEqual(log["lineage"][-1]["kind"], "final_error")
        axis, action = log["diagnose"]["axis"], log["diagnose"]["action"]
        self.assertIn(axis, auto.DIAG_AXES)
        self.assertTrue(any(a == axis and b == action
                            for a, b, _ in auto._DIAG_ROUTES["runtime"]))

    def test_sim_failure_stage_and_error(self):
        log = {"round": 8, "experiments": []}
        calls = {"n": 0}

        def _fake(args, env):
            calls["n"] += 1
            with open(auto.AUTO_STDOUT, "a", encoding="utf-8") as f:
                f.write(f"\nrun {args}\nRuntimeError: Not enough memory\n")
            return 0 if calls["n"] == 1 else 1
        with mock.patch.object(auto, "_disk_free_gb", return_value=9.0), \
             mock.patch.object(auto, "_run", side_effect=_fake):
            st = auto._final_judge(log, auto._lb_from_tag(TAG), self.best, {})
        self.assertEqual(st, "error")
        self.assertEqual(log["final_cache"][TAG]["stage"], "sim")
        self.assertIn("Not enough memory", log["final_cache"][TAG]["error_tail"])

    def test_preflight_defer_does_not_consume_holdout(self):
        log = {"round": 9, "experiments": []}
        with mock.patch.object(auto, "_disk_free_gb", return_value=0.5), \
             mock.patch.object(auto, "_run",
                               side_effect=AssertionError("不得启动终判子进程")):
            st = auto._final_judge(log, auto._lb_from_tag(TAG), self.best, {})
        self.assertEqual(st, "deferred")
        self.assertNotIn(TAG, log.get("holdout_consumed") or [])
        self.assertEqual(log["lineage"][-1]["kind"], "deferred_final")
        self.assertIn("磁盘余量", log["message"])

    def test_failed_cache_not_rerun(self):
        log = {"round": 10, "experiments": [],
               "final_cache": {TAG: dict(label=TAG, failed=True, stage="train")},
               "holdout_consumed": [TAG]}
        with mock.patch.object(auto, "_run",
                               side_effect=AssertionError("失败记录不得重算")):
            st = auto._final_judge(log, auto._lb_from_tag(TAG), self.best, {})
        self.assertEqual(st, "error")
        self.assertIsNone(log["final"])

    def test_log_tail_after_rotation(self):
        """日志被轮转(变小)时从头取, 仍能拿到 traceback"""
        with open(auto.AUTO_STDOUT, "w", encoding="utf-8") as f:
            f.write("line1\nTraceback: boom\n")
        self.assertIn("boom", auto._log_tail_from(10 ** 9))


class TestRuntimeRouting(unittest.TestCase):
    """P2.1: train/sim 失败归到 runtime 轴, 动作在白名单内且不阻断主循环"""

    def test_signal_runtime(self):
        self.assertEqual(auto._diag_signal(dict(runtime_error="train"), {}), "runtime")
        self.assertEqual(auto._diag_signal({}, dict(runtime_error="sim")), "runtime")

    def test_runtime_routes_whitelisted(self):
        for axis, action, hyp in auto._DIAG_ROUTES["runtime"]:
            self.assertIn(axis, auto.DIAG_AXES)
            self.assertTrue(action)
            self.assertTrue(hyp)
        # 不得落在 data 轴: 数据轴会阻断主循环, 运行时故障需继续产出新候选
        self.assertNotIn("data", [a for a, _, _ in auto._DIAG_ROUTES["runtime"]])

    def test_diagnose_returns_runtime_action(self):
        axis, action, hyp = auto._diagnose(dict(runtime_error="train",
                                                fail_reasons=["终判训练阶段工程失败"]),
                                           {}, [])
        self.assertEqual(axis, "execution")
        self.assertEqual(action, "reduce_load")
        self.assertIn("终判", hyp)


class TestOptunaArmDataPath(unittest.TestCase):
    """P1.2: trial 子进程必须用 ZT_ML_LBL 传窄标签, 走底座拼接;

    传 ZT_ML_DATA 会让 load_out() 整表直读窄标签(无特征列) → KeyError: 'pct'
    （2026-12-23 演练 50 trials 全失败的实际根因）。
    """

    def setUp(self):
        self._d = tempfile.mkdtemp()
        self._old = auto.OUT_DIR
        auto.OUT_DIR = self._d

    def tearDown(self):
        auto.OUT_DIR = self._old
        shutil.rmtree(self._d, ignore_errors=True)

    def _run_arm(self, lb, data, metrics=None):
        from research.zt_ml_tb import optuna_tune
        envs, log = [], {"experiments": []}

        def _fake_search(n, score_fn, logger=print):
            score_fn({"num_leaves": 31})
            return dict(trials=[], best_params=None, best_score=None)

        def _fake_run(args, env=None):
            envs.append(dict(env or {}))
            return 0            # train 成功 → 再走 sim

        with mock.patch.object(auto, "_optuna_ensure_data", return_value=data), \
             mock.patch.object(optuna_tune, "available", return_value=True), \
             mock.patch.object(optuna_tune, "search", _fake_search), \
             mock.patch.object(auto, "_run", _fake_run), \
             mock.patch.object(auto, "_read", return_value={}), \
             mock.patch.object(auto, "_metrics",
                               return_value=dict(metrics or {})), \
             mock.patch.object(auto, "_dsr_pbo_report"), \
             mock.patch.object(auto, "_save"):
            auto._optuna_arm(log, lb, 1)
        return envs, log["experiments"]

    def test_label_file_passed_as_lbl(self):
        lb = auto._lb_from_tag(TAG)
        lbl = auto._lbl_path(lb)
        envs, _ = self._run_arm(lb, lbl)
        for env in envs:
            self.assertEqual(env.get("ZT_ML_LBL"), lbl)
            self.assertNotIn("ZT_ML_DATA", env)

    def test_wide_file_still_passed_as_data(self):
        lb = auto._lb_from_tag(TAG)
        wide = auto._dataset_path(lb)
        envs, _ = self._run_arm(lb, wide)
        for env in envs:
            self.assertEqual(env.get("ZT_ML_DATA"), wide)
            self.assertNotIn("ZT_ML_LBL", env)

    def test_metrics_overlap_keys_do_not_raise_and_explicit_wins(self):
        """_metrics 自带 exit_mode/rotate/cost/fill_mode, 与显式行字段重名;

        旧实现 dict(**m, exit_mode=...) 抛 TypeError: got multiple values
        （2026-12-23 冒烟 trial 1 的实际失败点）。现改为 m 铺底 + update 覆盖。
        """
        lb = auto._lb_from_tag(TAG)
        rows = self._run_arm(
            lb, auto._lbl_path(lb),
            metrics=dict(exit_mode="sim-side", rotate=9, cost=0.002,
                         cost_source="sim", fill_mode="sim-side"))[1]
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["exit_mode"], auto.EXIT_MODE)
        self.assertEqual(rows[0]["rotate"], int(auto.ROTATE))
        self.assertEqual(rows[0]["fill_mode"], auto.FILL_MODE)


if __name__ == "__main__":
    unittest.main()
