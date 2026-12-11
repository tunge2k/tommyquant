# -*- coding: utf-8 -*-
"""通达信官网盘后包备胎: 解析 / 过滤 / 除权校验 / TickPlus 降级"""
import io
import os
import struct
import sys
import unittest
import zipfile
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import data_store as ds
import downloaders
import db
import data_manager as dm


def _mk_pkg(ymd, sh=(), sz=()):
    """构造合成盘后包; recs: [(code, prev_close, open, high, low, close, volume, amount)]"""
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as z:
        for market, recs in (("sh", sh), ("sz", sz)):
            cod, md1 = b"", b""
            for seq, rec in enumerate(recs):
                code, pc, o, h, l, c, v, a = rec
                head = bytearray(150)
                head[0:6] = code.encode("ascii")
                head[32:34] = struct.pack("<H", seq)
                name = "测试标的".encode("gbk")
                head[40:40 + len(name)] = name
                cod += bytes(head)
                blk = bytearray(512)
                struct.pack_into("<d", blk, 4, pc)
                struct.pack_into("<4d", blk, 12, o, h, l, c)
                struct.pack_into("<Q", blk, 56, v)
                struct.pack_into("<d", blk, 72, a)
                md1 += bytes(blk)
            z.writestr(f"{market}{ymd[2:]}.cod", cod)
            z.writestr(f"{market}{ymd[2:]}.md1", md1)
    return buf.getvalue()


# 一个包覆盖: ETF / 股票 / 指数 (sh000 不得映射成 sz000) / 可转债 (sz12 不得当 ETF)
_PKG = _mk_pkg("20261201",
               sh=[("510500", 6.5, 6.52, 6.6, 6.48, 6.55, 100000, 655000.0),
                   ("600519", 1700.0, 1702.0, 1710.0, 1695.0, 1705.0,
                    30000, 51150000.0),
                   ("000001", 3800.0, 3801.0, 3810.0, 3795.0, 3805.0,
                    10000, 38050000.0)],     # 上证指数 (sh 市场 0 开头)
               sz=[("159915", 2.8, 2.81, 2.85, 2.79, 2.83, 500000, 1415000.0),
                   ("000001", 12.2, 12.22, 12.3, 12.18, 12.25,
                    1500000, 18375000.0),    # 平安银行
                   ("124001", 100.0, 100.1, 100.5, 99.9, 100.2,
                    20000, 2004000.0)])      # 可转债 (sz 1 开头非 15)


class TestTdxParsePackage(unittest.TestCase):
    def setUp(self):
        # 合成包只有几条, 放开逐市场有价记录下限 (真实包由真实数据满足)
        self._floor = mock.patch.dict(downloaders._TDX_MIN_PRICED, {"sh": 1, "sz": 1})
        self._floor.start()

    def tearDown(self):
        self._floor.stop()

    def test_parse_basic_fields(self):
        """字段: OHLC/昨收四舍五入, volume=股, amount=元, date/market/code"""
        rows = ds._tdx_parse_package(_PKG, "20261201")
        self.assertEqual(len(rows), 6)       # 深 3 + 沪 3 (含指数, 解析层不滤)
        r = next(x for x in rows if x["code"] == "510500" and x["market"] == "sh")
        self.assertEqual(r["date"], "2026-12-01")
        self.assertEqual(r["prev_close"], 6.5)
        self.assertEqual(r["close"], 6.55)
        self.assertEqual(r["volume"], 100000)   # 包内即股, 不再 ×100
        self.assertEqual(r["amount"], 655000.0)

    def test_zero_close_skipped(self):
        """close<=0 (通达信自编板块指数) 不产出"""
        pkg = _mk_pkg("20261201", sh=[("880001", 0, 0, 0, 0, 0, 0, 0),
                                      ("510500", 6.5, 6.5, 6.6, 6.4, 6.5, 1, 6.5)],
                      sz=[("159915", 2.8, 2.8, 2.9, 2.7, 2.8, 1, 2.8)])
        rows = ds._tdx_parse_package(pkg, "20261201")
        self.assertEqual([x["code"] for x in rows], ["510500", "159915"])

    def test_missing_market_files_raise(self):
        """缺 sz 文件 → RuntimeError (不把半包当全市场)"""
        buf = io.BytesIO()
        with zipfile.ZipFile(buf, "w") as z:
            z.writestr("sh261201.cod", b"\x00" * 150)
            z.writestr("sh261201.md1", b"\x00" * 512)
        with self.assertRaises(RuntimeError):
            ds._tdx_parse_package(buf.getvalue(), "20261201")

    def test_bad_zip_raise(self):
        with self.assertRaises(RuntimeError):
            ds._tdx_parse_package(b"PK\x03\x04broken", "20261201")

    def test_min_priced_floor_raise(self):
        """有价记录低于逐市场下限 → RuntimeError"""
        pkg = _mk_pkg("20261201",
                      sh=[("510500", 6.5, 6.5, 6.6, 6.4, 6.5, 1, 6.5)],
                      sz=[("159915", 2.8, 2.8, 2.9, 2.7, 2.8, 1, 2.8)])
        with mock.patch.dict(downloaders._TDX_MIN_PRICED, {"sh": 100, "sz": 1}):
            with self.assertRaises(RuntimeError):
                ds._tdx_parse_package(pkg, "20261201")


class TestTdxUpdateDaily(unittest.TestCase):
    def setUp(self):
        self._floor = mock.patch.dict(downloaders._TDX_MIN_PRICED, {"sh": 1, "sz": 1})
        self._floor.start()

    def tearDown(self):
        self._floor.stop()

    def _run(self, kind="etf", only=None, prev=None, fetch=_PKG):
        with mock.patch.object(downloaders, "_tdx_fetch", return_value=fetch), \
                mock.patch.object(downloaders, "_tdx_prev_closes",
                                  return_value=prev or {}) as m_prev, \
                mock.patch.object(ds, "upsert_bars_batch",
                                  side_effect=lambda b, asset_type="stock":
                                  sum(len(v) for v in b.values())
                                  ) as m_up, \
                mock.patch.object(ds, "coverage_set_batch") as m_cov:
            n = ds.tdx_update_daily("2026-12-01", kind, only=only)
        return n, m_up, m_prev, m_cov

    def test_etf_kind_filter(self):
        """kind=etf: 只有 sh51/56/58 + sz15; 指数/可转债/股票都排除"""
        n, m_up, _, _ = self._run(kind="etf")
        self.assertEqual(n, 2)
        self.assertEqual(set(m_up.call_args.args[0]), {"sh510500", "sz159915"})

    def test_stock_kind_filter_and_index_not_mapped(self):
        """kind=stock: sh6+sz0/3; sh000001 指数绝不映射成 sz000001 股票"""
        n, m_up, _, _ = self._run(kind="stock")
        self.assertEqual(n, 2)
        got = m_up.call_args.args[0]
        self.assertEqual(set(got), {"sh600519", "sz000001"})
        self.assertEqual(got["sz000001"][0]["close"], 12.25)   # 是平安银行不是指数

    def test_only_filter(self):
        n, m_up, _, _ = self._run(kind="etf", only={"sh510500"})
        self.assertEqual(n, 1)
        self.assertEqual(set(m_up.call_args.args[0]), {"sh510500"})

    def test_units_pass_through(self):
        """包内 volume 已是股、amount 已是元, 不做 ×100"""
        n, m_up, _, _ = self._run(kind="etf")
        rec = m_up.call_args.args[0]["sh510500"][0]
        self.assertEqual(rec["volume"], 100000)
        self.assertEqual(rec["amount"], 655000.0)
        self.assertNotIn("prev_close", rec)   # 校验字段不入库

    def test_corp_action_skip(self):
        """除权: 包内昨收与库内前收差 >0.5% → 该标的跳过"""
        n, m_up, _, cov = self._run(
            kind="etf", prev={"sh510500": 6.5, "sz159915": 2.75})  # 159915 差 ~2.9%
        self.assertEqual(n, 1)
        self.assertEqual(set(m_up.call_args.args[0]), {"sh510500"})

    def test_new_symbol_without_ref_writes(self):
        """库内无前收的新标的无从校验 → 直接写"""
        n, m_up, _, _ = self._run(kind="etf", prev={})
        self.assertEqual(n, 2)

    def test_fetch_none_returns_zero(self):
        n, m_up, _, _ = self._run(fetch=None)
        self.assertEqual(n, 0)
        m_up.assert_not_called()

    def test_bad_content_returns_zero(self):
        n, m_up, _, _ = self._run(fetch=b"PK\x03\x04broken-content")
        self.assertEqual(n, 0)
        m_up.assert_not_called()


class TestFallbackToTdx(unittest.TestCase):
    """_tickplus_fill_small_gaps: TickPlus 整日写不进 → 降级盘后包"""

    def _run(self, tp_rows, tdx_rows=7):
        plan = {("2026-12-01", "2026-12-01"): ["sh510500"]}
        with mock.patch.object(dm, "_trading_days_between",
                               return_value=["2026-12-01"]), \
                mock.patch.object(dm.data_store, "tickplus_update_daily",
                                  return_value=tp_rows) as m_tp, \
                mock.patch.object(dm.data_store, "tdx_update_daily",
                                  return_value=tdx_rows) as m_tdx:
            rows = dm._tickplus_fill_small_gaps(["sh510500"], plan)
        return rows, m_tp, m_tdx

    def test_fallback_when_tickplus_zero(self):
        rows, m_tp, m_tdx = self._run(tp_rows=0)
        self.assertEqual(rows, 14)   # tdx etf+stock 各 7
        self.assertEqual(m_tdx.call_count, 2)
        first = m_tdx.call_args_list[0]
        self.assertEqual(first.args, ("2026-12-01", "etf"))
        self.assertEqual(first.kwargs.get("only"), {"sh510500"})

    def test_no_fallback_when_tickplus_ok(self):
        rows, m_tp, m_tdx = self._run(tp_rows=5)
        self.assertEqual(rows, 10)
        m_tdx.assert_not_called()

    def test_both_zero_returns_zero(self):
        rows, _, _ = self._run(tp_rows=0, tdx_rows=0)
        self.assertEqual(rows, 0)


if __name__ == "__main__":
    unittest.main()
