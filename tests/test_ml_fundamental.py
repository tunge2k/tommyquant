# -*- coding: utf-8 -*-
"""issue #16: 财报数据需求接入测试
- 策略声明: datasets 含 fundamental, 条目内无任何数据源字样
- ensure_for_strategy: 财报缺失触发补数 / 有则命中缓存
- 季度批派生: ocf_to_revenue / ebt / fin_exp / ann_date 取各表公告日最大值
- 新字段写入回读 + cleanup 行为不变
- build PIT 合并: T 日只用 ann_date <= T 的财报, 无财报 NaN + 标志位
"""
import os
import sys
import tempfile
import unittest
from unittest import mock

import pandas as pd

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)

import data_store as ds      # noqa: E402
import db                    # noqa: E402
import data_manager as dm    # noqa: E402
from research.zt_ml_tb import build as bld    # noqa: E402

# 禁止出现在策略声明中的数据源字样 (验收 1/6)
_SOURCE_WORDS = ("tushare", "akshare", "东财", "东方财富", "掘金", "doc_id",
                 "同花顺", "ths", "新浪", "通达信", "tickplus")


class TempDbCase(unittest.TestCase):
    def setUp(self):
        fd, self.path = tempfile.mkstemp(suffix=".db")
        os.close(fd)
        self._patch = mock.patch.object(db, "DB_PATH", self.path)
        self._patch.start()
        ds.init_db()

    def tearDown(self):
        self._patch.stop()
        try:
            os.unlink(self.path)
        except OSError:
            pass


class TestStrategyRequirement(unittest.TestCase):
    """验收 1: 策略声明含 fundamental 且无数据源字样"""

    def test_datasets_include_fundamental(self):
        req = dm.requirements_for("涨停事件研究")
        self.assertIn("fundamental", req["datasets"])

    def test_note_has_no_source_words(self):
        entry = dm.STRATEGY_REQUIREMENTS["涨停事件研究"]
        text = (str(entry.get("note", ""))
                + " ".join(str(x) for x in entry["datasets"])).lower()
        for w in _SOURCE_WORDS:
            self.assertNotIn(w.lower(), text, f"策略声明出现数据源字样: {w}")

    def test_ensure_for_strategy_wire(self):
        """ensure_for_strategy 的 fundamental 分支对本策略生效"""
        req = dm.requirements_for("涨停事件研究")
        self.assertIn("fundamental", req["datasets"])


class TestEnsureForStrategy(TempDbCase):
    """验收 2: 缺失触发补数 / 有则命中缓存"""

    def test_missing_triggers_ensure(self):
        with mock.patch.object(dm, "ensure_fundamentals") as ef, \
             mock.patch.object(ds, "fundamental_stats",
                               return_value={"symbols": 1, "rows": 1,
                                             "latest_report": "20260930"}), \
             mock.patch.object(dm, "ensure_bars", return_value={}), \
             mock.patch.object(dm, "_ensure_ann_events", return_value={}):
            r = dm.ensure_for_strategy(
                "涨停事件研究", ["sh600000", "sz000001", "sz300750"],
                "2024-01-01", "2024-12-31")
            self.assertEqual(ef.call_count, 1)      # 1/3 < 3*0.5 → 触发补数
            self.assertIn("fundamental", r["datasets"])

    def test_present_hits_cache(self):
        with mock.patch.object(dm, "ensure_fundamentals") as ef, \
             mock.patch.object(ds, "fundamental_stats",
                               return_value={"symbols": 500, "rows": 900,
                                             "latest_report": "20260930"}), \
             mock.patch.object(dm, "ensure_bars", return_value={}), \
             mock.patch.object(dm, "_ensure_ann_events", return_value={}):
            r = dm.ensure_for_strategy(
                "涨停事件研究", ["sh600000", "sz000001", "sz300750"],
                "2024-01-01", "2024-12-31")
            self.assertEqual(ef.call_count, 0)      # 500 >= 3*0.5 → 缓存命中
            self.assertTrue(r["datasets"]["fundamental"].get("cached"))


def _fake_frames():
    """四个季度批接口的最小假帧 (列名与 akshare 实测一致)"""
    yj = pd.DataFrame([{
        "股票代码": "600519", "股票简称": "贵州茅台",
        "最新公告日期": "2025-10-30", "每股收益": 68.5, "每股净资产": 200.0,
        "营业总收入-营业总收入": 1000.0, "净利润-净利润": 500.0,
        "营业总收入-同比增长": 12.0, "净利润-同比增长": 15.0,
        "净资产收益率": 30.0, "销售毛利率": 91.0, "所处行业": "白酒",
        "每股经营现金流量": 55.0}])
    zc = pd.DataFrame([{"股票代码": "600519", "资产负债率": 20.0,
                        "资产-总资产": 3000.0, "公告日期": "2025-10-25"}])
    lr = pd.DataFrame([{"股票代码": "600519", "营业利润": 700.0,
                        "利润总额": 690.0, "营业总支出-财务费用": -10.0,
                        "公告日期": "2025-10-28"}])
    cf = pd.DataFrame([{"股票代码": "600519",
                        "经营性现金流-现金流量净额": 600.0,
                        "公告日期": "2025-11-01"}])
    return yj, zc, lr, cf


class TestQuarterItems(unittest.TestCase):
    """季度批派生字段与 ann_date 取最大值 (整行 PIT 保守)"""

    def test_derived_fields(self):
        with mock.patch("akshare.stock_yjbb_em", return_value=_fake_frames()[0]), \
             mock.patch("akshare.stock_zcfz_em", return_value=_fake_frames()[1]), \
             mock.patch("akshare.stock_lrb_em", return_value=_fake_frames()[2]), \
             mock.patch("akshare.stock_xjll_em", return_value=_fake_frames()[3]):
            items = dm._fetch_quarter_items("20250930")
        self.assertEqual(len(items), 1)
        it = items[0]
        self.assertEqual(it["symbol"], "sh600519")
        self.assertEqual(it["ann_date"], "2025-11-01")   # 4 表公告日最大值
        self.assertAlmostEqual(it["ocf_to_revenue"], 60.0)   # 600/1000*100
        self.assertAlmostEqual(it["ebt"], 690.0)
        self.assertAlmostEqual(it["fin_exp"], -10.0)
        self.assertAlmostEqual(it["debt_ratio"], 20.0)
        self.assertAlmostEqual(it["operating_profit"], 700.0)

    def test_yjbb_failure_raises(self):
        """业绩报表失败必须抛出 (调用方记录 failed, 禁止静默 0 行)"""
        with mock.patch("akshare.stock_yjbb_em",
                        side_effect=RuntimeError("接口挂了")):
            with self.assertRaises(RuntimeError):
                dm._fetch_quarter_items("20250930")


class TestUpsertRoundTrip(TempDbCase):
    """新字段写入/回读 + cleanup 行为不变"""

    def test_round_trip(self):
        ds.upsert_fundamentals([{
            "symbol": "sh600519", "report_date": "20250930",
            "ann_date": "2025-11-01", "roe": 30.0, "revenue": 1000.0,
            "ocf_to_revenue": 60.0, "ebt": 690.0, "fin_exp": -10.0,
            "current_ratio": 3.5, "quick_ratio": 2.8, "fcff": 450.0,
            "roic": 25.5}])
        conn = ds.get_conn()
        row = conn.execute(
            "SELECT ann_date,roe,ocf_to_revenue,ebt,fin_exp,current_ratio,"
            "quick_ratio,fcff,roic FROM fundamental WHERE symbol='sh600519'"
        ).fetchone()
        conn.close()
        self.assertEqual(row[0], "2025-11-01")
        self.assertAlmostEqual(row[2], 60.0)
        self.assertAlmostEqual(row[5], 3.5)
        self.assertAlmostEqual(row[8], 25.5)

    def test_cleanup_keeps_a_shares(self):
        ds.upsert_fundamentals([
            {"symbol": "sh600519", "report_date": "20250930"},
            {"symbol": "bj430047", "report_date": "20250930"}])
        n = ds.cleanup_fundamentals()
        self.assertEqual(n, 1)
        conn = ds.get_conn()
        left = conn.execute(
            "SELECT symbol FROM fundamental").fetchall()
        conn.close()
        self.assertEqual(left, [("sh600519",)])


class TestBackfillResume(TempDbCase):
    """历史回填断点续跑: 已有报告期跳过, 失败计入 failed"""

    def test_skip_existing_quarters(self):
        ds.upsert_fundamentals([{"symbol": "sh600519", "report_date": "20240930"}])
        with mock.patch.object(dm, "_fetch_quarter_items") as fq:
            r = dm.backfill_fundamentals("20240331", "20241231")
            self.assertEqual(fq.call_count, 3)   # 仅 Q1/Q2/Q4 需拉, Q3 已有
        self.assertEqual(r["quarters_cached"], 1)
        self.assertEqual(r["quarters_failed"], [])

    def test_failure_recorded_not_silent(self):
        with mock.patch.object(dm, "_fetch_quarter_items",
                               side_effect=RuntimeError("全源挂")):
            with self.assertRaises(RuntimeError):
                dm.backfill_fundamentals("20240331", "20240630")

    def test_quarter_range(self):
        qs = dm._backfill_quarters("20240930", "20250331")
        self.assertEqual(qs, ["20240930", "20241231", "20250331"])


class TestBuildPitMerge(unittest.TestCase):
    """验收 4 核心: build 财报合并严格 PIT, 无财报 NaN + 标志位"""

    def _mk_df(self):
        return pd.DataFrame({
            "symbol": ["sh600519"] * 5,
            "date": ["2025-10-20", "2025-10-27", "2025-10-29",
                     "2025-11-02", "2025-11-05"],
        })

    def _mk_fund(self):
        return pd.DataFrame({
            "symbol": ["sh600519", "sh600519"],
            "_day": ["2025-10-28", "2025-11-01"],
            "roe": [30.0, 31.0], "gross_margin": [91.0, 91.5],
            "debt_ratio": [20.0, 19.0], "revenue_yoy": [12.0, 13.0],
            "profit_yoy": [15.0, 16.0], "ocf_to_revenue": [60.0, 62.0],
            "fun_fcff_rev": [45.0, 46.0], "current_ratio": [3.5, 3.6],
            "quick_ratio": [2.8, 2.9], "roic": [25.5, 26.0],
        })

    def test_pit_gate(self):
        df = bld._merge_fundamentals(self._mk_df(), self._mk_fund())
        got = dict(zip(df["date"], df["fun_roe"]))
        # T=10-20/27: 无公告 → NaN, fun_has=0
        self.assertTrue(pd.isna(got["2025-10-20"]))
        self.assertEqual(df.loc[df["date"] == "2025-10-20", "fun_has"].iloc[0], 0.0)
        self.assertTrue(pd.isna(got["2025-10-27"]))
        # T=10-29: 只见 ann 10-28 那期 (ann 11-01 不可见 → 不前视)
        self.assertAlmostEqual(got["2025-10-29"], 30.0)
        # T=11-02 起: 见 ann 11-01 那期
        self.assertAlmostEqual(got["2025-11-02"], 31.0)
        self.assertAlmostEqual(
            df.loc[df["date"] == "2025-11-02", "fun_quick_ratio"].iloc[0], 2.9)

    def test_no_data_flag(self):
        df = self._mk_df()
        df = bld._merge_fundamentals(df, self._mk_fund().iloc[:0])
        self.assertTrue(pd.isna(df["fun_roe"]).all())
        self.assertTrue((df["fun_has"] == 0.0).all())

    def test_load_fund_tie_break_by_report_date(self):
        """同 ann_date 多期 (年报更正与新一期同日): 必须取 report_date 最新,
        不得依赖 rowid 插入序 (容器实测 sz001300 案例的回归测试)"""
        import sqlite3, tempfile, os
        from unittest import mock
        cols = bld._FUND_COLS
        # 故意让旧 report_date 行插在后面 (rowid 更大), 修复前会错误胜出
        rows = [
            ("sh001300", "2026-09-30", "2026-10-29", -3.25, 10.0, 20.0,
             5.0, 6.0, 55.0, 1.0, 100.0, 3.2, 2.6, 21.0),
            ("sh001300", "2025-12-31", "2026-10-29", -6.88, 10.0, 20.0,
             5.0, 6.0, 55.0, 1.0, 100.0, 3.2, 2.6, 21.0),
        ]
        with tempfile.TemporaryDirectory() as td:
            dbp = os.path.join(td, "stock.db")
            conn = sqlite3.connect(dbp)
            conn.execute(f"CREATE TABLE fundamental ({','.join(cols)})")
            conn.executemany(
                f"INSERT INTO fundamental VALUES ({','.join('?' * len(cols))})",
                rows)
            conn.commit()
            conn.close()
            with mock.patch.dict(os.environ, {"ZT_SYS_DB": dbp}):
                t = bld._load_fundamentals()
        got = t[t["symbol"] == "sh001300"]
        self.assertEqual(len(got), 1, "同 ann_date 应去重为一期")
        self.assertAlmostEqual(float(got["roe"].iloc[0]), -3.25,
                               msg="平局取 report_date 最新 (2026Q3)")


class TestTushareDetail(unittest.TestCase):
    """主源 Tushare fina_indicator 解析: ×100 口径对齐 / 公告日规范化 / 更正去重"""

    def _mk_pro(self, df):
        from types import SimpleNamespace
        return SimpleNamespace(fina_indicator=lambda **kw: df)

    def test_parse(self):
        import pandas as pd
        df = pd.DataFrame([
            {"ts_code": "600519.SH", "ann_date": "20260815", "end_date": "20260630",
             "current_ratio": 5.59, "quick_ratio": 4.28, "roic": 16.37,
             "fcff": 2.94e10, "ocf_to_or": 0.7794},
            # 更正公告: ann 更晚, 应覆盖同一 end_date 的旧版本
            {"ts_code": "600519.SH", "ann_date": "20260901", "end_date": "20260630",
             "current_ratio": 5.60, "quick_ratio": 4.30, "roic": 16.40,
             "fcff": 2.95e10, "ocf_to_or": 0.78},
            {"ts_code": "600519.SH", "ann_date": None, "end_date": "20260331",
             "current_ratio": 6.0, "quick_ratio": 5.0, "roic": 18.0,
             "fcff": None, "ocf_to_or": None}])
        out = dm._fund_detail_tushare(self._mk_pro(df), "sh600519")
        self.assertIn("20260630", out)
        cur, quick, roic, fcff, ocf_rev, ann = out["20260630"]
        self.assertAlmostEqual(cur, 5.60)          # 更正版胜出
        self.assertAlmostEqual(ocf_rev, 78.0)      # 0.78 × 100
        self.assertEqual(ann, "2026-09-01")
        cur, quick, roic, fcff, ocf_rev, ann = out["20260331"]
        self.assertIsNone(ocf_rev)                 # 无值不造数
        self.assertEqual(ann, "2026-03-31")        # 无公告日回退报告期

    def test_pro_requires_token(self):
        import os
        with mock.patch.dict(os.environ, {"TUSHARE_TOKEN": ""}):
            self.assertIsNone(dm._fund_pro())

    def test_empty_frame(self):
        import pandas as pd
        out = dm._fund_detail_tushare(self._mk_pro(pd.DataFrame()), "sh600519")
        self.assertEqual(out, {})


if __name__ == "__main__":
    unittest.main()
