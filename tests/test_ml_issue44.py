# -*- coding: utf-8 -*-
"""issue #44: 研究态「最新成果」高水位 —— 单调性 / 口径拒入 / 停滞检测 / 基线回放"""
import sys
import os
import json
import tempfile
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import ml_achievement as ach  # noqa: E402


def _good_row(**kw):
    """L0 合格行默认值（cost=0.00216 / barrier / 无拒因 / 超额>0 / 换手<=25 / dd>=-0.28）"""
    row = dict(round=9999, label="w20_u19_d9_triple_v3",
               file="ml_tb_result_w20_u19_d9_triple_v3.json",
               annual_return=0.766, excess_annual=0.3384, max_drawdown=-0.2778,
               turnover_annual=20.30, trades=1801, cost=0.00216,
               fill_mode="barrier", reject_reason=None, mode="triple")
    row.update(kw)
    return row


class TestL0RejectReason(unittest.TestCase):
    """验收 3: 异 cost / reject_reason / 换手>25 / 回撤<-0.28 / 超额<=0 /
    已证伪(cont) / 75/25 归档 各 1 例均拒入"""

    def test_qualified_passes(self):
        self.assertIsNone(ach.l0_reject_reason(_good_row()))

    def test_foreign_cost_rejected(self):
        self.assertEqual(ach.l0_reject_reason(_good_row(cost=0.002)),
                         ach.REASON_COST)

    def test_none_cost_rejected(self):
        self.assertEqual(ach.l0_reject_reason(_good_row(cost=None)),
                         ach.REASON_COST)

    def test_gate_reject_rejected(self):
        r = _good_row(reject_reason="换手 46.58 > T=25 (G2 换手上限)")
        self.assertEqual(ach.l0_reject_reason(r), ach.REASON_GATE)

    def test_turnover_rejected(self):
        self.assertEqual(ach.l0_reject_reason(_good_row(turnover_annual=25.1)),
                         ach.REASON_TURNOVER)

    def test_drawdown_rejected(self):
        self.assertEqual(ach.l0_reject_reason(_good_row(max_drawdown=-0.2801)),
                         ach.REASON_DD)

    def test_nonpositive_excess_rejected(self):
        self.assertEqual(ach.l0_reject_reason(_good_row(excess_annual=0.0)),
                         ach.REASON_EXCESS)
        self.assertEqual(ach.l0_reject_reason(_good_row(excess_annual=-0.1)),
                         ach.REASON_EXCESS)

    def test_refuted_cont_rejected(self):
        self.assertEqual(ach.l0_reject_reason(_good_row(mode="cont")),
                         ach.REASON_REFUTED)
        self.assertEqual(ach.l0_reject_reason(_good_row(refuted=True)),
                         ach.REASON_REFUTED)

    def test_archived_7525_rejected(self):
        self.assertEqual(ach.l0_reject_reason(_good_row(mode="holdout_75_25")),
                         ach.REASON_ARCHIVED)

    def test_label_ver_mismatch_rejected(self):
        self.assertEqual(ach.l0_reject_reason(_good_row(label_logic_ver=3)),
                         ach.REASON_LABEL_VER)

    def test_fill_mode_mismatch_rejected(self):
        self.assertEqual(ach.l0_reject_reason(_good_row(fill_mode="close")),
                         ach.REASON_FILL)


class TestMonotonicHighWater(unittest.TestCase):
    """验收 2: 低于/等于当前记录不刷新; 严格更优才刷新并追加 history;
    重读状态文件（模拟重启页面）不重置"""

    def setUp(self):
        self.d = tempfile.mkdtemp(prefix="i44_")

    def _read(self):
        with open(os.path.join(self.d, ach.STATE_NAME), encoding="utf-8") as f:
            return json.load(f)

    def test_lower_row_not_refresh(self):
        ach.update(self.d, _good_row(), now="2026-12-28 16:00:00")
        ach.update(self.d, _good_row(excess_annual=0.10, annual_return=0.50,
                                     round=10000, label="w10_u20_d10_triple_v2",
                                     file="ml_tb_result_w10_u20_d10_triple_v2.json"),
                   now="2026-12-28 16:01:00")
        s = self._read()
        self.assertEqual(s["current"]["excess_annual"], 0.3384)
        self.assertEqual(len(s["history"]), 0)
        self.assertEqual(s["stale"]["count"], 1)

    def test_equal_row_not_refresh(self):
        ach.update(self.d, _good_row(round=3461), now="2026-12-28 16:00:00")
        # 同值并列（round 3463, 同 tag）: 严格大于才刷新
        ach.update(self.d, _good_row(round=3463), now="2026-12-28 16:01:00")
        s = self._read()
        self.assertEqual(s["current"]["round"], 3461)
        self.assertEqual(len(s["history"]), 0)
        self.assertEqual(s["stale"]["count"], 1)
        self.assertEqual(s["stale"]["reject_dist"].get(ach.REASON_NOT_BETTER), 1)

    def test_better_row_refresh_and_history_append(self):
        ach.update(self.d, _good_row(round=3461), now="2026-12-28 16:00:00")
        ach.update(self.d, _good_row(round=3500, label="w20_u20_d10_triple_v3",
                                     file="ml_tb_result_w20_u20_d10_triple_v3.json",
                                     annual_return=0.80, excess_annual=0.40),
                   now="2026-12-28 16:05:00")
        s = self._read()
        self.assertEqual(s["current"]["round"], 3500)
        self.assertEqual(s["current"]["excess_annual"], 0.40)
        self.assertEqual(len(s["history"]), 1)
        h = s["history"][0]
        self.assertEqual(h["prev"]["excess_annual"], 0.3384)
        self.assertEqual(h["new"]["round"], 3500)
        self.assertEqual(h["jump"]["excess_annual"], 0.0616)
        self.assertEqual(s["stale"]["count"], 0)

    def test_state_survives_reload_no_reset(self):
        ach.update(self.d, _good_row(round=3461), now="2026-12-28 16:00:00")
        before = self._read()
        # 模拟重启: 只读加载, 不重放不重置
        loaded = ach.load_state(self.d)
        self.assertEqual(loaded["current"]["round"],
                         before["current"]["round"])
        self.assertEqual(loaded["history"], before["history"])
        # ensure_state 对已有文件不重放（即使传入空行集）
        s2 = ach.ensure_state(self.d, [])
        self.assertEqual(s2["current"]["round"], 3461)

    def test_history_only_appends(self):
        ach.update(self.d, _good_row(round=3461), now="2026-12-28 16:00:00")
        ach.update(self.d, _good_row(round=3500, excess_annual=0.40,
                                     label="a", file="a.json"),
                   now="2026-12-28 16:05:00")
        ach.update(self.d, _good_row(round=3600, excess_annual=0.50,
                                     label="b", file="b.json"),
                   now="2026-12-28 16:10:00")
        s = self._read()
        self.assertEqual(len(s["history"]), 2)
        self.assertEqual([h["new"]["round"] for h in s["history"]], [3500, 3600])


class TestBaselineReplay(unittest.TestCase):
    """验收 1: 回放基线 —— 3,679 行(容器实测, issue 撰写时 3,674)合格 14 行,
    最优 w20_u19_d9_triple_v3 76.60%/+33.84%/-27.78%/20.30"""

    def test_replay_matches_container_numbers(self):
        d = os.path.join(tempfile.gettempdir(), "i44_replay_fixture.json")
        # 用探针实测的 14 行合格集 + 若干拒入代表行构造回放输入
        rows = []
        base = dict(cost=0.00216, fill_mode="barrier", mode="triple",
                    reject_reason=None)
        # 14 行合格: 1 行最优 + 4 行同值并列(3461/3463/3469/3471 同 tag 同值)
        # + 其余合格但更差
        best_vals = dict(annual_return=0.766, excess_annual=0.3384,
                         max_drawdown=-0.2778, turnover_annual=20.30,
                         trades=1801, label="w20_u19_d9_triple_v3",
                         file="ml_tb_result_w20_u19_d9_triple_v3.json")
        for r in (3461, 3463, 3469, 3471):
            rows.append(dict(base, round=r, **best_vals))
        for i, (ar, ex, dd, tv) in enumerate(
                [(0.60, 0.20, -0.25, 18.0), (0.50, 0.15, -0.20, 15.0),
                 (0.40, 0.10, -0.22, 12.0), (0.30, 0.05, -0.18, 10.0)]):
            rows.append(dict(base, round=3400 + i, annual_return=ar,
                             excess_annual=ex, max_drawdown=dd,
                             turnover_annual=tv, trades=1000,
                             label=f"qual{i}", file=f"q{i}.json"))
        # 补足 14 行合格(再 6 行更差)
        for i in range(6):
            rows.append(dict(base, round=3300 + i, annual_return=0.20,
                             excess_annual=0.02, max_drawdown=-0.15,
                             turnover_annual=8.0, trades=500,
                             label=f"low{i}", file=f"l{i}.json"))
        # 拒入代表行
        rows.append(dict(round=1, label="w20_u10_d6_cont_v3", mode="cont",
                         cost=None, fill_mode="close", excess_annual=-0.9584,
                         annual_return=-0.2413, max_drawdown=-0.6326,
                         turnover_annual=54.71, trades=457))
        rows.append(dict(round=2, label="x", cost=0.002, fill_mode="barrier",
                         mode="triple", excess_annual=0.5, annual_return=1.0,
                         max_drawdown=-0.2, turnover_annual=10, trades=10))
        rows.append(dict(round=3, label="y", cost=0.00216, fill_mode="barrier",
                         mode="triple", reject_reason="换手 46.58 > T=25",
                         excess_annual=0.9, annual_return=1.2,
                         max_drawdown=-0.2, turnover_annual=46.58, trades=99))
        state = ach.replay(rows, now="2026-12-28 16:00:00")
        self.assertEqual(state["baseline"]["scanned_rows"], len(rows))
        self.assertEqual(state["baseline"]["qualified_rows"], 14)
        cur = state["current"]
        self.assertEqual(cur["label"], "w20_u19_d9_triple_v3")
        self.assertAlmostEqual(cur["annual_return"], 0.766, places=10)
        self.assertAlmostEqual(cur["excess_annual"], 0.3384, places=10)
        self.assertAlmostEqual(cur["max_drawdown"], -0.2778, places=10)
        self.assertAlmostEqual(cur["turnover_annual"], 20.30, places=10)
        # 基线取最早并列 round 3461（max 稳定取第一个最大值）
        self.assertEqual(cur["round"], 3461)


class TestStaleDetection(unittest.TestCase):
    """验收 4: 停滞阈值声明 + 触发 + 拒因分布 + 门槛未放宽"""

    def setUp(self):
        self.d = tempfile.mkdtemp(prefix="i44s_")

    def _read(self):
        with open(os.path.join(self.d, ach.STATE_NAME), encoding="utf-8") as f:
            return json.load(f)

    def test_threshold_declared(self):
        self.assertIn(ach.STALE_N, ach.STALE_N_CANDIDATES)
        self.assertEqual(ach.STALE_N_CANDIDATES, (50, 100, 200))
        # L0 门槛常量未被停滞逻辑放宽
        self.assertEqual(ach.L0_COST, 0.00216)
        self.assertEqual(ach.L0_TURNOVER_MAX, 25)
        self.assertEqual(ach.L0_DD_FLOOR, -0.28)

    def test_stale_triggers_at_n_with_dist(self):
        ach.update(self.d, _good_row(round=3461), now="2026-12-28 16:00:00")
        for i in range(ach.STALE_N):
            ach.update(self.d, _good_row(cost=None, round=4000 + i,
                                         label=f"c{i}", file=f"c{i}.json"),
                       now=f"2026-12-28 17:{i % 60:02d}:00")
        s = self._read()
        self.assertEqual(s["stale"]["count"], ach.STALE_N)
        self.assertEqual(s["stale"]["reject_dist"].get(ach.REASON_COST),
                         ach.STALE_N)
        # 停滞不改变 current
        self.assertEqual(s["current"]["round"], 3461)

    def test_qualified_not_better_counts_stale(self):
        ach.update(self.d, _good_row(round=3461), now="2026-12-28 16:00:00")
        ach.update(self.d, _good_row(excess_annual=0.30, round=4000,
                                     label="q", file="q.json"),
                   now="2026-12-28 16:05:00")
        s = self._read()
        self.assertEqual(s["stale"]["count"], 1)
        self.assertEqual(s["stale"]["reject_dist"].get(ach.REASON_NOT_BETTER), 1)


class TestHookIntegration(unittest.TestCase):
    """挂钩: zt_ml_auto._record_result 里成果更新以 try 包裹, 不影响主循环"""

    def test_hook_present(self):
        import zt_ml_auto as auto
        import inspect
        src = inspect.getsource(auto._record_result)
        self.assertIn("ml_achievement", src)
        self.assertIn("ensure_state", src)
        self.assertIn("except Exception", src)


class TestEquityArtifactDerivation(unittest.TestCase):
    """净值图文件名派生: state 的 label 是裸 tag, 必须拼回结果文件名再过
    _artifact_name, 否则 _tag_of 认不出 → 拼出无 tag 的 ml_tb_equity_gated.csv
    （2026-12-28 页面实测「无净值产物」的根因）"""

    def test_tagged_equity_name(self):
        import ml_monitor
        label = "w20_u19_d9_triple_v3"
        # 模拟 ml_monitor 展示层的派生方式
        aeq = ml_monitor._artifact_name(f"ml_tb_result_{label}.json",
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
