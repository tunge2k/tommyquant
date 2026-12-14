"""issue #10 测试: walk-forward 主评估 + TARGET_POS 90/70 条件部署。

覆盖:
- _wf_ic_gate: 12 个年度 OOS 段 IC 方向一致（不得连续两年以上为负）
- _judge: wf_report 门槛触发与旧结果向后兼容
- EXEC_GRID: TARGET_POS 90/70 两档入枚举, 执行参数键唯一
- _val_done: phase=wf 主评估结果可续跑, 旧 val 结果兼容
"""
import json
import os
import sys
import tempfile
import time
import unittest
from unittest import mock

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)

import zt_ml_auto as auto  # noqa: E402


def _report(ics: list) -> dict:
    """构造 wf_report: 年份 2014 起, 每段 {ic, annual_return, max_drawdown}"""
    return {str(2014 + i): dict(ic=ic, annual_return=0.10, max_drawdown=-0.10)
            for i, ic in enumerate(ics)}


class TestWfIcGate(unittest.TestCase):
    def test_pass_all_positive(self):
        ok, worst, n = auto._wf_ic_gate(_report([0.05] * 12))
        self.assertTrue(ok)
        self.assertEqual((worst, n), (0, 12))

    def test_pass_isolated_negatives(self):
        # 个别年份为负允许: 负年份被正年份隔开
        ok, worst, n = auto._wf_ic_gate(
            _report([0.05, -0.01, 0.03, -0.02, 0.04] + [0.01] * 7))
        self.assertTrue(ok)
        self.assertEqual(worst, 1)

    def test_pass_two_consecutive_negatives(self):
        # 门槛语义: 不得「连续两年以上」为负 → 连续 2 年恰好在边界内, 放行
        ok, worst, _ = auto._wf_ic_gate(_report([0.05, -0.01, -0.02, 0.03] + [0.01] * 8))
        self.assertTrue(ok)
        self.assertEqual(worst, 2)

    def test_fail_three_consecutive_negatives(self):
        ok, worst, n = auto._wf_ic_gate(
            _report([0.05, -0.01, -0.02, -0.03] + [0.01] * 8))
        self.assertFalse(ok)
        self.assertEqual((worst, n), (3, 12))

    def test_fail_all_negative(self):
        ok, worst, _ = auto._wf_ic_gate(_report([-0.01] * 12))
        self.assertFalse(ok)
        self.assertEqual(worst, 12)

    def test_empty_report_passes(self):
        ok, worst, n = auto._wf_ic_gate({})
        self.assertTrue(ok)
        self.assertEqual((worst, n), (0, 0))


class TestExecGrid(unittest.TestCase):
    def test_pos_two_levels_in_grid(self):
        poss = {c["pos"] for c in auto.EXEC_GRID}
        self.assertEqual(poss, {0.90, 0.70})

    def test_exec_key_unique_and_includes_pos(self):
        keys = [auto._exec_key(c) for c in auto.EXEC_GRID]
        self.assertEqual(len(keys), len(set(keys)))
        for c, k in zip(auto.EXEC_GRID, keys):
            self.assertIn(f"{c['pos']:.2f}", k)

    def test_grid_counts(self):
        # gate(2) × topn(2) × minhold(2) × tp(默认 1 档) × pos(2) = 16
        self.assertEqual(len(auto.EXEC_GRID), 16)


class TestJudgeWfGate(unittest.TestCase):
    def _m(self, wf_report):
        return dict(excess_annual=0.05, ic_mean=0.02, max_drawdown=-0.20,
                    wf_report=wf_report)

    def test_gate_pass_with_mild_negatives(self):
        passed, reasons = auto._judge(self._m(_report(
            [0.05, -0.01, -0.02, 0.03] + [0.01] * 8)))
        self.assertTrue(passed, reasons)

    def test_gate_fail_with_3_consecutive_negatives(self):
        passed, reasons = auto._judge(self._m(_report(
            [0.05, -0.01, -0.02, -0.03] + [0.01] * 8)))
        self.assertFalse(passed)
        self.assertTrue(any("连续" in r for r in reasons), reasons)

    def test_backward_compat_without_wf_report(self):
        # 旧结果 / 终判(75/25 holdout)不带 wf_report → 不触发新门槛
        m = dict(excess_annual=0.05, ic_mean=0.02, max_drawdown=-0.20)
        passed, reasons = auto._judge(m)
        self.assertTrue(passed)
        self.assertFalse(any("连续" in r for r in reasons))


class TestValDoneWfPhase(unittest.TestCase):
    def _setup(self, tmp, phase, res_older: bool):
        d = os.path.join(tmp, "research")
        os.makedirs(d, exist_ok=True)
        data = os.path.join(d, "ds.parquet")
        with open(data, "w") as f:
            f.write("x")
        p = os.path.join(d, "ml_tb_result_t.json")
        with open(p, "w") as f:
            json.dump({"phase": phase} if phase == "wf" else
                      {"phase": phase, "split": {"a": 1}}, f)
        if res_older:
            old = time.time() - 60
            os.utime(p, (old, old))
        return d, data

    def test_wf_result_newer_passes(self):
        with tempfile.TemporaryDirectory() as tmp:
            d, data = self._setup(tmp, "wf", res_older=False)
            with mock.patch.object(auto, "OUT_DIR", d):
                self.assertTrue(auto._val_done("t", data))

    def test_wf_result_stale_fails(self):
        with tempfile.TemporaryDirectory() as tmp:
            d, data = self._setup(tmp, "wf", res_older=True)
            with mock.patch.object(auto, "OUT_DIR", d):
                self.assertFalse(auto._val_done("t", data))

    def test_legacy_val_result_still_accepted(self):
        with tempfile.TemporaryDirectory() as tmp:
            d, data = self._setup(tmp, "val", res_older=False)
            with mock.patch.object(auto, "OUT_DIR", d):
                self.assertTrue(auto._val_done("t", data))

    def test_holdout_phase_not_accepted_as_main_eval(self):
        # 留出段终判结果不能当主评估完成标记
        with tempfile.TemporaryDirectory() as tmp:
            d, data = self._setup(tmp, "holdout", res_older=False)
            with mock.patch.object(auto, "OUT_DIR", d):
                self.assertFalse(auto._val_done("t", data))


class TestLegacyConfigSkip(unittest.TestCase):
    """issue #10 滚动衔接: 旧 val 配置不再用新 pos 网格重刷, 直接跳过"""

    def _write_res(self, tmp, phase):
        d = os.path.join(tmp, "research")
        os.makedirs(d, exist_ok=True)
        p = os.path.join(d, "ml_tb_result_t.json")
        with open(p, "w") as f:
            json.dump({"phase": phase} if phase == "wf" else
                      {"phase": phase, "split": {"a": 1}}, f)
        return d

    def test_legacy_val_result_skips_regrid(self):
        with tempfile.TemporaryDirectory() as tmp:
            d = self._write_res(tmp, "val")
            with mock.patch.object(auto, "OUT_DIR", d):
                res0 = auto._read("t")
                self.assertTrue(res0 and res0.get("phase") not in ("wf",))

    def test_wf_result_not_skipped(self):
        with tempfile.TemporaryDirectory() as tmp:
            d = self._write_res(tmp, "wf")
            with mock.patch.object(auto, "OUT_DIR", d):
                res0 = auto._read("t")
                self.assertFalse(res0 and res0.get("phase") not in ("wf",))

    def test_missing_result_not_skipped(self):
        with tempfile.TemporaryDirectory() as tmp:
            d = os.path.join(tmp, "research")
            os.makedirs(d, exist_ok=True)
            with mock.patch.object(auto, "OUT_DIR", d):
                res0 = auto._read("t")
                self.assertFalse(res0)


if __name__ == "__main__":
    unittest.main()
