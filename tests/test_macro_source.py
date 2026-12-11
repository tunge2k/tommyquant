"""宏观数据源测试 (AKShare 主源 + 中债备份 + whatsid 三参)

覆盖:
  1. 日期解析: 季度末/月末 (GDP/CPI/M2 标签格式)
  2. macro_upsert / macro_latest / macro_history: 落库与多源并存
  3. fetch_whatsid: points 解析、success=false、坏值丢弃
  4. sync_macro: 单源失败不影响其他源
运行: py -3.13 -X utf8 -m unittest discover -s tests -p "test_macro_source.py"
"""
import os
import sys
import unittest
from unittest import mock

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)

import data_store
import downloaders
import db
import data_store as ds  # noqa: E402
import macro_source as ms  # noqa: E402


class TestDateParse(unittest.TestCase):
    def test_quarter_end(self):
        self.assertEqual(ms._quarter_end("2026年第1-3季度"), "2026-09-30")
        self.assertEqual(ms._quarter_end("2026年第1季度"), "2026-03-31")
        self.assertEqual(ms._quarter_end("2026年第4季度"), "2026-12-31")
        self.assertIsNone(ms._quarter_end("bad"))

    def test_month_end(self):
        self.assertEqual(ms._month_end("2026年10月份"), "2026-10-31")
        self.assertEqual(ms._month_end("2026年2月份"), "2026-02-28")
        self.assertEqual(ms._month_end("2026.10"), "2026-10-31")
        self.assertEqual(ms._month_end("2026年12月份"), "2026-12-31")
        self.assertIsNone(ms._month_end("bad"))


class TestMacroStore(unittest.TestCase):
    """macro_upsert / macro_latest / macro_history (临时库)"""

    def setUp(self):
        import sqlite3
        import tempfile
        fd, self.path = tempfile.mkstemp(suffix=".db")
        os.close(fd)
        self._patch = mock.patch.object(db, "DB_PATH", self.path)
        self._patch.start()
        ds.init_db()

    def tearDown(self):
        self._patch.stop()
        os.unlink(self.path)

    def test_upsert_and_latest_multi_source(self):
        """同序列多 source 并存, latest 按 (series, source) 分组"""
        ds.macro_upsert("treasury_10y", [("2026-11-28", 1.59),
                                         ("2026-11-30", 1.58)], "akshare")
        ds.macro_upsert("treasury_10y", [("2026-11-27", 1.60)], "whatsid")
        latest = ds.macro_latest()
        self.assertEqual(latest["treasury_10y"]["akshare"], ("2026-11-30", 1.58))
        self.assertEqual(latest["treasury_10y"]["whatsid"], ("2026-11-27", 1.60))

    def test_upsert_idempotent_and_skips_invalid(self):
        """REPLACE 幂等; None 值丢弃"""
        n1 = ds.macro_upsert("cpi_yoy", [("2026-10-31", 0.7), ("2026-09-30", None)], "akshare")
        n2 = ds.macro_upsert("cpi_yoy", [("2026-10-31", 0.8)], "akshare")
        self.assertEqual(n1, 1)
        self.assertEqual(n2, 1)
        h = ds.macro_history("cpi_yoy", source="akshare")
        self.assertEqual(h, [("2026-10-31", 0.8, "akshare")])

    def test_history_sorted_and_source_filter(self):
        ds.macro_upsert("m2_yoy", [("2026-09-30", 7.2), ("2026-10-31", 7.1)], "akshare")
        ds.macro_upsert("m2_yoy", [("2026-10-31", 7.15)], "whatsid")
        all_src = ds.macro_history("m2_yoy")
        self.assertEqual([r[0] for r in all_src], ["2026-09-30", "2026-10-31", "2026-10-31"])
        only_ak = ds.macro_history("m2_yoy", source="akshare")
        self.assertEqual(len(only_ak), 2)
        self.assertTrue(all(r[2] == "akshare" for r in only_ak))

    def test_empty_upsert(self):
        self.assertEqual(ds.macro_upsert("x", [], "akshare"), 0)


class TestFetchWhatsid(unittest.TestCase):
    def _payload(self, success=True, points=None):
        return {
            "success": success,
            "macro_history": {
                "treasury_10y": {"as_of": "2026-11-27",
                                 "points": points or [["2026-11-26", 1.59],
                                                      ["2026-11-27", None]]},
                "all_market_pe": {"points": [["2026-11-30", 30.16]]},
                "us_treasury": {"ten_year": {"points": [["2026-11-25", 4.85]]}},
            },
        }

    def _run(self, payload):
        resp = mock.Mock()
        resp.json.return_value = payload
        resp.raise_for_status.return_value = None
        with mock.patch("requests.get", return_value=resp):
            return ms.fetch_whatsid()

    def test_parse_points_and_nested(self):
        out = self._run(self._payload())
        self.assertEqual(out["treasury_10y"], [("2026-11-26", 1.59)])  # None 丢弃
        self.assertEqual(out["all_market_pe"], [("2026-11-30", 30.16)])
        self.assertEqual(out["us_treasury_10y"], [("2026-11-25", 4.85)])

    def test_success_false_returns_empty(self):
        self.assertEqual(self._run(self._payload(success=False)), {})


class TestSyncMacro(unittest.TestCase):
    def test_partial_failure_isolated(self):
        """akshare 抛错 → 记入失败, chinabond/whatsid 照常落库"""
        with mock.patch.object(ms, "fetch_akshare",
                               side_effect=RuntimeError("boom")), \
                mock.patch.object(ms, "fetch_chinabond",
                                  return_value={"treasury_10y": [("2026-11-30", 1.58)]}), \
                mock.patch.object(ms, "fetch_whatsid",
                                  return_value={"all_market_pe": [("2026-11-30", 30.2)]}), \
                mock.patch.object(data_store, "macro_upsert",
                                  side_effect=lambda s, p, src: len(p)) as m_up:
            stats = ms.sync_macro()
        self.assertIn("失败", stats["akshare"])
        self.assertEqual(stats["chinabond"], 1)
        self.assertEqual(stats["whatsid"], 1)
        self.assertEqual(m_up.call_count, 2)


if __name__ == "__main__":
    unittest.main()
