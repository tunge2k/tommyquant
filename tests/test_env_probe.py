# -*- coding: utf-8 -*-
"""issue #22 T1: research/env_probe 环境探测与并行度推导单测

覆盖: #21 §3 公式正确性（注入假探测值）、cgroup 解析、Windows/无 psutil 降级、
探测失败回退、ZT_ML_NJOBS/ZT_ML_THREADS/ZT_ML_AUTO_ENV=0 覆盖入口、
真实默认环境断言（不 mock, 防默认值盲区）。
"""
import os
import sys
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from research import env_probe
from research.env_probe import (_cores_logical, _load1, _parse_cpu_max,
                                _parse_mem_max, lgb_threads, plan, probe)

_OVERRIDES = ("ZT_ML_NJOBS", "ZT_ML_THREADS", "ZT_ML_AUTO_ENV")


def _fake_prof(cores=28, avail=67.0, total=96.6, load1=10.0, disk=5.3):
    """注入假探测快照（容器规格: 28核/96GB）"""
    return dict(cores_logical=cores, cores_physical=max(1, cores // 2),
                mem_avail_gb=avail, mem_total_gb=total, load1=load1,
                disk_free_gb=disk)


class _CleanEnv(unittest.TestCase):
    """每个用例前清空 ZT_ML_* 覆盖变量, 避免相互污染"""

    def setUp(self):
        self._saved = {k: os.environ.get(k) for k in _OVERRIDES}
        for k in _OVERRIDES:
            os.environ.pop(k, None)

    def tearDown(self):
        for k, v in self._saved.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v


class TestPlanFormula(_CleanEnv):
    def test_container_defaults(self):
        # 容器 28核/96GB: reserve=max(8, 9.66)=9.66 → P_mem=⌊57.34/4.5⌋=12,
        # P_cpu=14, load 10/28<0.75 → n=clamp(12,1,4)=4, threads=⌊28/4⌋=7
        self.assertEqual(plan(4.5, 4, _fake_prof()), (4, 7))

    def test_high_load_halving(self):
        # load1/cores = 22/28 = 0.79 > 0.75 → ×0.5: ⌊12×0.5⌋=6, threads=⌊28/6⌋=4
        self.assertEqual(plan(4.5, 8, _fake_prof(load1=22.0)), (6, 4))

    def test_low_memory_single_worker(self):
        # avail=10 ≤ reserve=9.66+ε → P_mem≤0 → 1; threads=⌊28/1⌋→8(封顶)
        self.assertEqual(plan(4.5, 4, _fake_prof(avail=10.0)), (1, 8))

    def test_negative_memory_clamps_to_one(self):
        self.assertEqual(plan(4.5, 4, _fake_prof(avail=2.0)), (1, 8))

    def test_small_machine(self):
        # 4核小机: P_cpu=2, reserve=max(8, 0.8)=8 → avail=6<8 → P_mem=1
        # → n=1, threads=clamp(4,2,8)=4
        self.assertEqual(plan(4.5, 4, _fake_prof(cores=4, avail=6.0,
                                                total=8.0)), (1, 4))

    def test_threads_capped_at_eight(self):
        # 富余大机 want_n=3 → threads=⌊28/3⌋=9 → 封顶 8
        self.assertEqual(plan(4.5, 3, _fake_prof(avail=100.0,
                                                total=100.0))[1], 8)

    def test_want_n_bounds_workers(self):
        n, _ = plan(4.5, 2, _fake_prof(avail=100.0, total=100.0))
        self.assertEqual(n, 2)
        n, _ = plan(4.5, 0, _fake_prof())          # want_n 非法也至少 1
        self.assertEqual(n, 1)

    def test_custom_mem_per_worker(self):
        # 单 worker 6GB: P_mem=⌊57.34/6⌋=9 → n=clamp(9,1,16)=9
        self.assertEqual(plan(6.0, 16, _fake_prof())[0], 9)


class TestOverrides(_CleanEnv):
    def test_njobs_pin(self):
        os.environ["ZT_ML_NJOBS"] = "2"
        self.assertEqual(plan(4.5, 8, _fake_prof())[0], 2)

    def test_threads_pin(self):
        os.environ["ZT_ML_THREADS"] = "3"
        self.assertEqual(plan(4.5, 4, _fake_prof())[1], 3)
        self.assertEqual(lgb_threads(), 3)

    def test_auto_env_off_legacy(self):
        # 关闭探测 → 旧行为 (1, 8), 与探测值无关
        os.environ["ZT_ML_AUTO_ENV"] = "0"
        self.assertEqual(plan(4.5, 4, _fake_prof()), (1, 8))
        self.assertEqual(lgb_threads(), 8)

    def test_pins_work_with_auto_off(self):
        os.environ["ZT_ML_AUTO_ENV"] = "0"
        os.environ["ZT_ML_THREADS"] = "4"
        self.assertEqual(plan(4.5, 4), (1, 4))

    def test_invalid_env_value_ignored(self):
        os.environ["ZT_ML_NJOBS"] = "abc"
        self.assertEqual(plan(4.5, 4, _fake_prof()), (4, 7))


class TestProbe(_CleanEnv):
    def test_probe_returns_all_keys(self):
        p = probe()
        for k in ("cores_logical", "cores_physical", "mem_avail_gb",
                  "mem_total_gb", "load1", "disk_free_gb"):
            self.assertIn(k, p)
            self.assertIsInstance(p[k], (int, float))
        self.assertGreaterEqual(p["cores_logical"], 1)
        self.assertGreaterEqual(p["mem_total_gb"], 0.0)

    def test_plan_never_raises_on_broken_prof(self):
        # 探测快照缺字段 → 回退 (1, 8), 不抛。注意必须传「非空但坏」的 dict:
        # {} 是 falsy, plan 会忽略注入值改走真实 probe(), 断言随机器状态漂移。
        self.assertEqual(plan(4.5, 4, dict(broken=True)), (1, 8))
        self.assertEqual(plan(4.5, 4, dict(cores_logical=0)), (1, 8))

    def test_plan_never_raises_when_probe_explodes(self):
        real = env_probe.probe
        try:
            env_probe.probe = lambda *a, **k: (_ for _ in ()).throw(
                RuntimeError("boom"))
            self.assertEqual(plan(4.5, 4), (1, 8))
        finally:
            env_probe.probe = real


class TestCgroupParse(unittest.TestCase):
    def test_cpu_max_quota(self):
        self.assertEqual(_parse_cpu_max("800000 100000"), 8)
        self.assertEqual(_parse_cpu_max("200000 100000"), 2)
        self.assertEqual(_parse_cpu_max("50000 100000"), 1)   # 不足 1 核取 1

    def test_cpu_max_unlimited_and_garbage(self):
        self.assertIsNone(_parse_cpu_max("max 100000"))
        self.assertIsNone(_parse_cpu_max(""))
        self.assertIsNone(_parse_cpu_max("abc def"))
        self.assertIsNone(_parse_cpu_max("0 100000"))

    def test_mem_max(self):
        self.assertAlmostEqual(_parse_mem_max("103079215104"), 96.0, places=1)
        self.assertIsNone(_parse_mem_max("max"))
        self.assertIsNone(_parse_mem_max(""))
        self.assertIsNone(_parse_mem_max("junk"))

    def test_cores_logical_uses_cgroup_first(self):
        real = env_probe._read_text
        try:
            env_probe._read_text = lambda p: (
                "800000 100000" if p == env_probe.CGROUP_CPU_MAX else "")
            self.assertEqual(_cores_logical(), 8)
        finally:
            env_probe._read_text = real


class TestWindowsDegrade(_CleanEnv):
    def test_load1_fallback_chain(self):
        # 模拟 Windows: 无 os.getloadavg → psutil 折算（本机装有 psutil）→ 数值
        saved_avg = getattr(os, "getloadavg", None)
        try:
            if saved_avg is not None:
                del os.getloadavg
            v = _load1(8)
            self.assertGreaterEqual(v, 0.0)
            # 再模拟 psutil 缺失 → 保守默认 0.5×cores
            saved_ps = sys.modules.get("psutil")
            sys.modules["psutil"] = None
            try:
                self.assertEqual(_load1(8), env_probe.DEF_LOAD_PER_CORE * 8)
            finally:
                if saved_ps is not None:
                    sys.modules["psutil"] = saved_ps
                else:
                    sys.modules.pop("psutil", None)
        finally:
            if saved_avg is not None:
                os.getloadavg = saved_avg

    def test_plan_survives_default_probe(self):
        # 真实环境（无 ZT_* 覆盖）: plan 不抛且值域合法
        n, t = plan(4.5, 4)
        self.assertGreaterEqual(n, 1)
        self.assertTrue(2 <= t <= 8)


class TestRealDefaultNoMock(_CleanEnv):
    """项目教训: 必须有一条不 mock 的真实默认配置断言（防默认值盲区）"""

    def test_default_lgb_threads_is_legacy_eight(self):
        # 本机 8 核 ≥ MAX_THREADS → 与改造前硬编码 8 完全一致
        self.assertGreaterEqual(os.cpu_count() or 0, env_probe.MAX_THREADS)
        self.assertEqual(lgb_threads(), 8)

    def test_default_plan_does_not_raise(self):
        self.assertEqual(len(plan()), 2)


if __name__ == "__main__":
    unittest.main()
