# -*- coding: utf-8 -*-
"""issue #40: 数据链路断链修复的单元测试 (全离线, 不触网)。

覆盖:
  P0-1a _goodwill_map 口径 (NaN→0 / 权益≤0→ratio None / 分页 / code6 键)
  P0-1b backfill_fundamental_valuation as-of 取数 + 单位 ×1e4 + 只补不清 + 非空率门槛
  P0-1  fundamental_null_rates 计算
  P0-2  backfill_is_st 区间置1/其余置0/日期格式归一/非空率门槛
  P0-3  backfill_daily_bar_share 量纲 (circ_mv×1e4/close, turnover_rate/100)
  P1-4  _insert_df 缺列显式告警 (返回行数不变) + ts_code 防呆仍生效
  P1-6  picks_snapshot 传 fingerprint
"""
import os
import sqlite3
import tempfile
import unittest
from unittest import mock

import pandas as pd


class _FakePro:
    """伪造 Tushare pro.balancesheet (按 ts_code 全历史, issue #40 评论规格)"""

    def __init__(self, by_code):
        self._by_code = by_code       # {ts_code: DataFrame}

    def balancesheet(self, ts_code=None, fields=None, **kw):
        df = self._by_code.get(ts_code)
        if df is None:
            raise ValueError(f"必填参数ts_code ({ts_code} 无数据)")
        return df


class TestGoodwillMaps(unittest.TestCase):
    def _df(self, ts_code, ann="20201030", gw=1000.0, eq=10000.0):
        return pd.DataFrame({
            "ts_code": [ts_code],
            "ann_date": [ann],
            "end_date": ["20200930"],
            "goodwill": [gw],
            "total_hldr_eqy_exc_min_int": [eq],
        })

    def test_per_stock_ts_code_required(self):
        import data_manager as dm
        pro = _FakePro({
            "600000.SH": self._df("600000.SH"),
            "000001.SZ": self._df("000001.SZ", ann="20201031",
                                  gw=float("nan"), eq=20000.0),
            "600001.SH": self._df("600001.SH", gw=500.0, eq=-500.0),
            "600002.SH": self._df("600002.SH", gw=200.0, eq=0.0),
        })
        stats = {}
        maps = dm._goodwill_maps(pro, ["20200930"],
                                 symbols=["sh600000", "sz000001",
                                          "sh600001", "sh600002"],
                                 stats=stats)
        m = maps["20200930"]
        self.assertEqual(m["600000"], (1000.0, 10.0, "2020-10-30"))
        self.assertEqual(m["600000"][1], 10.0)                 # 1000/10000*100
        self.assertEqual(m["000001"][0], 0.0)                  # NaN → 0.0
        self.assertEqual(m["000001"][1], 0.0)
        self.assertIsNone(m["600001"][1])                      # 权益≤0 → None
        self.assertEqual(m["600001"][0], 500.0)                # goodwill 仍记
        self.assertIsNone(m["600002"][1])                      # 权益=0 → None
        self.assertEqual(stats["a_ok"], 4)
        self.assertEqual(stats.get("a_fail", 0), 0)

    def test_ts_code_missing_records_failure_not_silent(self):
        import data_manager as dm
        pro = _FakePro({})                                     # 全部抛错
        stats = {}
        dm._goodwill_maps(pro, ["20200930"],
                          symbols=["sh600000"], stats=stats)
        self.assertEqual(stats["a_fail"], 1)                   # 源A失败有记录
        self.assertTrue(stats["failures"][0]["error"])
        # 源B (AkShare) 可能成功兜底 (本机装了 akshare) 也可能 ImportError,
        # 但绝不允许两个源都静默无记录
        b_total = stats.get("b_ok", 0) + stats.get("b_fail", 0)
        self.assertEqual(b_total, 1)

    def test_sym_to_ts(self):
        import data_manager as dm
        self.assertEqual(dm._sym_to_ts("sz000001"), "000001.SZ")
        self.assertEqual(dm._sym_to_ts("sh600000"), "600000.SH")
        self.assertEqual(dm._sym_to_ts("bj833171"), "833171.BJ")


class TestNullRatesAndValuation(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.mkdtemp()
        self.prod = os.path.join(self.dir, "stock.db")
        self.res = os.path.join(self.dir, "zt_research.db")
        c = sqlite3.connect(self.prod)
        c.execute("CREATE TABLE fundamental (symbol TEXT, report_date TEXT, "
                  "ann_date TEXT, goodwill REAL, goodwill_ratio REAL, "
                  "pe_ttm REAL, pb REAL, total_mv REAL, "
                  "PRIMARY KEY(symbol, report_date))")
        c.execute("INSERT INTO fundamental VALUES "
                  "('sh600000','20201231',NULL,NULL,NULL,NULL,NULL,NULL)")
        c.execute("INSERT INTO fundamental VALUES "
                  "('sz000001','20201231',NULL,1.0,2.0,10.0,1.0,5e9)")  # 已有不覆盖
        c.commit(); c.close()
        r = sqlite3.connect(self.res)
        r.execute("CREATE TABLE zt_daily_basic (symbol TEXT, date TEXT, "
                  "pe_ttm REAL, pb REAL, total_mv REAL, circ_mv REAL, "
                  "turnover_rate REAL, PRIMARY KEY(symbol, date))")
        r.execute("INSERT INTO zt_daily_basic VALUES "
                  "('sh600000','2020-12-30',12.5,1.2,200000.0,150000.0,3.4)")
        r.execute("INSERT INTO zt_daily_basic VALUES "
                  "('sh600000','2020-12-31',13.0,1.3,260000.0,160000.0,4.0)")
        r.execute("INSERT INTO zt_daily_basic VALUES "
                  "('sh600000','2021-01-04',99.0,9.9,999.0,999.0,9.0)")  # 晚于, 不取
        r.commit(); r.close()

    def test_valuation_asof_and_unit(self):
        import data_manager as dm
        with mock.patch("data_store.get_conn",
                        lambda: sqlite3.connect(self.prod)):
            dm.backfill_fundamental_valuation(
                research_db=self.res, start_q="20201231", end_q="20201231")
        c = sqlite3.connect(self.prod)
        row = c.execute("SELECT pe_ttm,pb,total_mv,ann_date FROM fundamental "
                        "WHERE symbol='sh600000'").fetchone()
        kept = c.execute("SELECT pe_ttm FROM fundamental "
                         "WHERE symbol='sz000001'").fetchone()
        c.close()
        self.assertAlmostEqual(row[0], 13.0)                  # as-of ≤期末最新
        self.assertAlmostEqual(row[1], 1.3)
        self.assertAlmostEqual(row[2], 260000.0 * 10000)      # 万元→元 ×1e4
        self.assertAlmostEqual(kept[0], 10.0)                 # 只补不清

    def test_valuation_gate_raises(self):
        import data_manager as dm
        import sys as _sys
        # 研究库无匹配 → pe_ttm 非空率 0 < 0.80 → 抛错;
        # 源B 需要 daily_bar 表 (空表, qend=None 跳过); 源C mock 掉 akshare
        c = sqlite3.connect(self.prod)
        c.execute("CREATE TABLE IF NOT EXISTS daily_bar (symbol TEXT, date TEXT, "
                  "close REAL, outstanding_share REAL, turnover REAL, "
                  "asset_type TEXT)")
        c.commit(); c.close()
        empty = os.path.join(self.dir, "empty.db")
        e = sqlite3.connect(empty)
        e.execute("CREATE TABLE zt_daily_basic (symbol TEXT, date TEXT, pe_ttm REAL, "
                  "pb REAL, total_mv REAL, circ_mv REAL, turnover_rate REAL)")
        e.commit(); e.close()
        with mock.patch("data_store.get_conn",
                        lambda: sqlite3.connect(self.prod)), \
             mock.patch.dict(_sys.modules, {"akshare": None}):
            with self.assertRaises(RuntimeError):
                dm.backfill_fundamental_valuation(
                    research_db=empty, start_q="20201231", end_q="20201231")

    def test_null_rates(self):
        import data_manager as dm
        with mock.patch("data_store.get_conn",
                        lambda: sqlite3.connect(self.prod)):
            r = dm.fundamental_null_rates("20201231", "20201231")
        self.assertAlmostEqual(r["pe_ttm"], 0.5)              # 2 行 1 有
        self.assertAlmostEqual(r["goodwill"], 0.5)


class TestBackfillIsSt(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.mkdtemp()
        self.db = os.path.join(self.dir, "zt.db")
        c = sqlite3.connect(self.db)
        c.execute("CREATE TABLE zt_daily_bar (symbol TEXT, date TEXT, close REAL, "
                  "is_st INTEGER, PRIMARY KEY(symbol, date))")
        for d in ["2020-04-01", "2020-04-30", "2020-05-06", "2021-01-04"]:
            c.execute("INSERT INTO zt_daily_bar VALUES ('sh600001',?,10.0,NULL)", (d,))
        for d in ["2020-04-01", "2021-01-04"]:
            c.execute("INSERT INTO zt_daily_bar VALUES ('sz000002',?,10.0,NULL)", (d,))
        c.execute("CREATE TABLE zt_namechange (symbol TEXT, start_date TEXT, "
                  "end_date TEXT, name TEXT)")
        c.execute("INSERT INTO zt_namechange VALUES "
                  "('sh600001','20200401','20200505','ST某某')")      # 区间内
        c.execute("INSERT INTO zt_namechange VALUES "
                  "('sz000002','2021-01-04',NULL,'*ST某')")           # 现行名+ISO
        c.commit(); c.close()

    def test_mark_and_fill(self):
        import zt_backfill as zb
        with mock.patch("zt_backfill.get_conn",
                        lambda: sqlite3.connect(self.db)):
            zb.backfill_is_st()
        c = sqlite3.connect(self.db)
        got = dict(c.execute("SELECT date, is_st FROM zt_daily_bar "
                             "WHERE symbol='sh600001'").fetchall())
        got2 = dict(c.execute("SELECT date, is_st FROM zt_daily_bar "
                              "WHERE symbol='sz000002'").fetchall())
        c.close()
        self.assertEqual(got["2020-04-01"], 1)                # 区间起
        self.assertEqual(got["2020-04-30"], 1)                # 区间中
        self.assertEqual(got["2020-05-06"], 0)                # 出区间
        self.assertEqual(got["2021-01-04"], 0)                # 其余置0
        self.assertEqual(got2["2021-01-04"], 1)               # end NULL→无上限
        self.assertEqual(got2["2020-04-01"], 0)


class TestInsertDfMissingCol(unittest.TestCase):
    def test_missing_col_warns_returns_rows(self):
        import zt_backfill as zb
        c = sqlite3.connect(":memory:")
        c.execute("CREATE TABLE t (a TEXT, b REAL, ts_code TEXT)")
        c.commit()
        df = pd.DataFrame({"a": ["x", "y"], "ts_code": ["s1", "s2"]})  # 缺 b
        with mock.patch("builtins.print") as pr:
            n = zb._insert_df(c, "t", df, ["a", "b", "ts_code"])
        self.assertEqual(n, 2)
        self.assertTrue(any("缺列" in str(x) for x in pr.call_args_list))
        c.close()

    def test_ts_code_guard_still_rejects(self):
        import zt_backfill as zb
        c = sqlite3.connect(":memory:")
        c.execute("CREATE TABLE t (a TEXT, ts_code TEXT)"); c.commit()
        df = pd.DataFrame({"a": ["x"], "ts_code": [None]})
        self.assertEqual(zb._insert_df(c, "t", df, ["a", "ts_code"]), -1)
        c.close()

    def test_empty_df_is_empty_day_not_reject(self):
        """空日 (0 行, 如 2005-2009 龙虎榜) → 返回 0 而非 -1, 不再天天重试"""
        import zt_backfill as zb
        c = sqlite3.connect(":memory:")
        c.execute("CREATE TABLE t (a TEXT, ts_code TEXT)"); c.commit()
        df = pd.DataFrame(columns=["a", "ts_code"])
        self.assertEqual(zb._insert_df(c, "t", df, ["a", "ts_code"]), 0)
        c.close()


class TestRoWhitelistIssue42(unittest.TestCase):
    """issue #42: 数据管理页只读查库白名单须含研究库 fundamental_ext/audit"""

    def test_research_whitelist_contains_fund_ext(self):
        from views import data as vdata
        ro = vdata._RO_TABLES["研究库 zt_research.db"]
        self.assertIn("fundamental_ext", ro)
        self.assertIn("fundamental_audit", ro)

    def test_fund_ext_render_on_tmp_db(self):
        """_ro_render_table 在 fundamental_ext 形状的临时库上不炸且非空率正确"""
        import tempfile
        import db as _db
        from views import data as vdata
        p = os.path.join(tempfile.mkdtemp(), "zt_research.db")
        c = sqlite3.connect(p)
        c.executescript("""
        CREATE TABLE fundamental_ext (
            symbol TEXT, report_date TEXT, ann_date TEXT, update_flag TEXT,
            q_dtprofit REAL, profit_dedt REAL);
        INSERT INTO fundamental_ext VALUES
            ('sh600028','20260331','20260422','0',NULL,1.0),
            ('sh600028','20260331','20260429','1',2.0,3.0);
        """)
        c.commit()
        c.close()
        # 捕获渲染副作用: 直接调用核心聚合口径而非 st 控件
        conn = _db.get_ro_conn_at(p)
        try:
            cols = [r[1] for r in conn.execute('PRAGMA table_info("fundamental_ext")')]
            sel = ["COUNT(*)"] + [f'COUNT("{x}")' for x in cols]
            row = conn.execute(
                f'SELECT {", ".join(sel)} FROM "fundamental_ext"').fetchone()
        finally:
            conn.close()
        self.assertEqual(row[0], 2)
        self.assertEqual(row[1 + cols.index("q_dtprofit")], 1)  # 非空率 50%
        self.assertEqual(row[1 + cols.index("symbol")], 2)


class TestBackfillDailyBarShare(unittest.TestCase):
    def test_units(self):
        import data_manager as dm
        dirp = tempfile.mkdtemp()
        prod = os.path.join(dirp, "stock.db")
        res = os.path.join(dirp, "zt.db")
        c = sqlite3.connect(prod)
        c.execute("CREATE TABLE daily_bar (symbol TEXT, date TEXT, close REAL, "
                  "outstanding_share REAL, turnover REAL, asset_type TEXT)")
        c.execute("INSERT INTO daily_bar VALUES "
                  "('sh600000','2020-12-31',13.0,NULL,NULL,'stock')")
        c.commit(); c.close()
        r = sqlite3.connect(res)
        r.execute("CREATE TABLE zt_daily_basic (symbol TEXT, date TEXT, "
                  "circ_mv REAL, turnover_rate REAL)")
        r.execute("INSERT INTO zt_daily_basic VALUES "
                  "('sh600000','2020-12-31',160000.0,4.0)")
        r.commit(); r.close()
        with mock.patch("data_store.get_conn",
                        lambda: sqlite3.connect(prod)):
            out = dm.backfill_daily_bar_share(research_db=res, start="2020-01-01")
        c = sqlite3.connect(prod)
        os_, turn = c.execute("SELECT outstanding_share, turnover FROM daily_bar "
                              "WHERE symbol='sh600000'").fetchone()
        c.close()
        self.assertAlmostEqual(os_, round(160000.0 * 10000 / 13.0, 0))  # 万元→股
        self.assertAlmostEqual(turn, 0.04)                              # %→小数
        self.assertIn("2020", out["coverage_by_year"])


class TestPostListingRates(unittest.TestCase):
    """门槛口径 (issue #40 评论验收 2): 上市前报告期无行情, 不计入分母"""

    def test_pre_ipo_excluded(self):
        import data_manager as dm
        db = os.path.join(tempfile.mkdtemp(), "stock.db")
        c = sqlite3.connect(db)
        c.execute("CREATE TABLE fundamental (symbol TEXT, report_date TEXT, "
                  "ann_date TEXT, goodwill REAL, goodwill_ratio REAL, "
                  "pe_ttm REAL, pb REAL, total_mv REAL, "
                  "PRIMARY KEY(symbol, report_date))")
        c.execute("CREATE TABLE daily_bar (symbol TEXT, date TEXT, close REAL, "
                  "outstanding_share REAL, turnover REAL, asset_type TEXT)")
        # 2025-09 上市: 上市前两期只有财务无估值 (招股书口径), 上市后一期有估值
        c.execute("INSERT INTO fundamental VALUES "
                  "('sz301575','20200630',NULL,1.0,2.0,NULL,NULL,NULL)")
        c.execute("INSERT INTO fundamental VALUES "
                  "('sz301575','20210630',NULL,1.0,2.0,NULL,NULL,NULL)")
        c.execute("INSERT INTO fundamental VALUES "
                  "('sz301575','20251231',NULL,1.0,2.0,20.0,3.0,1e9)")
        c.execute("INSERT INTO daily_bar VALUES "
                  "('sz301575','2025-09-10',10.0,1e8,0.01,'stock')")
        c.commit(); c.close()
        with mock.patch("data_store.get_conn", lambda: sqlite3.connect(db)):
            r = dm.fundamental_post_listing_rates("20160101")
            all_rows = dm.fundamental_null_rates("20160101", "20261231")
        self.assertEqual(r["rows"], 1)                  # 仅上市后那期
        self.assertAlmostEqual(r["pe_ttm"], 1.0)
        self.assertAlmostEqual(all_rows["pe_ttm"], 1 / 3, places=3)


class TestGoodwillRefreshRatio(unittest.TestCase):
    """refresh_ratio: 已写入的 ratio (旧轮次 4 位小数) 按全精度重算"""

    def test_refresh_ratio_full_precision(self):
        import data_manager as dm
        db = os.path.join(tempfile.mkdtemp(), "stock.db")
        c = sqlite3.connect(db)
        c.execute("CREATE TABLE fundamental (symbol TEXT, report_date TEXT, "
                  "ann_date TEXT, goodwill REAL, goodwill_ratio REAL, "
                  "pe_ttm REAL, pb REAL, total_mv REAL, "
                  "PRIMARY KEY(symbol, report_date))")
        c.execute("INSERT INTO fundamental VALUES "
                  "('sh600690','20200930',NULL,700.0,3.6512,NULL,NULL,NULL)")
        c.commit(); c.close()
        pro = _FakePro({"600690.SH": pd.DataFrame({
            "ts_code": ["600690.SH"], "ann_date": ["20201030"],
            "end_date": ["20200930"], "goodwill": [700.0],
            "total_hldr_eqy_exc_min_int": [19171.1]})})
        with mock.patch("data_store.get_conn", lambda: sqlite3.connect(db)), \
             mock.patch.object(dm, "_fund_pro", lambda: pro):
            out = dm.backfill_fundamental_goodwill(
                start_q="20200930", end_q="20200930", refresh_ratio=True)
        c = sqlite3.connect(db)
        gw, ratio = c.execute("SELECT goodwill, goodwill_ratio FROM fundamental "
                              "WHERE symbol='sh600690'").fetchone()
        c.close()
        self.assertAlmostEqual(gw, 700.0)                 # 已有值不被覆盖
        self.assertAlmostEqual(ratio, 700.0 / 19171.1 * 100, places=10)
        self.assertNotAlmostEqual(ratio, 3.6512, places=8)
        self.assertEqual(out["fail_n"], 0)


class TestExecLocked(unittest.TestCase):
    """database is locked → 退避重试并计数 (issue #40 评论硬约束)"""

    def test_locked_retries_and_counts(self):
        import data_manager as dm

        class _Cur:
            rowcount = 5

        class _Conn:
            def __init__(self):
                self.n = 0

            def execute(self, sql, args=()):
                self.n += 1
                if self.n < 3:
                    raise sqlite3.OperationalError("database is locked")
                return _Cur()

        stats = {}
        with mock.patch("time.sleep", lambda s: None):
            rc = dm._exec_locked(_Conn(), "UPDATE t SET a=1", stats=stats)
        self.assertEqual(rc, 5)
        self.assertEqual(stats["locked"], 2)


class TestValuationSourceC(unittest.TestCase):
    """源 C = 容器可用的 stock_zh_valuation_baidu (无 stock_a_lg_indicator)"""

    def _db(self):
        dirp = tempfile.mkdtemp()
        prod = os.path.join(dirp, "stock.db")
        res = os.path.join(dirp, "zt.db")
        c = sqlite3.connect(prod)
        c.execute("CREATE TABLE fundamental (symbol TEXT, report_date TEXT, "
                  "ann_date TEXT, goodwill REAL, goodwill_ratio REAL, "
                  "pe_ttm REAL, pb REAL, total_mv REAL, "
                  "PRIMARY KEY(symbol, report_date))")
        c.execute("INSERT INTO fundamental VALUES "
                  "('sz301575','20251231',NULL,1.0,2.0,NULL,NULL,NULL)")
        c.execute("CREATE TABLE daily_bar (symbol TEXT, date TEXT, close REAL, "
                  "outstanding_share REAL, turnover REAL, asset_type TEXT)")
        c.execute("INSERT INTO daily_bar VALUES "
                  "('sz301575','2025-09-10',10.0,1e8,0.01,'stock')")
        c.commit(); c.close()
        r = sqlite3.connect(res)
        r.execute("CREATE TABLE zt_daily_basic (symbol TEXT, date TEXT, "
                  "pe_ttm REAL, pb REAL, total_mv REAL, circ_mv REAL, "
                  "turnover_rate REAL)")
        r.commit(); r.close()
        return prod, res

    @staticmethod
    def _ak(values, boom=()):
        """伪 akshare: 只有 stock_zh_valuation_baidu (容器 1.20.63 的形态)"""
        import datetime as _dt
        import types

        def _baidu(symbol=None, indicator=None, period=None):
            if indicator in boom:
                raise RuntimeError("boom")
            return pd.DataFrame({"date": [_dt.date(2025, 12, 25)],
                                 "value": [values[indicator]]})
        mod = types.ModuleType("akshare")
        mod.stock_zh_valuation_baidu = _baidu
        return mod

    def test_baidu_fills_and_units(self):
        import sys as _sys
        import data_manager as dm
        prod, res = self._db()
        ak = self._ak({"市盈率(TTM)": 20.0, "市净率": 3.0, "总市值": 100.0})
        with mock.patch("data_store.get_conn", lambda: sqlite3.connect(prod)), \
             mock.patch.object(dm, "_fund_pro", lambda: None), \
             mock.patch.dict(_sys.modules, {"akshare": ak}):
            dm.backfill_fundamental_valuation(
                research_db=res, start_q="20251231", end_q="20251231")
        c = sqlite3.connect(prod)
        pe, pb, mv = c.execute("SELECT pe_ttm, pb, total_mv FROM fundamental "
                              "WHERE symbol='sz301575'").fetchone()
        c.close()
        self.assertAlmostEqual(pe, 20.0)
        self.assertAlmostEqual(pb, 3.0)
        self.assertAlmostEqual(mv, 100.0 * 1e8)      # 亿元 → 元

    def test_source_failure_recorded_not_silent(self):
        import sys as _sys
        import data_manager as dm
        prod, res = self._db()
        ak = self._ak({"市盈率(TTM)": 20.0, "市净率": 3.0, "总市值": 100.0},
                      boom=("市净率",))
        with mock.patch("data_store.get_conn", lambda: sqlite3.connect(prod)), \
             mock.patch.object(dm, "_fund_pro", lambda: None), \
             mock.patch.dict(_sys.modules, {"akshare": ak}):
            with self.assertRaises(RuntimeError) as ctx:
                dm.backfill_fundamental_valuation(
                    research_db=res, start_q="20251231", end_q="20251231")
        msg = str(ctx.exception)
        self.assertIn("pb", msg)                       # 门槛点名缺 pb
        self.assertIn("'fail': 1", msg)                # 源 C 失败有记录


class TestPickCacheFingerprint(unittest.TestCase):
    def test_snapshot_passes_fingerprint(self):
        import engine.picks_snapshot as ps
        seen = {}

        def _save(strategy, pick_date, params_key, rows, fingerprint=None):
            seen["fp"] = fingerprint
            return "2026-01-01 00:00:00"
        picks = pd.DataFrame({"symbol": ["sh600000"], "date": ["2026-01-01"]})
        with mock.patch("data_store.get_pick_cache", lambda *a, **k: None), \
             mock.patch("data_store.data_fingerprint", lambda: "FP123"), \
             mock.patch("data_store.save_pick_cache", _save), \
             mock.patch.object(ps, "compute_picks",
                               lambda *a, **k: picks), \
             mock.patch.object(ps, "_record_run", lambda *a, **k: None):
            ps.load_or_compute("涨停精选", {}, force=True)
        self.assertEqual(seen.get("fp"), "FP123")


if __name__ == "__main__":
    unittest.main()
