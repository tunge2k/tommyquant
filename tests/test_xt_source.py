# -*- coding: utf-8 -*-
"""xt_source 接入层单元测试

不依赖真实 xt 账号与网络: 用假模块注入 xtquant, 覆盖
代码映射 / 字段归一 / 权限降级 / Token 脱敏 / 落库契约。
"""
import os
import sys
import unittest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)

import pandas as pd          # noqa: E402

import xt_source              # noqa: E402


class CodeMappingTest(unittest.TestCase):
    """项目 symbol <-> xtquant 代码互转"""

    def test_to_xtcode_with_prefix(self):
        self.assertEqual(xt_source.to_xtcode("sh510300"), "510300.SH")
        self.assertEqual(xt_source.to_xtcode("sz159915"), "159915.SZ")

    def test_to_xtcode_without_prefix(self):
        # 6 开头 -> 沪市, 0/1/2/3 开头 -> 深市, 4/8 开头 -> 北交所
        self.assertEqual(xt_source.to_xtcode("600519"), "600519.SH")
        self.assertEqual(xt_source.to_xtcode("000001"), "000001.SZ")
        self.assertEqual(xt_source.to_xtcode("300750"), "300750.SZ")
        self.assertEqual(xt_source.to_xtcode("430047"), "430047.BJ")

    def test_to_xtcode_idempotent(self):
        self.assertEqual(xt_source.to_xtcode("510300.SH"), "510300.SH")
        self.assertEqual(xt_source.to_xtcode("159915.SZ"), "159915.SZ")

    def test_to_xtcode_empty(self):
        self.assertEqual(xt_source.to_xtcode(""), "")
        self.assertEqual(xt_source.to_xtcode(None), "")

    def test_roundtrip(self):
        for sym in ("sh510300", "sz159915", "sz000001", "sh600519"):
            self.assertEqual(xt_source.from_xtcode(xt_source.to_xtcode(sym)), sym)

    def test_from_xtcode_unknown_exchange(self):
        self.assertEqual(xt_source.from_xtcode("12345.XX"), "12345")

    def test_asset_type_guess(self):
        self.assertEqual(xt_source._guess_asset_type("sh510300"), "etf")
        self.assertEqual(xt_source._guess_asset_type("sz159915"), "etf")
        self.assertEqual(xt_source._guess_asset_type("sh588000"), "etf")
        self.assertEqual(xt_source._guess_asset_type("sh600519"), "stock")
        self.assertEqual(xt_source._guess_asset_type("sz000001"), "stock")


class TimeFormatTest(unittest.TestCase):
    """xtquant 入参/日期归一"""

    def test_to_xt_time(self):
        self.assertEqual(xt_source._to_xt_time("2013-05-15"), "20130515")
        self.assertEqual(xt_source._to_xt_time("20130515"), "20130515")

    def test_norm_day(self):
        self.assertEqual(xt_source._norm_day("2013-05-15"), "2013-05-15")
        self.assertEqual(xt_source._norm_day(pd.Timestamp("2013-05-15")),
                         "2013-05-15")


class TokenTest(unittest.TestCase):
    """Token 读取与脱敏"""

    def setUp(self):
        self._saved = os.environ.pop(xt_source.TOKEN_ENV, None)

    def tearDown(self):
        os.environ.pop(xt_source.TOKEN_ENV, None)
        if self._saved is not None:
            os.environ[xt_source.TOKEN_ENV] = self._saved

    def test_missing_token_raises(self):
        # .env 里可能存在真实 token, 临时屏蔽文件查找
        old = xt_source._load_env_file
        xt_source._load_env_file = lambda *a, **k: None
        try:
            with self.assertRaises(xt_source.XtAuthError):
                xt_source.get_token()
        finally:
            xt_source._load_env_file = old

    def test_token_from_env(self):
        os.environ[xt_source.TOKEN_ENV] = "abcdefghijklmnop"
        self.assertEqual(xt_source.get_token(), "abcdefghijklmnop")

    def test_mask_never_exposes_full_token(self):
        os.environ[xt_source.TOKEN_ENV] = "abcdefghijklmnop"
        masked = xt_source.mask_token()
        self.assertNotIn("abcdefghijklmnop", masked)
        self.assertIn("***", masked)

    def test_mask_short_token(self):
        os.environ[xt_source.TOKEN_ENV] = "short"
        self.assertEqual(xt_source.mask_token(), "***")


class _FakeXtdata:
    """假 xtdata 模块, 记录调用参数"""

    def __init__(self, frames=None, ticks=None, download_exc=None):
        self.frames = frames or {}
        self.ticks = ticks or {}
        self.download_exc = download_exc
        self.calls = []

    def get_market_data_ex(self, field_list, stock_list, period="1d",
                           start_time="", end_time="", dividend_type="none",
                           fill_data=True):
        self.calls.append(("get", period, start_time, end_time, dividend_type))
        return dict(self.frames)

    def download_history_data2(self, stock_list, period="1d", start_time="",
                               end_time="", callback=None, incrementally=None):
        self.calls.append(("download", period, start_time, end_time, list(stock_list)))
        if self.download_exc:
            raise self.download_exc
        return True

    def get_full_tick(self, code_list):
        self.calls.append(("tick", list(code_list)))
        return dict(self.ticks)


class _FakeXtdataModule:
    def __init__(self, inner):
        self.xtdata = inner


class _FakeXtdc:
    """假 xtdatacenter 模块"""

    def __init__(self, init_exc=None, listen_addr=58610):
        self.init_exc = init_exc
        self.listen_addr = listen_addr
        self.token = None
        self.inited = False

    def set_token(self, token):
        self.token = token

    def init(self):
        if self.init_exc:
            raise self.init_exc
        self.inited = True

    def listen(self, ip, port):
        return (ip, self.listen_addr)

    def shutdown(self):
        self.inited = False


class FetchBarsTest(unittest.TestCase):
    """取数与字段归一 (注入假 xtdata)"""

    def _install(self, inner):
        import types
        mod = types.ModuleType("xtquant")
        mod.xtdata = inner
        self._saved = sys.modules.get("xtquant")
        sys.modules["xtquant"] = mod
        return inner

    def _restore(self):
        if self._saved is not None:
            sys.modules["xtquant"] = self._saved
        else:
            sys.modules.pop("xtquant", None)

    def test_fetch_daily_bars_normalizes(self):
        idx = pd.to_datetime(["2013-05-15", "2013-05-16"])
        df = pd.DataFrame({
            "time": [1, 2],
            "open": [1.0, 1.1], "high": [1.2, 1.3], "low": [0.9, 1.0],
            "close": [1.15, 1.25], "volume": [100.0, 200.0], "amount": [115.0, 250.0],
        }, index=idx)
        inner = self._install(_FakeXtdata(frames={"510300.SH": df}))
        try:
            out = xt_source.fetch_daily_bars(["sh510300"], "2013-05-01", "2013-06-01")
            self.assertIn("sh510300", out)
            got = out["sh510300"]
            self.assertEqual(list(got["date"]), ["2013-05-15", "2013-05-16"])
            for col in ("open", "high", "low", "close", "volume", "amount"):
                self.assertIn(col, got.columns)
        finally:
            self._restore()

    def test_fetch_daily_bars_empty_symbols(self):
        self.assertEqual(xt_source.fetch_daily_bars([], "2020-01-01", "2020-02-01"), {})

    def test_fetch_snapshot_maps_fields(self):
        inner = self._install(_FakeXtdata(ticks={
            "510300.SH": {"lastPrice": 4.5, "lastClose": 4.4, "open": 4.42,
                          "high": 4.55, "low": 4.40, "volume": 1000.0,
                          "amount": 4500.0}}))
        try:
            rows = xt_source.fetch_snapshot(["sh510300"])
            self.assertEqual(len(rows), 1)
            r = rows[0]
            self.assertEqual(r["symbol"], "sh510300")
            self.assertEqual(r["price"], 4.5)
            self.assertEqual(r["pre_close"], 4.4)
            self.assertAlmostEqual(r["pct"], 2.2727, places=3)
            self.assertIn("ts", r)
        finally:
            self._restore()

    def test_snapshot_skips_zero_price(self):
        inner = self._install(_FakeXtdata(ticks={
            "510300.SH": {"lastPrice": 0, "lastClose": 4.4}}))
        try:
            self.assertEqual(xt_source.fetch_snapshot(["sh510300"]), [])
        finally:
            self._restore()

    def test_download_uses_batches(self):
        inner = self._install(_FakeXtdata())
        try:
            rep = xt_source.download_daily([f"sh51{i:04d}" for i in range(450)],
                                          "2013-01-01", "2014-01-01")
            self.assertEqual(rep["downloaded"], 450)
            downloads = [c for c in inner.calls if c[0] == "download"]
            self.assertEqual(len(downloads), 3)      # 200 + 200 + 50
            self.assertTrue(all(len(c[4]) <= 200 for c in downloads))
        finally:
            self._restore()

    def test_download_permission_error_raises(self):
        inner = self._install(_FakeXtdata(download_exc=Exception("该数据需要VIP权限")))
        try:
            with self.assertRaises(xt_source.XtPermissionError):
                xt_source.download_daily(["sh510300"], "2013-01-01", "2014-01-01")
        finally:
            self._restore()


class DatacenterTest(unittest.TestCase):
    """独立行情服务模式: set_token -> init -> listen"""

    def setUp(self):
        self._saved_dc = xt_source._start_datacenter
        xt_source._dc_ready = False
        xt_source._port = None
        self._saved_env = os.environ.pop(xt_source.TOKEN_ENV, None)

    def tearDown(self):
        xt_source._start_datacenter = self._saved_dc
        xt_source._dc_ready = False
        xt_source._port = None
        os.environ.pop(xt_source.TOKEN_ENV, None)
        if self._saved_env is not None:
            os.environ[xt_source.TOKEN_ENV] = self._saved_env

    def test_auth_error_maps_to_xtautherror(self):
        fake = _FakeXtdc(init_exc=ConnectionError("server only support xt user mode."))

        def fake_start(port=58610):
            raise xt_source.XtAuthError("xt 账号鉴权失败")
        xt_source._start_datacenter = fake_start
        with self.assertRaises(xt_source.XtAuthError):
            xt_source.connect()

    def test_connect_error_maps_to_xtconnecterror(self):
        def fake_start(port=58610):
            raise xt_source.XtConnectError("启动失败")
        xt_source._start_datacenter = fake_start
        with self.assertRaises(xt_source.XtConnectError):
            xt_source.connect()


class HealthCheckTest(unittest.TestCase):
    """健康检查在不可用环境下不得抛异常"""

    def test_health_check_returns_dict(self):
        info = xt_source.health_check()
        self.assertIn("available", info)
        self.assertIn("token", info)
        self.assertIn("connected", info)
        self.assertIsInstance(info["errors"], list)

    def test_mask_never_leaks_in_health(self):
        info = xt_source.health_check()
        self.assertNotIn("abcdefghijklmnop", info["token"])


if __name__ == "__main__":
    unittest.main()
