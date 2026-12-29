# -*- coding: utf-8 -*-
"""issue #44(纠偏版): 判定源=结果文件顶层口径+sim_gated —— 单调性 / 口径拒入 /
停滞检测 / 基线回放 / 一次性基线纠错迁移（issuecomment-8174157742）"""
import sys
import os
import json
import tempfile
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import ml_achievement as ach  # noqa: E402


def _res(tag, ar, ex, dd, tv, trades, sim_kw=None, **kw):
    """结果 JSON fixture: 顶层口径 + sim_gated 指标（L0 合格默认值）。
    kw 覆盖顶层口径字段; sim_kw 覆盖 sim_gated 指标字段。"""
    sim = dict(annual_return=ar, excess_annual=ex, max_drawdown=dd,
               turnover_annual=tv, trades=trades,
               equity_file=f"ml_tb_equity_{tag}_gated.csv")
    sim.update(sim_kw or {})
    res = dict(cost=0.00216, fill_mode="barrier", label_logic_ver=4,
               mode="walk_forward", phase="wf",
               saved_at="2026-12-22 06:10:38", sim_gated=sim)
    res.update(kw)
    return res


def _best_res(**kw):
    """纠偏基线: w30_u21_d11_triple_v3 95.99% / +53.15% / −25.14% / 18.40 / 903 笔"""
    return _res("w30_u21_d11_triple_v3", 0.9599, 0.5315, -0.2514, 18.40, 903, **kw)


def _write_res(d, tag, res):
    with open(os.path.join(d, f"ml_tb_result_{tag}.json"), "w",
              encoding="utf-8") as f:
        json.dump(res, f)


class TestL0RejectReason(unittest.TestCase):
    """验收(纠偏)#2: 结果文件顶层 label_logic_ver/mode/phase 缺失即拒入"""

    def setUp(self):
        self.r = _best_res()

    def test_qualified_passes(self):
        self.assertIsNone(ach.l0_reject_reason(ach.normalize_result(
            "ml_tb_result_w30_u21_d11_triple_v3.json", self.r)))

    def test_label_ver_none_rejected(self):
        self.assertEqual(ach.l0_reject_reason(
            ach.normalize_result("x.json", _best_res(label_logic_ver=None))),
            ach.REASON_LABEL_VER)
        self.assertEqual(ach.l0_reject_reason(
            ach.normalize_result("x.json", _best_res(label_logic_ver=3))),
            ach.REASON_LABEL_VER)

    def test_mode_phase_rejected(self):
        self.assertEqual(ach.l0_reject_reason(ach.normalize_result(
            "x.json", _best_res(mode="holdout_75_25"))), ach.REASON_ARCHIVED)
        self.assertEqual(ach.l0_reject_reason(ach.normalize_result(
            "x.json", _best_res(phase="final"))), ach.REASON_MODE_PHASE)
        self.assertEqual(ach.l0_reject_reason(ach.normalize_result(
            "x.json", _best_res(mode=None))), ach.REASON_MODE_PHASE)

    def test_foreign_cost_rejected(self):
        self.assertEqual(ach.l0_reject_reason(ach.normalize_result(
            "x.json", _best_res(cost=0.002))), ach.REASON_COST)

    def test_sim_gated_cost_rounding_ignored(self):
        """sim_gated.cost=0.0022 是顶层 0.00216 的四舍五入展示值, 不是异口径"""
        r = _best_res()
        r["sim_gated"]["cost"] = 0.0022
        self.assertIsNone(ach.l0_reject_reason(
            ach.normalize_result("x.json", r)))

    def test_gate_reject_rejected(self):
        r = _best_res(reject_reason="换手 46.58 > T=25 (G2 换手上限)")
        self.assertEqual(ach.l0_reject_reason(
            ach.normalize_result("x.json", r)), ach.REASON_GATE)

    def test_turnover_rejected(self):
        self.assertEqual(ach.l0_reject_reason(ach.normalize_result(
            "x.json", _best_res(sim_kw=dict(turnover_annual=25.1)))),
            ach.REASON_TURNOVER)

    def test_drawdown_rejected(self):
        """验收(纠偏)#3: w20_u20_d10_triple_v1 dd=-0.5527 被拒"""
        r = _res("w20_u20_d10_triple_v1", 0.9758, 0.5483, -0.5527, 20.37, 3784)
        self.assertEqual(ach.l0_reject_reason(
            ach.normalize_result("ml_tb_result_w20_u20_d10_triple_v1.json", r)),
            ach.REASON_DD)

    def test_nonpositive_excess_rejected(self):
        self.assertEqual(ach.l0_reject_reason(ach.normalize_result(
            "x.json", _best_res(sim_kw=dict(excess_annual=0.0)))),
            ach.REASON_EXCESS)

    def test_refuted_cont_rejected(self):
        self.assertEqual(ach.l0_reject_reason(ach.normalize_result(
            "x.json", _best_res(label="cont"))), ach.REASON_REFUTED)
        self.assertEqual(ach.l0_reject_reason(ach.normalize_result(
            "x.json", _best_res(refuted=True))), ach.REASON_REFUTED)


class TestNormalizeResult(unittest.TestCase):
    """验收(纠偏)#2: replay/ensure_state/update 消费 sim_gated, 不读 experiments 行"""

    def test_incomplete_returns_none(self):
        self.assertIsNone(ach.normalize_result("x.json", {}))
        self.assertIsNone(ach.normalize_result(
            "x.json", dict(sim_gated=dict())))            # 无 trades 未完工

    def test_metrics_from_sim_gated(self):
        n = ach.normalize_result("ml_tb_result_w30_u21_d11_triple_v3.json",
                                 _best_res())
        self.assertEqual(n["label"], "w30_u21_d11_triple_v3")
        self.assertEqual(n["annual_return"], 0.9599)
        self.assertEqual(n["max_drawdown"], -0.2514)
        self.assertEqual(n["equity_file"],
                         "ml_tb_equity_w30_u21_d11_triple_v3_gated.csv")


class TestMonotonicHighWater(unittest.TestCase):
    """验收(纠偏)#1: 严格优于才刷新; history 只追加; schema=2 不重放不重置"""

    def setUp(self):
        self.d = tempfile.mkdtemp(prefix="i44_")

    def _read(self):
        with open(os.path.join(self.d, ach.STATE_NAME), encoding="utf-8") as f:
            return json.load(f)

    def test_lower_row_not_refresh(self):
        ach.update(self.d, "ml_tb_result_w30_u21_d11_triple_v3.json",
                   _best_res())
        ach.update(self.d, "ml_tb_result_w20_u19_d9_triple_v3.json",
                   _res("w20_u19_d9_triple_v3", 0.766, 0.3384, -0.2778,
                        20.30, 1801))
        s = self._read()
        self.assertEqual(s["current"]["annual_return"], 0.9599)
        self.assertEqual(len(s["history"]), 0)
        self.assertEqual(s["stale"]["count"], 1)

    def test_equal_row_not_refresh(self):
        ach.update(self.d, "ml_tb_result_w30_u21_d11_triple_v3.json",
                   _best_res(saved_at="t1"))
        ach.update(self.d, "ml_tb_result_w30_u21_d11_triple_v1.json",
                   _best_res(saved_at="t2"))
        s = self._read()
        self.assertEqual(s["current"]["saved_at"], "t1")
        self.assertEqual(s["stale"]["reject_dist"].get(ach.REASON_NOT_BETTER), 1)

    def test_better_row_refresh_and_history_append(self):
        ach.update(self.d, "ml_tb_result_w30_u21_d11_triple_v3.json",
                   _best_res())
        ach.update(self.d, "ml_tb_result_w30_u22_d12_triple_v3.json",
                   _res("w30_u22_d12_triple_v3", 0.98, 0.60, -0.24, 18.0, 900))
        s = self._read()
        self.assertEqual(s["current"]["label"], "w30_u22_d12_triple_v3")
        self.assertEqual(len(s["history"]), 1)
        h = s["history"][0]
        self.assertEqual(h["kind"], "refresh")
        self.assertEqual(h["prev"]["excess_annual"], 0.5315)
        self.assertEqual(h["jump"]["excess_annual"], 0.0685)
        self.assertEqual(s["stale"]["count"], 0)

    def test_state_survives_reload_no_reset(self):
        ach.update(self.d, "ml_tb_result_w30_u21_d11_triple_v3.json",
                   _best_res())
        before = self._read()
        self.assertEqual(ach.load_state(self.d)["current"],
                         before["current"])
        # schema=2 已有文件不重放（即使目录内容变化）
        _write_res(self.d, "zz_new", _res("zz_new", 0.99, 0.70, -0.20, 10, 100))
        s2 = ach.ensure_state(self.d)
        self.assertEqual(s2["current"]["label"], "w30_u21_d11_triple_v3")


class TestBaselineReplay(unittest.TestCase):
    """验收(纠偏)#1: 回放结果文件 → current=w30_u21_d11_triple_v3(95.99%/+53.15%/
    −25.14%/18.40/903 笔), 记扫描文件数与合格数"""

    def setUp(self):
        self.d = tempfile.mkdtemp(prefix="i44r_")
        _write_res(self.d, "w30_u21_d11_triple_v3", _best_res())
        _write_res(self.d, "w30_u21_d11_triple_v1",
                   _res("w30_u21_d11_triple_v1", 0.9579, 0.5295, -0.2524,
                        18.31, 1500))
        _write_res(self.d, "w20_u21_d11_triple_v2",
                   _res("w20_u21_d11_triple_v2", 0.9236, 0.4919, -0.2684,
                        24.12, 1595))
        _write_res(self.d, "w20_u19_d9_triple_v3",
                   _res("w20_u19_d9_triple_v3", 0.766, 0.3384, -0.2778,
                        20.30, 1801))
        # 拒入代表: 97.58% 高年化但回撤 -0.5527（纠偏评论实测例）
        _write_res(self.d, "w20_u20_d10_triple_v1",
                   _res("w20_u20_d10_triple_v1", 0.9758, 0.5483, -0.5527,
                        20.37, 3784))
        # 未完工: 无 sim_gated
        _write_res(self.d, "w10_incomplete", dict(cost=0.00216, mode="walk_forward"))
        # 旧 cont 证伪基线
        _write_res(self.d, "w10_u10_d6_cont_v1",
                   dict(cost=None, fill_mode="close", label="cont",
                        label_logic_ver=4, mode="walk_forward", phase="wf",
                        sim_gated=dict(annual_return=-0.24, excess_annual=-0.96,
                                       max_drawdown=-0.63, turnover_annual=54.7,
                                       trades=457)))

    def test_replay_matches_correction_numbers(self):
        s = ach.replay(self.d, now="2026-12-29 12:00:00")
        self.assertEqual(s["baseline"]["scanned_files"], 7)
        self.assertEqual(s["baseline"]["qualified_files"], 4)
        cur = s["current"]
        self.assertEqual(cur["label"], "w30_u21_d11_triple_v3")
        self.assertAlmostEqual(cur["annual_return"], 0.9599, places=10)
        self.assertAlmostEqual(cur["excess_annual"], 0.5315, places=10)
        self.assertAlmostEqual(cur["max_drawdown"], -0.2514, places=10)
        self.assertAlmostEqual(cur["turnover_annual"], 18.40, places=10)
        self.assertEqual(cur["trades"], 903)
        self.assertEqual(cur["equity_file"],
                         "ml_tb_equity_w30_u21_d11_triple_v3_gated.csv")
        self.assertEqual(cur["file"], "ml_tb_result_w30_u21_d11_triple_v3.json")
        dist = s["baseline"]["reject_dist"]
        self.assertEqual(dist.get(ach.REASON_DD), 1)
        self.assertEqual(dist.get(ach.REASON_INCOMPLETE), 1)
        self.assertEqual(dist.get(ach.REASON_REFUTED), 1)   # cont 先于 cost 拦截


class TestMigration(unittest.TestCase):
    """验收(纠偏)#1: schema=1 旧错基线 → 一次性纠错迁移: current 76.60%→95.99%,
    supersedes 留痕, history 追加 kind=baseline_correction, stale 重置 0"""

    def setUp(self):
        self.d = tempfile.mkdtemp(prefix="i44m_")
        _write_res(self.d, "w30_u21_d11_triple_v3", _best_res())
        _write_res(self.d, "w20_u19_d9_triple_v3",
                   _res("w20_u19_d9_triple_v3", 0.766, 0.3384, -0.2778,
                        20.30, 1801))
        # 旧 schema=1 状态（experiments 判定源的错基线 + stale=272）
        old = dict(schema=1, stale_n=200,
                   baseline=dict(replayed_at="2026-12-28 16:04:58",
                                 scanned_rows=3679, qualified_rows=14,
                                 best=dict(label="w20_u19_d9_triple_v3",
                                           annual_return=0.766,
                                           excess_annual=0.3384)),
                   current=dict(label="w20_u19_d9_triple_v3",
                                file="ml_tb_result_w20_u19_d9_triple_v3.json",
                                annual_return=0.766, excess_annual=0.3384,
                                max_drawdown=-0.2778, turnover_annual=20.30,
                                trades=1801),
                   history=[],
                   stale=dict(count=272, since_round=3461, reject_dist={}))
        with open(os.path.join(self.d, ach.STATE_NAME), "w",
                  encoding="utf-8") as f:
            json.dump(old, f)

    def test_migration_corrects_baseline(self):
        s = ach.ensure_state(self.d, now="2026-12-29 12:00:00")
        self.assertEqual(s["schema"], ach.SCHEMA)
        cur = s["current"]
        self.assertEqual(cur["label"], "w30_u21_d11_triple_v3")
        self.assertAlmostEqual(cur["annual_return"], 0.9599, places=10)
        self.assertAlmostEqual(cur["excess_annual"], 0.5315, places=10)
        self.assertEqual(cur["trades"], 903)
        sup = s["baseline"]["supersedes"]
        self.assertEqual(sup["current"]["annual_return"], 0.766)
        self.assertEqual(sup["scanned_rows"], 3679)
        self.assertEqual(sup["qualified_rows"], 14)
        self.assertEqual(sup["stale_count_before"], 272)
        self.assertIn("漏检", sup["reason"])
        # history: 只追加一条 baseline_correction, 不覆盖
        kinds = [h["kind"] for h in s["history"]]
        self.assertEqual(kinds, ["baseline_correction"])
        h = s["history"][0]
        self.assertEqual(h["prev"]["annual_return"], 0.766)
        self.assertAlmostEqual(h["new"]["annual_return"], 0.9599, places=10)
        self.assertAlmostEqual(h["jump"]["annual_return"], 0.1939, places=10)
        # stale 重置 0 并留痕
        self.assertEqual(s["stale"]["count"], 0)
        self.assertIn("重置 0", s["baseline"]["stale_reset_reason"])

    def test_migration_not_repeated(self):
        ach.ensure_state(self.d, now="2026-12-29 12:00:00")
        s2 = ach.ensure_state(self.d, now="2026-12-29 13:00:00")
        self.assertEqual(len(s2["history"]), 1)   # 不重复迁移


class TestStaleDetection(unittest.TestCase):
    """验收(纠偏)#3: 97.58% 因 dd 被拒且 stale+1; 门槛常量未放宽"""

    def setUp(self):
        self.d = tempfile.mkdtemp(prefix="i44s_")

    def _read(self):
        with open(os.path.join(self.d, ach.STATE_NAME), encoding="utf-8") as f:
            return json.load(f)

    def test_threshold_declared(self):
        self.assertIn(ach.STALE_N, ach.STALE_N_CANDIDATES)
        self.assertEqual(ach.STALE_N_CANDIDATES, (50, 100, 200))
        self.assertEqual(ach.STALE_N, 200)
        self.assertEqual(ach.L0_COST, 0.00216)
        self.assertEqual(ach.L0_TURNOVER_MAX, 25)
        self.assertEqual(ach.L0_DD_FLOOR, -0.28)
        self.assertEqual(ach.L0_LABEL_VER, 4)

    def test_rejected_dd_counts_stale(self):
        ach.update(self.d, "ml_tb_result_w30_u21_d11_triple_v3.json",
                   _best_res())
        ach.update(self.d, "ml_tb_result_w20_u20_d10_triple_v1.json",
                   _res("w20_u20_d10_triple_v1", 0.9758, 0.5483, -0.5527,
                        20.37, 3784))
        s = self._read()
        self.assertEqual(s["stale"]["count"], 1)
        self.assertEqual(s["stale"]["reject_dist"].get(ach.REASON_DD), 1)
        self.assertEqual(s["current"]["label"], "w30_u21_d11_triple_v3")

    def test_incomplete_ignored(self):
        ach.update(self.d, "ml_tb_result_w30_u21_d11_triple_v3.json",
                   _best_res())
        ach.update(self.d, "ml_tb_result_b.json", dict(cost=0.00216))
        s = self._read()
        self.assertEqual(s["stale"]["count"], 0)

    def test_stale_triggers_at_n(self):
        ach.update(self.d, "ml_tb_result_w30_u21_d11_triple_v3.json",
                   _best_res())
        for i in range(ach.STALE_N):
            ach.update(self.d, f"ml_tb_result_c{i}.json",
                       _res(f"c{i}", 0.5, 0.1, -0.2, 10, 100))
        s = self._read()
        self.assertEqual(s["stale"]["count"], ach.STALE_N)
        self.assertEqual(s["current"]["label"], "w30_u21_d11_triple_v3")


class TestHumanReason(unittest.TestCase):
    """验收(纠偏)#4: 最近一次实验小字带具体数字拒因"""

    def test_dd_reason_text(self):
        n = ach.normalize_result("ml_tb_result_w20_u20_d10_triple_v1.json",
                                 _res("w20_u20_d10_triple_v1", 0.9758, 0.5483,
                                      -0.5527, 20.37, 3784))
        self.assertEqual(ach.human_reason(n), "回撤 -55.27% < -28%, L0 拒入")

    def test_qualified_none(self):
        n = ach.normalize_result("x.json", _best_res())
        self.assertIsNone(ach.human_reason(n))


class TestHookIntegration(unittest.TestCase):
    """挂钩: 判定源=结果文件名, try 包裹不影响主循环"""

    def test_hook_present(self):
        import zt_ml_auto as auto
        import inspect
        src = inspect.getsource(auto._record_result)
        self.assertIn("ml_achievement", src)
        self.assertIn("row.get(\"file\")", src)
        self.assertIn("except Exception", src)


class TestEquityArtifactDerivation(unittest.TestCase):
    """净值图文件名: 优先状态记录 equity_file, 兜底按结果文件名派生"""

    def test_prefer_record_equity_file(self):
        cur = dict(equity_file="ml_tb_equity_w30_u21_d11_triple_v3_gated.csv",
                   label="w30_u21_d11_triple_v3")
        aeq = cur.get("equity_file")
        self.assertEqual(aeq, "ml_tb_equity_w30_u21_d11_triple_v3_gated.csv")

    def test_fallback_derivation(self):
        import ml_monitor
        aeq = ml_monitor._artifact_name("ml_tb_result_w20_u19_d9_triple_v3.json",
                                        "ml_tb_equity", "_gated", ".csv")
        self.assertEqual(aeq, "ml_tb_equity_w20_u19_d9_triple_v3_gated.csv")

    def test_bare_label_fails_recognition(self):
        # 反例: 直接传裸 tag 会丢 tag（记录此行为防回归理解）
        import ml_monitor
        self.assertEqual(
            ml_monitor._artifact_name("w20_u19_d9_triple_v3",
                                      "ml_tb_equity", "_gated", ".csv"),
            "ml_tb_equity_gated.csv")


if __name__ == "__main__":
    unittest.main()
