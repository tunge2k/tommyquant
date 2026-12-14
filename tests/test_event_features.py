# -*- coding: utf-8 -*-
"""issue #12: 事件数据链路测试 — update_worker 触发 / 前视守护 / v5 特征集 / 基线可复现"""
import os
import sys
import tempfile
import unittest
from unittest import mock

import numpy as np
import pandas as pd

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)

from research.zt_ml_tb import build  # noqa: E402
from research.zt_ml_tb import features  # noqa: E402
import zt_backfill  # noqa: E402

# 8 个连续交易日（YYYY-MM-DD 字符串, 与研究库口径一致）
DATES = [d.strftime("%Y-%m-%d") for d in pd.bdate_range("2024-01-01", periods=8)]


def _df():
    return pd.DataFrame({"symbol": ["sz000001"] * len(DATES), "date": DATES})


def _events():
    """事件帧（与 _read_event_tables 输出同构）:
    - 预告 ann_date = DATES[4]（对前 4 行是未来 → 不可见）
    - 快报 ann_date = DATES[2]（对 DATES[2] 当日即生效）
    - 龙虎榜 trade_date = DATES[3]（盘后生效 → DATES[4] 才可见）
    - 停复牌 trade_date = DATES[1]（顺延到 DATES[2] 可见）
    """
    fc = pd.DataFrame({"symbol": ["sz000001"], "_day": [DATES[4]],
                       "p_change_mid": [20.0], "pre_inc": [1.0]})
    ex = pd.DataFrame({"symbol": ["sz000001"], "_day": [DATES[2]],
                       "n_income_yoy": [30.0], "revenue_yoy": [10.0]})
    tl = pd.DataFrame({"symbol": ["sz000001"], "_day": [DATES[3]],
                       "net_amount": [100.0], "float_values": [1000.0]})
    su = pd.DataFrame({"symbol": ["sz000001"], "_day": [DATES[1]]})
    return fc, ex, tl, su


def _row(out, d):
    return out.loc[out["date"] == d].iloc[0]


class TestPitGuard(unittest.TestCase):
    """验收 4: 前视守护 — ann_date > T 的预告不影响 T 日特征; 龙虎榜 T 日盘后才可见"""

    def test_forecast_future_ann_invisible(self):
        out = build._merge_events_v5(_df(), *_events())
        self.assertTrue(np.isnan(_row(out, DATES[3])["fc_days"]),
                        "ann_date 在 T 之后的预告不得影响 T 日 fc_days")
        self.assertEqual(_row(out, DATES[4])["fc_days"], 0.0,
                         "公告日当日 (ann_date == T) 可见")
        self.assertAlmostEqual(_row(out, DATES[5])["fc_days"],
                               (pd.Timestamp(DATES[5]) - pd.Timestamp(DATES[4])).days)

    def test_express_same_day_visible(self):
        out = build._merge_events_v5(_df(), *_events())
        # ann_date <= T 当日生效（issue 口径: T 日可用 ann_date <= T 的记录）
        self.assertAlmostEqual(_row(out, DATES[2])["ex_income_yoy"], 30.0)
        self.assertTrue(np.isnan(_row(out, DATES[1])["ex_income_yoy"]))

    def test_toplist_shifted_one_day(self):
        out = build._merge_events_v5(_df(), *_events())
        self.assertEqual(_row(out, DATES[3])["lhb_evt_cnt"], 0.0,
                         "龙虎榜 trade_date=T 当日不可见（盘后才生效）")
        self.assertEqual(_row(out, DATES[4])["lhb_evt_cnt"], 1.0)
        self.assertAlmostEqual(_row(out, DATES[4])["lhb_net_ratio_evt"], 0.1)

    def test_suspend_shifted_and_rolling(self):
        out = build._merge_events_v5(_df(), *_events())
        self.assertEqual(_row(out, DATES[1])["susp_evt"], 0.0)
        self.assertEqual(_row(out, DATES[2])["susp_evt"], 1.0)

    def test_v5_features_flags(self):
        out = features._add_v5_features(build._merge_events_v5(_df(), *_events()))
        self.assertEqual(_row(out, DATES[3])["has_forecast_20"], 0.0)
        self.assertEqual(_row(out, DATES[4])["has_forecast_20"], 1.0)
        self.assertEqual(_row(out, DATES[2])["has_express_20"], 1.0)
        self.assertEqual(_row(out, DATES[4])["lhb_cnt5"], 1.0)
        self.assertEqual(_row(out, DATES[2])["susp20"], 1.0)
        # 近 5 日窗口滑出后: DATES[7] 距快报公告日已超 20 日? 不, 但 lhb_cnt5 应仍为 1
        self.assertEqual(_row(out, DATES[7])["lhb_cnt5"], 1.0)

    def test_empty_event_tables(self):
        """事件表全空（链路未跑过）→ 列仍存在, 计数 0 / 数值 NaN, 不报错"""
        empty = pd.DataFrame()
        out = build._merge_events_v5(_df(), empty, empty, empty, empty)
        for col in ("fc_days", "fc_pc_mid", "ex_income_yoy", "lhb_net_ratio_evt"):
            self.assertTrue(np.isnan(out[col]).all())
        self.assertTrue((out["lhb_evt_cnt"] == 0).all())
        self.assertTrue((out["susp_evt"] == 0).all())


class TestNorm8(unittest.TestCase):
    def test_float_suffix_and_plain(self):
        self.assertEqual(build._norm8("20261204.0"), "2026-12-04")
        self.assertEqual(build._norm8("20261204"), "2026-12-04")
        self.assertEqual(build._norm8("nan"), "nan")
        self.assertEqual(build._norm8("2026-12-04"), "2026-12-04")

    def test_ts_to_symbol_degenerate(self):
        # 空帧/全无后缀 → 全 NaN, 不抛 KeyError（容器冒烟曾炸在这里）
        self.assertTrue(build._ts_to_symbol(pd.Series([], dtype="object")).isna().all())
        self.assertTrue(build._ts_to_symbol(pd.Series(["abc", "def"])).isna().all())
        self.assertEqual(build._ts_to_symbol(pd.Series(["000001.SZ"])).iloc[0],
                         "sz000001")

    def test_em_suffix_mapping(self):
        # 东财 6 位代码 → 交易所后缀; 北交所等研究范围外返回 None
        self.assertEqual(zt_backfill._em_suffix("600001"), "SH")
        self.assertEqual(zt_backfill._em_suffix("688981"), "SH")
        self.assertEqual(zt_backfill._em_suffix("000001"), "SZ")
        self.assertEqual(zt_backfill._em_suffix("300750"), "SZ")
        self.assertIsNone(zt_backfill._em_suffix("830001"))
        self.assertIsNone(zt_backfill._em_suffix("430047"))


class TestV5Config(unittest.TestCase):
    """验收 5: v5 独立枚举; v1~v4 基线可复现（输出列不变）"""

    def _cfg(self):
        import importlib.util
        path = os.path.join(ROOT, "research", "zt_ml_tb", "config.py")
        spec = importlib.util.spec_from_file_location("_cfg_v5_probe", path)
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)
        return mod

    def test_v5_feature_list(self):
        old = {k: os.environ.pop(k) for k in ("ZT_ML_FEATSET",) if k in os.environ}
        os.environ["ZT_ML_FEATSET"] = "v5"
        try:
            mod = self._cfg()
            self.assertEqual(len(mod.FEATURES_V5), len(mod.FEATURES_V1) + 11)
            self.assertEqual(mod.FEATURES, mod.FEATURES_V5)
            for col in ("fc_days", "fc_pc_mid", "fc_pre_inc", "has_forecast_20",
                        "ex_income_yoy", "ex_rev_yoy", "has_express_20",
                        "lhb_cnt5", "lhb_cnt20", "lhb_net_ratio", "susp20"):
                self.assertIn(col, mod.FEATURES)
        finally:
            os.environ.pop("ZT_ML_FEATSET", None)
            os.environ.update(old)

    def test_v1_to_v4_baseline_unchanged(self):
        old = {k: os.environ.pop(k) for k in ("ZT_ML_FEATSET", "ZT_ML_V4_EXTRA")
               if k in os.environ}
        try:
            mod = self._cfg()
            self.assertEqual(mod.FEATURES, mod.FEATURES_V1)
            os.environ["ZT_ML_FEATSET"] = "v4"
            mod4 = self._cfg()
            # v4 结构 = V1 + FEATURES_V4 (V1+V4_EXTRA[]): 不被 v5 改动污染
            self.assertEqual(mod4.FEATURES, mod4.FEATURES_V1 + mod4.FEATURES_V4)
            self.assertNotIn("lhb_cnt5", mod4.FEATURES)
            os.environ["ZT_ML_FEATSET"] = "v2"
            mod2 = self._cfg()
            self.assertEqual(mod2.FEATURES,
                             mod2.FEATURES_V1 + mod2.FEATURES_V2)
        finally:
            os.environ.pop("ZT_ML_FEATSET", None)
            os.environ.pop("ZT_ML_V4_EXTRA", None)
            os.environ.update(old)


class TestUpdateWorkerAnn(unittest.TestCase):
    """验收 2: update_worker 数据集枚举能触发事件补数"""

    def test_run_task_ann_triggers_backfill(self):
        import update_worker
        import zt_backfill
        calls = []
        with mock.patch.object(zt_backfill, "backfill_ann",
                               side_effect=lambda: {"zt_toplist": 1}), \
             mock.patch.object(update_worker.data_store, "task_update") as tu, \
             mock.patch.object(update_worker.data_store, "task_recover_stale",
                               return_value=0):
            update_worker.run_task({"id": 1, "dataset": "ann", "params": "{}"})
            calls = [c.args[1] for c in tu.call_args_list]
        self.assertIn("done", calls)
        self.assertNotIn("failed", calls)

    def test_run_task_ann_failure_marks_failed(self):
        import update_worker
        import zt_backfill
        with mock.patch.object(zt_backfill, "backfill_ann",
                               side_effect=RuntimeError("boom")), \
             mock.patch.object(update_worker.data_store, "task_update") as tu, \
             mock.patch.object(update_worker.data_store, "task_recover_stale",
                               return_value=0):
            update_worker.run_task({"id": 2, "dataset": "ann", "params": "{}"})
            calls = [c.args[1] for c in tu.call_args_list]
        self.assertIn("failed", calls)


class TestInsertGuard(unittest.TestCase):
    """验收 1 防呆: 缺 ts_code 拒绝写入（返回 -1, 不写行）, 杜绝静默坏数据"""

    def _conn(self):
        import sqlite3
        import zt_backfill
        conn = sqlite3.connect(":memory:")
        conn.executescript(zt_backfill.DDL)
        return conn

    def test_rejects_missing_ts_code(self):
        import zt_backfill
        conn = self._conn()
        df = pd.DataFrame({"ann_date": ["20250101"], "end_date": ["20250331"]})
        self.assertEqual(zt_backfill._insert_df(
            conn, "zt_forecast", df,
            ["ts_code", "ann_date", "end_date"]), -1)
        self.assertEqual(conn.execute(
            "SELECT COUNT(*) FROM zt_forecast").fetchone()[0], 0)

    def test_rejects_all_null_ts_code(self):
        import zt_backfill
        conn = self._conn()
        df = pd.DataFrame({"ts_code": [None, None],
                           "ann_date": ["20250101"] * 2,
                           "end_date": ["20250331"] * 2})
        self.assertEqual(zt_backfill._insert_df(
            conn, "zt_forecast", df,
            ["ts_code", "ann_date", "end_date"]), -1)

    def test_accepts_good_rows(self):
        import zt_backfill
        conn = self._conn()
        df = pd.DataFrame({"ts_code": ["000001.SZ"], "ann_date": ["20250101"],
                           "end_date": ["20250331"]})
        self.assertEqual(zt_backfill._insert_df(
            conn, "zt_forecast", df,
            ["ts_code", "ann_date", "end_date"]), 1)

    def test_n_keeps_strings(self):
        """根因修复回归: 字符串原样, 数字串不再 float 化, NaN → None"""
        import zt_backfill
        self.assertEqual(zt_backfill._n("000001.SZ"), "000001.SZ")
        self.assertEqual(zt_backfill._n("20100428"), "20100428")
        self.assertIsNone(zt_backfill._n(float("nan")))
        self.assertIsNone(zt_backfill._n(None))
        self.assertEqual(zt_backfill._n(3.5), 3.5)
        self.assertEqual(zt_backfill._n(7), 7)


class TestStrategyRequirements(unittest.TestCase):
    """验收 2/改动一: 策略声明事件依赖, ensure_for_strategy 能触发补数"""

    def test_strategy_declares_ann(self):
        import data_manager
        req = data_manager.STRATEGY_REQUIREMENTS["涨停事件研究"]
        self.assertIn("ann", req["datasets"])
        self.assertEqual(data_manager.requirements_for("涨停事件研究"), req)

    def test_ensure_ann_events_cached_when_populated(self):
        import data_manager
        import zt_backfill
        with tempfile.TemporaryDirectory() as d:
            db = os.path.join(d, "r.db")
            import sqlite3
            conn = sqlite3.connect(db)
            conn.execute("CREATE TABLE zt_toplist (ts_code TEXT)")
            conn.execute("INSERT INTO zt_toplist VALUES ('x')")
            for t in ("zt_forecast", "zt_express", "zt_suspend"):
                conn.execute(f"CREATE TABLE {t} (ts_code TEXT)")
                conn.execute(f"INSERT INTO {t} VALUES ('y')")
            conn.commit()
            conn.close()
            with mock.patch.object(zt_backfill, "DB_PATH", db), \
                 mock.patch.object(zt_backfill, "backfill_ann") as bf:
                r = data_manager._ensure_ann_events()
            self.assertEqual(r, {"cached": True})
            bf.assert_not_called()

    def test_ensure_ann_events_triggers_when_empty(self):
        import data_manager
        import zt_backfill
        with tempfile.TemporaryDirectory() as d:
            db = os.path.join(d, "r.db")
            with mock.patch.object(zt_backfill, "DB_PATH", db), \
                 mock.patch.object(zt_backfill, "backfill_ann",
                                   return_value={"zt_toplist": 1}) as bf:
                r = data_manager._ensure_ann_events()
            self.assertTrue(r.get("backfilled"))
            bf.assert_called_once()


class TestAutoEnsureWiring(unittest.TestCase):
    """验收 1/改动一: zt_ml_auto 研究循环启动前接入 ensure_for_strategy 判断"""

    def test_ensure_data_calls_strategy_check(self):
        import zt_ml_auto
        with mock.patch("data_manager.ensure_for_strategy") as p:
            p.return_value = {"ok": True,
                              "datasets": {"ann": {"cached": True}}}
            r = zt_ml_auto._ensure_data()
        self.assertTrue(r["ok"])
        args, _ = p.call_args
        self.assertEqual(args[0], "涨停事件研究")
        # 研究行情由 zt_backfill 在研究库自维护, symbols 传空避免误触生产库下载
        self.assertEqual(args[1], [])

    def test_ensure_data_failure_not_blocking(self):
        """判断/补数失败只降级返回, 不抛异常阻塞研究循环"""
        import zt_ml_auto
        with mock.patch("data_manager.ensure_for_strategy",
                        side_effect=RuntimeError("网络断")):
            r = zt_ml_auto._ensure_data()
        self.assertFalse(r["ok"])
        self.assertIn("RuntimeError", r["error"])

    def test_main_calls_ensure_before_loop(self):
        """生产调用点必须存在于 main() 且在配置循环之前（特征构建前判断）"""
        import inspect
        import zt_ml_auto
        src = inspect.getsource(zt_ml_auto.main)
        self.assertIn("_ensure_data()", src)
        self.assertLess(src.index("_ensure_data()"),
                        src.index("while True"),
                        "启动判断必须先于配置循环")


if __name__ == "__main__":
    unittest.main()
