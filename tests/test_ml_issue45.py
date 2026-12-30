# -*- coding: utf-8 -*-
"""issue #45 Step 1: _pbo_cscv 向量化数值等价 —— 新旧实现四元组逐字段相等 + 边界"""
import sys
import os
import random
import unittest

import numpy as np

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import zt_ml_auto as auto  # noqa: E402


def _pbo_cscv_ref(year_matrix):
    """旧实现（Python 列表推导版）留作等价基准——issue #45 验收 1 专用，
    与改造前 zt_ml_auto._pbo_cscv 逐行一致。"""
    labels = sorted(year_matrix)
    if len(labels) < 2:
        return None
    years = sorted(set.intersection(*(set(year_matrix[l]) for l in labels)))
    if len(years) < 4:
        return None
    M = np.array([[year_matrix[l][y] for y in years] for l in labels],
                 dtype="float64")
    if not np.isfinite(M).all():
        return None
    S = min(12, len(years) - len(years) % 2)
    if S < 4:
        return None
    blocks = np.array_split(np.arange(len(years)), S)
    from itertools import combinations
    K = len(labels)
    n_over = n_tot = 0
    for combo in combinations(range(S), S // 2):
        is_idx = np.concatenate([blocks[i] for i in combo])
        oos_idx = np.concatenate([blocks[i] for i in range(S) if i not in combo])
        is_sh = [r.mean() / r.std(ddof=1) if r.std(ddof=1) > 0 else -1e9
                 for r in M[:, is_idx]]
        i_best = int(np.argmax(is_sh))
        oos_sh = np.array([r.mean() / r.std(ddof=1) if r.std(ddof=1) > 0 else -1e9
                           for r in M[:, oos_idx]])
        order = np.argsort(oos_sh)[::-1]
        rank_of = np.empty(K, dtype=int)
        rank_of[order] = np.arange(1, K + 1)
        rel = 1.0 - rank_of[i_best] / K
        n_tot += 1
        if rel < 0.5:
            n_over += 1
    return (n_over / n_tot if n_tot else None), n_tot, K, len(years)


def _rand_matrix(seed, n_cfg=40, years=range(2010, 2022)):
    rng = random.Random(seed)
    return {f"cfg{c}": {y: rng.uniform(-0.5, 1.5) for y in years}
            for c in range(n_cfg)}


class TestPboEquivalence(unittest.TestCase):
    def test_random_matrices_equal(self):
        for seed in (1, 7, 42, 123, 999):
            m = _rand_matrix(seed, n_cfg=30 + seed % 11)
            self.assertEqual(auto._pbo_cscv(m), _pbo_cscv_ref(m),
                             f"seed={seed} 四元组不一致")

    def test_partial_year_overlap(self):
        # 年份覆盖不完全一致: 只保留交集年份, 新旧行为一致
        m = _rand_matrix(5, n_cfg=25)
        k0 = next(iter(m))
        m[k0] = {y: v for y, v in list(m[k0].items())[:8]}
        self.assertEqual(auto._pbo_cscv(m), _pbo_cscv_ref(m))

    def test_odd_years_capped_S(self):
        m = _rand_matrix(9, n_cfg=20, years=range(2010, 2021))  # 11 年 → S=10
        self.assertEqual(auto._pbo_cscv(m), _pbo_cscv_ref(m))

    def test_12_plus_years(self):
        m = _rand_matrix(11, n_cfg=20, years=range(2005, 2022))  # 17 年 → S=12
        self.assertEqual(auto._pbo_cscv(m), _pbo_cscv_ref(m))


class TestPboBoundaries(unittest.TestCase):
    """验收 1: std=0 / len(labels)<2 / len(years)<4 三个边界"""

    def test_std_zero_rows(self):
        m = _rand_matrix(3, n_cfg=12)
        k0, k1 = list(m)[:2]
        m[k0] = {y: 0.1 for y in m[k0]}          # 常数行 std=0 → -1e9
        m[k1] = {y: -0.3 for y in m[k1]}         # 常数负行同样 std=0
        r_new, r_ref = auto._pbo_cscv(m), _pbo_cscv_ref(m)
        self.assertEqual(r_new, r_ref)
        self.assertIsNotNone(r_new)

    def test_all_rows_constant(self):
        # 全部 std=0: 每 combo 的 is_sh/oos_sh 全 -1e9, argmax=0, 新旧一致
        m = {f"c{i}": {y: 0.2 for y in range(2010, 2022)} for i in range(6)}
        self.assertEqual(auto._pbo_cscv(m), _pbo_cscv_ref(m))

    def test_fewer_than_2_labels(self):
        m = {"only": {y: 0.1 for y in range(2010, 2022)}}
        self.assertIsNone(auto._pbo_cscv(m))
        self.assertIsNone(_pbo_cscv_ref(m))

    def test_fewer_than_4_years(self):
        m = _rand_matrix(4, n_cfg=10, years=range(2010, 2013))
        self.assertIsNone(auto._pbo_cscv(m))
        self.assertIsNone(_pbo_cscv_ref(m))

    def test_non_finite_rejected(self):
        m = _rand_matrix(6, n_cfg=10)
        k0 = next(iter(m))
        m[k0][2015] = float("nan")
        self.assertIsNone(auto._pbo_cscv(m))
        self.assertIsNone(_pbo_cscv_ref(m))


class TestMonitorHonestTiming(unittest.TestCase):
    """验收 4 的代码侧保障: 300s 兜底已移除, *_done 不再画进度条"""

    def test_no_300s_fallback(self):
        import inspect
        import ml_monitor
        src = inspect.getsource(ml_monitor)
        self.assertNotIn('_STAGE_SECONDS.get(stage, 300.0)', src)
        self.assertIn("耗时统计中", src)
        self.assertIn("记账/下一阶段排队", src)
        # 补齐实际阶段（含 *_done 与 roll）
        for st_key in ("sim_done", "roll_done", "cv_done", "wf_done",
                       "build_done", "holdout_done", "roll"):
            self.assertIn(f'"{st_key}"', src)


if __name__ == "__main__":
    unittest.main()
