"""模拟盘涨跌停拦截单元测试 (issue #17 第一段)

构造: 临时库 + 固定昨收日线 + mock 实时价, 不触网。
运行: py -3.13 -m unittest tests.test_paper_price_limits -v
"""
import inspect
import os
import sys
import tempfile
import unittest
from datetime import datetime
from unittest import mock

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)

import data_store  # noqa: E402
import db  # noqa: E402
import paper_trading as pt  # noqa: E402
from backtest_engine import CostModel  # noqa: E402

ZERO_FEE = {
    "commission_rate": 0.0, "commission_min": 0.0,
    "etf_commission_rate": 0.0, "etf_commission_min": 0.0,
    "stamp_tax_rate": 0.0, "transfer_fee_rate": 0.0, "slippage_rate": 0.0,
}
GRID_PARAMS = {
    "top_n": 1, "base_weight": 0.5, "grid_size": 0.04, "safety_k": 2.0,
    "n0": 3, "min_amount": 0.0, "min_history": 1,
}
# 昨收基准日 (涨跌停价 = 昨收 ± 10%)
PREV_DATE = "2026-11-27"
CODE = "sh513100"        # ETF: 涨跌停 10%


class PaperPriceLimitTest(unittest.TestCase):

    def setUp(self):
        self._old_path = db.DB_PATH
        self._tmp = tempfile.mkdtemp()
        db.DB_PATH = os.path.join(self._tmp, "t.db")
        data_store.init_db()
        pt._BARS_CACHE.update(ts=0.0, data={})
        pt._PRICE_STATE.note = ""          # 线程本地 note 清零, 防跨测试泄漏

    def tearDown(self):
        db.DB_PATH = self._old_path

    def _insert_prev_close(self, code: str, close: float):
        conn = data_store.get_conn()
        conn.execute(
            "INSERT OR REPLACE INTO daily_bar (symbol,date,close,volume) "
            "VALUES (?,?,?,0)", (code, PREV_DATE, close))
        conn.commit()
        conn.close()

    def _grid_tick(self, aid: int, price: float, code: str = CODE):
        """按给定实时价推进一轮网格 (去抖: 网格触发需连续两轮同向)"""
        with mock.patch.object(pt, "_in_trading_hours", return_value=True), \
                mock.patch.object(pt, "_latest_bar_date", return_value=PREV_DATE), \
                mock.patch.object(pt, "_is_holiday", return_value=False), \
                mock.patch.object(pt, "_etf_rank", return_value=[code]), \
                mock.patch.object(pt, "_price_map",
                                  side_effect=lambda codes, intraday=False, **kw:
                                  {code: price}):
            pt.tick_account(aid)

    # ---------- 验收 1: 涨停买入拦截 ----------
    def test_buy_blocked_at_limit_up(self):
        """昨收 1.0 → 涨停价 1.10; 现价触板 → 拒买, 无成交记录 + note 有原因"""
        self._insert_prev_close(CODE, 1.0)
        aid = pt.create_account("涨停买", "ETF网格策略", 1_000_000,
                                GRID_PARAMS, fee=ZERO_FEE)
        self._grid_tick(aid, 1.10)
        self.assertEqual(pt.get_trades(aid), [])          # 无成交记录
        self.assertEqual(pt.get_positions(aid), [])       # 无持仓
        self.assertIn("涨停拦截", pt._price_note())        # 与快照过期同通道

    def _seed_position(self, aid: int):
        """手工建仓 (绕过网格信号路径, 只测 _sell 撮合出口)"""
        conn = data_store.get_conn()
        conn.execute(
            "INSERT INTO paper_position (account_id,code,name,qty,cost,entry_date,"
            "ref_price,mb,ms,last_dir) VALUES (?,?,?,?,?,?,?,?,?,?)",
            (aid, CODE, "测试标的", 1000, 1.0, PREV_DATE, 1.0, 0, 0, ""))
        conn.commit()
        conn.close()

    # ---------- 验收 2: 跌停卖出拦截 ----------
    def test_sell_blocked_at_limit_down(self):
        """昨收 1.0 → 跌停价 0.90; 现价触跌停 → 拒卖, 持仓不变 (直接测撮合出口)"""
        self._insert_prev_close(CODE, 1.0)
        aid = pt.create_account("跌停卖", "ETF网格策略", 1_000_000,
                                GRID_PARAMS, fee=ZERO_FEE)
        self._seed_position(aid)
        conn = data_store.get_conn()
        try:
            fp = pt._sell(conn, aid, CODE, "测试标的", 1000, 0.90,
                          "测试卖出", CostModel(**ZERO_FEE))
            conn.commit()
        finally:
            conn.close()
        self.assertIsNone(fp)                              # 拒绝成交
        self.assertEqual(len(pt.get_positions(aid)), 1)    # 持仓不变
        self.assertIn("跌停拦截", pt._price_note())

    def test_sell_allowed_above_limit_down(self):
        """现价 0.91 (跌停上方 1 分, 差值 > PRICE_TOL) → 正常卖出"""
        self._insert_prev_close(CODE, 1.0)
        aid = pt.create_account("跌停上方", "ETF网格策略", 1_000_000,
                                GRID_PARAMS, fee=ZERO_FEE)
        self._seed_position(aid)
        conn = data_store.get_conn()
        try:
            fp = pt._sell(conn, aid, CODE, "测试标的", 1000, 0.91,
                          "测试卖出", CostModel(**ZERO_FEE))
            conn.commit()
        finally:
            conn.close()
        self.assertAlmostEqual(fp, 0.91, places=4)
        self.assertEqual(pt.get_positions(aid), [])        # 已清仓

    # ---------- 验收 3: 涨停下方 1 分正常成交 ----------
    def test_fill_allowed_below_limit(self):
        """昨收 1.0 建仓后, 现价 1.09 (涨停下方 1 分, 差值 > PRICE_TOL) → 网格卖出正常成交"""
        self._insert_prev_close(CODE, 1.0)
        aid = pt.create_account("触板下方", "ETF网格策略", 1_000_000,
                                GRID_PARAMS, fee=ZERO_FEE)
        self._grid_tick(aid, 1.0)                         # 建仓 ref_price=1.0
        self._grid_tick(aid, 1.09)                        # +9% ≥ 4%, 第 1 轮记信号
        self._grid_tick(aid, 1.09)                        # 第 2 轮触发卖出
        sells = [t for t in pt.get_trades(aid) if t["side"] == "sell"]
        self.assertEqual(len(sells), 1)
        self.assertAlmostEqual(sells[0]["price"], 1.09, places=4)

    def test_missing_prev_close_never_blocks(self):
        """昨收缺失时无法判定涨跌停 → 放行, 不误伤 (验收 3 反向)"""
        aid = pt.create_account("无昨收", "ETF网格策略", 1_000_000,
                                GRID_PARAMS, fee=ZERO_FEE)
        self._grid_tick(aid, 1.10)                        # 无日线, 不拦截
        self.assertEqual(len(pt.get_trades(aid)), 1)
        self.assertEqual(pt._price_note(), "")

    def test_stock_default_pct_when_st_unknown(self):
        """ST 标记取不到时按默认板块涨跌幅 (主板 10%), 不因缺字段跳过判定"""
        code = "sh600000"
        self._insert_prev_close(code, 10.0)               # 涨停 11.0 / 跌停 9.0
        aid = pt.create_account("主板", "ETF网格策略", 1_000_000,
                                GRID_PARAMS, fee=ZERO_FEE)
        self._grid_tick(aid, 11.0, code=code)
        self.assertEqual(pt.get_trades(aid), [])
        self.assertIn("涨停拦截", pt._price_note())

    # ---------- 钩子位: _can_fill 纯函数 ----------
    def test_can_fill_hook(self):
        """可成交性判定抽成纯函数 (第二段盘口只在此扩展), 返回 (bool, reason)"""
        ok, note = pt._can_fill("buy", "sh600000", 11.0, 10.0, False, "2026-12-18")
        self.assertFalse(ok)                              # 涨停价拒买
        self.assertIn("涨停拦截", note)
        ok, note = pt._can_fill("sell", "sh600000", 9.0, 10.0, False, "2026-12-18")
        self.assertFalse(ok)                              # 跌停价拒卖
        self.assertIn("跌停拦截", note)
        ok, note = pt._can_fill("buy", "sh600000", 10.99, 10.0, False, "2026-12-18")
        self.assertTrue(ok)                               # 涨停下方 1 分放行
        self.assertEqual(note, "")
        ok, note = pt._can_fill("buy", "sh600000", 11.2, 10.0, False, "2026-12-18")
        self.assertFalse(ok)                              # 越过涨停价同样拒买

    def test_pre_close_priority_from_realtime_quote(self):
        """基准价优先取当日快照 pre_close: 昨收日线 1.0 / 快照 pre_close 2.0 → 涨停 2.20"""
        self._insert_prev_close(CODE, 1.0)
        today = datetime.now().strftime("%Y-%m-%d")
        data_store.save_realtime([
            {"symbol": CODE, "ts": today + " 14:56:52", "price": 2.20, "pre_close": 2.0},
        ])
        aid = pt.create_account("快照昨收", "ETF网格策略", 1_000_000,
                                GRID_PARAMS, fee=ZERO_FEE)
        conn = data_store.get_conn()
        try:
            fp = pt._buy(conn, aid, CODE, "测试标的", 100, 2.20, "测试买入",
                         CostModel(**ZERO_FEE))
            conn.commit()
        finally:
            conn.close()
        self.assertIsNone(fp)                             # 拒买
        self.assertEqual(pt.get_trades(aid), [])
        self.assertIn("涨停价 2.20", pt._price_note())    # 用的是快照 pre_close 而非日线

    # ---------- 验收 4: 四条路径全覆盖 (无绕过) ----------
    def test_all_tick_paths_route_through_buy_sell(self):
        """四条 tick 路径的成交都必须经 _buy/_sell 入口 (含调仓/信号中转)"""
        routes = {"_tick_grid": ("_buy(", "_sell("),
                  "_tick_rebalance": ("_rebalance_to_target(", "_buy("),
                  "_tick_factor": ("_rebalance_to_target(", "_sell("),
                  "_tick_custom": ("_apply_signal(",)}
        for fn, tokens in routes.items():
            src = inspect.getsource(getattr(pt, fn))
            for tok in tokens:
                self.assertIn(tok, src, f"{fn} 应经 {tok} 撮合")
        # 拦截逻辑必须挂在 _buy/_sell 入口 (唯一撮合出口)
        self.assertIn("_limit_block_reason", inspect.getsource(pt._buy))
        self.assertIn("_limit_block_reason", inspect.getsource(pt._sell))
        # 成交流水只有 _log_trade 一处写入, 且只被 _buy/_sell 调用 → 无绕过通道
        self.assertEqual(inspect.getsource(pt).count("INSERT INTO paper_trade"), 1)
        self.assertEqual(inspect.getsource(pt._buy).count("_log_trade("), 1)
        self.assertEqual(inspect.getsource(pt._sell).count("_log_trade("), 1)

    # ---------- 验收 7: 展示口径不变 ----------
    def test_price_map_display_untouched(self):
        """intraday=False 估值场景仍走原口径 (当日快照采用/隔日退日线)"""
        from datetime import datetime
        today = datetime.now().strftime("%Y-%m-%d")
        self._insert_prev_close(CODE, 1.913)
        data_store.save_realtime([
            {"symbol": CODE, "ts": today + " 14:56:52", "price": 2.10},
        ])
        px = pt._price_map([CODE], intraday=False)
        self.assertEqual(px[CODE], 2.10)                  # 估值不做涨跌停拦截


if __name__ == "__main__":
    unittest.main()
