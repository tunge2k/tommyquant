# -*- coding: utf-8 -*-
"""issue #39 单测: 估值不被财报回填清空 / 亏损股 PE 显示 / 今日选股快照缓存

运行: py -3.13 -m unittest discover -s tests
"""
import os
import shutil
import sys
import tempfile
import unittest
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import pandas as pd

import db
import data_store as ds
from engine import picks_snapshot as ps
from engine.universe import STRATEGIES


class _TempDB(unittest.TestCase):
    """把 DB_PATH 指向临时库, 不污染真实数据"""

    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="picks_cache_test_")
        self._orig = db.DB_PATH
        db.DB_PATH = os.path.join(self.tmp, "t.db")
        ds.init_db()

    def tearDown(self):
        db.DB_PATH = self._orig
        ds.invalidate_stats()
        shutil.rmtree(self.tmp, ignore_errors=True)


class TestFundamentalUpsert(_TempDB):
    """P1: 财报回填 (只带财报字段) 不得把估值列清空 —— 这是 PE 全空的根因"""

    def test_report_backfill_keeps_valuation(self):
        ds.upsert_fundamentals([{
            "symbol": "sh600000", "report_date": "20260930", "eps": 0.5, "roe": 5.0,
            "pe_ttm": 12.3, "pb": 1.1, "total_mv": 1e10, "industry": "银行"}])
        # 模拟 backfill_fundamentals: 同一报告期重抓, 只带财报字段
        ds.upsert_fundamentals([{"symbol": "sh600000", "report_date": "20260930",
                                 "eps": 0.6, "roe": 6.0}])
        f = ds.load_fundamentals()["sh600000"]
        self.assertAlmostEqual(f["eps"], 0.6)        # 新值覆盖
        self.assertAlmostEqual(f["pe_ttm"], 12.3)    # 旧值保留
        self.assertAlmostEqual(f["pb"], 1.1)
        self.assertAlmostEqual(f["total_mv"], 1e10)
        self.assertEqual(f["industry"], "银行")

    def test_blank_field_keeps_old_value(self):
        ds.upsert_fundamentals([{"symbol": "sh600001", "report_date": "20260930", "eps": 0.5}])
        ds.upsert_fundamentals([{"symbol": "sh600001", "report_date": "20260930", "eps": None}])
        self.assertAlmostEqual(ds.load_fundamentals()["sh600001"]["eps"], 0.5)

    def test_refetch_does_not_duplicate_rows(self):
        for _ in range(3):
            ds.upsert_fundamentals([{"symbol": "sh600002", "report_date": "20260930",
                                     "eps": 0.5}])
        self.assertEqual(ds.fundamental_stats()["rows"], 1)


class TestPickCacheStore(_TempDB):
    """P2: pick_cache 存取与失效口径"""

    def test_table_columns(self):
        conn = ds.get_conn()
        cols = [r[1] for r in conn.execute("PRAGMA table_info(pick_cache)")]
        conn.close()
        self.assertEqual(cols, ["strategy", "pick_date", "params_key",
                                "fingerprint", "rows", "created_at"])

    def test_save_get_latest_and_exact(self):
        rows = [{"code": "600000", "close": 10.0, "eps": 0.5, "pe_ttm": 20.0}]
        created = ds.save_pick_cache("S", "2026-12-19", "k1", rows)
        self.assertTrue(created)
        ds.save_pick_cache("S", "2026-12-22", "k1", rows)
        rec = ds.get_pick_cache("S", "k1")            # 默认取最近一天
        self.assertEqual(rec["pick_date"], "2026-12-22")
        self.assertEqual(rec["rows"][0]["code"], "600000")
        self.assertEqual(ds.get_pick_cache("S", "k1", "2026-12-19")["pick_date"], "2026-12-19")
        self.assertIsNone(ds.get_pick_cache("S", "k2"))    # 参数键不同 → 不命中
        self.assertIsNone(ds.get_pick_cache("T", "k1"))    # 策略不同 → 不命中


def _feat() -> dict:
    """最小 feat 结构: get_today_picks 只取每个标的的最后一行"""
    d = pd.date_range("2026-11-02", periods=20, freq="B")
    df = pd.DataFrame({"date": d, "open": 10.0, "high": 10.5, "low": 9.8,
                       "close": [10.0 + i * 0.1 for i in range(20)],
                       "volume": 1e6, "amount": 1e7})
    return {"sh600000": df.copy(), "sz000001": df.copy()}


class TestSnapshotFlow(_TempDB):
    """P2/P3: 预热写缓存 → 页面直读; 参数变化自动失效"""

    def test_params_key_changes_with_params(self):
        self.assertNotEqual(ps.params_key("ETF策略", {"mom_days": 60}),
                            ps.params_key("ETF策略", {"mom_days": 30}))
        self.assertEqual(ps.params_key("市值策略", {"top_n": 50}),
                         ps.params_key("市值策略", {"top_n": 50}))

    def test_warm_all_covers_new_strategy_dynamically(self):
        """以后新增的策略只改 ui.constants.PICK_STRATEGIES, 预热自动纳入"""
        calls = []

        def _new_strategy(snap, top_n=50, **kw):
            calls.append(1)
            return sorted(snap)[:1]

        with mock.patch.dict(STRATEGIES, {"新策略X": _new_strategy}), \
                mock.patch("ui.constants.PICK_STRATEGIES", ("新策略X",)):
            res = ps.warm_all(_feat())
        self.assertIn("新策略X", res)
        self.assertEqual(res["新策略X"]["rows"], 1)
        self.assertEqual(len(calls), 1)
        rec = ds.get_pick_cache("新策略X",
                                ps.params_key("新策略X", ps.default_pick_params("新策略X")))
        self.assertIsNotNone(rec)
        self.assertEqual(rec["rows"][0]["code"], "600000")

    def test_cache_hit_skips_recompute(self):
        calls = []

        def _s(snap, top_n=50, **kw):
            calls.append(1)
            return sorted(snap)[:1]

        with mock.patch.dict(STRATEGIES, {"新策略Y": _s}):
            p1, m1 = ps.load_or_compute("新策略Y", _feat(), {"top_n": 50})
            p2, m2 = ps.load_or_compute("新策略Y", _feat(), {"top_n": 50})
        self.assertEqual(m1["origin"], "fresh")
        self.assertEqual(m2["origin"], "cache")
        self.assertEqual(len(calls), 1)                 # 第二次没有再算
        self.assertEqual(list(p1["code"]), list(p2["code"]))
        self.assertIn("eps", p2.columns)                # 缓存回读保留展示字段
        # force=True 强制重算
        with mock.patch.dict(STRATEGIES, {"新策略Y": _s}):
            _, m3 = ps.load_or_compute("新策略Y", _feat(), {"top_n": 50}, force=True)
        self.assertEqual(m3["origin"], "fresh")
        self.assertEqual(len(calls), 2)


class TestPicksHtmlLossCell(unittest.TestCase):
    """P1: 亏损股 PE 列显示「亏损」(由 picks.py 传 pn 标记, 模板按标记渲染)"""

    def test_template_renders_loss_text(self):
        from ui.widgets import _PICKS_HTML
        self.assertIn("'亏损'", _PICKS_HTML)
        self.assertIn("r.pn", _PICKS_HTML)


if __name__ == "__main__":
    unittest.main()
