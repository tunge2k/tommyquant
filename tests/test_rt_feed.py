"""实时行情多源接入回归测试 (rt_feed + data_manager 快频通道, 不触网)。"""
import os
import sys
import tempfile
import unittest
from unittest import mock

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)

import data_store  # noqa: E402
import data_manager  # noqa: E402
import rt_feed  # noqa: E402


def _tx_line(**over):
    """构造一行腾讯报文 (88 段, ~ 分隔); over 可覆盖任意下标字段。

    关键下标 (实测): 1=名称 3=现价 4=昨收 5=今开 6=成交量(手)
    30=时间 31=涨跌额 32=涨跌幅% 33=最高 34=最低
    35="价/量/额" 37=成交额(万元) 38=换手率%
    """
    f = [""] * 88
    f[0] = "1"
    f[1] = over.get("name", "浦发银行")
    f[2] = over.get("code", "600000")
    f[3] = over.get("price", "10.34")
    f[4] = over.get("pre_close", "10.26")
    f[5] = over.get("open", "10.17")
    f[6] = over.get("volume", "395312")
    f[30] = over.get("ts", "20261202120558")
    f[31] = over.get("chg", "0.08")
    f[32] = over.get("pct", "0.78")
    f[33] = over.get("high", "10.38")
    f[34] = over.get("low", "10.10")
    f[35] = over.get("detail", "10.34/395312/405876495")
    f[36] = over.get("volume2", "395312")
    f[37] = over.get("amount_wan", "40588")
    f[38] = over.get("turnover", "0.12")
    return "v_" + over.get("symbol", "sh600000") + '="' + "~".join(f) + '";'


# 腾讯双标的报文 (实测样本)
TX_RAW = (_tx_line(symbol="sh600000") + "\n" +
          _tx_line(symbol="sz000001", name="平安银行", code="000001",
                   price="12.07", pre_close="12.16", open="12.11",
                   volume="602466", chg="-0.09", pct="-0.74",
                   high="12.16", low="12.06",
                   detail="12.07/602466/729268697", amount_wan="72927",
                   turnover="0.31") + "\n")

# 新浪原始报文样例 (成交量单位=股, 成交额单位=元)
SINA_RAW = (
    'var hq_str_sh600000="浦发银行,10.17,10.34,10.30,10.38,10.10,'
    '10.17,10.30,39531208,405876495.000,12345,12345,12345,10.38,10.10,'
    '10.30,20261202,15:00:00,00";\n'
)


class RtFeedParseTest(unittest.TestCase):
    """报文解析与单位换算"""

    def test_parse_tencent(self):
        rows = rt_feed._parse_tencent(TX_RAW)
        self.assertEqual(len(rows), 2)
        r = rows[0]
        self.assertEqual(r["symbol"], "sh600000")
        self.assertAlmostEqual(r["price"], 10.34)
        self.assertAlmostEqual(r["pre_close"], 10.26)
        self.assertAlmostEqual(r["open"], 10.17)
        self.assertAlmostEqual(r["high"], 10.38)
        self.assertAlmostEqual(r["low"], 10.10)
        self.assertAlmostEqual(r["pct"], 0.78)
        # 成交量: 腾讯单位为手, 统一换算为股
        self.assertAlmostEqual(r["volume"], 395312 * 100)
        # 成交额: 取 idx35 第三段 (元)
        self.assertAlmostEqual(r["amount"], 405876495.0)
        self.assertAlmostEqual(r["turnover"], 0.12)

    def test_parse_tencent_amount_fallback(self):
        """idx35 缺失时退化到 idx37 (万元)"""
        rows = rt_feed._parse_tencent(_tx_line(detail=""))
        self.assertEqual(len(rows), 1)
        self.assertAlmostEqual(rows[0]["amount"], 40588 * 10000)

    def test_parse_tencent_pct_from_prices(self):
        """idx32 缺失时用现价/昨收推算涨跌幅"""
        rows = rt_feed._parse_tencent(_tx_line(pct=""))
        self.assertAlmostEqual(rows[0]["pct"], (10.34 / 10.26 - 1) * 100)

    def test_parse_tencent_skips_invalid(self):
        self.assertEqual(rt_feed._parse_tencent(""), [])
        # 现价为 0 → 跳过
        self.assertEqual(rt_feed._parse_tencent(_tx_line(price="0")), [])

    def test_parse_sina(self):
        rows = rt_feed._parse_sina(SINA_RAW)
        self.assertEqual(len(rows), 1)
        r = rows[0]
        self.assertEqual(r["symbol"], "sh600000")
        self.assertAlmostEqual(r["price"], 10.30)
        self.assertAlmostEqual(r["pre_close"], 10.34)
        # 新浪成交量单位已是股
        self.assertAlmostEqual(r["volume"], 39531208.0)
        self.assertAlmostEqual(r["amount"], 405876495.0)
        self.assertAlmostEqual(r["pct"], (10.30 / 10.34 - 1) * 100)


class RtFeedFallbackTest(unittest.TestCase):
    """熔断降级"""

    def setUp(self):
        rt_feed._state.update({"tencent_fail": 0, "tencent_open_until": 0.0})

    def tearDown(self):
        rt_feed._state.update({"tencent_fail": 0, "tencent_open_until": 0.0})

    def test_primary_success(self):
        with mock.patch.object(rt_feed, "_fetch_tencent",
                               return_value=[{"symbol": "sh600000"}]), \
             mock.patch.object(rt_feed, "_fetch_sina") as sina:
            out = rt_feed.fetch(["sh600000"])
        self.assertEqual(len(out), 1)
        sina.assert_not_called()

    def test_primary_error_falls_back(self):
        with mock.patch.object(rt_feed, "_fetch_tencent", side_effect=OSError("boom")), \
             mock.patch.object(rt_feed, "_fetch_sina",
                               return_value=[{"symbol": "sh600000"}]) as sina:
            out = rt_feed.fetch(["sh600000"])
        self.assertEqual(len(out), 1)
        sina.assert_called_once()
        self.assertEqual(rt_feed._state["tencent_fail"], 1)

    def test_circuit_breaker_skips_primary(self):
        """连续失败达阈值后进入冷却, 冷却期内直接走备源"""
        rt_feed._state["tencent_fail"] = rt_feed.FAIL_THRESHOLD
        rt_feed._state["tencent_open_until"] = 9e9   # 冷却中
        with mock.patch.object(rt_feed, "_fetch_tencent") as tx, \
             mock.patch.object(rt_feed, "_fetch_sina",
                               return_value=[{"symbol": "sh600000"}]):
            out = rt_feed.fetch(["sh600000"])
        tx.assert_not_called()
        self.assertEqual(len(out), 1)
        self.assertTrue(rt_feed.source_state()["tencent_cooling"])

    def test_circuit_breaker_reopens_after_success(self):
        """冷却结束回到主源并成功 → 熔断状态复位"""
        rt_feed._state["tencent_fail"] = rt_feed.FAIL_THRESHOLD
        rt_feed._state["tencent_open_until"] = 0.0     # 冷却已过
        with mock.patch.object(rt_feed, "_fetch_tencent",
                               return_value=[{"symbol": "sh600000"}]), \
             mock.patch.object(rt_feed, "_fetch_sina") as sina:
            rt_feed.fetch(["sh600000"])
        sina.assert_not_called()
        self.assertEqual(rt_feed._state["tencent_fail"], 0)
        self.assertFalse(rt_feed.source_state()["tencent_cooling"])

    def test_all_sources_fail_returns_empty(self):
        with mock.patch.object(rt_feed, "_fetch_tencent", side_effect=OSError("t")), \
             mock.patch.object(rt_feed, "_fetch_sina", side_effect=OSError("s")):
            self.assertEqual(rt_feed.fetch(["sh600000"]), [])

    def test_empty_symbols(self):
        self.assertEqual(rt_feed.fetch([]), [])


class EnsureRealtimeFastTest(unittest.TestCase):
    """data_manager 快频通道落库"""

    def setUp(self):
        self._old_path = data_store.DB_PATH
        self._tmp = tempfile.mkdtemp()
        data_store.DB_PATH = os.path.join(self._tmp, "t.db")
        data_store.init_db()

    def tearDown(self):
        data_store.DB_PATH = self._old_path

    def test_fast_path_writes_db(self):
        rows = [{
            "symbol": "sh600000", "price": 10.34, "pct": 0.78, "open": 10.17,
            "high": 10.38, "low": 10.10, "pre_close": 10.26,
            "volume": 39531200.0, "amount": 405876495.0, "turnover": 0.12,
        }]
        with mock.patch.object(rt_feed, "fetch", return_value=rows):
            n = data_manager.ensure_realtime_fast(["sh600000"])
        self.assertEqual(n, 1)
        latest = data_store.load_realtime_latest(["sh600000"])
        self.assertAlmostEqual(latest["sh600000"]["price"], 10.34)

    def test_fast_path_falls_back_to_legacy(self):
        """多源全失败时回落到旧链路, 保证不断流"""
        with mock.patch.object(rt_feed, "fetch", return_value=[]), \
             mock.patch.object(data_manager, "ensure_realtime", return_value=7) as legacy:
            n = data_manager.ensure_realtime_fast(["sh600000"])
        self.assertEqual(n, 7)
        legacy.assert_called_once()

    def test_fast_path_empty_symbols(self):
        self.assertEqual(data_manager.ensure_realtime_fast([]), 0)


class CleanupRealtimeTest(unittest.TestCase):
    """快照表保留期清理"""

    def setUp(self):
        self._old_path = data_store.DB_PATH
        self._tmp = tempfile.mkdtemp()
        data_store.DB_PATH = os.path.join(self._tmp, "t.db")
        data_store.init_db()

    def tearDown(self):
        data_store.DB_PATH = self._old_path

    def test_cleanup_removes_old_rows(self):
        conn = data_store.get_conn()
        conn.execute(
            "INSERT INTO realtime_quote (symbol,ts,price) VALUES (?,?,?)",
            ("sh600000", "2020-01-01 10:00:00", 1.0))
        conn.execute(
            "INSERT INTO realtime_quote (symbol,ts,price) VALUES (?,?,?)",
            ("sh600000", "2999-01-01 10:00:00", 2.0))
        conn.commit()
        conn.close()
        n = data_store.cleanup_realtime(keep_days=2)
        self.assertEqual(n, 1)
        latest = data_store.load_realtime_latest(["sh600000"])
        self.assertAlmostEqual(latest["sh600000"]["price"], 2.0)


if __name__ == "__main__":
    unittest.main()
