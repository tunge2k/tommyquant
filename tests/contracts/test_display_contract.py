# -*- coding: utf-8 -*-
"""常驻契约 ② · 展示语义（issue #32 / #28）

门禁目标：主 KPI 与净值曲线冻结到冠军/终判结果，不随新实验 mtime 或最高
年化漂移；已证伪结果不进主展示；历史实验产物保留而非物理删除；页面明示
「阶段性研究成果 · sim_gated · 终判前 · 非实盘」。
"""
import os
import sys
import unittest


def _project_root() -> str:
    candidates = [os.environ.get("CONTRACT_PROJECT_ROOT"), os.getcwd(), "/app"]
    d = os.path.dirname(os.path.abspath(__file__))
    for _ in range(6):
        candidates.append(d)
        parent = os.path.dirname(d)
        if parent == d:
            break
        d = parent
    for c in candidates:
        if c and os.path.isfile(os.path.join(c, "ml_monitor.py")):
            return os.path.abspath(c)
    raise RuntimeError("cannot locate project root containing ml_monitor.py")


ROOT = _project_root()
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)


def _cands():
    """按 mtime 新→旧；新实验年化更高但冠军必须保持主展示。"""
    return [
        ("ml_tb_result_new_high_annual.json",
         {"mode": "walk_forward", "sim_gated": {"annual": 0.80, "excess_annual": 0.60}}),
        ("ml_tb_result_champion.json",
         {"mode": "walk_forward", "sim_gated": {"annual": 0.17, "excess_annual": -0.06}}),
        ("ml_tb_result_old.json",
         {"mode": "walk_forward", "sim_gated": {"annual": 0.12}}),
    ]


class TestHeroFreezeContract(unittest.TestCase):
    def setUp(self):
        import ml_monitor
        self.mm = ml_monitor

    def test_hero_binds_champion_not_mtime(self):
        champ = {"file": "ml_tb_result_champion.json"}
        name, res, reason = self.mm._pick_hero_result(_cands(), champ)
        self.assertEqual(name, "ml_tb_result_champion.json")
        self.assertEqual(reason, "champion")
        self.assertAlmostEqual(res["sim_gated"]["annual"], 0.17)

    def test_new_experiment_does_not_shift_hero(self):
        """插一个新实验到 mtime 头部，主展示不得变；新实验只进折叠区。"""
        champ = {"file": "ml_tb_result_champion.json"}
        before = self.mm._pick_hero_result(_cands(), champ)[0]
        cands = [("ml_tb_result_even_newer.json",
                  {"mode": "walk_forward", "sim_gated": {"annual": 1.20}})] + _cands()
        after, _, reason = self.mm._pick_hero_result(cands, champ)
        self.assertEqual(after, before)
        self.assertEqual(reason, "champion")
        # 历史产物仍可通过最新实验选择器访问，不因冻结主展示而删除
        self.assertEqual(self.mm._pick_main_result(cands), "ml_tb_result_even_newer.json")

    def test_no_annual_return_sorting(self):
        """冠军年化低于其它实验时仍必须选冠军（禁止按最高年化挑）。"""
        champ = {"file": "ml_tb_result_champion.json"}
        name, _, _ = self.mm._pick_hero_result(_cands(), champ)
        self.assertNotEqual(name, "ml_tb_result_new_high_annual.json")

    def test_refuted_never_becomes_hero(self):
        """已证伪 cont 即使被冠军指向，也必须过滤并回退告警。"""
        cands = [
            ("ml_tb_result_w20_u9_d6_cont_v1.json",
             {"mode": "walk_forward", "refuted": True, "sim_gated": {"annual": 0.33}}),
            ("ml_tb_result_champion.json",
             {"mode": "walk_forward", "sim_gated": {"annual": 0.17}}),
        ]
        name, _, reason = self.mm._pick_hero_result(
            cands, {"file": "ml_tb_result_w20_u9_d6_cont_v1.json"})
        self.assertEqual(name, "ml_tb_result_champion.json")
        self.assertEqual(reason, "unverified_fallback")

    def test_missing_champion_falls_back_with_warning_reason(self):
        name, _, reason = self.mm._pick_hero_result(_cands(), {})
        self.assertEqual(name, "ml_tb_result_new_high_annual.json")
        self.assertEqual(reason, "unverified_fallback")

    def test_empty_candidates_safe(self):
        name, res, reason = self.mm._pick_hero_result([], {})
        self.assertEqual(name, "")
        self.assertEqual(res, {})
        self.assertEqual(reason, "unverified_fallback")


class TestDisplaySemanticsContract(unittest.TestCase):
    """展示口径标识不可被静默移除；口径徽标必须同源同字段。"""

    def test_stage_banner_and_folded_latest_experiment(self):
        src = open(os.path.join(ROOT, "ml_monitor.py"), encoding="utf-8").read()
        for token in ("阶段性研究成果", "sim_gated", "终判", "非实盘",
                      # issue #44: 折叠区更名「最新成果」高水位; 原「最新实验」
                      # 降级为「最近一次实验」一行小字, 仍须保留排障可见性
                      "最新成果（研究态高水位 · 非可交付冠军）",
                      "最近一次实验", "unverified_fallback"):
            self.assertIn(token, src, f"展示语义标识缺失: {token}")

    def test_caliber_badge_single_source(self):
        import ml_monitor
        res = {"mode": "walk_forward", "phase": "holdout", "label": "triple",
               "featset": "v2", "cost": 0.00216, "label_logic_ver": 4,
               "fill_mode": "barrier"}
        sim = {"excess_annual": -0.0656, "benchmark_annual": 0.2364}
        badge = ml_monitor._caliber_badge(res, "f.json", sim)
        self.assertEqual(badge["file"], "f.json")
        self.assertEqual(badge["label"], "triple")
        self.assertEqual(badge["fill_mode"], "barrier")
        self.assertEqual(badge["label_logic_ver"], 4)
        self.assertAlmostEqual(badge["benchmark_annual"], 0.2364)


if __name__ == "__main__":
    unittest.main()
