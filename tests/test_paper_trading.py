"""模拟交易账户回归测试 (临时库 + 固定行情, 不触网)。"""
import os
import sys
import tempfile
import unittest
from unittest import mock

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)

import data_store
import downloaders
import db  # noqa: E402
import paper_trading as pt  # noqa: E402

ZERO_FEE = {
    "commission_rate": 0.0, "commission_min": 0.0,
    "etf_commission_rate": 0.0, "etf_commission_min": 0.0,
    "stamp_tax_rate": 0.0, "transfer_fee_rate": 0.0, "slippage_rate": 0.0,
}
GRID_PARAMS = {
    "top_n": 1, "base_weight": 0.5, "grid_size": 0.04, "safety_k": 2.0,
    "n0": 3, "min_amount": 0.0, "min_history": 1,
}


class PaperTradingTest(unittest.TestCase):

    def setUp(self):
        self._old_path = db.DB_PATH
        self._tmp = tempfile.mkdtemp()
        db.DB_PATH = os.path.join(self._tmp, "t.db")
        data_store.init_db()
        pt._BARS_CACHE.update(ts=0.0, data={})
        self._patches = [
            mock.patch.object(pt, "_latest_bar_date", return_value="2026-11-27"),
            mock.patch.object(pt, "_is_holiday", return_value=False),
        ]
        for p in self._patches:
            p.start()

    def tearDown(self):
        for p in self._patches:
            p.stop()
        db.DB_PATH = self._old_path

    # ---------- 账户 ----------
    def test_create_account_inherits_fee_snapshot(self):
        data_store.set_setting("cost_commission_rate", "0.0002")
        data_store.set_setting("cost_commission_min", "5")
        aid = pt.create_account("测试网格", "ETF网格策略", 100000, GRID_PARAMS)
        acc = pt.get_account(aid)
        self.assertEqual(acc["name"], "测试网格")
        self.assertEqual(acc["strategy"], "ETF网格策略")
        self.assertEqual(float(acc["cash"]), 100000.0)
        self.assertEqual(acc["fee"]["commission_rate"], 0.0002)
        self.assertEqual(acc["fee"]["commission_min"], 5.0)

        # 之后改全局费率, 账户内快照不变
        data_store.set_setting("cost_commission_rate", "0.0009")
        self.assertEqual(pt.get_account(aid)["fee"]["commission_rate"], 0.0002)
        self.assertEqual(len(pt.list_accounts()), 1)
        pt.delete_account(aid)
        self.assertEqual(pt.list_accounts(), [])

    def test_create_account_rejects_bad_input(self):
        with self.assertRaises(ValueError):
            pt.create_account("x", "不存在策略", 100000)
        with self.assertRaises(ValueError):
            pt.create_account("x", "ETF网格策略", 0)

    def test_list_accounts_by_status_and_tick_all(self):
        """回归: list_accounts(status=...) 曾漏传参数, 导致后台线程每分钟崩一次"""
        a1 = pt.create_account("A", "ETF网格策略", 100000)
        a2 = pt.create_account("B", "ETF网格策略", 100000)
        pt.set_status(a2, "paused")
        self.assertEqual([a["id"] for a in pt.list_accounts(status="active")], [a1])
        self.assertEqual(len(pt.list_accounts()), 2)
        with mock.patch.object(pt, "_in_trading_hours", return_value=False):
            self.assertEqual(pt.tick_all()["trades"], 0)   # 不抛异常即通过

    def test_tick_claim_blocks_concurrent_process(self):
        """跨进程租约: 另一个进程已持有时, 本进程不得重复推进"""
        aid = pt.create_account("A", "ETF网格策略", 100000)
        self.assertTrue(pt._claim_tick(aid))
        with mock.patch.object(pt, "_in_trading_hours", return_value=True):
            r = pt.tick_account(aid)
        self.assertEqual(r["trades"], 0)
        self.assertIn("正在推进", r["reason"])

    def test_price_map_uses_today_snapshot_after_hours(self):
        """回归: 盘后估值曾退回上一交易日收盘价 (日线未补到当天时为上周五价),
        与界面浏览器直连的实时行情对不上, 表现为上下盈亏数字矛盾。
        现口径: 当日快照在非交易时段也采用; 隔日旧快照不采用, 退回日线收盘。"""
        from datetime import datetime
        today = datetime.now().strftime("%Y-%m-%d")
        conn = data_store.get_conn()
        conn.executemany(
            "INSERT INTO daily_bar (symbol,date,close,volume) VALUES (?,?,?,0)",
            [("sh513100", "2026-11-27", 1.913), ("sz159915", "2026-11-27", 2.50)])
        conn.commit()
        conn.close()
        data_store.save_realtime([
            {"symbol": "sh513100", "ts": today + " 14:56:52", "price": 1.932},
            {"symbol": "sz159915", "ts": "2026-11-27 14:56:52", "price": 1.900},
        ])
        px = pt._price_map(["sh513100", "sz159915"], intraday=False)
        self.assertEqual(px["sh513100"], 1.932)   # 当日快照: 盘后也采用
        self.assertEqual(px["sz159915"], 2.50)    # 隔日旧快照: 退回日线收盘价

    def test_price_map_strict_mode_drops_stale_snapshot(self):
        """盘中严格模式: 快照过期 (>90s) 的标的不参与撮合, 且不退回日线收盘价。

        回归: 曾用几十秒前的旧价 (或昨日收盘价) 判定网格/调仓阈值,
        表现为"该成交却没成交"。
        """
        from datetime import datetime, timedelta
        now = datetime.now()
        old_ts = (now - timedelta(seconds=300)).strftime("%Y-%m-%d %H:%M:%S")
        fresh_ts = (now - timedelta(seconds=10)).strftime("%Y-%m-%d %H:%M:%S")
        data_store.save_realtime([
            {"symbol": "sh510300", "ts": old_ts, "price": 3.100},
            {"symbol": "sh510500", "ts": fresh_ts, "price": 5.000},
        ])
        px = pt._price_map(["sh510300", "sh510500"], intraday=False,
                           max_age_sec=pt.MAX_SNAPSHOT_AGE_SEC)
        self.assertNotIn("sh510300", px)         # 过期: 不参与撮合
        self.assertIn("sh510500", px)
        self.assertIn("行情快照不可用", pt._price_note())

    def test_snapshot_age_sec_parses_ts(self):
        from datetime import datetime, timedelta
        ts = (datetime.now() - timedelta(seconds=42)).strftime("%Y-%m-%d %H:%M:%S")
        age = pt._snapshot_age_sec(ts)
        self.assertIsNotNone(age)
        self.assertTrue(40 <= age <= 60)
        self.assertIsNone(pt._snapshot_age_sec("坏时间"))

    # ---------- 网格 ----------
    def _run_grid(self, prices: dict, fee=None):
        aid = pt.create_account("网格", "ETF网格策略", 1_000_000, GRID_PARAMS,
                                fee=fee or ZERO_FEE)
        with mock.patch.object(pt, "_in_trading_hours", return_value=True), \
                mock.patch.object(pt, "_etf_rank", return_value=["sh513100"]), \
                mock.patch.object(pt, "_price_map", side_effect=lambda codes,
                                  intraday=False, **kw: {c: prices[c] for c in codes
                                                          if c in prices}):
            pt.tick_account(aid)
        return aid

    def _grid_tick(self, aid: int, price: float):
        """按给定价格推进一轮网格"""
        with mock.patch.object(pt, "_in_trading_hours", return_value=True), \
                mock.patch.object(pt, "_etf_rank", return_value=["sh513100"]), \
                mock.patch.object(pt, "_price_map",
                                  side_effect=lambda codes, intraday=False, **kw:
                                  {"sh513100": price}):
            pt.tick_account(aid)

    def test_grid_entry_then_sell_at_grid(self):
        aid = self._run_grid({"sh513100": 1.0})
        pos = pt.get_positions(aid)
        self.assertEqual(len(pos), 1)
        self.assertEqual(pos[0]["qty"], 500000)      # 50% 底仓, 100 股整手
        self.assertEqual(pos[0]["ref_price"], 1.0)
        self.assertAlmostEqual(float(pt.get_account(aid)["cash"]), 500000.0, places=2)

        # 涨 5% 触发网格卖出 (去抖: 需连续两轮同向越阈才成交)
        self._grid_tick(aid, 1.05)
        self.assertEqual(len([t for t in pt.get_trades(aid) if t["side"] == "sell"]), 0)
        self._grid_tick(aid, 1.05)
        trades = pt.get_trades(aid)
        sells = [t for t in trades if t["side"] == "sell"]
        self.assertEqual(len(sells), 1)
        self.assertEqual(sells[0]["reason"], "网格卖出")
        self.assertEqual(sells[0]["qty"] % 100, 0)
        self.assertGreater(float(pt.get_account(aid)["cash"]), 500000.0)

    def test_grid_buy_after_drop_and_cash_never_negative(self):
        aid = self._run_grid({"sh513100": 1.0})
        self._grid_tick(aid, 0.90)     # 去抖: 第一轮只记信号
        self._grid_tick(aid, 0.90)
        buys = [t for t in pt.get_trades(aid) if t["side"] == "buy"]
        self.assertEqual(len(buys), 2)               # 建仓 + 跌 10% 补仓
        self.assertGreaterEqual(float(pt.get_account(aid)["cash"]), 0.0)

    def test_grid_signal_resets_when_back_inside_threshold(self):
        """越阈后回落, 去抖计数清零 —— 下一次越阈需重新累计两轮"""
        aid = self._run_grid({"sh513100": 1.0})
        self._grid_tick(aid, 1.05)     # 第 1 轮越阈
        self._grid_tick(aid, 1.01)     # 回到阈值内 → 计数清零
        self._grid_tick(aid, 1.05)     # 重新越阈 → 计数又从 1 开始
        self.assertEqual(len([t for t in pt.get_trades(aid) if t["side"] == "sell"]), 0)
        self._grid_tick(aid, 1.05)
        self.assertEqual(len([t for t in pt.get_trades(aid) if t["side"] == "sell"]), 1)

    def test_fee_inherited_on_fills(self):
        fee = {"commission_rate": 0.001, "commission_min": 5.0,
               "etf_commission_rate": 0.001, "etf_commission_min": 0.2,
               "stamp_tax_rate": 0.001, "transfer_fee_rate": 0.00001,
               "slippage_rate": 0.001}
        aid = self._run_grid({"sh513100": 1.0}, fee=fee)
        trade = pt.get_trades(aid)[0]
        self.assertGreater(trade["fee"], 0.0)
        self.assertAlmostEqual(trade["price"], 1.001, places=4)   # 买入滑点
        self.assertEqual(trade["reason"], "底仓建仓")

    # ---------- 调仓 ----------
    def test_rebalance_trims_weight_deviation(self):
        params = {"top_n": 1, "weight_fraction": 0.9, "deviation_threshold": 0.05,
                  "price_trigger_pct": 10.0, "min_amount": 0.0, "min_history": 1}
        aid = pt.create_account("调仓", "ETF调仓策略", 1_000_000, params, fee=ZERO_FEE)
        with mock.patch.object(pt, "_in_trading_hours", return_value=True), \
                mock.patch.object(pt, "_etf_rank", return_value=["sh513100"]), \
                mock.patch.object(pt, "_price_map",
                                  side_effect=lambda codes, intraday=False, **kw:
                                  {"sh513100": 1.0}):
            pt.tick_account(aid)
        self.assertEqual(pt.get_positions(aid)[0]["qty"], 900000)

        # 价格翻倍以上才会让 90% 仓位的偏离度超过 5% (现金占比封顶)
        # 去抖: 需连续两轮同向越阈才成交
        for _ in range(2):
            with mock.patch.object(pt, "_in_trading_hours", return_value=True), \
                    mock.patch.object(pt, "_etf_rank", return_value=["sh513100"]), \
                    mock.patch.object(pt, "_price_map",
                                      side_effect=lambda codes, intraday=False, **kw:
                                      {"sh513100": 2.5}):
                pt.tick_account(aid)
        sells = [t for t in pt.get_trades(aid) if t["side"] == "sell"]
        self.assertTrue(sells)
        self.assertEqual(sells[0]["reason"], "偏离调仓卖出")

    def test_rebalance_price_trigger_sells_after_4pct_gain(self):
        """价格触发是主触发: 较上次成交价涨 ≥4% 且超配 → 兑现卖出"""
        params = {"top_n": 1, "weight_fraction": 0.9, "deviation_threshold": 0.04,
                  "min_amount": 0.0, "min_history": 1}
        aid = pt.create_account("调仓", "ETF调仓策略", 1_000_000, params, fee=ZERO_FEE)
        with mock.patch.object(pt, "_in_trading_hours", return_value=True), \
                mock.patch.object(pt, "_etf_rank", return_value=["sh513100"]), \
                mock.patch.object(pt, "_price_map",
                                  side_effect=lambda codes, intraday=False, **kw:
                                  {"sh513100": 1.0}):
            pt.tick_account(aid)
        # 持仓成本 1.0, 涨到 1.10 = +10% ≥ 4% → 超配 9000 元 > 碎单门槛 → 兑现卖出
        for _ in range(2):
            with mock.patch.object(pt, "_in_trading_hours", return_value=True), \
                    mock.patch.object(pt, "_etf_rank", return_value=["sh513100"]), \
                    mock.patch.object(pt, "_price_map",
                                      side_effect=lambda codes, intraday=False, **kw:
                                      {"sh513100": 1.10}):
                pt.tick_account(aid)
        sells = [t for t in pt.get_trades(aid) if t["side"] == "sell"]
        self.assertTrue(sells)
        self.assertEqual(sells[0]["reason"], "价格触发卖出")

    # ---------- 连续竞价时段 ----------
    def test_trading_hours_exclude_call_auction(self):
        from datetime import datetime

        def at(h, m, day=30):
            return datetime(2026, 11, day, h, m)

        self.assertFalse(pt._in_trading_hours(at(9, 20)))    # 开盘集合竞价
        self.assertFalse(pt._in_trading_hours(at(9, 25)))
        self.assertTrue(pt._in_trading_hours(at(9, 30)))
        self.assertTrue(pt._in_trading_hours(at(14, 56)))
        self.assertFalse(pt._in_trading_hours(at(14, 58)))   # 收盘集合竞价
        self.assertFalse(pt._in_trading_hours(at(15, 0)))
        self.assertFalse(pt._in_trading_hours(at(12, 0)))    # 午休
        self.assertFalse(pt._in_trading_hours(at(10, 0, day=28)))  # 周六

    # ---------- 交易时点闸门 ----------
    def test_grid_blocked_outside_trading_hours(self):
        """非交易时段不得按上一交易日收盘价造假成交"""
        aid = self._run_grid({"sh513100": 1.0})
        n0 = len(pt.get_trades(aid))
        with mock.patch.object(pt, "_in_trading_hours", return_value=False), \
                mock.patch.object(pt, "_etf_rank", return_value=["sh513100"]), \
                mock.patch.object(pt, "_price_map",
                                  side_effect=lambda codes, intraday=False, **kw:
                                  {"sh513100": 1.20}):
            r = pt.tick_account(aid)
        self.assertEqual(r["trades"], 0)
        self.assertIn("非交易时段", r["reason"])
        self.assertEqual(len(pt.get_trades(aid)), n0)

    def test_factor_blocked_outside_session(self):
        aid = pt.create_account("ETF", "ETF策略", 100000,
                                {"top_n": 1, "weight_fraction": 1.0}, fee=ZERO_FEE)
        with mock.patch.object(pt, "_in_trading_hours", return_value=False):
            r = pt.tick_account(aid)
        self.assertEqual(r["trades"], 0)
        self.assertIn("非交易时段", r["reason"])
        self.assertEqual(pt.get_trades(aid), [])

    def test_factor_feat_not_ready_keeps_retry_flag(self):
        aid = pt.create_account("ETF", "ETF策略", 100000,
                                {"top_n": 1, "weight_fraction": 1.0}, fee=ZERO_FEE)
        with mock.patch.object(pt, "_in_trading_hours", return_value=True), \
                mock.patch.object(pt.data_store, "load_feat_cached", return_value={}):
            r = pt.tick_account(aid)
        self.assertEqual(r["trades"], 0)
        # 因子未就绪时不写 last_daily_date, 以便调度器稍后重试
        self.assertIsNone(pt.get_account(aid)["last_daily_date"])


if __name__ == "__main__":
    unittest.main()
