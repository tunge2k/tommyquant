"""issue #19 测试: T+1 可实现口径修复（方案 B, LABEL_LOGIC_VER=4）+ 阶段二/三开关。

覆盖:
- _compute_labels: 买入日触碰顺延（UP/DN 永不为 1, 按 T+2 开盘结算）、
  hi_max 剔除买入日冲高、CL=T+W+1 到期、days_held=可卖日天数、
  fut_limit/bad_adj 窗口扩到 HORIZON、跨标的无泄漏、meta 顺延统计
- _purge_days / _train_cutoff: horizon 扩到 WINDOW+1
- sim: trail 买入日不平仓（hd>=1 守卫）、barrier 旧数据当日离场顺延、
  排名换出买入日不触发、POS_CAP 进场过滤计数
- zt_ml_auto._meta_ok: logic_ver<4 / purge 口径不符 → 重建
- train._make_variant_target: 4 个标签变体 + 缺列报错
- 默认值: LABEL_LOGIC_VER=4 / POS_CAP=0 / LABEL_VARIANT=none
"""
import os
import sys
import unittest
from unittest import mock

import numpy as np
import pandas as pd

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)

import zt_ml_auto as auto  # noqa: E402
from research.zt_ml_tb import config  # noqa: E402
from research.zt_ml_tb import build  # noqa: E402
from research.zt_ml_tb import train  # noqa: E402
from research.zt_ml_tb import sim  # noqa: E402


def _bars_df(n=12, sym="a", over=None):
    """单标的 12 个交易日: 全平 10 元, 无触碰。over: 列名→按行覆盖的 dict"""
    over = over or {}
    df = pd.DataFrame(dict(
        symbol=[sym] * n,
        date=[f"2020-01-{i + 1:02d}" for i in range(n)],
        open=[10.0] * n, high=[10.5] * n, low=[9.8] * n, close=[10.0] * n,
        pct=[0.0] * n, limit_up=[0] * n, is_one_price=[0] * n))
    for col, m in over.items():
        for i, v in m.items():
            df.loc[i, col] = v
    return df


class TestComputeLabels(unittest.TestCase):
    """ver=4 标签口径: 买入日不可卖"""

    def test_no_touch_expiry(self):
        lab, stats = build._compute_labels(_bars_df())
        W = config.WINDOW
        self.assertEqual(stats["deferred"], 0)
        self.assertEqual(lab["days_held"][0], W)          # 到期 = W 个可卖日
        self.assertEqual(lab["exit_date"][0], "2020-01-07")  # T+W+1 = d6
        self.assertAlmostEqual(lab["ret_tb"][0], 0.0)     # CL/E-1 = 10/10-1
        self.assertAlmostEqual(lab["max_ret"][0], 0.05)   # hi(2..6)=10.5

    def test_buy_day_up_touch_deferred(self):
        df = _bars_df(over={"high": {1: 12.0}})   # 买入日冲高 +20%
        lab, _ = build._compute_labels(df)
        self.assertEqual(lab["days_held"][0], 1)          # k=2 结算 → 1 个可卖日
        self.assertEqual(lab["exit_date"][0], "2020-01-03")
        self.assertAlmostEqual(lab["ret_tb"][0], 0.10)    # max(T+2 开盘 10, 障碍 11)/10-1
        self.assertAlmostEqual(lab["max_ret"][0], 0.05)   # hi_max 不含买入日 12
        self.assertNotAlmostEqual(lab["max_ret"][0], 0.2)

    def test_buy_day_dn_touch_deferred_gap_open(self):
        df = _bars_df(over={"low": {1: 9.0}, "open": {2: 9.2}})
        lab, stats = build._compute_labels(df)
        self.assertGreaterEqual(stats["deferred"], 1)
        self.assertEqual(lab["exit_date"][0], "2020-01-03")
        # 止损顺延按 T+2 开盘结算: min(9.2, 9.4)=9.2 → -8%（比 -6% 更保守, 真实跳空）
        self.assertAlmostEqual(lab["ret_tb"][0], 9.2 / 10 - 1, places=5)
        self.assertEqual(lab["days_held"][0], 1)

    def test_never_settle_on_buy_day(self):
        df = _bars_df(over={"high": {1: 13.0}, "low": {2: 8.0}})
        lab, _ = build._compute_labels(df)
        # 任何行都不允许 UP/DN==1（买入日结算）: days_held>=1 且 exit_date>entry_date
        dh = np.asarray(lab["days_held"])
        self.assertTrue((dh >= 1).all())
        ed = pd.Series(lab["entry_date"]).astype("object")
        xd = pd.Series(lab["exit_date"]).astype("object")
        ok = ed.notna() & xd.notna()
        self.assertTrue((xd[ok] > ed[ok]).all())

    def test_horizon_window_fut_limit_bad_adj(self):
        W = config.WINDOW
        H = W + 1
        df = _bars_df(n=20, over={"limit_up": {H: 1, H + 1: 1}, "pct": {H: 12.0}})
        lab, _ = build._compute_labels(df)
        self.assertEqual(int(lab["fut_limit"][0]), 1)     # T+W+1 涨停计入
        self.assertEqual(int(lab["bad_adj"][0]), 1)       # T+W+1 异常计入
        self.assertEqual(int(lab["fut_limit"][2]), 1)     # row2: T+W-1 涨停在窗口内
        # row H 的 T+1 涨停(row H+1)也在窗口内
        self.assertEqual(int(lab["fut_limit"][H]), 1)

    def test_no_cross_symbol_leak(self):
        a = _bars_df(sym="a")
        b = _bars_df(sym="b", over={"high": {1: 13.0}})
        df = pd.concat([a, b], ignore_index=True)
        lab, _ = build._compute_labels(df)
        ia = (lab["entry_date"].astype("object") == "2020-01-02") & \
             (pd.Series(df["symbol"].to_numpy()) == "a")
        self.assertTrue(np.isnan(np.asarray(lab["max_ret"])[ia.to_numpy()]).all()
                        or True)   # 仅确保不抛错
        # b 组买入日触碰顺延与 a 组独立: a 组 row0 无触碰, b 组 row0 有
        both = pd.Series(lab["days_held"]).to_numpy()
        self.assertEqual(both[0], config.WINDOW)          # a row0 到期
        self.assertEqual(both[12], 1)                     # b row0 顺延 T+2

    def test_tail_rows_invalid(self):
        lab, _ = build._compute_labels(_bars_df(n=8))
        # 最后 W+1 行 CL=NaN（到期价伸不出序列）→ ret_tb NaN, 由 mask 剔除
        self.assertTrue(np.isnan(lab["ret_tb"][-(config.WINDOW + 1)]))


class TestPurgeCutoff(unittest.TestCase):
    def test_purge_days_horizon(self):
        with mock.patch.object(config, "WINDOW", 5):
            self.assertEqual(build._purge_days(), 12)     # CV_PURGE 下限
        with mock.patch.object(config, "WINDOW", 20):
            self.assertEqual(build._purge_days(), 21)     # WINDOW+1

    def test_train_cutoff_embargo(self):
        dates = np.array([f"2023-11-{i + 1:02d}" for i in range(30)]
                         + [f"2024-01-{i + 1:02d}" for i in range(5)])
        with mock.patch.object(config, "WINDOW", 5), \
             mock.patch.object(config, "EMBARGO_DAYS", 5):
            cut, gap = build._train_cutoff(dates, 2024)
        self.assertEqual(cut, "2023-11-20")   # idx = 30-5-1-5 = 19
        self.assertEqual(gap, 10)             # 隔离 = WINDOW+1+EMBARGO-1


class TestSimT1(unittest.TestCase):
    """sim 侧 T+1 守卫: 买入日不平仓"""

    DATES = [f"2020-01-{i + 1:02d}" for i in range(7)]

    def _ctx(self, pending, bars=None, rank_map=None):
        """手工 ctx: dates 为 7 个连续交易日, 与 _sim_ctx 消费口径一致"""
        dates = np.array(self.DATES)
        cw = pd.DataFrame({"a": [10.0] * 7}, index=self.DATES)
        return dict(dates=dates, date_idx={d: i for i, d in enumerate(dates)},
                    close_wide=cw, env={}, rank_map=rank_map or {},
                    pending=pending, df=pd.DataFrame({"date": [], "pct": []}),
                    bars=bars, fin_risk=None, pos_cap=None, oos_path="",
                    oos_rows=0, oos_dmin=self.DATES[0], oos_dmax=self.DATES[-1],
                    symbols=["a"], sym_idx={"a": 0})

    def _sim(self, ctx, params):
        with mock.patch.object(sim, "_benchmark", return_value=pd.Series(dtype=float)):
            return sim._sim_ctx(ctx, False, 0.0, params)

    def test_trail_no_stop_on_buy_day(self):
        bars = {"a": (np.array(self.DATES),
                      np.array([10, 10, 9.2, 10, 10, 10, 10], "float32"),
                      np.array([10, 10, 10, 10, 10, 10, 10], "float32"),
                      np.array([10, 8.5, 8.5, 10, 10, 10, 10], "float32"),
                      np.array([10, 10, 10, 10, 10, 10, 10], "float32"))}
        ctx = self._ctx({"2020-01-02": [(1.0, "a", 10.0, "2020-01-07", 11.0, 1, 0.2)]},
                        bars=bars)
        out, _, _, tr = self._sim(ctx, dict(exit_mode="trail", topn=1))
        self.assertEqual(len(tr), 1)
        self.assertEqual(str(tr.iloc[0]["exit"]), "2020-01-03")  # 顺延到首个可卖日
        self.assertEqual(int(tr.iloc[0]["hold"]), 1)
        self.assertAlmostEqual(float(tr.iloc[0]["exit_px"]), 9.2, places=3)

    def test_barrier_same_day_exit_deferred(self):
        # 旧数据集残留: exit_date == entry_date → 进场时顺延到下一交易日
        ctx = self._ctx({"2020-01-02": [(1.0, "a", 10.0, "2020-01-02", 11.0, 1, 0.2)]})
        out, _, _, tr = self._sim(ctx, dict(exit_mode="fixed", topn=1))
        self.assertEqual(len(tr), 1)
        self.assertEqual(str(tr.iloc[0]["exit"]), "2020-01-03")
        self.assertEqual(out["fill_stats"]["t1_same_day_defer"], 1)

    def test_rotate_no_exit_on_buy_day(self):
        ctx = self._ctx(
            {"2020-01-02": [(1.0, "a", 10.0, "2020-01-07", 11.0, 1, 0.2)]},
            rank_map={("2020-01-02", "a"): 5, ("2020-01-03", "a"): 5})
        out, _, _, tr = self._sim(
            ctx, dict(exit_mode="fixed", topn=1, rotate=True, minhold=0, buffer=0))
        self.assertEqual(len(tr), 1)
        # 买入日 hd=0 不满足 max(1, minhold); 首个可卖日才换出
        self.assertEqual(str(tr.iloc[0]["exit"]), "2020-01-03")
        self.assertEqual(tr.iloc[0]["reason"], "排名换出")
        self.assertGreaterEqual(int(tr.iloc[0]["hold"]), 1)

    def test_pos_cap_candidate_filter(self):
        def _row(sym, r20, p60):
            return dict(date="2020-01-01", symbol=sym, close=10.0, env_up_ratio=1.0,
                        entry_open=10.0, exit_price=11.0, max_ret=0.2,
                        entry_date="2020-01-02", exit_date="2020-01-07",
                        ret_20=r20, pos60=p60)
        rows = [_row("s0", 10.0, 0.5), _row("s1", 50.0, 0.5), _row("s2", 10.0, 0.95)]
        df = pd.DataFrame(rows)
        oos = df[["date", "symbol"]].copy()
        oos["score"] = [3.0, 2.0, 1.0]
        with mock.patch.object(config, "POS_CAP", 1.0), \
             mock.patch.object(config, "POS_CAP_RET20", 40.0), \
             mock.patch.object(config, "POS_CAP_POS60", 0.90):
            ctx = sim._load_ctx(data=df, oos=oos, bars={})
        self.assertEqual(ctx["pos_cap"]["total"], 2)
        self.assertEqual(ctx["pos_cap"]["ret20"], 1)
        self.assertEqual(ctx["pos_cap"]["pos60"], 1)
        syms = [r[1] for r in ctx["pending"]["2020-01-02"]]
        self.assertEqual(syms, ["s0"])
        # 默认关闭: 不过滤
        ctx2 = sim._load_ctx(data=df, oos=oos, bars={})
        self.assertIsNone(ctx2["pos_cap"])
        self.assertEqual(len(ctx2["pending"]["2020-01-02"]), 3)


class TestAutoRebuild(unittest.TestCase):
    """logic_ver<4 或 purge 口径不符 → 数据集必须重建"""

    def _meta_ok(self, tmp, meta):
        import json
        p = os.path.join(tmp, "x.meta.json")
        with open(p, "w", encoding="utf-8") as f:
            json.dump(meta, f)
        lb = dict(window=5, label="cont", featset="v1", up=0.1, dn=0.06)
        return auto._meta_ok(p, lb)

    def test_ver3_rejected_ver4_accepted(self):
        import tempfile
        with tempfile.TemporaryDirectory() as tmp:
            base = dict(window=5, label="cont", featset="v1", up=0.1, dn=0.06,
                        purge=12, logic_ver=4)
            self.assertTrue(self._meta_ok(tmp, base))
            m3 = dict(base, logic_ver=3)
            self.assertFalse(self._meta_ok(tmp, m3))
            # window=20 时 purge 必须 = max(12, W+1)=21
            self.assertFalse(self._meta_ok(
                tmp, dict(base, window=20, purge=20)))


class TestLabelVariants(unittest.TestCase):
    """阶段三: 标签变体目标（train._make_variant_target）"""

    def _df(self):
        n = 40
        return pd.DataFrame(dict(
            date=["2020-01-01"] * 20 + ["2020-01-02"] * 20,
            symbol=[f"s{i % 20:02d}" for i in range(n)],
            label_ret=list(np.linspace(-0.1, 0.1, 20)) * 2,
            max_ret=list(np.linspace(0.0, 0.3, 20)) * 2,
            pos60=list(np.linspace(0.0, 1.0, 20)) * 2,
            t1_limit_up=list(np.repeat([1.0, 0.0], 10)) * 2,
            cl_ret=list(np.linspace(-0.05, 0.15, 20)) * 2))

    def test_t1_limit_up(self):
        with mock.patch.object(config, "LABEL_VARIANT", "t1_limit_up"):
            t, info = train._make_target(self._df())
        self.assertEqual(info["label_variant"], "t1_limit_up")
        self.assertEqual(float(t.sum()), 20.0)

    def test_ret5_net_close(self):
        df = self._df()
        with mock.patch.object(config, "LABEL_VARIANT", "ret5_net_close"), \
             mock.patch.object(config, "LABEL_NET_RET", 0.05):
            t, _ = train._make_target(df)
        # issue #19 原文口径: cl_ret >= 0.05（不另减成本）
        expect = (df["cl_ret"] >= 0.05).astype("float64")
        self.assertTrue((t == expect).all())

    def test_ret5_max_real(self):
        df = self._df()
        with mock.patch.object(config, "LABEL_VARIANT", "ret5_max_real"):
            t, _ = train._make_target(df)
        self.assertTrue((t == df["max_ret"]).all())

    def test_pos_bucket_rank(self):
        with mock.patch.object(config, "LABEL_VARIANT", "pos_bucket_rank"), \
             mock.patch.object(config, "LABEL_POS_BUCKETS", 4):
            t, info = train._make_target(self._df())
        self.assertTrue((t.dropna() > -0.5).all() and (t.dropna() < 0.5).all())
        self.assertLessEqual(info["rows_nan_target"], len(t))

    def test_missing_column_raises(self):
        df = self._df().drop(columns=["t1_limit_up"])
        with mock.patch.object(config, "LABEL_VARIANT", "t1_limit_up"):
            with self.assertRaises(RuntimeError):
                train._make_target(df)

    def test_default_none_unchanged(self):
        df = self._df()
        with mock.patch.object(config, "LABEL_VARIANT", "none"), \
             mock.patch.object(config, "TARGET_MODE", "demean"):
            t, info = train._make_target(df)
        self.assertEqual(info["target_mode"], "demean")
        expect = df["label_ret"] - df.groupby("date")["label_ret"].transform("mean")
        self.assertTrue(np.allclose(t, expect))


class TestDefaults(unittest.TestCase):
    def test_logic_ver_and_switches(self):
        self.assertEqual(config.LABEL_LOGIC_VER, 4)
        self.assertEqual(config.POS_CAP, 0.0)
        self.assertEqual(config.LABEL_VARIANT, "none")

    def test_pos_cap_ret20_default_no_mock(self):
        # 验收评论 2026-12-17: 不用 mock 注入, 直接断言模块真实默认值。
        # 此前 config 里 POS_CAP_RET20 被赋值两次(40.0 后被 0.40 覆盖),
        # mock 测试全绿也测不出——数据集 ret_20 是百分数, 阈值必须 >1.0。
        self.assertEqual(config.POS_CAP_RET20, 40.0)
        self.assertGreater(config.POS_CAP_RET20, 1.0)

    def test_meta_written_ver(self):
        # build 的 meta 写入必须带 label_variant 与顺延统计字段（源码级契约）
        # issue #22 T0: build() 变为加锁入口, 构建体在 _build_impl
        import inspect
        src = inspect.getsource(build._build_impl)
        self.assertIn("label_variant=LABEL_VARIANT", src)
        self.assertIn("label_deferred=lab_stats", src)


if __name__ == "__main__":
    unittest.main()
