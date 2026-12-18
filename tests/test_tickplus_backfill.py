"""TickPlus 按日全市场日线快补测试

覆盖:
  1. tickplus_update_daily: 量纲换算 (手→股)、代码→symbol 映射、only 过滤、坏行跳过
  2. 无 token / 接口异常 / 接口返回错误 dict → 返回 0, 不写库
  3. _tickplus_fill_small_gaps: 小缺口按日期调用、大缺口跳过、无缺口返回 0
  4. ensure_bars: bulk 补齐后重新规划, 不再走逐只路径; bulk 为 0 时走原路径

运行: py -3.13 -m unittest discover -s tests -p "test_tickplus_backfill.py"
"""
import os
import shutil
import sys
import tempfile
import unittest
from unittest import mock

import pandas as pd

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)

import data_manager as dm  # noqa: E402
import data_store as ds  # noqa: E402
import db
import downloaders


def _tp_rows():
    """TickPlus 按日全市场返回样例: 2 只 ETF + 2 只股票 + 1 只北交所(跳过) + 坏行"""
    return [
        {"t": "2026-12-01 00:00:00", "code": "510500", "o": 6.5, "c": 6.6,
         "h": 6.7, "l": 6.4, "v": 1000.0, "a": 6600000.0, "pc": 6.59},
        {"t": "2026-12-01 00:00:00", "code": "159915", "o": 3.2, "c": 3.3,
         "h": 3.3, "l": 3.1, "v": 500.0, "a": 1650000.0, "pc": 3.28},
        {"t": "2026-12-01 00:00:00", "code": "600519", "o": 1400.0, "c": 1410.0,
         "h": 1420.0, "l": 1390.0, "v": 3000.0, "a": 4.23e9, "pc": 1405.0},
        {"t": "2026-12-01 00:00:00", "code": "000001", "o": 12.0, "c": 12.1,
         "h": 12.2, "l": 11.9, "v": 8000.0, "a": 9.68e8, "pc": 12.2},
        {"t": "2026-12-01 00:00:00", "code": "430047", "o": 1.0, "c": 1.1,
         "h": 1.1, "l": 1.0, "v": 100.0, "a": 110.0, "pc": 1.0},   # 北交所跳过
        {"t": "2026-12-01 00:00:00", "code": "abc", "o": 1.0, "c": 1.0,
         "h": 1.0, "l": 1.0, "v": 1.0, "a": 1.0, "pc": 1.0},        # 坏行跳过
    ]


class TestTickplusUpdateDaily(unittest.TestCase):
    def _run(self, rows, kind="etf", only=None):
        """跑 tickplus_update_daily, 捕获 upsert_bars_batch / coverage_set 调用"""
        with mock.patch.dict(os.environ, {"TICKPLUS_TOKEN": "t"}), \
                mock.patch("tickplus.scripts.api.BasicApi.getUpdateDayKline",
                           return_value=rows), \
                mock.patch.object(ds, "upsert_bars_batch",
                                  side_effect=lambda buckets, asset_type="stock":
                                  sum(len(v) for v in buckets.values())
                                  ) as m_upsert, \
                mock.patch.object(ds, "coverage_set_batch") as m_cov:
            n = ds.tickplus_update_daily("2026-12-01", kind, only=only)
        return n, m_upsert, m_cov

    def test_etf_mapping_and_volume_scale(self):
        """ETF: 5→sh / 1→sz, volume 手→股(×100), amount 原样"""
        n, m_up, _ = self._run(_tp_rows(), kind="etf")
        self.assertEqual(n, 2)   # 只有 2 只 ETF (股票/北交所/坏行都排除)
        buckets = m_up.call_args.args[0]
        self.assertEqual(set(buckets), {"sh510500", "sz159915"})
        rec = buckets["sh510500"][0]
        self.assertEqual(rec["volume"], 1000.0 * 100)   # 手→股
        self.assertEqual(rec["amount"], 6600000.0)      # 元原样
        self.assertEqual(rec["close"], 6.6)
        self.assertEqual(m_up.call_args.kwargs.get("asset_type"), "etf")  # asset_type=kind

    def test_stock_mapping(self):
        """股票: 6→sh / 0,3→sz, 北交所跳过"""
        n, m_up, _ = self._run(_tp_rows(), kind="stock")
        self.assertEqual(n, 2)
        self.assertEqual(set(m_up.call_args.args[0]), {"sh600519", "sz000001"})

    def test_only_filter(self):
        """only 集合外的标的不写"""
        n, m_up, _ = self._run(_tp_rows(), kind="etf", only={"sh510500"})
        self.assertEqual(n, 1)
        self.assertEqual(set(m_up.call_args.args[0]), {"sh510500"})

    def test_no_token_returns_zero(self):
        """无 token: 不发网络、不写库"""
        with mock.patch.dict(os.environ, {}, clear=False), \
                mock.patch.dict(sys.modules, {"dotenv": None}), \
                mock.patch("tickplus.scripts.api.BasicApi.getUpdateDayKline") as m_api:
            os.environ.pop("TICKPLUS_TOKEN", None)
            self.assertEqual(ds.tickplus_update_daily("2026-12-01", "etf"), 0)
            m_api.assert_not_called()

    def test_api_error_returns_zero(self):
        """接口异常: 返回 0 (调用方回退逐只路径)"""
        with mock.patch.dict(os.environ, {"TICKPLUS_TOKEN": "t"}), \
                mock.patch("tickplus.scripts.api.BasicApi.getUpdateDayKline",
                           side_effect=RuntimeError("boom")), \
                mock.patch.object(ds, "upsert_bars_batch") as m_up:
            self.assertEqual(ds.tickplus_update_daily("2026-12-01", "etf"), 0)
            m_up.assert_not_called()

    def test_error_dict_response_returns_zero(self):
        """issue #23: 接口被拒时 SDK 返回错误 dict 而非抛异常。

        旧代码直接 `for r in rows` 会迭代到 dict 的键 (str), 崩在
        `'str' object has no attribute 'get'`, 整个 daily_bar 任务失败。
        """
        resp = {"code": -1, "message": "token=abcdef123456,无该接口请求权限。",
                "data": None}
        with mock.patch.dict(os.environ, {"TICKPLUS_TOKEN": "t"}), \
                mock.patch("tickplus.scripts.api.BasicApi.getUpdateDayKline",
                           return_value=resp), \
                mock.patch.object(ds, "upsert_bars_batch") as m_up:
            self.assertEqual(ds.tickplus_update_daily("2026-12-01", "etf"), 0)
            m_up.assert_not_called()

    def test_str_response_returns_zero(self):
        """返回字符串同样降级为 0, 不崩"""
        with mock.patch.dict(os.environ, {"TICKPLUS_TOKEN": "t"}), \
                mock.patch("tickplus.scripts.api.BasicApi.getUpdateDayKline",
                           return_value="internal error"), \
                mock.patch.object(ds, "upsert_bars_batch") as m_up:
            self.assertEqual(ds.tickplus_update_daily("2026-12-01", "etf"), 0)
            m_up.assert_not_called()

    def test_err_reason_redacts_token(self):
        """可读原因保留 code/message, 但 token 必须脱敏 (issue #23 验收 7)"""
        r = downloaders._tp_err_reason(
            {"code": -1, "message": "token=a2d5ee87f608,无该接口请求权限。"})
        self.assertIn("code=-1", r)
        self.assertIn("无该接口请求权限", r)
        self.assertIn("token=***", r)
        self.assertNotIn("a2d5ee87f608", r)


class TestTickplusFillSmallGaps(unittest.TestCase):
    def test_small_gap_calls_bulk_per_day(self):
        """缺口 3 个交易日: 每日期 etf+stock 各一次调用"""
        plan = {("2026-11-28", "2026-12-01"): ["sh510500", "sz000001"]}
        with mock.patch.object(dm, "trading_days",
                               return_value=["2026-11-30", "2026-12-01"]), \
                mock.patch.object(downloaders, "tickplus_update_daily",
                                  side_effect=lambda *a, **k: 10) as m_tp:
            rows = dm._tickplus_fill_small_gaps(["sh510500"], plan)
        self.assertEqual(rows, 40)     # 2 天 × (etf+stock) × 10
        self.assertEqual(m_tp.call_count, 4)

    def test_large_gap_skipped(self):
        """缺口 >12 个交易日: 不调 TickPlus (历史缺口走逐只路径)"""
        plan = {("2020-01-01", "2026-12-01"): ["sh510500"]}
        with mock.patch.object(dm, "trading_days",
                               return_value=[f"2026-11-{d:02d}" for d in range(1, 30)]), \
                mock.patch.object(downloaders, "tickplus_update_daily") as m_tp:
            rows = dm._tickplus_fill_small_gaps(["sh510500"], plan)
        self.assertEqual(rows, 0)
        m_tp.assert_not_called()

    def test_empty_plan_returns_zero(self):
        self.assertEqual(dm._tickplus_fill_small_gaps([], {}), 0)


class TestCoverageSetBatch(unittest.TestCase):
    """coverage_set_batch: 单事务读-合-写, 区间取 min/max、rows 累加"""

    def setUp(self):
        import sqlite3
        import tempfile
        fd, self.path = tempfile.mkstemp(suffix=".db")
        os.close(fd)
        conn = sqlite3.connect(self.path)
        conn.execute("CREATE TABLE data_coverage (dataset TEXT, symbol TEXT, "
                     "start_date TEXT, end_date TEXT, rows INTEGER, "
                     "updated_at TEXT, PRIMARY KEY (dataset, symbol))")
        conn.commit()
        conn.close()
        self._patch = mock.patch.object(db, "DB_PATH", self.path)
        self._patch.start()

    def tearDown(self):
        self._patch.stop()
        os.unlink(self.path)

    def _read(self, sym):
        import sqlite3
        conn = sqlite3.connect(self.path)
        row = conn.execute("SELECT start_date, end_date, rows FROM data_coverage "
                           "WHERE dataset='daily_bar' AND symbol=?", (sym,)).fetchone()
        conn.close()
        return row

    def test_insert_new_and_merge_existing(self):
        """新标的直接写; 已有区间取 min/max 合并, rows 累加"""
        ds.coverage_set_batch("daily_bar", {"sh510500": ("2026-11-30", "2026-11-30", 1)})
        ds.coverage_set_batch("daily_bar", {"sh510500": ("2026-11-26", "2026-12-01", 5),
                                            "sz159915": ("2026-12-01", "2026-12-01", 1)})
        self.assertEqual(self._read("sh510500"), ("2026-11-26", "2026-12-01", 6))
        self.assertEqual(self._read("sz159915"), ("2026-12-01", "2026-12-01", 1))

    def test_empty_updates_returns_zero(self):
        self.assertEqual(ds.coverage_set_batch("daily_bar", {}), 0)


class TestEnsureBarsBulk(unittest.TestCase):
    def test_bulk_fills_then_replan_empty(self):
        """bulk 补齐 → 重新规划为空 → 直接返回 bulk 行数, 不走逐只路径"""
        p1 = {"plan": {("2026-11-28", "2026-12-01"): ["sh510500"]}, "skipped": 5, "total": 6}
        p2 = {"plan": {}, "skipped": 6, "total": 6}
        with mock.patch.object(dm, "plan_bars", side_effect=[p1, p2]), \
                mock.patch.object(dm, "_gm_fill_gaps", return_value=(0, p1["plan"])), \
                mock.patch.object(dm, "_tickplus_fill_small_gaps",
                                  return_value=42) as m_bulk, \
                mock.patch.object(downloaders, "download_etf_one") as m_dl, \
                mock.patch.object(downloaders, "download_batch") as m_batch:
            r = dm.ensure_bars(["sh510500"], "2026-11-28", "2026-12-01")
        self.assertEqual(r, {"downloaded": 0, "rows": 42, "skipped": 6})
        m_bulk.assert_called_once()
        m_dl.assert_not_called()
        m_batch.assert_not_called()

    def test_bulk_zero_keeps_original_path(self):
        """bulk 为 0 (无 token 等) → 原逐只路径照常"""
        p1 = {"plan": {("2026-11-28", "2026-12-01"): ["sh510500"]}, "skipped": 5, "total": 6}
        with mock.patch.object(dm, "plan_bars", return_value=p1), \
                mock.patch.object(dm, "_gm_fill_gaps", return_value=(0, p1["plan"])), \
                mock.patch.object(dm, "_tickplus_fill_small_gaps", return_value=0), \
                mock.patch.object(downloaders, "download_etf_one",
                                  return_value=("sh510500", 7)) as m_dl, \
                mock.patch.object(ds, "coverage_set"), \
                mock.patch.object(dm, "time"):
            r = dm.ensure_bars(["sh510500"], "2026-11-28", "2026-12-01")
        self.assertEqual(r["rows"], 7)
        self.assertEqual(r["downloaded"], 1)
        m_dl.assert_called_once()


class TestPlanBarsListingClamp(unittest.TestCase):
    """plan_bars 不能把「单日快照」的首根K线当上市日, 否则历史缺口永久跳过"""

    def test_single_bar_snapshot_does_not_clip_history(self):
        with mock.patch.object(ds, "get_all_coverage",
                               return_value={"sh600000": ("2026-12-01", "2026-12-01")}), \
                mock.patch.object(ds, "get_all_bar_ranges",
                                  return_value={"sh600000": ("2026-12-01", "2026-12-01", 1)}):
            p = dm.plan_bars(["sh600000"], "2013-01-01", "2026-12-01")
        self.assertIn(("2013-01-01", "2026-11-30"), p["plan"])
        self.assertIn("sh600000", p["plan"][("2013-01-01", "2026-11-30")])

    def test_long_history_still_clipped_to_listing(self):
        with mock.patch.object(ds, "get_all_coverage",
                               return_value={"sh600000": ("2013-01-04", "2026-12-01")}), \
                mock.patch.object(ds, "get_all_bar_ranges",
                                  return_value={"sh600000": ("2015-06-01", "2026-12-01", 2800)}):
            p = dm.plan_bars(["sh600000"], "2013-01-01", "2026-12-01")
        self.assertEqual(p["skipped"], 1)
        self.assertEqual(p["plan"], {})


class TestFilterMissingBars(unittest.TestCase):
    """已存在行必须按 (symbol, date) 隔离, 不能按日期并集把别的标的一起丢掉"""

    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self._p = mock.patch.object(db, "DB_PATH", os.path.join(self.tmp, "t.db"))
        self._p.start()
        ds.init_db()

    def tearDown(self):
        self._p.stop()
        shutil.rmtree(self.tmp, ignore_errors=True)

    def test_same_date_other_symbol_does_not_drop_row(self):
        conn = ds.get_conn()
        conn.execute("INSERT INTO daily_bar (symbol,date,open,high,low,close,volume,amount) "
                     "VALUES ('sh600000','2026-12-01',1,1,1,1,1,1)")
        conn.commit()
        conn.close()
        buckets = {"sh600000": [{"date": "2026-12-01", "open": 1}],
                   "sz000001": [{"date": "2026-12-01", "open": 1}]}
        out = ds._filter_missing_bars(buckets)
        self.assertNotIn("sh600000", out)      # 自己已有 → 剔除
        self.assertIn("sz000001", out)         # 同一天但不同标的 → 必须保留


if __name__ == "__main__":
    unittest.main()
