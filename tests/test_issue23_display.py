# -*- coding: utf-8 -*-
"""issue #23 展示层修复单测: 主KPI同源选择 / 口径徽标 / best 回填守卫 /
产物按 tag 派生 / _metrics 口径字段 / 日志轮转。只测纯函数, 不跑 streamlit。"""
import os
import tempfile
import unittest

import ml_monitor


class TestArtifactDerive(unittest.TestCase):
    """P0-4: 产物文件名按当前结果 tag 派生, 禁止跨实验回退"""

    def test_tag_of(self):
        self.assertEqual(
            ml_monitor._tag_of("ml_tb_result_w10_u20_d10_triple_v2.json"),
            "_w10_u20_d10_triple_v2")
        self.assertEqual(ml_monitor._tag_of("ml_tb_result.json"), "")
        self.assertEqual(ml_monitor._tag_of("other.json"), "")

    def test_cv_roll_equity_same_tag(self):
        rn = "ml_tb_result_w5_u10_d6_cont_v2.json"
        self.assertEqual(
            ml_monitor._artifact_name(rn, "ml_cv_result"),
            "ml_cv_result_w5_u10_d6_cont_v2.json")
        self.assertEqual(
            ml_monitor._artifact_name(rn, "ml_tb_roll"),
            "ml_tb_roll_w5_u10_d6_cont_v2.json")
        self.assertEqual(
            ml_monitor._artifact_name(rn, "ml_tb_equity", "_gated", ".csv"),
            "ml_tb_equity_w5_u10_d6_cont_v2_gated.csv")

    def test_untagged_result_keeps_base_name(self):
        self.assertEqual(
            ml_monitor._artifact_name("ml_tb_result.json", "ml_cv_result"),
            "ml_cv_result.json")


class TestMainResultPick(unittest.TestCase):
    """P0-1: 主 KPI 优先最新 walk_forward, 75/25 归档不冒充现状"""

    def test_prefers_walk_forward_over_newer_holdout(self):
        cands = [
            ("ml_tb_result_old.json", {"mode": "holdout_75_25",
                                       "sim": {"trades": 10}}),
            ("ml_tb_result_new.json", {"mode": "walk_forward",
                                       "sim": {"trades": 5}}),
        ]
        # cands 按 mtime 新→旧: 即便 holdout 排前面也应选 wf? 不——列表序即新旧序,
        # wf 在第二位仍应胜出(口径优先于时间)
        self.assertEqual(ml_monitor._pick_main_result(cands),
                         "ml_tb_result_new.json")

    def test_fallback_to_latest_with_sim(self):
        cands = [
            ("a.json", {"mode": "holdout_75_25"}),
            ("b.json", {"mode": "holdout_75_25", "sim": {"trades": 1}}),
        ]
        self.assertEqual(ml_monitor._pick_main_result(cands), "b.json")

    def test_empty(self):
        self.assertEqual(ml_monitor._pick_main_result([]), "")

    def test_archived_flag(self):
        self.assertTrue(ml_monitor._is_archived({"mode": "holdout_75_25"}))
        self.assertFalse(ml_monitor._is_archived({"mode": "walk_forward"}))


class TestCaliberBadge(unittest.TestCase):
    """P0-1: 徽标字段全部同源结果 JSON; 旧文件缺字段回退 config 现值"""

    def test_all_from_res(self):
        res = {"mode": "walk_forward", "phase": "wf", "cost": 0.00216,
               "cost_source": "系统真实费率(app_settings)",
               "label_logic_ver": 4, "fill_mode": "barrier"}
        b = ml_monitor._caliber_badge(res, "ml_tb_result_x.json", {})
        self.assertEqual(b["mode"], "walk_forward")
        self.assertEqual(b["phase"], "wf")
        self.assertEqual(b["cost"], 0.00216)
        self.assertEqual(b["fill_mode"], "barrier")
        self.assertEqual(b["label_logic_ver"], 4)
        self.assertEqual(b["file"], "ml_tb_result_x.json")

    def test_missing_falls_back_to_config(self):
        from research.zt_ml_tb import config as cfg
        b = ml_monitor._caliber_badge({}, "ml_tb_result.json", {})
        self.assertEqual(b["label_logic_ver"], cfg.LABEL_LOGIC_VER)
        self.assertEqual(b["fill_mode"], cfg.FILL_MODE)


class TestBestBackfill(unittest.TestCase):
    """P0-3: 缺字段先回填, 回填后仍不一致才隐藏且给出具体差异值"""

    def test_backfill_from_result_json(self):
        bm = {"label": "t", "cost": None, "cost_source": None, "fill_mode": None}
        rj = {"cost": 0.00216, "cost_source": "系统真实费率(app_settings)",
              "sim": {"fill_mode": "barrier"}}
        out = ml_monitor._backfill_best(bm, rj)
        self.assertEqual(out["cost"], 0.00216)
        self.assertEqual(out["fill_mode"], "barrier")
        self.assertIsNone(bm["cost"])     # 不改入参

    def test_backfill_keeps_existing(self):
        bm = {"cost": 0.002}
        out = ml_monitor._backfill_best(bm, {"cost": 0.00216})
        self.assertEqual(out["cost"], 0.002)

    def test_diff_empty_after_backfill(self):
        res = {"cost": 0.00216, "cost_source": "sys"}
        sim = {"fill_mode": "barrier"}
        bm = {"cost": 0.00216, "cost_source": "sys", "fill_mode": "barrier"}
        self.assertEqual(ml_monitor._caliber_diff(bm, res, sim), [])

    def test_diff_shows_concrete_values(self):
        res = {"cost": 0.00216}
        sim = {"fill_mode": "barrier"}
        bm = {"cost": 0.002, "fill_mode": "close"}
        diffs = ml_monitor._caliber_diff(bm, res, sim)
        self.assertEqual(len(diffs), 2)
        self.assertIn("0.002", diffs[0])
        self.assertIn("0.00216", diffs[0])
        self.assertIn("close", diffs[1])

    def test_none_both_sides_not_compared(self):
        self.assertEqual(ml_monitor._caliber_diff({}, {}, {}), [])


class TestAutoMetricsCaliber(unittest.TestCase):
    """P0-3: zt_ml_auto._metrics 补写 cost/cost_source/fill_mode"""

    def test_metrics_contains_caliber(self):
        import zt_ml_auto
        res = {"cost": 0.00216, "cost_source": "系统真实费率(app_settings)",
               "sim": {"fill_mode": "barrier", "daily_mean_ret": 0.001,
                       "trades": 3},
               "years": {}, "overall": {}}
        m = zt_ml_auto._metrics(res)
        self.assertEqual(m["cost"], 0.00216)
        self.assertEqual(m["cost_source"], "系统真实费率(app_settings)")
        self.assertEqual(m["fill_mode"], "barrier")


class TestRealDefaults(unittest.TestCase):
    """真实默认配置断言(不 mock): 费率/成交口径与 issue #23 实测基线一致"""

    def test_fill_mode_barrier(self):
        from research.zt_ml_tb import config as cfg
        self.assertEqual(cfg.FILL_MODE, "barrier")
        self.assertEqual(cfg.LABEL_LOGIC_VER, 4)

    def test_fee_formula_and_engine_default(self):
        from research.zt_ml_tb import config as cfg
        # 真实(非 mock)断言: COST 恒等于买卖均值公式(无论读 DB 还是兜底)
        f = cfg._system_fees()
        buy = f["commission"] + f["transfer"] + f["slip"]
        sell = f["commission"] + f["stamp"] + f["transfer"] + f["slip"]
        self.assertAlmostEqual(cfg._real_single_side_cost(), (buy + sell) / 2,
                               places=12)
        if not os.environ.get("ZT_ML_COST", "").strip():
            self.assertEqual(cfg.COST_SOURCE, "系统真实费率(app_settings)")
        # issue #23 P2.1: 裸 CostModel() 兜底默认已对齐 app_settings 真实万9
        from backtest_engine import CostModel
        self.assertAlmostEqual(CostModel().commission_of("sh600000", 100000.0),
                               90.0)


class TestHeroPick(unittest.TestCase):
    """issue #32: 主展示冻结冠军/终判结果 —— 不随新实验 mtime 漂移,
    不按最高年化挑选, 已证伪结果不参与。"""

    def _cands(self):
        return [
            ("ml_tb_result_new.json", {"mode": "walk_forward",
                                       "sim_gated": {"trades": 3, "annual_return": 9.9}}),
            ("ml_tb_result_champ.json", {"mode": "walk_forward",
                                         "sim_gated": {"trades": 8, "annual_return": 0.2}}),
        ]

    def test_champion_bound(self):
        name, res, reason = ml_monitor._pick_hero_result(
            self._cands(), {"file": "ml_tb_result_champ.json"})
        self.assertEqual(name, "ml_tb_result_champ.json")
        self.assertEqual(reason, "champion")
        self.assertTrue(res)

    def test_not_picking_highest_annual(self):
        # new 实验年化 9.9 更高, 但 hero 仍绑定冠军(选择偏差防护)
        name, _, _ = ml_monitor._pick_hero_result(
            self._cands(), {"file": "ml_tb_result_champ.json"})
        self.assertNotEqual(name, "ml_tb_result_new.json")

    def test_no_champion_falls_back_latest(self):
        name, _, reason = ml_monitor._pick_hero_result(self._cands(), {})
        self.assertEqual(name, "ml_tb_result_new.json")
        self.assertEqual(reason, "unverified_fallback")

    def test_champion_file_missing_falls_back(self):
        name, _, reason = ml_monitor._pick_hero_result(
            self._cands(), {"file": "ml_tb_result_gone.json"})
        self.assertEqual(name, "ml_tb_result_new.json")
        self.assertEqual(reason, "unverified_fallback")

    def test_refuted_champion_not_used(self):
        cands = [("ml_tb_result_cont.json", {"mode": "walk_forward", "refuted": True,
                                             "sim": {"trades": 1}}),
                 ("ml_tb_result_ok.json", {"mode": "walk_forward", "sim": {"trades": 1}})]
        name, _, reason = ml_monitor._pick_hero_result(
            cands, {"file": "ml_tb_result_cont.json"})
        self.assertEqual(name, "ml_tb_result_ok.json")
        self.assertEqual(reason, "unverified_fallback")

    def test_empty_cands(self):
        name, res, reason = ml_monitor._pick_hero_result([], {})
        self.assertEqual(name, "")
        self.assertEqual(res, {})
        self.assertEqual(reason, "unverified_fallback")


class TestProdExportMeta(unittest.TestCase):
    """issue #32: 生产 meta 带终判审计字段, 手工路径默认 manual_override"""

    def test_default_manual_override(self):
        import prod_export
        m = prod_export._build_meta(["a", "b"], "cont", "v1",
                                    {"label": "w20_cont_v2"}, "ds.parquet", 10, 100)
        self.assertEqual(m["promote_source"], "manual_override")
        self.assertIsNone(m["final_judge"])
        self.assertEqual(m["champion_file"], "ml_tb_result_w20_cont_v2.json")
        self.assertEqual(m["pipeline_version"], prod_export.PIPELINE_VERSION)
        self.assertTrue(m["exported_at"])

    def test_auto_final_judge_carried(self):
        import prod_export
        fj = {"passed": True, "fail_reasons": [],
              "judge_at": "2026-12-21 10:00:00",
              "holdout_file": "ml_tb_result_w20_cont_v2.json",
              "annual_equiv": 0.2, "excess_annual": 0.1, "max_drawdown": -0.2}
        m = prod_export._build_meta(["a"], "cont", "v1", {"label": "w20_cont_v2"},
                                    "ds.parquet", 10, 100,
                                    promote_source="auto_final_judge",
                                    final_judge=fj)
        self.assertEqual(m["promote_source"], "auto_final_judge")
        self.assertTrue(m["final_judge"]["passed"])

    def test_untagged_champion_file(self):
        import prod_export
        self.assertEqual(prod_export._champion_file_of({}), "ml_tb_result.json")


class TestRotateLog(unittest.TestCase):
    """P2.3: ml_auto.log 按大小轮转保留 N 份"""

    def test_rotate_keeps_n(self):
        import zt_ml_auto
        with tempfile.TemporaryDirectory() as d:
            p = os.path.join(d, "ml_auto.log")
            for i in range(3):
                with open(f"{p}.{i+1}", "w") as f:
                    f.write("old")
            with open(p, "w") as f:
                f.write("x" * 200)
            self.assertEqual(zt_ml_auto._rotate_log(p, max_bytes=100, keep=3), 1)
            self.assertFalse(os.path.exists(p))          # 已改名
            self.assertEqual(os.path.getsize(f"{p}.1"), 200)
            with open(f"{p}.3", encoding="utf-8") as fh:   # 链后移
                self.assertEqual(fh.read(), "old")
            self.assertFalse(os.path.exists(f"{p}.4"))   # 超出的最旧删除

    def test_below_threshold_noop(self):
        import zt_ml_auto
        with tempfile.TemporaryDirectory() as d:
            p = os.path.join(d, "ml_auto.log")
            with open(p, "w") as f:
                f.write("small")
            self.assertEqual(zt_ml_auto._rotate_log(p, max_bytes=100, keep=3), 0)
            self.assertTrue(os.path.exists(p))


if __name__ == "__main__":
    unittest.main()
