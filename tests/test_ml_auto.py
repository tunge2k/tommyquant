# -*- coding: utf-8 -*-
"""ML 自动研究循环的配置生成与工具函数测试"""
import json
import os
import shutil
import sys
import tempfile
import unittest
from unittest import mock

import zt_ml_auto as auto


class TestConfigPool(unittest.TestCase):
    def test_exec_grid_issue5(self):
        """issue #5 出场三改: 固化 fixed + 不换出; TP 验收不达标回退 0（网格维度保留）"""
        self.assertEqual(auto.EXIT_MODE, "fixed")
        self.assertFalse(auto.ROTATE)
        self.assertEqual(auto.TP, 0.0)
        # issue #10: EXEC_GRID 增加 pos∈(0.90,0.70) 两档 → gate(2)×topn(2)×minhold(2)×pos(2)=16/tp档
        self.assertEqual(len(auto.EXEC_GRID), 16 * len(auto.TP_GRID))
        self.assertEqual({c["pos"] for c in auto.EXEC_GRID}, {0.90, 0.70})

    def test_research_rotate_default_off(self):
        """问题2 诊断结论: 研究层 config.ROTATE 默认必须关闭, 与生产 zt_ml_auto.ROTATE 对齐。

        holdout 段 (2021-08~2026-12) 逐年重跑显示 rotate1 6/6 年全部跑输 rotate0
        (全段年化 0.0784 vs 0.1859), 机制是排名换出把 +20% 止盈截断成 +1.17% 小赚。
        研究层默认值与生产不一致会造成误用, 故钉死为关。
        """
        import importlib.util
        from research.zt_ml_tb import config as cfg
        path = cfg.__file__
        old_env = {k: os.environ.pop(k) for k in
                   ("ZT_ML_ROTATE", "ZT_ML_RANK_EXIT") if k in os.environ}
        try:
            spec = importlib.util.spec_from_file_location("_cfg_probe", path)
            mod = importlib.util.module_from_spec(spec)
            spec.loader.exec_module(mod)
            self.assertFalse(mod.ROTATE, "研究层 ROTATE 默认应为关闭")
            # 环境变量仍可显式打开（实验用）
            os.environ["ZT_ML_ROTATE"] = "1"
            spec = importlib.util.spec_from_file_location("_cfg_probe2", path)
            mod2 = importlib.util.module_from_spec(spec)
            spec.loader.exec_module(mod2)
            self.assertTrue(mod2.ROTATE, "ZT_ML_ROTATE=1 仍应能打开排名换出")
        finally:
            os.environ.pop("ZT_ML_ROTATE", None)
            os.environ.update(old_env)

    def test_tried_keys_tp_backward_compat(self):
        """旧实验行无 tp 字段 → 按 0 处理, 不与新 tp 组合冲突"""
        log = {"experiments": [
            dict(label="t1", gate=0.9, topn=5, minhold=3, buffer=2),
            dict(label="t1", gate=0.9, topn=5, minhold=3, buffer=2, tp=0.20),
        ]}
        self.assertEqual(auto._tried_keys(log),
                         {"t1|0.90|5|3|2|0.00", "t1|0.90|5|3|2|0.20"})

    def test_pool_size_and_unique_tags(self):
        pool = list(auto.configs(1))
        self.assertEqual(len(pool), len(auto.WINDOWS) * len(auto.LABEL_MODES)
                         * len(auto.FEATSETS) * len(auto.UPDN))
        tags = [auto._tag(x) for x in pool]
        self.assertEqual(len(tags), len(set(tags)))

    def test_cycle_perturbs_thresholds(self):
        a = {auto._tag(x) for x in auto.configs(1)}
        b = {auto._tag(x) for x in auto.configs(2)}
        self.assertFalse(a & b, "不同批次应产出不同标签配置, 保证循环不结束")

    def test_tag_format(self):
        lb = dict(window=5, up=0.1, dn=0.06, label="cont", featset="v2")
        self.assertEqual(auto._tag(lb), "w5_u10_d6_cont_v2")


class TestHelpers(unittest.TestCase):
    def test_annual_equiv_prefers_daily(self):
        v = auto._annual_equiv({"daily_mean_ret": 0.001, "annual_return": 0.5})
        self.assertAlmostEqual(v, (1.001 ** 252) - 1, places=6)

    def test_annual_equiv_fallback(self):
        self.assertAlmostEqual(auto._annual_equiv({"annual_return": 0.25}), 0.25)

    def test_tried_keys(self):
        log = {"experiments": [
            dict(label="w5_u10_d6_v2", gate=0.9, topn=5, minhold=3, buffer=2),
            dict(label="bad"),
        ]}
        self.assertEqual(auto._tried_keys(log), {"w5_u10_d6_v2|0.90|5|3|2|0.00"})

    def test_meta_ok(self):
        lb = dict(window=10, up=0.08, dn=0.05, label="triple", featset="v2")
        with tempfile.TemporaryDirectory() as d:
            meta = os.path.join(d, "x.meta.json")
            with open(meta, "w", encoding="utf-8") as f:
                json.dump(dict(window=10, up=0.08, dn=0.05, purge=12, logic_ver=4,
                               label="triple", featset="v2"), f)
            self.assertTrue(auto._meta_ok(meta, lb))
            lb["featset"] = "v1"
            self.assertFalse(auto._meta_ok(meta, lb))
            # 旧版 meta 无 purge 字段(泄漏数据集) → 一律重建
            with open(meta, "w", encoding="utf-8") as f:
                json.dump(dict(window=10, up=0.08, dn=0.05,
                               label="triple", featset="v1"), f)
            self.assertFalse(auto._meta_ok(meta, lb))
            lb["featset"] = "v2"
            # 首触修复前(logic_ver 缺失或 <2) / 止盈跳空修正前(<3) /
            # T+1 口径修复前(<4, issue #19) → 一律重建
            with open(meta, "w", encoding="utf-8") as f:
                json.dump(dict(window=10, up=0.08, dn=0.05, purge=12,
                               label="triple", featset="v2"), f)
            self.assertFalse(auto._meta_ok(meta, lb))
            with open(meta, "w", encoding="utf-8") as f:
                json.dump(dict(window=10, up=0.08, dn=0.05, purge=12, logic_ver=3,
                               label="triple", featset="v2"), f)
            self.assertFalse(auto._meta_ok(meta, lb))

    def test_meta_ok_cont_ignores_updn(self):
        """cont 模式下 up/dn 不影响数据集内容, 6 组共用同一份"""
        lb = dict(window=20, up=0.10, dn=0.06, label="cont", featset="v2")
        with tempfile.TemporaryDirectory() as d:
            meta = os.path.join(d, "x.meta.json")
            with open(meta, "w", encoding="utf-8") as f:
                # issue #19: purge 口径 = max(12, window+1) = 21
                json.dump(dict(window=20, up=0.10, dn=0.06, purge=21, logic_ver=4,
                               label="cont", featset="v2"), f)
            self.assertTrue(auto._meta_ok(meta, lb))
            lb2 = dict(lb, up=0.15, dn=0.08)
            self.assertTrue(auto._meta_ok(meta, lb2),
                           "cont 应忽略 up/dn 差异")
            lb3 = dict(lb, window=10)
            self.assertFalse(auto._meta_ok(meta, lb3))


    def test_dataset_path_cont_canonical(self):
        """cont 数据集按 (窗口,特征) 唯一, 不含 up/dn"""
        lb = dict(window=20, up=0.10, dn=0.06, label="cont", featset="v2")
        p = auto._dataset_path(lb)
        self.assertEqual(os.path.basename(p), "ml_tb_dataset_w20_cont_v2.parquet")
        lb2 = dict(lb, up=0.15, dn=0.08)
        self.assertEqual(auto._dataset_path(lb), auto._dataset_path(lb2))
        lb3 = dict(lb, label="triple")
        self.assertIn("u10_d6", auto._dataset_path(lb3))

    def test_data_tag(self):
        """数据标签: cont 不含 up/dn(共用), triple 含(独立), _tag 不受影响"""
        lb = dict(window=20, up=0.10, dn=0.06, label="cont", featset="v2")
        self.assertEqual(auto._data_tag(lb), "w20_cont_v2")
        self.assertEqual(auto._tag(lb), "w20_u10_d6_cont_v2")  # 参数标签不变
        lb2 = dict(lb, label="triple")
        self.assertEqual(auto._data_tag(lb2), auto._tag(lb2))
        lb3 = dict(lb, up=0.15, dn=0.08)
        self.assertEqual(auto._data_tag(lb), auto._data_tag(lb3))
        self.assertNotEqual(auto._data_tag(lb2),
                            auto._data_tag(dict(lb2, up=0.15)))

    def test_is_cont_redundant(self):
        self.assertTrue(auto._is_cont_redundant(
            "/x/ml_tb_dataset_w20_u10_d6_cont_v2.parquet"))
        self.assertFalse(auto._is_cont_redundant(
            "/x/ml_tb_dataset_w20_cont_v2.parquet"))
        self.assertFalse(auto._is_cont_redundant(
            "/x/ml_tb_dataset_w20_u10_d6_triple_v2.parquet"))

    def test_lb_from_tag(self):
        lb = auto._lb_from_tag("w20_u10_d6_cont_v2")
        self.assertEqual(lb["window"], 20)
        self.assertEqual(lb["label"], "cont")
        self.assertEqual(lb["featset"], "v2")
        self.assertAlmostEqual(lb["up"], 0.10)

    def test_pause_flag(self):
        """暂停标志文件存在 → _paused() 为真; 删除后恢复"""
        with tempfile.TemporaryDirectory() as d:
            flag = os.path.join(d, "ml_tb_paused")
            old = auto.PAUSE_FLAG
            auto.PAUSE_FLAG = flag
            try:
                self.assertFalse(auto._paused())
                with open(flag, "w", encoding="utf-8") as f:
                    f.write("paused by UI\n")
                self.assertTrue(auto._paused())
                os.remove(flag)
                self.assertFalse(auto._paused())
            finally:
                auto.PAUSE_FLAG = old

    def test_mark_paused_writes_status(self):
        """暂停时状态文件写 status=paused, 界面可见"""
        with tempfile.TemporaryDirectory() as d:
            old_flag, old_log = auto.PAUSE_FLAG, auto.AUTO_LOG
            auto.PAUSE_FLAG = os.path.join(d, "ml_tb_paused")
            auto.AUTO_LOG = os.path.join(d, "ml_tb_auto.json")
            try:
                log = {"status": "running"}
                auto._mark_paused(log)
                self.assertEqual(log["status"], "paused")
                with open(auto.AUTO_LOG, encoding="utf-8") as f:
                    saved = json.load(f)
                self.assertEqual(saved["status"], "paused")
            finally:
                auto.PAUSE_FLAG, auto.AUTO_LOG = old_flag, old_log

    def test_pick_pair(self):
        res = dict(sim=dict(excess_annual=0.05), sim_gated=dict(excess_annual=-0.01))
        sim, gated = auto._pick_pair(res)
        self.assertEqual(sim["excess_annual"], 0.05)
        self.assertEqual(gated["excess_annual"], -0.01)

    def test_metrics_three_modes(self):
        res = dict(sim=dict(daily_mean_ret=0.001, excess_annual=0.05,
                            max_drawdown=-0.2),
                   sim_gated=dict(excess_annual=-0.01),
                   years={2021: dict(ic=0.03), 2022: dict(ic=-0.01),
                          2023: dict(ic=0.02), 2024: dict(ic=0.01)})
        m = auto._metrics(res)
        self.assertAlmostEqual(m["daily_mean_ret"], 0.001)
        self.assertAlmostEqual(m["excess_annual"], 0.05)
        self.assertAlmostEqual(m["excess_annual_ungated"], 0.05)
        self.assertAlmostEqual(m["excess_annual_gated"], -0.01)
        self.assertAlmostEqual(m["ic_mean"], 0.0125)
        self.assertAlmostEqual(m["ic_pos_ratio"], 0.75)
        self.assertEqual(m["ic_pos_years"], 3)

    def test_judge_benchmark_excess(self):
        m = dict(excess_annual=0.04, ic_mean=0.015, ic_pos_ratio=0.7,
                 max_drawdown=-0.2)
        self.assertTrue(auto._judge(m)[0])
        m2 = dict(m, excess_annual=0.01)
        passed, reasons = auto._judge(m2)
        self.assertFalse(passed)
        self.assertTrue(any("超额" in r for r in reasons))
        m3 = dict(m, ic_mean=-0.01)
        self.assertFalse(auto._judge(m3)[0])
        m4 = dict(m, max_drawdown=-0.35)
        self.assertFalse(auto._judge(m4)[0])

    def test_judge_daily_mode(self):
        old = auto.TARGET_MODE
        try:
            auto.TARGET_MODE = "daily"
            self.assertTrue(auto._judge(dict(daily_mean_ret=0.02,
                                           max_drawdown=-0.2))[0])
            passed, reasons = auto._judge(dict(daily_mean_ret=0.001,
                                             max_drawdown=-0.2))
            self.assertFalse(passed)
            self.assertTrue(any("日均" in r for r in reasons))
        finally:
            auto.TARGET_MODE = old

    def test_judge_ic_mode_requires_ratio(self):
        old = auto.TARGET_MODE
        try:
            auto.TARGET_MODE = "ic"
            m = dict(excess_annual=0.04, ic_mean=0.03, ic_pos_ratio=0.5,
                     max_drawdown=-0.2)
            self.assertFalse(auto._judge(m)[0])
            m["ic_pos_ratio"] = 0.7
            self.assertTrue(auto._judge(m)[0])
        finally:
            auto.TARGET_MODE = old


class TestAlphaScore(unittest.TestCase):
    """复合 alpha 分数 = mean(top5_excess) × IC_IR × sqrt(有效天数)"""

    def test_basic(self):
        self.assertAlmostEqual(auto._alpha_score(0.002, 0.5, 100), 0.01, places=5)

    def test_missing_returns_none(self):
        self.assertIsNone(auto._alpha_score(None, 0.5, 100))
        self.assertIsNone(auto._alpha_score(0.002, None, 100))
        self.assertIsNone(auto._alpha_score(0.002, 0.5, 0))

    def test_metrics_alpha_fields(self):
        res = dict(
            sim=dict(daily_mean_ret=0.001, excess_annual=0.05, max_drawdown=-0.2),
            overall=dict(ic_mean=0.03, ic_std=0.06, ic_ir=0.5,
                         ic_pos_ratio=0.55, decile_monotonic=0.9,
                         top5_excess=0.004, ls_spread=0.008, days=500),
            years={"2024": dict(ic=0.02, top5_excess=0.004),
                   "2025": dict(ic=0.01, top5_excess=0.002)})
        m = auto._metrics(res)
        self.assertAlmostEqual(m["alpha_score"],
                               auto._alpha_score(0.003, 0.5, 500), places=5)
        self.assertAlmostEqual(m["alpha_ic_ir"], 0.5)
        self.assertAlmostEqual(m["decile_monotonic"], 0.9)
        self.assertAlmostEqual(m["ls_spread"], 0.008)
        self.assertAlmostEqual(m["top5_excess_mean"], 0.003, places=5)
        self.assertEqual(m["days"], 500)


class TestTbAlphaMetrics(unittest.TestCase):
    """zt_ml_tb._alpha_metrics: 合成数据上验证 IC/分层单调性/多空价差"""

    @classmethod
    def setUpClass(cls):
        import research.zt_ml_tb as tb
        cls.tb = tb

    def _mk(self):
        import numpy as np
        import pandas as pd
        rng = np.random.default_rng(7)
        rows = []
        for d in range(60):
            date = f"2024-{(d // 28) + 1:02d}-{(d % 28) + 1:02d}"
            n = 60
            score = rng.normal(size=n)
            # ret 与 score 强单调相关 + 微噪声 → 逐日 IC 接近 1, 分层单调
            ret = score * 0.01 + rng.normal(scale=0.002, size=n)
            for i in range(n):
                rows.append(dict(date=date, symbol=f"sz{i:06d}",
                                 score=score[i], ret_tb=ret[i]))
        return pd.DataFrame(rows)

    def test_alpha_metrics_values(self):
        df = self._mk()
        out = self.tb._alpha_metrics(df, df["score"].to_numpy())
        self.assertGreater(out["ic_mean"], 0.5)
        self.assertEqual(out["days"], 60)
        self.assertGreater(out["ic_pos_ratio"], 0.9)
        self.assertGreater(out["decile_monotonic"], 0.9)
        self.assertGreater(out["top5_excess"], 0)
        self.assertGreater(out["ls_spread"], 0)
        # ic_ir/各分量均为 4 位舍入值, 用 2% 相对容差校验一致性
        self.assertAlmostEqual(out["ic_ir"], out["ic_mean"] / out["ic_std"],
                               delta=max(abs(out["ic_ir"]) * 0.02, 1e-6))

    def test_alpha_metrics_no_nan(self):
        """样本不足 → 全 None, 不返回 NaN 字面量(JSON 序列化安全)"""
        df = self._mk().head(10)
        out = self.tb._alpha_metrics(df, df["score"].to_numpy())
        self.assertEqual(out["days"], 0)
        for k in ("ic_mean", "ic_ir", "decile_monotonic",
                  "top5_excess", "ls_spread"):
            self.assertIsNone(out[k])


class TestSimExecSwitches(unittest.TestCase):
    """执行层开关: ZT_ML_ROTATE / ZT_ML_TP / ZT_ML_COOLDOWN / ZT_ML_ENTRY_RANK（合成数据, 不碰训练侧）"""

    @classmethod
    def setUpClass(cls):
        import numpy as np
        import pandas as pd
        cls.np, cls.pd = np, pd
        import research.zt_ml_tb as tb
        cls.tb = tb
        tb.sim._benchmark = lambda s, e: pd.Series(dtype=float)

    DATES = ["2024-01-02", "2024-01-03", "2024-01-04", "2024-01-05",
             "2024-01-08", "2024-01-09", "2024-01-10", "2024-01-11",
             "2024-01-12"]

    def _mk(self, exit_idx, exit_price, px, with_rival=True, rival_score=0.9,
            rival_entry=2):
        """主标的 day0 高分进场; with_rival 时 day1+ 有备选股排名压过主标的。
        issue #19: 离场日必须晚于进场日（T+1 可卖日语义, ver=4 数据集保证）,
        备选股进场日默认 day2, 需要晚于主标的离场日时传 rival_entry。"""
        pd = self.pd
        dates = self.DATES
        rows, oos = [], []
        for i, d in enumerate(dates):
            p = px[i]
            rows.append(dict(date=d, symbol="sz000001",
                             close=p, high=p + 0.2, low=p - 0.2, open=p,
                             entry_open=px[0], entry_date=dates[1],
                             exit_date=dates[exit_idx], exit_price=exit_price,
                             ret_tb=exit_price / px[0] - 1, max_ret=0.2,
                             env_up_ratio=1.0))
            oos.append(dict(date=d, symbol="sz000001",
                            score=1.0 if i == 0 else 0.1))
            if with_rival and i >= 1:   # 备选股: 排名压过主标的, 但槽位被占不进场
                rows.append(dict(date=d, symbol="sz000002",
                                 close=20.0, high=20.1, low=19.9, open=20.0,
                                 entry_open=20.0, entry_date=dates[rival_entry],
                                 exit_date=dates[8], exit_price=20.0,
                                 ret_tb=0.0, max_ret=0.0, env_up_ratio=1.0))
                oos.append(dict(date=d, symbol="sz000002", score=rival_score))
        return (pd.DataFrame(rows), pd.DataFrame(oos))

    def _run(self, df, oos, rotate, tp_pct, up_pct=0.10, cooldown=0, entry_rank=0):
        tb = self.tb
        cfg = tb.config
        old = (cfg.ROTATE, cfg.TP_PCT, cfg.UP_PCT, cfg.MIN_HOLD, cfg.RANK_BUFFER,
               cfg.TOP_N, cfg.WINDOW, cfg.GATE, cfg.COOLDOWN, cfg.ENTRY_RANK,
               cfg.FILL_MODE)
        cfg.ROTATE, cfg.TP_PCT, cfg.UP_PCT = rotate, tp_pct, up_pct
        cfg.MIN_HOLD, cfg.RANK_BUFFER, cfg.TOP_N = 3, 0, 1
        cfg.WINDOW, cfg.GATE = 5, 0.0
        cfg.COOLDOWN, cfg.ENTRY_RANK = cooldown, entry_rank
        # 本组用例只测执行开关, 不测成交假设; 钉 barrier 以免 need_bars 触发本地连库
        cfg.FILL_MODE = "barrier"
        try:
            return tb._sim_once(gate=False, cost=0.0, data=df, oos=oos)
        finally:
            (cfg.ROTATE, cfg.TP_PCT, cfg.UP_PCT, cfg.MIN_HOLD, cfg.RANK_BUFFER,
             cfg.TOP_N, cfg.WINDOW, cfg.GATE, cfg.COOLDOWN, cfg.ENTRY_RANK,
             cfg.FILL_MODE) = old

    def _main_trades(self, tr):
        return [t for t in tr.itertuples() if t.sym == "sz000001"]

    def test_rank_exit_off(self):
        """排名跌出后: 基线排名换出(10.9); ROTATE=0 持有到止盈(11.0)"""
        px = [10.0, 10.5, 10.8, 11.0, 10.9, 10.8, 10.7, 10.6, 10.5]
        df, oos = self._mk(6, 11.0, px)
        base = self._run(df, oos, rotate=True, tp_pct=0.0)
        off = self._run(df, oos, rotate=False, tp_pct=0.0)
        bt = self._main_trades(base[3])
        ot = self._main_trades(off[3])
        self.assertEqual(len(bt), 1)
        self.assertEqual(bt[0].reason, "排名换出")
        self.assertEqual(len(ot), 1)
        self.assertEqual(ot[0].reason, "止盈")
        self.assertGreater(off[0]["total_return"], base[0]["total_return"])
        # ROTATE=0 时全部离场原因不应出现"排名换出"
        self.assertNotIn("排名换出", set(off[3]["reason"]))

    def test_tp_override(self):
        """TP_PCT=0.15: 止盈不封顶 10%, max_ret 触及挂单价按 +15% 成交"""
        px = [10.0, 10.5, 10.8, 11.0, 11.2, 11.6, 11.5, 11.4, 11.3]
        df, oos = self._mk(3, 11.0, px, with_rival=False)
        df.loc[df["symbol"] == "sz000001", "max_ret"] = 0.20   # 未来最大涨幅 20% > 15%
        base = self._run(df, oos, rotate=True, tp_pct=0.0)
        up = self._run(df, oos, rotate=True, tp_pct=0.15)
        self.assertEqual(self._main_trades(base[3])[0].reason, "止盈")
        ut = self._main_trades(up[3])
        self.assertEqual(ut[0].reason, "止盈放开")
        self.assertAlmostEqual(ut[0].exit_px, 11.5, places=3)
        self.assertGreater(up[0]["total_return"], base[0]["total_return"])

    def test_tp_deadline_exit(self):
        """TP 未触及(max_ret=0.10<0.15): 宽限期满按 exit_price 离场, 结果比基线差也如实"""
        px = [10.0, 10.5, 10.8, 11.0, 10.8, 10.8, 10.8, 10.8, 10.8]
        df, oos = self._mk(3, 11.0, px, with_rival=False)
        df.loc[df["symbol"] == "sz000001", "max_ret"] = 0.10   # 只摸到 10%, 不到 15%
        out = self._run(df, oos, rotate=True, tp_pct=0.15)
        t = self._main_trades(out[3])[0]
        self.assertEqual(t.reason, "止盈放开到期")
        self.assertLess(out[0]["total_return"], 0.1)

    def test_cooldown_blocks_reentry(self):
        """COOLDOWN=1: 主标的 day2 止盈离场(T+1 口径下首个可卖日)后,
        备选股 day3 进场信号被冷静期丢弃; COOLDOWN=0 时正常补位"""
        px = [10.0, 11.0, 11.1, 11.2, 11.3, 11.4, 11.5, 11.6, 11.7]
        df, oos = self._mk(2, 11.0, px, rival_entry=3)
        on = self._run(df, oos, rotate=False, tp_pct=0.0, cooldown=0)
        cd = self._run(df, oos, rotate=False, tp_pct=0.0, cooldown=1)
        self.assertEqual(len(on[3]), 2)          # 主标的 + 补位的备选股
        self.assertEqual(len(cd[3]), 1)          # 冷静期内信号丢弃, 只剩主标的
        self.assertEqual(cd[0]["rotate"], False)
        self.assertEqual(cd[0]["cooldown"], 1)

    def test_entry_rank_gate(self):
        """ENTRY_RANK 门槛: 信号日排名超限的候选不进场; 0=等于 TOP_N"""
        px = [10.0, 11.0, 11.1, 11.2, 11.3, 11.4, 11.5, 11.6, 11.7]
        # 备选股 score 低于主标的 → 信号日排名 2, 超过 TOP_N=1
        # (issue #19: 主标的 day2 离场, 备选股 day3 才有空槽进场)
        df, oos = self._mk(2, 11.0, px, rival_score=0.05, rival_entry=3)
        strict = self._run(df, oos, rotate=False, tp_pct=0.0, entry_rank=0)
        loose = self._run(df, oos, rotate=False, tp_pct=0.0, entry_rank=2)
        self.assertEqual(len(strict[3]), 1)      # rank 2 被拦
        self.assertEqual(len(loose[3]), 2)       # 放宽到 rank<=2 可进场
        self.assertEqual(strict[0]["entry_rank"], 1)
        self.assertEqual(loose[0]["entry_rank"], 2)

    def test_min_hold_uses_trading_days(self):
        """MIN_HOLD 按真实交易日计数: 节假日(工作日但非交易日)不再虚增 hd。
        进场 04-30(周二), 05-01 劳动节休市: busday_count 到 05-03 已算 3,
        交易日索引到 05-03 只有 2 → 换出日应推迟到 05-06"""
        self.DATES = ["2024-04-29", "2024-04-30", "2024-05-02", "2024-05-03",
                      "2024-05-06", "2024-05-07", "2024-05-08", "2024-05-09",
                      "2024-05-10"]
        px = [10.0, 10.1, 10.2, 10.3, 10.4, 10.5, 10.6, 10.7, 10.8]
        df, oos = self._mk(8, 10.8, px)
        out = self._run(df, oos, rotate=True, tp_pct=0.0)
        t = self._main_trades(out[3])[0]
        self.assertEqual(t.reason, "排名换出")
        self.assertEqual(t.hold, 3)
        self.assertEqual(t.exit, "2024-05-06")
        del self.DATES


class TestSimTrailExit(unittest.TestCase):
    """P12 trail 模式: 移动止损状态机（合成数据集 + 合成日线, monkeypatch _load_bars）"""

    @classmethod
    def setUpClass(cls):
        import numpy as np
        import pandas as pd
        cls.np, cls.pd = np, pd
        import research.zt_ml_tb as tb
        cls.tb = tb
        tb.sim._benchmark = lambda s, e: pd.Series(dtype=float)

    DATES = ["2024-01-02", "2024-01-03", "2024-01-04", "2024-01-05",
             "2024-01-08", "2024-01-09", "2024-01-10", "2024-01-11",
             "2024-01-12"]

    def _mk(self, ohlc):
        """ohlc: 每日 (open,high,low,close) 或 None(停牌: 日线无该行, 但数据集仍有行)。
        主标的 day0 高分, day1 以 10.0 进场"""
        pd, np = self.pd, self.np
        dates = self.DATES
        rows, oos = [], []
        bd, bo, bh, bl, bc = [], [], [], [], []
        for i, d in enumerate(dates):
            o, h, l, c = ohlc[i] if ohlc[i] else (10.0, 10.0, 10.0, 10.0)
            rows.append(dict(date=d, symbol="sz000001", close=c, high=h, low=l,
                             open=o, entry_open=10.0, entry_date=dates[1],
                             exit_date=dates[8], exit_price=10.0,
                             ret_tb=0.0, max_ret=0.2, env_up_ratio=1.0))
            oos.append(dict(date=d, symbol="sz000001",
                            score=1.0 if i == 0 else 0.1))
            if ohlc[i]:
                bd.append(d)
                bo.append(o)
                bh.append(h)
                bl.append(l)
                bc.append(c)
        bars = {"sz000001": (np.array(bd), np.array(bo, "float32"),
                             np.array(bh, "float32"), np.array(bl, "float32"),
                             np.array(bc, "float32"))}
        return pd.DataFrame(rows), pd.DataFrame(oos), bars

    def _run(self, df, oos, bars, max_hold=0):
        tb = self.tb
        cfg = tb.config
        old = (cfg.EXIT_MODE, cfg.TRAIL_TRIG, cfg.TRAIL_PCT, cfg.INIT_STOP,
               cfg.MAX_HOLD, cfg.ROTATE, cfg.MIN_HOLD, cfg.RANK_BUFFER,
               cfg.TOP_N, cfg.WINDOW, cfg.GATE, cfg.TP_PCT, cfg.COOLDOWN,
               cfg.ENTRY_RANK)
        cfg.EXIT_MODE = "trail"
        cfg.TRAIL_TRIG, cfg.TRAIL_PCT, cfg.INIT_STOP = 0.10, 0.05, 0.06
        cfg.MAX_HOLD, cfg.ROTATE, cfg.MIN_HOLD = max_hold, False, 3
        cfg.RANK_BUFFER, cfg.TOP_N, cfg.WINDOW = 0, 1, 5
        cfg.GATE, cfg.TP_PCT, cfg.COOLDOWN, cfg.ENTRY_RANK = 0.0, 0.0, 0, 0
        old_lb = tb.sim._load_bars
        tb.sim._load_bars = lambda a, b: bars
        try:
            return tb._sim_once(gate=False, cost=0.0, data=df, oos=oos)
        finally:
            (cfg.EXIT_MODE, cfg.TRAIL_TRIG, cfg.TRAIL_PCT, cfg.INIT_STOP,
             cfg.MAX_HOLD, cfg.ROTATE, cfg.MIN_HOLD, cfg.RANK_BUFFER,
             cfg.TOP_N, cfg.WINDOW, cfg.GATE, cfg.TP_PCT, cfg.COOLDOWN,
             cfg.ENTRY_RANK) = old
            tb.sim._load_bars = old_lb

    def test_trail_activates_and_exits(self):
        """day2 收盘 peak=11.3 启动(当日不生效), day3 盘中 low 10.6 ≤ 11.3*0.95=10.735
        → 移动止损成交 min(open,10.735); 无"止盈"原因"""
        ohlc = [(10.0, 10.0, 10.0, 10.0),
                (10.0, 10.2, 9.9, 10.1),
                (10.1, 11.3, 10.0, 11.2),
                (11.2, 11.4, 10.6, 10.7),
                (10.7, 10.8, 10.5, 10.6),
                (10.6, 10.7, 10.4, 10.5),
                (10.5, 10.6, 10.3, 10.4),
                (10.4, 10.5, 10.2, 10.3),
                (10.3, 10.4, 10.1, 10.2)]
        df, oos, bars = self._mk(ohlc)
        out, _, _, tr = self._run(df, oos, bars)
        self.assertEqual(len(tr), 1)
        t = tr.iloc[0]
        self.assertEqual(t["reason"], "移动止损")
        self.assertEqual(t["exit"], self.DATES[3])
        self.assertAlmostEqual(t["exit_px"], 10.735, places=3)
        self.assertEqual(t["hold"], 2)
        self.assertGreater(t["ret"], 0.07)          # 盈利远超 +10% 封顶前的中位
        self.assertNotIn("止盈", set(tr["reason"]))
        self.assertEqual(out["exit_mode"], "trail")
        self.assertEqual(out["max_hold"], 5)        # MAX_HOLD=0 → WINDOW

    def test_initial_stop_before_activation(self):
        """启动前保护止损: day2 low 9.3 ≤ 10*0.94 → 初始止损, 成交 min(open,9.4)"""
        ohlc = [(10.0, 10.0, 10.0, 10.0),
                (10.0, 10.1, 9.9, 10.0),
                (9.5, 9.6, 9.3, 9.4),
                (9.4, 9.5, 9.2, 9.3),
                (9.3, 9.4, 9.1, 9.2),
                (9.2, 9.3, 9.0, 9.1),
                (9.1, 9.2, 9.0, 9.1),
                (9.1, 9.2, 9.0, 9.1),
                (9.1, 9.2, 9.0, 9.1)]
        df, oos, bars = self._mk(ohlc)
        _, _, _, tr = self._run(df, oos, bars)
        self.assertEqual(len(tr), 1)
        self.assertEqual(tr.iloc[0]["reason"], "初始止损")
        self.assertAlmostEqual(tr.iloc[0]["exit_px"], 9.4, places=3)

    def test_max_hold_expiry(self):
        """从未启动/触发止损: held_days ≥ MAX_HOLD=3 → day4 按收盘离场, reason=到期"""
        ohlc = [(10.0, 10.0, 10.0, 10.0)] + [
            (10.0, 10.3, 9.95, 10.2)] * 8
        df, oos, bars = self._mk(ohlc)
        _, _, _, tr = self._run(df, oos, bars, max_hold=3)
        self.assertEqual(len(tr), 1)
        t = tr.iloc[0]
        self.assertEqual(t["reason"], "到期")
        self.assertEqual(t["exit"], self.DATES[4])
        self.assertEqual(t["hold"], 3)
        self.assertAlmostEqual(t["exit_px"], 10.2, places=3)

    def test_suspended_day_skipped(self):
        """停牌日(day2, 数据集有行但日线无): 不更新 peak 也不触发止损;
        day3 恢复后 peak 才启动, day4 移动止损离场"""
        ohlc = [(10.0, 10.0, 10.0, 10.0),
                (10.0, 10.2, 9.9, 10.1),
                None,                          # 停牌: 数据集行按 10.0 填充, bars 缺 day2
                (10.1, 11.4, 10.0, 11.3),
                (11.2, 11.3, 10.8, 11.0),
                (10.9, 10.9, 10.2, 10.3),
                (10.3, 10.4, 10.1, 10.2),
                (10.2, 10.3, 10.0, 10.1),
                (10.1, 10.2, 10.0, 10.1)]
        # 停牌日数据集行用会触发止损的低价(8.8), 若 bars 误含该日则 day2 就离场
        df, oos, bars = self._mk(ohlc)
        df.loc[df["date"] == self.DATES[2], ["low", "close"]] = [8.8, 9.0]
        _, _, _, tr = self._run(df, oos, bars)
        self.assertEqual(len(tr), 1)
        t = tr.iloc[0]
        self.assertEqual(t["reason"], "移动止损")
        self.assertEqual(t["exit"], self.DATES[4])   # day4 而非 day2


class TestSweep(unittest.TestCase):
    """P13: _load_ctx/_sim_ctx 拆分 + sweep 子命令（合成数据, 不碰 DB）"""

    @classmethod
    def setUpClass(cls):
        import numpy as np
        import pandas as pd
        cls.np, cls.pd = np, pd
        import research.zt_ml_tb as tb
        cls.tb = tb
        tb.sim._benchmark = lambda s, e: pd.Series(dtype=float)

    def _mk(self):
        pd = self.pd
        dates = [f"2024-01-0{i + 2}" for i in range(6)]
        rows, oos = [], []
        for i, d in enumerate(dates):
            rows.append(dict(date=d, symbol="sz000001", close=10.0 + i * 0.2,
                             high=10.5 + i * 0.2, low=9.8 + i * 0.2,
                             open=10.0 + i * 0.2, entry_open=10.0,
                             entry_date=dates[1], exit_date=dates[3],
                             exit_price=10.4, ret_tb=0.04, max_ret=0.04,
                             env_up_ratio=1.0))
            oos.append(dict(date=d, symbol="sz000001",
                            score=1.0 if i == 0 else 0.1))
        return pd.DataFrame(rows), pd.DataFrame(oos)

    def test_ctx_reuse_and_csv(self):
        """2 组合 sweep: 数据集只读一次(_read_any 共 2 次), CSV 含全部必需字段"""
        import json as J
        import os
        import tempfile
        tb = self.tb
        df, oos = self._mk()
        calls, real_read = [], tb.sim._read_any
        tb.sim._read_any = lambda s, p: (calls.append(1), real_read(s, p))[1]
        cfg = tb.config
        old = (cfg.TOP_N, cfg.RANK_BUFFER, cfg.MIN_HOLD, cfg.GATE, cfg.ROTATE,
               cfg.COOLDOWN, cfg.ENTRY_RANK, cfg.EXIT_MODE, cfg.TP_PCT,
               cfg.WINDOW, cfg.FILL_MODE)
        cfg.TOP_N, cfg.RANK_BUFFER, cfg.MIN_HOLD = 1, 0, 3
        cfg.GATE, cfg.ROTATE, cfg.COOLDOWN, cfg.ENTRY_RANK = 0.0, True, 0, 0
        cfg.EXIT_MODE, cfg.TP_PCT, cfg.WINDOW = "fixed", 0.0, 5
        # 钉 barrier: 本用例只测 ctx 复用与 CSV 字段, 不测成交假设
        cfg.FILL_MODE = "barrier"
        grid = {"topn": [1], "minhold": [3], "buffer": [0], "gate": [0.0],
                "rotate": [1, 0], "cooldown": [0], "exit_mode": ["fixed"],
                "trail_trig": [0.1], "trail_pct": [0.05], "init_stop": [0.06],
                "max_hold": [0]}
        try:
            with tempfile.TemporaryDirectory() as td:
                gp = os.path.join(td, "g.json")
                with open(gp, "w", encoding="utf-8") as f:
                    J.dump(grid, f)
                outp = os.path.join(td, "s.csv")
                ds = os.path.join(td, "ds.parquet")
                df.to_parquet(ds)
                cfg = tb.config
                old_data_parq = cfg.DATA_PARQ
                cfg.DATA_PARQ = ds
                try:
                    self.assertEqual(tb.sweep(gp, oos, outp), 0)
                finally:
                    cfg.DATA_PARQ = old_data_parq
                res = self.pd.read_csv(outp)
                self.assertEqual(len(res), 2)
                for col in ("exit_mode", "topn", "minhold", "buffer", "gate",
                            "rotate", "cooldown", "annual_return",
                            "benchmark_annual", "excess_annual",
                            "gross_annual_return", "max_drawdown", "sharpe",
                            "turnover_annual", "trades", "win_rate", "avg_hold",
                            "per_trade_avg", "exit_breakdown", "hold_histogram",
                            "oos_path", "oos_range", "oos_rows"):
                    self.assertIn(col, res.columns)
                eb = J.loads(res.iloc[0]["exit_breakdown"])
                self.assertIn("到期", eb)
                self.assertEqual(eb["到期"]["n"], 1)
                # 性能硬要求: ctx 一次加载(数据集+OOS 各 1 次), 不随组合数翻倍
                self.assertEqual(len(calls), 2)
        finally:
            (cfg.TOP_N, cfg.RANK_BUFFER, cfg.MIN_HOLD, cfg.GATE, cfg.ROTATE,
             cfg.COOLDOWN, cfg.ENTRY_RANK, cfg.EXIT_MODE, cfg.TP_PCT,
             cfg.WINDOW, cfg.FILL_MODE) = old
            tb.sim._read_any = real_read

    def test_pool_benchmark_dual(self):
        """问题4 双基准: 有 pct 输出池子口径年化/超额; 无 pct 降级 None 不报错"""
        tb, pd = self.tb, self.pd
        df, oos = self._mk()
        df["pct"] = 2.0
        old_bars = tb.sim._load_bars
        tb.sim._load_bars = lambda a, b: {}
        try:
            res = tb.sim._sim_ctx(tb.sim._load_ctx(data=df, oos=oos),
                                  gate=False, cost=0.0)[0]
            self.assertIsNotNone(res["benchmark_pool_annual"])
            self.assertAlmostEqual(
                res["excess_pool_annual"],
                res["annual_return"] - res["benchmark_pool_annual"], places=3)
            res2 = tb.sim._sim_ctx(
                tb.sim._load_ctx(data=self._mk()[0], oos=oos),
                gate=False, cost=0.0)[0]
            self.assertIsNone(res2["benchmark_pool_annual"])
            self.assertIsNone(res2["excess_pool_annual"])
        finally:
            tb.sim._load_bars = old_bars

    def test_grid_too_large_guard(self):
        """>200 组: 读盘之前就报错退出(返回 1)"""
        import json as J
        import os
        import tempfile
        tb = self.tb
        grid = {k: [1, 2, 3] for k in ("topn", "minhold", "buffer", "gate", "rotate")}
        calls, real_ctx = [], tb._load_ctx
        tb.sim._load_ctx = lambda *a, **k: (calls.append(1), {})[1]
        try:
            with tempfile.TemporaryDirectory() as td:
                gp = os.path.join(td, "g.json")
                with open(gp, "w", encoding="utf-8") as f:
                    J.dump(grid, f)
                self.assertEqual(tb.sweep(gp, "x.parquet",
                                          os.path.join(td, "s.csv")), 1)
                self.assertEqual(len(calls), 0)
        finally:
            tb.sim._load_ctx = real_ctx


class TestSimFlowsAndFill(unittest.TestCase):
    """issue #7 止盈保守结算开关 + issue #8 买卖双向流水（合成数据, 不碰 DB）"""

    @classmethod
    def setUpClass(cls):
        import numpy as np
        import pandas as pd
        cls.np, cls.pd = np, pd
        import research.zt_ml_tb as tb
        cls.tb = tb
        tb.sim._benchmark = lambda s, e: pd.Series(dtype=float)

    DATES = ["2024-01-02", "2024-01-03", "2024-01-04", "2024-01-05",
             "2024-01-08", "2024-01-09", "2024-01-10", "2024-01-11",
             "2024-01-12"]

    def _mk(self, exit_idx, exit_price, px):
        """主标的 day0 打分、day1 以 px[0] 开盘进场, exit_idx 日按 exit_price 离场"""
        pd = self.pd
        dates = self.DATES
        rows, oos = [], []
        for i, d in enumerate(dates):
            p = px[i]
            rows.append(dict(date=d, symbol="sz000001", close=p,
                             high=p + 0.2, low=p - 0.2, open=p,
                             entry_open=px[0], entry_date=dates[1],
                             exit_date=dates[exit_idx], exit_price=exit_price,
                             ret_tb=exit_price / px[0] - 1, max_ret=0.2,
                             env_up_ratio=1.0))
            oos.append(dict(date=d, symbol="sz000001",
                            score=1.0 if i == 0 else 0.1))
        return pd.DataFrame(rows), pd.DataFrame(oos)

    def _bars(self, opens, closes, highs=None, lows=None):
        """合成日线: 默认 open=close, high/low 围绕收盘（非封板）"""
        np = self.np
        closes = self.pd.Series(closes).to_numpy("float32")
        opens = self.pd.Series(opens).to_numpy("float32")
        highs = np.asarray(highs if highs is not None else closes * 1.01, "float32")
        lows = np.asarray(lows if lows is not None else closes * 0.99, "float32")
        return {"sz000001": (np.array(self.DATES), opens, highs, lows, closes)}

    def _run(self, df, oos, bars, cost=0.002, fill_mode="barrier",
             limit_filter=False, exit_mode="fixed", ladder=None):
        tb = self.tb
        cfg = tb.config
        old = (cfg.ROTATE, cfg.MIN_HOLD, cfg.RANK_BUFFER, cfg.TOP_N,
               cfg.WINDOW, cfg.GATE, cfg.TP_PCT, cfg.COOLDOWN, cfg.ENTRY_RANK,
               cfg.UP_PCT, cfg.DN_PCT, cfg.FILL_MODE, cfg.LIMIT_FILTER,
               cfg.EXIT_MODE)
        cfg.ROTATE, cfg.MIN_HOLD, cfg.RANK_BUFFER = False, 3, 0
        cfg.TOP_N, cfg.WINDOW, cfg.GATE = 1, 5, 0.0
        cfg.TP_PCT, cfg.COOLDOWN, cfg.ENTRY_RANK = 0.0, 0, 0
        cfg.UP_PCT, cfg.DN_PCT = 0.10, 0.06
        cfg.FILL_MODE, cfg.LIMIT_FILTER = fill_mode, limit_filter
        cfg.EXIT_MODE = exit_mode
        # ladder 参数显式化: 不依赖 config 默认值(默认值会随策略口径调整而变)
        # 注意 sim.py 用 `from .config import LADDER_*`, 导入时即绑定值 → 必须 patch sim 上的常量
        old_lad = (tb.sim.LADDER_ARM, tb.sim.LADDER_SLOPE, tb.sim.LADDER_BASE)
        if ladder:
            tb.sim.LADDER_ARM, tb.sim.LADDER_SLOPE, tb.sim.LADDER_BASE = ladder
        old_lb = tb.sim._load_bars
        tb.sim._load_bars = lambda a, b: bars
        try:
            return tb._sim_once(gate=False, cost=cost, data=df, oos=oos)
        finally:
            (cfg.ROTATE, cfg.MIN_HOLD, cfg.RANK_BUFFER, cfg.TOP_N, cfg.WINDOW,
             cfg.GATE, cfg.TP_PCT, cfg.COOLDOWN, cfg.ENTRY_RANK, cfg.UP_PCT,
             cfg.DN_PCT, cfg.FILL_MODE, cfg.LIMIT_FILTER, cfg.EXIT_MODE) = old
            tb.sim.LADDER_ARM, tb.sim.LADDER_SLOPE, tb.sim.LADDER_BASE = old_lad
            tb.sim._load_bars = old_lb

    def _main_flows(self, out, side):
        return [f for f in out["flows"] if f["side"] == side]

    def test_flows_balance_and_cash_closure(self):
        """买卖配平 == trades 笔数; 买入价==entry_px; 现金流闭合到 equity 末值"""
        px = [10.0, 10.5, 10.8, 11.0, 10.9, 10.8, 10.7, 10.6, 10.5]
        df, oos = self._mk(6, 11.0, px)
        bars = self._bars(px, px)
        out, eq, _, tr = self._run(df, oos, bars, cost=0.002)
        buys, sells = self._main_flows(out, "buy"), self._main_flows(out, "sell")
        self.assertEqual(len(buys), len(sells))
        self.assertEqual(len(sells), out["trades"])
        self.assertEqual(out["flows_count"], len(out["flows"]))
        # 买入价 == 平仓表 entry_px（T+1 开盘价）
        for f, t in zip(buys, tr.to_dict("records")):
            self.assertAlmostEqual(f["price"], t["entry_px"], places=3)
        # 现金流闭合: 1e6 - Σ(买 notional+fee) + Σ(卖 notional-fee) == 期末权益
        cash = 1e6
        for f in out["flows"]:
            cash += (-f["notional"] - f["fee"]) if f["side"] == "buy" \
                else (f["notional"] - f["fee"])
        self.assertLessEqual(abs(cash - float(eq[-1])), 1.0)
        # 卖出流水带 pnl/ret/reason, 买入流水 reason=entry
        self.assertEqual(buys[0]["reason"], "entry")
        self.assertEqual(sells[0]["reason"], "止盈")
        self.assertIn("pnl", sells[0])
        self.assertIn("ret", sells[0])

    def test_fill_mode_close(self):
        """FILL_MODE=close: 止盈按触发日收盘成交, 不再是障碍价 11.0"""
        px = [10.0, 10.5, 10.8, 11.0, 10.9, 10.8, 10.7, 10.6, 10.5]
        df, oos = self._mk(6, 11.0, px)
        bars = self._bars(px, px)
        base = self._run(df, oos, bars)[0]
        close = self._run(df, oos, bars, fill_mode="close")[0]
        self.assertAlmostEqual(base["exit_breakdown"]["止盈"]["n"], 1)
        bt = [t for t in self._main_flows(base, "sell")][0]
        ct = [t for t in self._main_flows(close, "sell")][0]
        self.assertAlmostEqual(bt["price"], 11.0, places=3)
        self.assertAlmostEqual(ct["price"], px[6], places=3)   # 触发日收盘 10.7
        self.assertEqual(close["fill_stats"]["close_fill"], 1)

    def test_limit_filter_defer(self):
        """LIMIT_FILTER: 触发日一字板 → 顺延下一交易日按开盘成交"""
        px = [10.0, 10.5, 10.8, 11.0, 10.9, 10.8, 10.7, 10.6, 10.5]
        df, oos = self._mk(6, 11.0, px)
        # day6 一字涨停: open=high=low=close=12.0; day7 正常（开盘 10.6, 非封板）
        opens = list(px)
        closes = list(px)
        highs = [p + 0.2 for p in px]
        lows = [p - 0.2 for p in px]
        opens[6] = closes[6] = highs[6] = lows[6] = 12.0
        bars = self._bars(opens, closes, highs, lows)
        out = self._run(df, oos, bars, limit_filter=True)[0]
        sell = self._main_flows(out, "sell")[0]
        self.assertAlmostEqual(sell["price"], opens[7], places=3)  # 顺延日开盘
        self.assertEqual(out["fill_stats"]["seal_blocked"], 1)
        self.assertEqual(out["fill_stats"]["seal_defer_days"], 1)

    def test_ladder_trailing_take_profit(self):
        """ladder 移动止盈: 回落容忍线触发后按 min(开盘, 止盈线) 成交。

        用宽松回落参数 (slope0.2/base-0.03, 容=涨幅×0.2+3%) 验证:
        day4 收盘后 peak=11.6*1.01=11.716, E=10.0 → gp=17.16%
        容忍度 = 0.2×0.1716+0.03 = 6.432% → 止盈线 = 11.716×0.93568 = 10.9626
        day5 low=10.89 ≤ 线 → 触发; open=11.0 > 线 → 按止盈线成交。
        """
        closes = [10.0, 10.0, 10.5, 11.0, 11.6, 11.0, 10.9, 10.8, 10.7]
        df, oos = self._mk(6, 11.0, closes)
        bars = self._bars(closes, closes)
        out = self._run(df, oos, bars, exit_mode="ladder",
                        ladder=(0.05, 0.2, -0.03))[0]
        sells = self._main_flows(out, "sell")
        self.assertEqual(len(sells), 1)
        s = sells[0]
        self.assertEqual(s["reason"], "移动止盈")
        # 流水 price 取 round(px,3) = 10.962
        self.assertAlmostEqual(s["price"], 10.9626, places=2)
        self.assertGreater(s["ret"], 0.05)   # 锁定了一半以上涨幅

    def test_ladder_stop_never_below_entry(self):
        """ladder 不变式: 止盈线恒高于入场价（base 为负给容忍垫底, 触发即正收益）"""
        for arm, slope, base in [(0.05, 0.2, -0.03), (0.08, 0.3, -0.02),
                                 (0.05, 0.4, -0.02), (0.16, 0.2, -0.01)]:
            gp = arm
            while gp <= 1.0:
                tol = max(0.0, slope * gp - base)
                px = (1 + gp) * (1 - tol)      # 触发卖价 / 入场价
                self.assertGreater(px, 1.0,
                                   f"arm={arm} slope={slope} base={base} "
                                   f"gp={gp:.3f} 时卖价 {px:.4f} ≤ 入场价")
                gp += 0.001

    def test_ladder_hard_stop_before_arm(self):
        """ladder 未启动(峰值涨幅<5%)时按 -DN 硬止损"""
        closes = [10.0, 10.0, 9.8, 9.6, 9.3, 9.2, 9.1, 9.0, 8.9]
        df, oos = self._mk(6, 9.0, closes)
        bars = self._bars(closes, closes)
        out = self._run(df, oos, bars, exit_mode="ladder")[0]
        sells = self._main_flows(out, "sell")
        self.assertEqual(len(sells), 1)
        self.assertEqual(sells[0]["reason"], "止损")
        self.assertLess(sells[0]["ret"], -0.05)


class TestLabelFillPrices(unittest.TestCase):
    """build._label_prices: 三重障碍结算价（LABEL_LOGIC_VER=3 跳空口径）"""

    def setUp(self):
        import numpy as np
        from research.zt_ml_tb import build
        self.np = np
        self.build = build

    def _prices(self, E, UP, DN, UPO, OP, CL, up_pct=0.10, dn_pct=0.06):
        np = self.np
        return self.build._label_prices(
            np.array(E, dtype="float64"),
            np.array(UP, dtype="int8"),
            np.array(DN, dtype="int8"),
            np.array(UPO, dtype="float64"),
            np.array(OP, dtype="float64"),
            np.array(CL, dtype="float64"),
            up_pct, dn_pct)

    def test_take_profit_normal_touch(self):
        """正常上涨触及止盈: 成交价 = 障碍价"""
        ret, xp = self._prices([10.0], [2], [9], [10.2], [float("nan")], [9.8])
        self.assertAlmostEqual(float(xp[0]), 11.0, places=6)   # 10*(1+10%)
        self.assertAlmostEqual(float(ret[0]), 0.10, places=6)

    def test_take_profit_gap_up_uses_open(self):
        """跳空高开越过止盈: 成交价 = max(开盘价, 障碍价) = 开盘价, 且不早于当日最低价"""
        # 入场 10, 止盈障碍 11.0, 触发日开盘 12.8 (当日最低 12.5, 最高 13.1)
        ret, xp = self._prices([10.0], [2], [9], [12.8], [float("nan")], [12.9])
        self.assertAlmostEqual(float(xp[0]), 12.8, places=6)
        self.assertAlmostEqual(float(ret[0]), 0.28, places=6)

    def test_stop_loss_gap_down_uses_open(self):
        """跳空低开跌破止损: 成交价 = min(开盘价, 止损价) = 开盘价"""
        # 入场 10, 止损障碍 9.4, 触发日开盘 9.1 (当日最高 9.2)
        ret, xp = self._prices([10.0], [9], [2], [float("nan")], [9.1], [9.2])
        self.assertAlmostEqual(float(xp[0]), 9.1, places=6)
        self.assertAlmostEqual(float(ret[0]), -0.09, places=6)

    def test_expiry_uses_window_close(self):
        """都没触: 按窗口末收盘成交"""
        ret, xp = self._prices([10.0], [9], [9], [float("nan")], [float("nan")], [10.4])
        self.assertAlmostEqual(float(xp[0]), 10.4, places=6)
        self.assertAlmostEqual(float(ret[0]), 0.04, places=6)

    def test_tie_goes_to_stop_loss(self):
        """同日止盈止损: 归入止损（保守）"""
        ret, xp = self._prices([10.0], [3], [3], [10.5], [float("nan")], [10.0])
        self.assertAlmostEqual(float(xp[0]), 9.4, places=6)

    def test_fill_price_within_day_range(self):
        """可验证约束: 成交价必须落在当日 [最低价, 最高价] 内"""
        np = self.np
        # 三个样本: 正常触涨 / 跳空高开触涨 / 跳空低开触跌
        E = [10.0, 10.0, 10.0]
        UP = [2, 2, 9]
        DN = [9, 9, 2]
        UPO = [10.2, 12.8, float("nan")]
        OP = [float("nan"), float("nan"), 9.1]
        CL = [9.8, 12.9, 9.2]
        day_low = [10.0, 12.5, 9.0]
        day_high = [11.5, 13.1, 9.2]
        _, xp = self._prices(E, UP, DN, UPO, OP, CL)
        for i in range(3):
            self.assertGreaterEqual(float(xp[i]), day_low[i] - 1e-9,
                                    f"样本{i} 成交价低于当日最低价")
            self.assertLessEqual(float(xp[i]), day_high[i] + 1e-9,
                                 f"样本{i} 成交价高于当日最高价")


class TestSingleInstanceLock(unittest.TestCase):
    """单实例锁二次校验: pid 存活但命令行不是本进程时必须接管

    2026-12-22 事故: 容器重启后 PID 空间重置, 锁文件里的旧 pid 被 update_worker.py
    复用, 新实例误判"已有实例在跑"→ 自动循环停摆 3 小时。修复后必须按 cmdline 校验。
    """

    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="ml_lock_test_")
        self._orig_lock = auto.LOCK
        auto.LOCK = os.path.join(self.tmp, "ml_tb_auto.pid")

    def tearDown(self):
        auto.LOCK = self._orig_lock
        shutil.rmtree(self.tmp, ignore_errors=True)

    def _write(self, pid):
        with open(auto.LOCK, "w") as f:
            f.write(str(pid))

    def test_own_pid_acquires(self):
        self._write(os.getpid())
        self.assertTrue(auto._lock())

    def test_dead_pid_takes_over(self):
        self._write(999999)          # 不存在的 pid
        self.assertTrue(auto._lock())
        with open(auto.LOCK) as f:
            self.assertEqual(int(f.read().strip()), os.getpid())

    def test_live_pid_not_auto_takes_over(self):
        """pid 存活但是别的进程(如 update_worker) → 必须接管, 否则永久停摆"""
        self._write(12)
        with mock.patch.object(auto.os, "kill", return_value=None), \
                mock.patch.object(auto, "_pid_is_auto", return_value=False):
            self.assertTrue(auto._lock())

    def test_live_auto_pid_respected(self):
        self._write(12)
        with mock.patch.object(auto.os, "kill", return_value=None), \
                mock.patch.object(auto, "_pid_is_auto", return_value=True):
            self.assertFalse(auto._lock())

    def test_pid_is_auto_reads_cmdline(self):
        """Linux: /proc/<pid>/cmdline 读不到 → 判定非本进程(允许接管);
        非 Linux 无 /proc, 退回旧行为(按存活处理)"""
        if sys.platform.startswith("linux"):
            self.assertFalse(auto._pid_is_auto(999999))
        else:
            self.assertTrue(auto._pid_is_auto(999999))


if __name__ == "__main__":
    unittest.main()
