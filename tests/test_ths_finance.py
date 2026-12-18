# -*- coding: utf-8 -*-
"""ths_finance 补充源 provider 测试 (issue #20, 不联网, 全部假响应)

覆盖验收标准 2 要求的 4 类:
  1. Key 缺失时正确降级 (不抛异常)
  2. 非交易日 date_ms 被过滤 (不发起请求)
  3. 涨停池字段解析正确 (固定 JSON fixture, 不含真实 Key)
  4. 限流 4001 触发退避重试 (mock HTTP 层)
"""
import os
import sys
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import ths_source as ts
import ths_finance as tf


ALWAYS_TRADING = lambda d: True          # noqa: E731  测试注入: 恒为交易日
NEVER_TRADING = lambda d: False          # noqa: E731  测试注入: 恒为非交易日

# 官方文档响应示例改写 (688228 实测形态), 无任何真实 Key
POOL_ENVELOPE = {
    "code": 0, "message": "success", "request_id": "req-1",
    "data": {
        "timestamp": 1765900800000,
        "pagination": {"total": 2, "pages": 1, "size": 200, "page": 1},
        "item": [
            {"thscode": "688228.SH", "ticker": "688228", "name": "开普云",
             "is_st": False, "is_new": False, "last_price": 56.78,
             "price_change_ratio_pct": 20.0007, "limit_up_time": "13:46",
             "limit_up_reason": "AI算力", "continue_day_text": "2连板",
             "continue_day_cnt": 2, "seal_money": 56400000.0,
             "max_seal_money": 88000000.0},
            {"thscode": "603986.SH", "ticker": "603986", "name": "兆易创新",
             "is_st": False, "is_new": False, "last_price": 118.23,
             "price_change_ratio_pct": 10.0008, "limit_up_time": "09:34",
             "limit_up_reason": "", "continue_day_text": "首板",
             "continue_day_cnt": 1, "seal_money": 123456789.12,
             "max_seal_money": 234567890.12},
        ],
    },
}

LADDER_ENVELOPE = {
    "code": 0, "data": {
        "timestamp": 1765900800000,
        "window": {"length": 30, "date_list": ["20250620"]},
        "item": [
            {"date": "20250620", "boards": {
                "two_board": [{"thscode": "603986.SH", "ticker": "603986",
                               "name": "兆易创新", "board_num": 2,
                               "seal_nextday": True, "sign_level": 1}],
                "three_board": [{"thscode": "000001.SZ", "ticker": "000001",
                                  "name": "平安银行", "board_num": 3,
                                  "seal_nextday": False, "sign_level": 2}],
            }},
        ],
    },
}

STATS_ENVELOPE = {
    "code": 0, "data": {
        "timestamp": 1791957420015, "trade_date": "2026-10-12",
        "seal_rate": 0.647887323943662, "open_stock_count": 25,
        "limit_up_stock_count": 46, "touched_limit_up_stock_count": 71,
        "page_boards": [{"board_level": "two", "stock_count": 14,
                         "promotion_rate": 0.25}],
        "exact_boards": [{"board_num": 2, "stock_count": 14}],
    },
}


class _HttpRecorder:
    """替换 ths_source._http_get_json: 记录调用并返回预置信封。"""

    def __init__(self, payload):
        self.payload = payload
        self.calls = []

    def __call__(self, path, params=None, api_key=None):
        self.calls.append({"path": path, "params": dict(params or {}),
                           "api_key": api_key})
        return self.payload


class KeyDegradeTest(unittest.TestCase):
    """验收类 1: Key 缺失 → provider 不可用, 取数降级为空, 不抛异常"""

    def setUp(self):
        self._old_loaded = ts._ENV_LOADED
        self._old_h = os.environ.pop(tf.KEY_ENV, None)
        self._old_t = os.environ.pop(tf.KEY_ENV_FALLBACK, None)
        ts._ENV_LOADED = True                     # 跳过 .env 文件

    def tearDown(self):
        ts._ENV_LOADED = self._old_loaded
        for k, v in ((tf.KEY_ENV, self._old_h), (tf.KEY_ENV_FALLBACK, self._old_t)):
            if v is not None:
                os.environ[k] = v

    def test_missing_key_degrades(self):
        self.assertEqual(tf.resolve_api_key(), "")
        self.assertFalse(tf.available())
        p = tf.ThsFinanceProvider(is_trading_day=ALWAYS_TRADING)
        self.assertFalse(p.available())
        # 全部取数入口: 空结果 + 不抛
        self.assertEqual(p.limit_up_pool("2026-12-17"), [])
        self.assertEqual(p.limit_down_pool("2026-12-17"), [])
        self.assertEqual(p.limit_break_pool("2026-12-17"), [])
        self.assertEqual(p.limit_up_ladder(), [])
        self.assertIsNone(p.limit_up_statistics("2026-12-17"))
        self.assertEqual(p.daily_bars(["sh600519"], "2026-01-01", "2026-01-31"), {})
        h = p.health_check()
        self.assertFalse(h["ok"])
        self.assertNotIn("api_key_plain", h)

    def test_env_key_priority(self):
        os.environ[tf.KEY_ENV_FALLBACK] = "ths-fallback-key"
        self.assertEqual(tf.resolve_api_key(), "ths-fallback-key")
        os.environ[tf.KEY_ENV] = "hithink-primary-key"
        self.assertEqual(tf.resolve_api_key(), "hithink-primary-key")
        self.assertTrue(tf.available())

    def test_api_error_degrades_not_raises(self):
        """接口报错 (如超一年范围 code=1002) → 空结果, 不阻断"""
        p = tf.ThsFinanceProvider(api_key="k", is_trading_day=ALWAYS_TRADING)
        old = ts._http_get_json

        def boom(path, params=None, api_key=None):
            raise ts.ThsParamError("超出范围", code=1002)

        ts._http_get_json = boom
        try:
            self.assertEqual(p.limit_up_pool("2025-12-01"), [])
            self.assertIsNone(p.limit_up_statistics("2025-12-01"))
            self.assertEqual(p.limit_up_ladder(), [])
        finally:
            ts._http_get_json = old


class TradingDayFilterTest(unittest.TestCase):
    """验收类 2: 非交易日 date_ms 被过滤, 不发起 HTTP 请求"""

    def setUp(self):
        self.rec = _HttpRecorder(POOL_ENVELOPE)
        self._old = ts._http_get_json
        ts._http_get_json = self.rec

    def tearDown(self):
        ts._http_get_json = self._old

    def test_non_trading_day_no_request(self):
        p = tf.ThsFinanceProvider(api_key="k", is_trading_day=NEVER_TRADING)
        self.assertEqual(p.limit_up_pool("2026-12-19"), [])       # 周六
        self.assertEqual(p.limit_down_pool("2026-12-19"), [])
        self.assertEqual(p.limit_break_pool("2026-12-19"), [])
        self.assertIsNone(p.limit_up_statistics("2026-12-19"))
        self.assertEqual(self.rec.calls, [])

    def test_trading_day_sends_date_ms(self):
        p = tf.ThsFinanceProvider(api_key="k", is_trading_day=ALWAYS_TRADING)
        rows = p.limit_up_pool("2026-12-17")
        self.assertEqual(len(self.rec.calls), 1)
        ms = self.rec.calls[0]["params"]["date_ms"]
        self.assertEqual(ts._from_ms(ms), "2026-12-17")           # 上海零点毫秒戳
        self.assertEqual(self.rec.calls[0]["api_key"], "k")
        self.assertEqual(len(rows), 2)

    def test_calendar_failure_falls_through(self):
        """日历不可用 (注入抛异常) → 保守放行, 由 API 侧判定, 不静默吞请求"""
        def bad(d):
            raise RuntimeError("日历挂了")

        p = tf.ThsFinanceProvider(api_key="k", is_trading_day=bad)
        p.limit_up_pool("2026-12-19")
        self.assertEqual(len(self.rec.calls), 1)


class PoolParseTest(unittest.TestCase):
    """验收类 3: 涨停池/天梯/统计字段解析 (固定 fixture, 不含真实 Key)"""

    def setUp(self):
        self._old = ts._http_get_json
        self.p = tf.ThsFinanceProvider(api_key="k", is_trading_day=ALWAYS_TRADING)

    def tearDown(self):
        ts._http_get_json = self._old

    def test_limit_up_pool_fields(self):
        ts._http_get_json = _HttpRecorder(POOL_ENVELOPE)
        rows = self.p.limit_up_pool("2026-12-17")
        self.assertEqual(len(rows), 2)
        r = rows[0]
        self.assertEqual(r["symbol"], "sh688228")
        self.assertEqual(r["source"], "ths_finance")
        self.assertEqual(r["trade_date"], "2026-12-17")
        self.assertEqual(r["limit_up_time"], "13:46")
        self.assertEqual(r["limit_up_reason"], "AI算力")
        self.assertEqual(r["board_cnt"], 2)
        self.assertEqual(r["board_text"], "2连板")
        self.assertAlmostEqual(r["seal_money"], 56400000.0)
        self.assertAlmostEqual(r["max_seal_money"], 88000000.0)
        self.assertFalse(r["is_st"])
        self.assertTrue(r["data_ts"].startswith("20"), r["data_ts"])
        self.assertEqual(rows[1]["symbol"], "sh603986")

    def test_pool_pagination(self):
        page1 = {
            "code": 0, "data": {
                "timestamp": 1, "pagination": {"total": 3, "pages": 2,
                                               "size": 200, "page": 1},
                "item": POOL_ENVELOPE["data"]["item"]}}
        page2 = {
            "code": 0, "data": {
                "timestamp": 1, "pagination": {"total": 3, "pages": 2,
                                               "size": 200, "page": 2},
                "item": [POOL_ENVELOPE["data"]["item"][0]]}}
        seq = [page1, page2]
        rec = []

        def fake(path, params=None, api_key=None):
            rec.append(params["page"])
            return seq.pop(0)

        ts._http_get_json = fake
        rows = self.p.limit_up_pool("2026-12-17")
        self.assertEqual(rec, [1, 2])
        self.assertEqual(len(rows), 3)

    def test_ladder_flatten_with_seal_nextday(self):
        ts._http_get_json = _HttpRecorder(LADDER_ENVELOPE)
        rows = self.p.limit_up_ladder()
        self.assertEqual(len(rows), 2)
        by = {r["symbol"]: r for r in rows}
        self.assertEqual(set(by), {"sh603986", "sz000001"})
        self.assertEqual(by["sh603986"]["trade_date"], "2025-06-20")
        self.assertEqual(by["sh603986"]["board_num"], 2)
        self.assertIs(by["sh603986"]["seal_nextday"], True)
        self.assertIs(by["sz000001"]["seal_nextday"], False)

    def test_statistics_parse(self):
        ts._http_get_json = _HttpRecorder(STATS_ENVELOPE)
        d = self.p.limit_up_statistics("2026-10-12")
        self.assertEqual(d["trade_date"], "2026-10-12")
        self.assertAlmostEqual(d["seal_rate"], 0.647887323943662)
        self.assertEqual(d["open_stock_count"], 25)
        self.assertEqual(d["touched_limit_up_stock_count"], 71)
        self.assertEqual(d["page_boards"][0]["board_level"], "two")
        self.assertEqual(d["exact_boards"][0]["board_num"], 2)
        self.assertEqual(d["source"], "ths_finance")


class RateLimitRetryTest(unittest.TestCase):
    """验收类 4: 限流 code=4001 → 指数退避重试, 最多 MAX_RETRIES 次后降级"""

    class _Resp:
        def __init__(self, status=200, payload=None, text=""):
            self.status_code = status
            self._payload = payload
            self.text = text or str(payload)

        def json(self):
            return self._payload

    def setUp(self):
        self._old_get = ts.requests.get
        self._old_interval = ts.MIN_INTERVAL
        self._old_backoff = ts.BACKOFF_BASE
        ts.MIN_INTERVAL = 0.0
        ts.BACKOFF_BASE = 0.0
        self.calls = []

    def tearDown(self):
        ts.requests.get = self._old_get
        ts.MIN_INTERVAL = self._old_interval
        ts.BACKOFF_BASE = self._old_backoff

    def _serve(self, *responses):
        seq = list(responses)

        def fake(url, params=None, headers=None, timeout=None):
            self.calls.append(headers.get("X-api-key"))
            return seq.pop(0) if len(seq) > 1 else seq[0]

        ts.requests.get = fake

    def test_4001_retried_then_success(self):
        self._serve(self._Resp(200, {"code": 4001, "message": "限流"}),
                    self._Resp(200, {"code": 4001, "message": "限流"}),
                    self._Resp(200, POOL_ENVELOPE))
        p = tf.ThsFinanceProvider(api_key="k", is_trading_day=ALWAYS_TRADING)
        rows = p.limit_up_pool("2026-12-17")
        self.assertEqual(len(self.calls), 3)                 # 2 次 4001 + 成功
        self.assertEqual(len(rows), 2)
        self.assertTrue(all(h == "k" for h in self.calls))   # 用 provider 自己的 Key

    def test_4001_exhausts_then_degrades(self):
        self._serve(self._Resp(200, {"code": 4001, "message": "限流"}))
        p = tf.ThsFinanceProvider(api_key="k", is_trading_day=ALWAYS_TRADING)
        rows = p.limit_up_pool("2026-12-17")
        self.assertEqual(len(self.calls), ts.MAX_RETRIES + 1)
        self.assertEqual(rows, [])                           # 重试耗尽 → 降级空结果


class RequirementsTest(unittest.TestCase):
    """issue #20 验收类 3 (需求侧): 涨停事件研究声明可选字段且不改既有 datasets"""

    def test_optional_fields_declared(self):
        import data_manager
        req = data_manager.STRATEGY_REQUIREMENTS["涨停事件研究"]
        self.assertEqual(req["datasets"], ["daily_bar", "ann", "fundamental"])
        fields = req["optional_fields"]["fields"]
        for want in ("涨停时间", "涨停原因", "连板天数", "封单额", "峰值封单额",
                     "炸板标记", "次日续封(seal_nextday)", "龙虎榜上榜记录",
                     "机构买卖详情"):
            self.assertIn(want, fields)
        self.assertIn("降级", req["optional_fields"]["note"])


if __name__ == "__main__":
    unittest.main(verbosity=2)
