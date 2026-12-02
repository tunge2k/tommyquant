# -*- coding: utf-8 -*-
"""掘金数据源接入测试（不访问网络 / 不写真实库）

运行: py -3.13 -m unittest discover -s tests
"""
import os
import sys
import unittest
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import gm_source as gs          # noqa: E402


class TestSymbolMapping(unittest.TestCase):
    def test_to_gm_symbol(self):
        self.assertEqual(gs.to_gm_symbol("sh600519"), "SHSE.600519")
        self.assertEqual(gs.to_gm_symbol("sz300750"), "SZSE.300750")
        self.assertEqual(gs.to_gm_symbol("bj430047"), "BJSE.430047")
        self.assertEqual(gs.to_gm_symbol("SH600519"), "SHSE.600519")

    def test_to_gm_symbol_bad(self):
        with self.assertRaises(gs.SourceError):
            gs.to_gm_symbol("xy600519")
        with self.assertRaises(gs.SourceError):
            gs.to_gm_symbol("sh")

    def test_to_project_symbol(self):
        self.assertEqual(gs.to_project_symbol("SHSE.600519"), "sh600519")
        self.assertEqual(gs.to_project_symbol("SZSE.300750"), "sz300750")
        self.assertEqual(gs.to_project_symbol("BJSE.430047"), "bj430047")

    def test_to_project_symbol_unknown_exchange(self):
        with self.assertRaises(gs.SourceError):
            gs.to_project_symbol("XXXX.600519")

    def test_roundtrip(self):
        for sym in ("sh600519", "sz300750", "bj430047"):
            self.assertEqual(gs.to_project_symbol(gs.to_gm_symbol(sym)), sym)


class TestAdjust(unittest.TestCase):
    """复权口径: 个股前复权(1), ETF 不复权(0) —— 用错会破坏历史口径"""

    def test_adjust_by_kind(self):
        self.assertEqual(gs._adjust_for("stock"), 1)
        self.assertEqual(gs._adjust_for("STOCK"), 1)
        self.assertEqual(gs._adjust_for("etf"), 0)
        self.assertEqual(gs._adjust_for("ETF"), 0)


class TestTimestamp(unittest.TestCase):
    """掘金 epoch 对应北京时间 00:00, 必须 +8h"""

    def test_epoch_to_date(self):
        self.assertEqual(gs._epoch_to_date(1794931200), "2026-11-18")
        self.assertEqual(gs._epoch_to_date(1592928000), "2020-06-24")

    def test_epoch_invalid(self):
        self.assertEqual(gs._epoch_to_date(None), "")
        self.assertEqual(gs._epoch_to_date(0), "")
        self.assertEqual(gs._epoch_to_date("abc"), "")


class TestNormalize(unittest.TestCase):
    """float32 噪声必须被消除, 否则与库内逐位不一致"""

    def test_price_round(self):
        self.assertEqual(gs._px(1446.43994140625), 1446.44)
        self.assertEqual(gs._px(1395.02001953125), 1395.02)
        self.assertIsNone(gs._px(None))

    def test_volume_round(self):
        self.assertEqual(gs._vol(3240848.0), 3240848.0)
        self.assertEqual(gs._vol(3240800.5), 3240800.0)
        self.assertIsNone(gs._vol(None))

    def test_amount_round(self):
        self.assertEqual(gs._amt(11849258014.54), 11849258014.54)
        self.assertIsNone(gs._amt(None))

    def test_float_none_and_nan(self):
        self.assertIsNone(gs._f(None))
        self.assertIsNone(gs._f(float("nan")))
        self.assertEqual(gs._f(0), 0.0)


class TestMask(unittest.TestCase):
    """服务端鉴权失败会回显 token, 日志必须脱敏"""

    def test_mask_token_echo(self):
        s = gs._mask("[GADMIN] 鉴权失败。Token: fd7017f15e8b761cb63b0d6c5a069c36658f0b53")
        self.assertNotIn("fd7017f", s)
        self.assertIn("***", s)

    def test_mask_bare_hex(self):
        s = gs._mask("fd7017f15e8b761cb63b0d6c5a069c36658f0b53")
        self.assertNotIn("fd7017f", s)

    def test_mask_empty(self):
        self.assertEqual(gs._mask(""), "")


class TestAvailable(unittest.TestCase):
    def test_disabled_by_env(self):
        with mock.patch.dict(os.environ, {"GM_ENABLED": "0", "GM_TOKEN": "x"}):
            self.assertFalse(gs.available())

    def test_no_token(self):
        env = {k: v for k, v in os.environ.items() if k != "GM_TOKEN"}
        with mock.patch.dict(os.environ, env, clear=True):
            with mock.patch.object(gs, "_load_dotenv_token", return_value=""):
                self.assertFalse(gs.available())

    def test_has_token(self):
        with mock.patch.dict(os.environ, {"GM_TOKEN": "abc"}):
            with mock.patch.object(gs, "_load_dotenv_token", return_value=""):
                self.assertTrue(gs.available())


class TestMetadata(unittest.TestCase):
    """鉴权头必须是小写 header + 小写 bearer 前缀, 否则服务端拒绝"""

    def test_metadata_format(self):
        with mock.patch.dict(os.environ, {"GM_TOKEN": "TOKEN123"}):
            md = gs._metadata()
        self.assertEqual(md, [("authorization", "bearer TOKEN123")])

    def test_metadata_requires_token(self):
        env = {k: v for k, v in os.environ.items() if k != "GM_TOKEN"}
        with mock.patch.dict(os.environ, env, clear=True):
            with mock.patch.object(gs, "_load_dotenv_token", return_value=""):
                with self.assertRaises(gs.SourceError):
                    gs._metadata()


class TestRetryAndHostSwitch(unittest.TestCase):
    """主 host 失败切备; 鉴权失败不重试"""

    def test_host_switch(self):
        calls = []

        def fake_call(host, method, req, rsp_cls, timeout=None):
            calls.append(host)
            if host == gs.DEFAULT_HOSTS[0]:
                raise gs.SourceError("StatusCode.UNAVAILABLE")
            return "ok"

        with mock.patch.object(gs, "_call", side_effect=fake_call):
            r = gs._call_with_retry("/x", mock.Mock(), mock.Mock())
        self.assertEqual(r, "ok")
        self.assertEqual(calls, [gs.DEFAULT_HOSTS[0], gs.DEFAULT_HOSTS[1]])

    def test_no_retry_on_auth_error(self):
        calls = []

        def fake_call(host, method, req, rsp_cls, timeout=None):
            calls.append(host)
            raise gs.SourceError("StatusCode.UNAUTHENTICATED [GADMIN] 鉴权失败")

        with mock.patch.object(gs, "_call", side_effect=fake_call):
            with self.assertRaises(gs.SourceError):
                gs._call_with_retry("/x", mock.Mock(), mock.Mock())
        # 每个 host 只试 1 次 (不重试), 共 2 个 host
        self.assertEqual(len(calls), 2)

    def test_retry_same_host(self):
        """服务端瞬时错误 (DEADLINE_EXCEEDED) 同 host 退避重试"""
        calls = []

        def fake_call(host, method, req, rsp_cls, timeout=None):
            calls.append(host)
            if len(calls) < 3:
                raise gs.SourceError("StatusCode.DEADLINE_EXCEEDED")
            return "ok"

        with mock.patch.object(gs, "_call", side_effect=fake_call):
            with mock.patch.object(gs.time, "sleep"):
                r = gs._call_with_retry("/x", mock.Mock(), mock.Mock())
        self.assertEqual(r, "ok")
        self.assertEqual(len(calls), 3)

    def test_unavailable_switches_host_immediately(self):
        """host 不可达 → 不在同 host 重试, 直接切下一个"""
        calls = []

        def fake_call(host, method, req, rsp_cls, timeout=None):
            calls.append(host)
            if host == gs.DEFAULT_HOSTS[0]:
                raise gs.SourceError("StatusCode.UNAVAILABLE")
            return "ok"

        with mock.patch.object(gs, "_call", side_effect=fake_call):
            r = gs._call_with_retry("/x", mock.Mock(), mock.Mock())
        self.assertEqual(r, "ok")
        self.assertEqual(calls, [gs.DEFAULT_HOSTS[0], gs.DEFAULT_HOSTS[1]])

    def test_all_hosts_fail(self):
        with mock.patch.object(gs, "_call", side_effect=gs.SourceError("UNAVAILABLE")):
            with self.assertRaises(gs.SourceError):
                gs._call_with_retry("/x", mock.Mock(), mock.Mock())


class TestFetchBars(unittest.TestCase):
    """fetch_daily_bars 的归一化与请求构造 (mock RPC 出口)"""

    def _bars(self, data):
        import gm_proto
        rsp = gm_proto.Bars()
        for d in data:
            b = rsp.data.add()
            b.symbol = d["symbol"]
            b.open = d["open"]
            b.high = d["high"]
            b.low = d["low"]
            b.close = d["close"]
            b.volume = int(d["volume"])
            b.amount = d["amount"]
            b.bob.seconds = d["epoch"]
        return rsp

    def test_normalize_and_sort(self):
        import gm_proto
        rsp = self._bars([
            {"symbol": "SHSE.600519", "open": 1.0, "high": 2.0, "low": 0.5,
             "close": 1.5, "volume": 100.0, "amount": 150.0, "epoch": 1794931200},
            {"symbol": "SHSE.600519", "open": 1.0, "high": 2.0, "low": 0.5,
             "close": 1.6, "volume": 110.0, "amount": 160.0, "epoch": 1794844800},
        ])
        with mock.patch.object(gs, "_call_with_retry", return_value=rsp):
            rows = gs.fetch_daily_bars("sh600519", "stock", "2026-11-01", "2026-12-01")
        self.assertEqual(len(rows), 2)
        self.assertEqual(rows[0]["date"], "2026-11-17")   # epoch+8h
        self.assertEqual(rows[1]["date"], "2026-11-18")
        self.assertEqual(rows[0]["symbol"], "sh600519")

    def test_request_fields(self):
        captured = {}

        def fake(method, req, rsp_cls, timeout=None):
            captured["method"] = method
            captured["req"] = req
            return self._bars([])

        with mock.patch.object(gs, "_call_with_retry", side_effect=fake):
            gs.fetch_daily_bars("sh600519", "stock", "2026-11-01", "2026-12-01")
        self.assertEqual(captured["method"], gs._M_HISTORY_BARS)
        self.assertEqual(captured["req"].symbols, "SHSE.600519")
        self.assertEqual(captured["req"].frequency, "1d")
        self.assertEqual(captured["req"].adjust, 1)
        self.assertEqual(captured["req"].start_time, "2026-11-01")

    def test_etf_adjust_zero(self):
        captured = {}

        def fake(method, req, rsp_cls, timeout=None):
            captured["req"] = req
            return self._bars([])

        with mock.patch.object(gs, "_call_with_retry", side_effect=fake):
            gs.fetch_daily_bars("sh510300", "etf", "2026-11-01", "2026-12-01")
        self.assertEqual(captured["req"].adjust, 0)

    def test_empty_result_is_failure_semantics(self):
        """空结果必须返回空列表 (调用方据此判失败), 不能当成有数据"""
        import gm_proto
        with mock.patch.object(gs, "_call_with_retry", return_value=gm_proto.Bars()):
            rows = gs.fetch_daily_bars("sh600519", "stock", "2026-11-01", "2026-12-01")
        self.assertEqual(rows, [])

    def test_bulk_skips_failed_symbols(self):
        def fake_call(host, method, req, rsp_cls, timeout=None):
            if "600519" in req.symbols:
                raise gs.SourceError("boom")
            return self._bars([
                {"symbol": "SHSE.510300", "open": 1.0, "high": 2.0, "low": 0.5,
                 "close": 1.5, "volume": 100.0, "amount": 150.0, "epoch": 1794931200},
            ])

        with mock.patch.object(gs, "_call", side_effect=fake_call):
            rows = gs.fetch_daily_bars_bulk(
                ["sh600519", "sh510300"], "etf", "2026-11-18", "2026-11-18", workers=2)
        self.assertEqual([r["symbol"] for r in rows], ["sh510300"])


class TestFetchDividends(unittest.TestCase):
    def test_dividend_normalize(self):
        import gm_proto
        rsp = gm_proto.Dividends()
        d = rsp.data.add()
        d.symbol = "SHSE.510300"
        d.cash_div = 0.123
        d.created_at.seconds = 1794931200
        with mock.patch.object(gs, "_call_with_retry", return_value=rsp):
            rows = gs.fetch_dividends("sh510300")
        self.assertEqual(rows, [{"date": "2026-11-18", "cash_div": 0.123}])

    def test_dividend_always_sends_range(self):
        """服务端不带区间时返回空, 必须始终给 start/end"""
        captured = {}

        def fake(method, req, rsp_cls, timeout=None):
            captured["req"] = req
            import gm_proto
            return gm_proto.Dividends()

        with mock.patch.object(gs, "_call_with_retry", side_effect=fake):
            gs.fetch_dividends("sh510300")
        self.assertTrue(captured["req"].start_date)
        self.assertTrue(captured["req"].end_date)
        self.assertEqual(captured["req"].symbol, "SHSE.510300")


class TestFetchAdjFactors(unittest.TestCase):
    def test_instruments_normalize(self):
        import gm_proto
        rsp = gm_proto.Instruments()
        i1 = rsp.data.add()
        i1.symbol = "SHSE.600519"
        i1.adj_factor = 1.23
        i1.info.sec_type = 1
        i2 = rsp.data.add()
        i2.symbol = "SHSE.510300"
        i2.adj_factor = 0.98
        i2.info.sec_type = 2
        with mock.patch.object(gs, "_call_with_retry", return_value=rsp):
            items = gs.fetch_instruments()
        self.assertEqual(len(items), 2)
        by = {it["symbol"]: it for it in items}
        self.assertEqual(by["sh600519"]["adj_factor"], 1.23)
        self.assertEqual(by["sh600519"]["sec_type"], 1)
        self.assertEqual(by["sh510300"]["sec_type"], 2)

    def test_adj_factor_zero_filtered(self):
        """复权因子为 0 的标的 (可转债等) 必须过滤, 否则会污染校验"""
        import gm_proto
        rsp = gm_proto.Instruments()
        i1 = rsp.data.add()
        i1.symbol = "SHSE.600519"
        i1.adj_factor = 1.23
        i2 = rsp.data.add()
        i2.symbol = "SHSE.118062"
        i2.adj_factor = 0.0
        with mock.patch.object(gs, "_call_with_retry", return_value=rsp):
            out = gs.fetch_adj_factors(["SHSE"])
        self.assertEqual(out, {"sh600519": 1.23})


class TestFetchTradingDates(unittest.TestCase):
    def test_dates(self):
        import gm_proto
        rsp = gm_proto.GetTradingDatesRsp()
        ts = rsp.dates.add()
        ts.seconds = 1794931200
        with mock.patch.object(gs, "_call_with_retry", return_value=rsp):
            out = gs.fetch_trading_dates("SHSE", "2026-11-18", "2026-11-18")
        self.assertEqual(out, ["2026-11-18"])


if __name__ == "__main__":
    unittest.main()
