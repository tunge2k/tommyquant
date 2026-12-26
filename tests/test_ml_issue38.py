# -*- coding: utf-8 -*-
"""issue #38 契约测试: 失败驱动诊断路由器 + 谱系记账 + 试验预算闸门。

覆盖验收标准:
1. 终判失败自动写 lineage, axis 单值白名单、action 属该轴离散集;
2. 同一失败信号连续出现给出不同 (axis, action); 同动作连续 3 次进 blacklist;
3. 每轮新增试验 ≤50, 实验行数与 DSR 分母同步;
4. 数据契约红灯 → data 轴并阻断调参;
5. val 冠军不合格时 holdout_consumed 不增加; 真终判失败只增 1;
6. 不动终判门槛/冠军（本文件用 mock 隔离, 不读写真实产物）。
"""
import os
import unittest
from unittest import mock

import zt_ml_auto as auto

LB = dict(window=5, up=0.10, dn=0.06, label="triple", featset="v3")
ROW = dict(label="w5_u10_d6_triple_v3", featset="v3", alpha_score=0.8,
           ic_mean=-0.02, max_drawdown=-0.5, excess_annual=0.01,
           gate=0.90, topn=3, minhold=5, buffer=2, tp=0.0, pos=0.75)


def _sim_steps(n):
    return [dict(kind="train")] + [dict(kind="sim", cfg={}) for _ in range(n)]


class TestDiagnoseRouter(unittest.TestCase):
    def test_axis_action_whitelist(self):
        """归因表: IC→特征·标签, 回撤/超额→执行, 红灯→数据, DSR→统计"""
        cases = [
            (dict(fail_reasons=["留出段 Rank IC 均值 -0.01 非正"]), "feature_label"),
            (dict(fail_reasons=["年度 OOS IC 连续 3 年为负 (12 段)"]), "feature_label"),
            (dict(fail_reasons=["回撤 -0.5 劣于下限 -28%"]), "execution"),
            (dict(fail_reasons=["扣费后年化超额 +1.00% 未达 3%"],
                  ic_mean=0.03), "execution"),
            (dict(fail_reasons=[], data_contract="red"), "data"),
            (dict(fail_reasons=[], dsr_top1=0.2, dsr_target=0.95), "stats"),
        ]
        for fin, want in cases:
            axis, action, hyp = auto._diagnose(fin, ROW, [])
            self.assertEqual(axis, want, fin)
            self.assertIsInstance(axis, str)
            self.assertIn(axis, auto.DIAG_AXES)
            self.assertIn(action, auto.DIAG_ACTIONS[axis])
            self.assertTrue(hyp)

    def test_pure_and_deterministic(self):
        """纯函数: 同输入同输出, 不修改入参"""
        fin = dict(fail_reasons=["回撤 -0.5 劣于下限 -28%"])
        hist = [dict(signal="drawdown", axis="execution", action="tighten_drawdown")]
        snap_f, snap_h = dict(fin), [dict(h) for h in hist]
        a = auto._diagnose(fin, ROW, hist)
        b = auto._diagnose(fin, ROW, hist)
        self.assertEqual(a, b)
        self.assertEqual(fin, snap_f)
        self.assertEqual(hist, snap_h)

    def test_same_reason_rotates_action(self):
        """连续两步失败原因相同 → 换下一个 (axis, action)"""
        fin = dict(fail_reasons=["回撤 -0.5 劣于下限 -28%"])
        axis1, act1, _ = auto._diagnose(fin, ROW, [])
        hist = [dict(signal="drawdown", axis=axis1, action=act1)]
        axis2, act2, _ = auto._diagnose(fin, ROW, hist)
        self.assertNotEqual((axis1, act1), (axis2, act2))
        self.assertIn(act2, auto.DIAG_ACTIONS[axis2])

    def test_blacklist_after_three_consecutive(self):
        """同一动作连续失败 3 次 → 写入 blacklist, 之后不再选"""
        log = dict(lineage=[], experiments=[], dsr_pbo={})
        fin = dict(fail_reasons=["回撤 -0.5 劣于下限 -28%"])
        axis, action, hyp = auto._diagnose(fin, ROW, log["lineage"])
        for _ in range(3):
            auto._append_lineage(log, fin, ROW, axis, action, hyp)
            auto._update_blacklist(log, axis, action)
        bl = {(b["axis"], b["action"]) for b in log["blacklist"]}
        self.assertIn((axis, action), bl)
        self.assertTrue(log["lineage"][-1]["blacklisted"])
        axis2, action2, _ = auto._diagnose(fin, ROW, log["lineage"])
        self.assertNotEqual((axis, action), (axis2, action2))
        self.assertNotIn((axis2, action2), bl)

    def test_data_red_blocks_candidates(self):
        """数据契约红灯 → data 轴, 候选列表被清空（阻断调参）"""
        fin = dict(fail_reasons=[], data_contract="red")
        axis, action, _ = auto._diagnose(fin, ROW, [])
        self.assertEqual(axis, "data")
        planned = [dict(tag=f"c{i}", lb=dict(featset="v3"),
                        steps=_sim_steps(1)) for i in range(4)]
        self.assertEqual(
            auto._prioritize(planned, dict(diagnose=dict(axis=axis, action=action)), 1),
            [])


class TestLineage(unittest.TestCase):
    def test_fields_and_chain(self):
        """P1: 谱系字段齐全, round/parent_round 串成链, DSR 口径同源"""
        log = dict(experiments=[{"round": i + 1} for i in range(5)],
                   dsr_pbo=dict(n_trials=7, top1_dsr=0.0033), lineage=[])
        fin = dict(fail_reasons=["回撤 -0.5 劣于下限 -28%"], ic_mean=-0.02,
                   max_drawdown=-0.5, excess_annual=0.01)
        e1 = auto._append_lineage(log, fin, ROW, "execution",
                                  "tighten_drawdown", "h")
        for k in ("round", "parent_round", "axis", "action", "hypothesis",
                  "config_diff", "val_metrics", "fail_reasons", "dsr_n",
                  "dsr_top1", "timestamp"):
            self.assertIn(k, e1)
        self.assertEqual(e1["round"], 5)
        self.assertIsNone(e1["parent_round"])
        self.assertEqual(e1["dsr_n"], 7)
        self.assertEqual(e1["dsr_top1"], 0.0033)
        self.assertEqual(e1["config_diff"]["before"]["topn"], 3)
        e2 = auto._append_lineage(log, fin, ROW, "execution", "tune_minhold", "h2")
        self.assertEqual(e2["parent_round"], e1["round"])
        self.assertEqual(len(log["lineage"]), 2)

    def test_blacklist_idempotent(self):
        """同一 (axis, action) 只拉黑一次"""
        log = dict(lineage=[dict(axis="execution", action="tighten_drawdown")]
                   * 3, experiments=[], dsr_pbo={}, blacklist=[])
        self.assertTrue(auto._update_blacklist(log, "execution", "tighten_drawdown"))
        self.assertTrue(auto._update_blacklist(log, "execution", "tighten_drawdown"))
        self.assertEqual(len(log["blacklist"]), 1)


class TestBudgetGate(unittest.TestCase):
    def test_round_budget_env(self):
        self.assertEqual(auto._round_budget(), 50)
        with mock.patch.dict(os.environ, {"ZT_ML_ROUND_TRIAL_BUDGET": "8"}):
            self.assertEqual(auto._round_budget(), 8)
        with mock.patch.dict(os.environ, {"ZT_ML_ROUND_TRIAL_BUDGET": "bad"}):
            self.assertEqual(auto._round_budget(), 50)

    def test_trim_never_exceeds_budget(self):
        """P2: 批次按新增试验行数截断, 每轮 ≤left"""
        def cfg(name, n):
            return dict(tag=name, lb=LB, steps=_sim_steps(n))
        batch = [cfg("a", 16), cfg("b", 16), cfg("c", 16)]

        def rows(out):
            return sum(1 for x in out for s in x["steps"] if s["kind"] == "sim")

        out = auto._trim_budget(batch, 50)
        self.assertLessEqual(rows(out), 50)
        self.assertEqual([x["tag"] for x in out], ["a", "b", "c"])
        out2 = auto._trim_budget(batch, 20)
        self.assertLessEqual(rows(out2), 20)
        self.assertEqual(out2[0]["tag"], "a")
        self.assertEqual(len(out2), 2)
        self.assertEqual(rows(out2), 20)
        # 单配置第一项也超预算时只保留前 left 条 sim, train 步骤不丢
        out3 = auto._trim_budget([cfg("big", 16)], 6)
        self.assertEqual(rows(out3), 6)
        self.assertTrue(any(s["kind"] == "train" for s in out3[0]["steps"]))

    def test_dsr_denominator_syncs(self):
        """每个 trial 计入 DSR 分母: n_trials == len(experiments)"""
        log = dict(experiments=[dict(round=i + 1, label=f"x{i}", wf_report={})
                                for i in range(4)])
        tmp = os.path.join(os.environ.get("TEMP", "."), "_i38_dsr.json")
        with mock.patch.object(auto, "DSR_PBO_PATH", tmp):
            auto._dsr_pbo_report(log)
        self.assertEqual(log["dsr_pbo"]["n_trials"], len(log["experiments"]))
        if os.path.exists(tmp):
            os.remove(tmp)

    def test_prioritize_orders_router_candidates_first(self):
        """路由器候选优先, 补充候选准随机且做一层 SH 粗筛"""
        planned = [dict(tag=f"c{i}", lb=dict(featset="v3" if i < 2 else "v1"),
                        steps=_sim_steps(1)) for i in range(8)]
        log = dict(diagnose=dict(axis="feature_label",
                                 action="prune_low_importance"))
        out = auto._prioritize(planned, log, 1)
        self.assertEqual([x["tag"] for x in out[:2]], ["c0", "c1"])
        self.assertLessEqual(len(out), 2 + 3)
        # 无诊断 → 原顺序不变
        self.assertEqual(auto._prioritize(planned, {}, 1), planned)


class TestDeferFinal(unittest.TestCase):
    def test_defer_when_bad_dd_and_not_improved(self):
        log = dict(final_candidate=dict(alpha_score=0.85))
        best = dict(label="t", max_drawdown=-0.87, alpha_score=0.84)
        self.assertTrue(auto._defer_final(log, best))
        self.assertEqual(log["defer_streak"], 1)
        self.assertTrue(log["deferred_final"]["reason"])
        # 连续第 3 次触发告警（不改变判据）
        self.assertTrue(auto._defer_final(log, best))
        with mock.patch("builtins.print") as pr:
            self.assertTrue(auto._defer_final(log, best))
        self.assertEqual(log["defer_streak"], 3)
        self.assertTrue(any("连续 3 轮延后" in str(c.args[0])
                            for c in pr.call_args_list))

    def test_admit_when_improved_or_dd_ok(self):
        log = dict(final_candidate=dict(alpha_score=0.84))
        self.assertEqual(auto._defer_final(
            log, dict(max_drawdown=-0.87, alpha_score=0.90)), "")
        self.assertEqual(log["defer_streak"], 0)
        log2 = dict(final_candidate=dict(alpha_score=0.99))
        self.assertEqual(auto._defer_final(
            log2, dict(max_drawdown=-0.20, alpha_score=0.10)), "")
        # 首次无上一轮候选 → 放行（避免死锁）
        self.assertEqual(auto._defer_final(
            dict(), dict(max_drawdown=-0.87, alpha_score=0.1)), "")

    def test_final_judge_defer_keeps_holdout(self):
        """验收5: 不合格 val 冠军 → holdout_consumed 不增加, 只记谱系"""
        tag = auto._tag(LB)
        log = dict(experiments=[dict(round=i + 1, label=f"seed{i}") for i in range(3)],
                   dsr_pbo=dict(n_trials=3, top1_dsr=0.0033),
                   holdout_consumed=[], final_cache={}, lineage=[],
                   final_candidate=dict(alpha_score=0.90), status="running")
        best = dict(ROW, label=tag, alpha_score=0.80, max_drawdown=-0.87)
        with mock.patch.object(auto, "_save") as save:
            auto._final_judge(log, LB, best, None)
        self.assertEqual(log["holdout_consumed"], [])
        self.assertEqual(len(log["lineage"]), 1)
        e = log["lineage"][0]
        self.assertEqual(e["kind"], "deferred_final")
        self.assertTrue(e["deferred_final"])
        self.assertIn(e["axis"], auto.DIAG_AXES)
        self.assertIn(e["action"], auto.DIAG_ACTIONS[e["axis"]])
        self.assertEqual(log["status"], "running")
        self.assertIn("延后", log["message"])
        self.assertTrue(save.called)

    def test_final_judge_fail_appends_lineage_once(self):
        """验收1+5: 真终判失败只消耗 1 次留出段, 并自动写谱系与下一轴"""
        tag = auto._tag(LB)
        log = dict(experiments=[dict(round=i + 1, label=f"seed{i}") for i in range(3)],
                   dsr_pbo=dict(n_trials=3, top1_dsr=0.0033),
                   holdout_consumed=[], final_cache={}, lineage=[],
                   status="running")
        best = dict(ROW, label=tag, max_drawdown=None, alpha_score=0.80,
                    cost=0.00216, excess_annual=0.05,
                    turnover_annual=20.0)  # issue #41: 过门禁才走终判失败路径
        fin = dict(daily_mean_ret=None, excess_annual=0.01, ic_mean=-0.02,
                   max_drawdown=None)
        with mock.patch.object(auto, "_save"), \
                mock.patch.object(auto, "_save_champion"), \
                mock.patch.object(auto, "_run", return_value=0), \
                mock.patch.object(auto, "_read", return_value={}), \
                mock.patch.object(auto, "_metrics", return_value=fin):
            auto._final_judge(log, LB, best, None)
        self.assertEqual(log["holdout_consumed"], [tag])
        self.assertEqual(len(log["lineage"]), 1)
        e = log["lineage"][0]
        self.assertEqual(e["kind"], "final_fail")
        self.assertTrue(e["fail_reasons"])
        self.assertIn(e["axis"], auto.DIAG_AXES)
        self.assertIn(e["action"], auto.DIAG_ACTIONS[e["axis"]])
        self.assertEqual(log["status"], "running")
        self.assertNotIn("production_ready", log)


if __name__ == "__main__":
    unittest.main()
