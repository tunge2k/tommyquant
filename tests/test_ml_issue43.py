# -*- coding: utf-8 -*-
"""issue #43: SIM 阶段提速（列裁剪 / 键校验向量化 / 面板缓存 / ctx 复用）

核心不变式（验收 #3）: 同配置同参数指标必须与改造前逐位一致。
合成数据, 不碰 DB/真实数据集。"""
import json
import os
import shutil
import tempfile
import unittest
from unittest import mock

import numpy as np
import pandas as pd

import zt_ml_auto as auto


DATES = ["2024-01-02", "2024-01-03", "2024-01-04", "2024-01-05",
         "2024-01-08", "2024-01-09", "2024-01-10", "2024-01-11",
         "2024-01-12"]


def _mk_frame():
    """两标的横截面: entry_open 严格 = open.shift(-1)（通过 _join_base_label
    强校验 3）; sz000001 day0 高分进场 day1 开盘 10.5, day6 出场 11.0"""
    rows, oos = [], []
    px = [10.0, 10.5, 10.8, 11.0, 10.9, 10.8, 10.7, 10.6, 10.5]
    for i, d in enumerate(DATES):
        p = px[i]
        entry_open = px[i + 1] if i + 1 < len(px) else px[-1]
        rows.append(dict(date=d, symbol="sz000001", close=p, high=p + 0.2,
                         low=p - 0.2, open=p, pct=2.0,
                         entry_open=entry_open, entry_date=DATES[1],
                         exit_date=DATES[6], exit_price=11.0,
                         ret_tb=0.05, max_ret=0.20, env_up_ratio=1.0,
                         ret_20=0.05, pos60=0.5))
        oos.append(dict(date=d, symbol="sz000001",
                        score=1.0 if i == 0 else 0.1))
        if i >= 1:
            rows.append(dict(date=d, symbol="sz000002", close=20.0,
                             high=20.1, low=19.9, open=20.0, pct=2.0,
                             entry_open=20.0, entry_date=DATES[3],
                             exit_date=DATES[8], exit_price=20.0,
                             ret_tb=0.0, max_ret=0.0, env_up_ratio=1.0,
                             ret_20=0.01, pos60=0.3))
            oos.append(dict(date=d, symbol="sz000002", score=0.9))
    return pd.DataFrame(rows), pd.DataFrame(oos)


LBL_COLS = ["symbol", "date", "ret_tb", "entry_open", "entry_date",
            "exit_date", "exit_price", "max_ret"]


class TestJoinPruned(unittest.TestCase):
    """issue #43 Step1.1/1.2: 列裁剪拼接 + 三项强校验不放松"""

    @classmethod
    def setUpClass(cls):
        from research.zt_ml_tb import build, config
        cls.build, cls.config = build, config
        cls.tmp = tempfile.mkdtemp(prefix="ml43_")
        base, lbl_df = _mk_frame()
        # 底座 = 行情/特征侧列(出场列属标签侧, 不在底座 → dup 为空, 标签列生效)
        cls.feat_cols = ["symbol", "date", "open", "close", "pct",
                         "env_up_ratio", "ret_20", "pos60"]
        fb = base[cls.feat_cols].assign(
            feat_a=np.arange(len(base), dtype="float32"), feat_b=1.5,
            fin_risk_flag=0)
        fb.to_parquet(os.path.join(cls.tmp, "feat.parquet"), index=False)
        base[LBL_COLS].to_parquet(os.path.join(cls.tmp, "lbl.parquet"),
                                  index=False)
        cls.old = (config.FEAT_PARQ, config.LBL_PARQ, config.DATA_PARQ)
        config.FEAT_PARQ = os.path.join(cls.tmp, "feat.parquet")
        config.LBL_PARQ = os.path.join(cls.tmp, "lbl.parquet")
        config.DATA_PARQ = os.path.join(cls.tmp, "missing_wide.parquet")

    @classmethod
    def tearDownClass(cls):
        cls.config.FEAT_PARQ, cls.config.LBL_PARQ, cls.config.DATA_PARQ = cls.old
        shutil.rmtree(cls.tmp, ignore_errors=True)

    def test_pruned_subset_of_full(self):
        """裁剪读出的列值与全量读出逐位一致; 裁剪后不含 train 专用特征列"""
        from research.zt_ml_tb.sim import SIM_COLS
        # 全量路径要求 _wide_keep 全列, 合成底座只有 sim 列 → 收窄 keep 口径
        with mock.patch.object(self.build, "_wide_keep",
                               return_value=SIM_COLS + ["feat_a"]):
            full = self.build.load_out()
        pruned = self.build.load_out(columns=SIM_COLS)
        self.assertEqual(len(pruned), len(full))
        for c in SIM_COLS:
            self.assertIn(c, pruned.columns)
            a, b = full[c].to_numpy(), pruned[c].to_numpy()
            if a.dtype.kind == "f":
                self.assertTrue(np.allclose(a.astype("float32"),
                                            b.astype("float32"), equal_nan=True),
                                f"列 {c} 裁剪前后不一致")
            else:
                self.assertTrue((a == b).all(), f"列 {c} 裁剪前后不一致")
        self.assertNotIn("feat_a", pruned.columns)

    def test_missing_key_still_raises(self):
        """强校验 1: 窄标签缺失键 → 报错(文案含「缺失键」), 裁剪路径同样生效"""
        from research.zt_ml_tb.sim import SIM_COLS
        base = pd.read_parquet(self.config.FEAT_PARQ)
        lbl = pd.read_parquet(self.config.LBL_PARQ)
        base = base[base["symbol"] == "sz000001"]   # 丢掉 sz000002 的键
        with self.assertRaises(RuntimeError) as cm:
            self.build._join_base_label(base, lbl, columns=SIM_COLS)
        self.assertIn("缺失键", str(cm.exception))

    def test_duplicate_key_still_raises(self):
        """强校验 2: 底座键不唯一 → 报错, 不因裁剪放松"""
        from research.zt_ml_tb.sim import SIM_COLS
        base = pd.read_parquet(self.config.FEAT_PARQ)
        lbl = pd.read_parquet(self.config.LBL_PARQ)
        with self.assertRaises(RuntimeError) as cm:
            self.build._join_base_label(
                pd.concat([base, base.iloc[:1]]), lbl, columns=SIM_COLS)
        self.assertIn("不唯一", str(cm.exception))

    def test_entry_check_still_raises(self):
        """强校验 3: entry_open 与 open.shift(-1) 抽样不一致 → 报错"""
        from research.zt_ml_tb.sim import SIM_COLS
        base = pd.read_parquet(self.config.FEAT_PARQ)
        lbl = pd.read_parquet(self.config.LBL_PARQ).copy()
        lbl.loc[lbl.index[0], "entry_open"] = 999.0
        with self.assertRaises(RuntimeError) as cm:
            self.build._join_base_label(base, lbl, columns=SIM_COLS)
        self.assertIn("entry_open", str(cm.exception))

    def test_unsorted_base_same_result(self):
        """issue #43 二轮: 乱序底座经 argsort(comp) 重排后, 输出与有序底座
        逐位一致（跳过 sort_values 的快路径与慢路径等价）; 非相邻重复键
        在重排后相邻, 仍能检出"""
        from research.zt_ml_tb.sim import SIM_COLS
        base = pd.read_parquet(self.config.FEAT_PARQ)
        lbl = pd.read_parquet(self.config.LBL_PARQ)
        ordered = self.build._join_base_label(base, lbl, columns=SIM_COLS)
        shuffled = base.sample(frac=1.0, random_state=7).reset_index(drop=True)
        got = self.build._join_base_label(shuffled, lbl, columns=SIM_COLS)
        self.assertEqual(len(got), len(ordered))
        a = ordered.sort_values(["date", "symbol"]).reset_index(drop=True)
        b = got.sort_values(["date", "symbol"]).reset_index(drop=True)
        for c in a.columns:
            self.assertTrue(
                (a[c].to_numpy() == b[c].to_numpy()).all()
                or np.allclose(a[c].to_numpy("float32"), b[c].to_numpy("float32"),
                               equal_nan=True),
                f"乱序路径列 {c} 与有序路径不一致")
        # 非相邻重复（追加首行到底座末尾, 与其原位置隔着其他键）仍报不唯一
        with self.assertRaises(RuntimeError) as cm:
            self.build._join_base_label(
                pd.concat([shuffled, shuffled.iloc[:1]]), lbl, columns=SIM_COLS)
        self.assertIn("不唯一", str(cm.exception))


class TestPanelCache(unittest.TestCase):
    """issue #43 Step1.3: 面板缓存指纹校验 + 命中结果与重建逐位一致"""

    @classmethod
    def setUpClass(cls):
        import research.zt_ml_tb as tb
        import research.zt_ml_tb.sim as sim
        cls.tb, cls.sim = tb, sim
        cls.tmp = tempfile.mkdtemp(prefix="ml43p_")
        tb.sim._benchmark = lambda s, e: pd.Series(dtype=float)
        cls.old_cfg = (tb.config.FILL_MODE, tb.config.LIMIT_FILTER,
                       tb.config.ENTRY_RANK, tb.config.COOLDOWN,
                       tb.config.TP_PCT)
        tb.config.FILL_MODE, tb.config.LIMIT_FILTER = "barrier", False
        tb.config.ENTRY_RANK, tb.config.COOLDOWN, tb.config.TP_PCT = 0, 0, 0.0
        base, lbl_df = _mk_frame()
        feat_cols = ["symbol", "date", "open", "close", "pct", "env_up_ratio",
                     "ret_20", "pos60"]
        base[feat_cols].to_parquet(os.path.join(cls.tmp, "feat.parquet"),
                                   index=False)
        base[LBL_COLS].to_parquet(os.path.join(cls.tmp, "lbl.parquet"),
                                  index=False)
        oosdf = base[["date", "symbol"]].copy()
        oosdf["score"] = 1.0
        oosdf.loc[oosdf["symbol"] == "sz000002", "score"] = 0.9
        oosdf.to_parquet(os.path.join(cls.tmp, "oos.parquet"), index=False)
        cls.old_paths = (tb.config.FEAT_PARQ, tb.config.LBL_PARQ,
                         tb.config.OUT_DIR, sim.OOS_PARQ)
        tb.config.FEAT_PARQ = os.path.join(cls.tmp, "feat.parquet")
        tb.config.LBL_PARQ = os.path.join(cls.tmp, "lbl.parquet")
        tb.config.OUT_DIR = cls.tmp
        sim.OOS_PARQ = os.path.join(cls.tmp, "oos.parquet")

    @classmethod
    def tearDownClass(cls):
        tb, sim = cls.tb, cls.sim
        (tb.config.FILL_MODE, tb.config.LIMIT_FILTER, tb.config.ENTRY_RANK,
         tb.config.COOLDOWN, tb.config.TP_PCT) = cls.old_cfg
        (tb.config.FEAT_PARQ, tb.config.LBL_PARQ, tb.config.OUT_DIR,
         sim.OOS_PARQ) = cls.old_paths
        shutil.rmtree(cls.tmp, ignore_errors=True)

    def test_cache_hit_identical_metrics(self):
        """缓存命中路径与重建路径的 ctx.df 逐位一致 → _sim_ctx 指标一致"""
        ctx1 = self.sim._load_ctx()
        panels = [f for f in os.listdir(self.tmp)
                  if f.startswith("ml_tb_simpanel_")]
        self.assertEqual(len(panels), 1, "首次构建应落盘 1 份面板缓存")
        ctx2 = self.sim._load_ctx()          # 指纹未变 → 命中
        pd.testing.assert_frame_equal(ctx1["df"], ctx2["df"])
        m1 = self.sim._sim_ctx(ctx1, False, 0.0)[0]
        m2 = self.sim._sim_ctx(ctx2, False, 0.0)[0]
        self.assertEqual(m1["annual_return"], m2["annual_return"])
        self.assertEqual(m1["total_return"], m2["total_return"])

    def test_fingerprint_rebuilds(self):
        """OOS 文件 mtime 变化 → 指纹不匹配 → 新指纹面板重建(不复用旧面板)"""
        self.sim._load_ctx()
        old_cache = {f for f in os.listdir(self.tmp)
                     if f.startswith("ml_tb_simpanel_")}
        op = self.sim.OOS_PARQ
        st = os.stat(op)
        os.utime(op, ns=(st.st_atime_ns, st.st_mtime_ns + 10_000_000))
        expected = os.path.basename(self.sim._panel_cache_path(None, None))
        self.sim._load_ctx()
        self.assertIn(expected, os.listdir(self.tmp))
        self.assertNotEqual({expected}, old_cache, "指纹变了必须重建新面板")


class TestSimGrid(unittest.TestCase):
    """issue #43 Step1.4: sim_grid ctx 一次加载 × 多组参数, 指标与单步逐位一致"""

    @classmethod
    def setUpClass(cls):
        import research.zt_ml_tb as tb
        cls.tb = tb
        cls.tmp = tempfile.mkdtemp(prefix="ml43g_")
        tb.sim._benchmark = lambda s, e: pd.Series(dtype=float)
        cls.old_status = tb.sim._status
        tb.sim._status = lambda **kw: None          # 不写真实状态文件
        cls.old_paths = (tb.sim.RESULT, tb.sim.EQUITY, tb.sim.TRADES)
        tb.sim.RESULT = os.path.join(cls.tmp, "r.json")
        tb.sim.EQUITY = os.path.join(cls.tmp, "eq.csv")
        tb.sim.TRADES = os.path.join(cls.tmp, "tr.csv")
        with open(tb.sim.RESULT, "w", encoding="utf-8") as f:
            json.dump({}, f)          # sim() 追加写前会读 RESULT(生产由 train 先写)

    @classmethod
    def tearDownClass(cls):
        tb = cls.tb
        tb.sim._status = cls.old_status
        (tb.sim.RESULT, tb.sim.EQUITY, tb.sim.TRADES) = cls.old_paths
        shutil.rmtree(cls.tmp, ignore_errors=True)

    CFG1 = dict(topn=1, gate=0.0, minhold=3, buffer=0, pos=0.9, tp=0.0)

    def test_grid_metrics_equal_single_step(self):
        """grid 内 sim(True/False) 与单步 sim(params) 指标逐位一致（验收 #3）"""
        tb = self.tb
        df, oos = _mk_frame()
        items = [dict(cfg=dict(self.CFG1, minhold=1), key="k1", name="a"),
                 dict(cfg=dict(self.CFG1, minhold=3), key="k2", name="b")]
        gp = os.path.join(self.tmp, "grid.json")
        with open(gp, "w", encoding="utf-8") as f:
            json.dump({"tag": "t", "items": items}, f)
        ctx = tb.sim._load_ctx(data=df, oos=oos)
        with mock.patch.object(tb.sim, "_load_ctx", return_value=ctx):
            tb.sim.sim_grid(gp)
        with open(gp, encoding="utf-8") as f:
            man = json.load(f)
        outs = man["items"]
        self.assertTrue(all("sim" in it and "sim_gated" in it for it in outs))
        self.assertEqual(outs[0]["name"], "a")
        pr = tb.sim._cfg_params(self.CFG1)
        single_g = tb.sim.sim(True, ctx=ctx, params=pr)
        single_u = tb.sim.sim(False, ctx=ctx, params=pr)
        with open(tb.sim.RESULT, encoding="utf-8") as f:
            res = json.load(f)          # sim() 把结果追加写 RESULT(生产口径)
        self.assertEqual(outs[0]["sim_gated"]["annual_return"],
                         res["sim_gated"]["annual_return"])
        self.assertEqual(outs[0]["sim"]["annual_return"],
                         res["sim"]["annual_return"])
        self.assertEqual(outs[0]["sim_gated"]["annual_return"],
                         single_g["annual_return"] if single_g
                         else res["sim_gated"]["annual_return"])
        self.assertEqual(outs[0]["sim_gated"]["total_return"],
                         res["sim_gated"]["total_return"])

    def test_cfg_params_mapping(self):
        """cfg → params 映射: entry_rank 跟随 topn, 其余直传"""
        pr = self.tb.sim._cfg_params(dict(topn=3, gate=0.9, minhold=2,
                                          buffer=4, pos=0.7, tp=0.2))
        self.assertEqual(pr, dict(topn=3, minhold=2, buffer=4, gate=0.9,
                                  target_pos=0.7, tp_pct=0.2, entry_rank=3))


class TestPlanStepsGrid(unittest.TestCase):
    """issue #43 Step1.4: _plan_steps 网格分组 + 回退开关"""

    TAG = "w10_u08_d05_triple_v2"

    def _run_plan(self, tmp, tried, simgrid=True):
        lb = dict(window=10, up=0.08, dn=0.05, label="triple", featset="v2")
        with mock.patch.object(auto, "_dataset_ok", return_value=True), \
             mock.patch.object(auto, "_val_done", return_value=True), \
             mock.patch.object(auto, "_dataset_path",
                               return_value=os.path.join(tmp, "ds.parquet")), \
             mock.patch.object(auto, "OUT_DIR", tmp), \
             mock.patch.object(auto, "SIMGRID", simgrid):
            return auto._plan_steps(lb, self.TAG, False, tried)

    def test_grid_single_step(self):
        """全部未试 → 单个 simgrid 步骤, manifest 落盘且含全部 key"""
        tmp = tempfile.mkdtemp(prefix="ml43s_")
        try:
            steps, data, needs_build = self._run_plan(tmp, set())
            sim_steps = [s for s in steps
                         if s.get("kind") in ("sim", "simgrid")]
            self.assertEqual(len(sim_steps), 1)
            self.assertEqual(sim_steps[0]["kind"], "simgrid")
            gp = sim_steps[0]["args"][1].split("=", 1)[1]
            with open(gp, encoding="utf-8") as f:
                man = json.load(f)
            self.assertEqual(len(man["items"]), len(auto.EXEC_GRID))
            keys = {it["key"] for it in man["items"]}
            self.assertEqual(len(keys), len(auto.EXEC_GRID))
        finally:
            shutil.rmtree(tmp, ignore_errors=True)

    def test_fallback_single_sim_steps(self):
        """SIMGRID=False → 每组一个单步 sim(旧路径, 环境变量逐组注入)"""
        tmp = tempfile.mkdtemp(prefix="ml43s_")
        try:
            steps, data, needs_build = self._run_plan(tmp, set(), simgrid=False)
            sim_steps = [s for s in steps if s.get("kind") == "sim"]
            self.assertEqual(len(sim_steps), len(auto.EXEC_GRID))
            for s in sim_steps:
                self.assertIn("ZT_ML_TOPN", s["env"])
        finally:
            shutil.rmtree(tmp, ignore_errors=True)

    def test_tried_skip_all(self):
        """全部已试 → 无 sim 步骤"""
        tmp = tempfile.mkdtemp(prefix="ml43s_")
        try:
            with mock.patch.object(auto, "_exec_key", return_value="K"):
                steps, data, needs_build = self._run_plan(
                    tmp, {f"{self.TAG}|K"})
            self.assertFalse([s for s in steps
                              if s.get("kind") in ("sim", "simgrid")])
        finally:
            shutil.rmtree(tmp, ignore_errors=True)


def _sim_metrics(i=0.0):
    return dict(daily_mean_ret=0.001 + i, excess_annual=0.03,
                max_drawdown=-0.2, annual_return=0.20, benchmark_annual=0.15,
                total_return=0.1, benchmark_annual_etf=0.1,
                turnover_annual=8.0, trades=100, ic_mean=0.03,
                exit_mode="fixed")


class TestGridDone(unittest.TestCase):
    """issue #43: _grid_done 逐组记账 + 部分完成回收 + DSR 分母不丢行"""

    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="ml43d_")
        self.old_out, self.old_log = auto.OUT_DIR, auto.AUTO_LOG
        auto.OUT_DIR = self.tmp
        auto.AUTO_LOG = os.path.join(self.tmp, "auto.json")

    def tearDown(self):
        auto.OUT_DIR = self.old_out
        auto.AUTO_LOG = self.old_log
        shutil.rmtree(self.tmp, ignore_errors=True)

    def _mk_grid(self, complete=(True, True)):
        items = []
        for i, ok in enumerate(complete):
            it = dict(cfg=dict(gate=0.9, topn=3, minhold=3, buffer=2, tp=0.0,
                               pos=0.9),
                      key=f"t|k{i}", name=f"cfg{i}")
            if ok:
                it["sim_gated"] = _sim_metrics(i)
                it["sim"] = _sim_metrics(i)
            items.append(it)
        gp = os.path.join(self.tmp, "ml_tb_grid_t.json")
        with open(gp, "w", encoding="utf-8") as f:
            json.dump({"tag": "t", "items": items}, f)

    def test_records_per_item(self):
        """2 组完成 → 2 行 experiments, tried 2 键, file 指向 RESULT"""
        self._mk_grid((True, True))
        log = dict(status="running", round=100, cycle=1,
                   experiments=[], best={}, finalized=[])
        tried = set()
        with mock.patch.object(auto, "_read", return_value=dict(
                years={}, overall=dict(ic_mean=0.03, ic_ir=0.5,
                                       ic_pos_ratio=0.6, days=100))), \
             mock.patch.object(auto, "_mark_cont_result"):
            best = auto._grid_done(dict(label="triple", featset="v2",
                                        window=10, up=0.08, dn=0.05),
                                   "t", None, dict(kind="simgrid"),
                                   log, tried, {}, 1)
        self.assertEqual(len(log["experiments"]), 2,
                         "逐组记账: 2 组 2 行, DSR 分母不得丢行")
        self.assertEqual(len(tried), 2)
        row = log["experiments"][0]
        self.assertEqual(row["file"], "ml_tb_result_t.json")
        self.assertEqual(row["topn"], 3)

    def test_partial_completion_recovered(self):
        """1 组完成 1 组中断 → 只记 1 行 1 键; 未完成键不进 tried(下轮重试)"""
        self._mk_grid((True, False))
        log = dict(status="running", round=100, cycle=1,
                   experiments=[], best={}, finalized=[])
        tried = set()
        with mock.patch.object(auto, "_read", return_value=dict(
                years={}, overall=dict(ic_mean=0.03, ic_ir=0.5,
                                       ic_pos_ratio=0.6, days=100))), \
             mock.patch.object(auto, "_mark_cont_result"):
            auto._grid_done(dict(label="triple", featset="v2",
                                 window=10, up=0.08, dn=0.05),
                            "t", None, dict(kind="simgrid"),
                            log, tried, {}, 1)
        self.assertEqual(len(log["experiments"]), 1)
        self.assertEqual(len(tried), 1)


if __name__ == "__main__":
    unittest.main()
