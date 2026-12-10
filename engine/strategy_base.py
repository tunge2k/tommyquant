# -*- coding: utf-8 -*-
"""从 backtest_engine.py 自动拆出的模块 (重构 v1.0.0)"""
import pandas as pd
import numpy as np
import os

from concurrent.futures import ThreadPoolExecutor, as_completed
import price_limits

from .events import MarketBarEvent, SignalEvent, FillEvent
from .ma30 import (fundamental_asof, weekly_bull_weeks,
                   weekly_long_trend_ok, weekly_ma30_premium)

"""BaseStrategy / FunctionStrategyAdapter"""


class BaseStrategy:
    """策略基类

    子类实现 on_bar 产生买卖信号。
    函数式 select(snapshot) 策略可用 FunctionStrategyAdapter 包装。
    """

    name = "base"
    params: dict = {}

    def on_init(self, context: dict) -> None:
        pass

    def on_bar(self, event: MarketBarEvent) -> SignalEvent | None:
        """接收每日行情, 返回信号 (买入列表 + 卖出列表)"""
        return None

    def on_trade(self, fill: FillEvent) -> None:
        """成交回报回调"""
        pass

    def on_finish(self) -> None:
        pass


class FunctionStrategyAdapter(BaseStrategy):
    """把函数式 select(snapshot, **params) 包装成 BaseStrategy"""

    def __init__(self, select_fn, name="adaptive", **params):
        self.select_fn = select_fn
        self.name = name
        self.params = params
        self._pending_sells = []   # 上一选股日标记的卖出 (T+1 执行)

    def on_bar(self, event: MarketBarEvent) -> SignalEvent | None:
        date = event.date
        snap = event.snapshot
        buys = []
        sells = list(self._pending_sells)
        self._pending_sells = []

        # 选股日: 用当日截面选股
        if snap and len(snap) >= self.params.get("top_n", 5):
            # 注入财务上下文 (避免未来函数); _sel_date 供需要 as-of 的选股函数读取
            # (事件引擎 snapshot 行不含 date 字段, 见 BarIndex._cols)
            _ctx = fundamental_asof(date)
            for _sc, _row in snap.items():
                if _ctx["map"]:
                    _row["_f"] = _ctx["map"].get(_sc)
                    _row["_fmed"] = _ctx["median"]
                _row["_sel_date"] = date
            try:
                selected = self.select_fn(snap, **self.params) or []
            except Exception:
                selected = []
            buys = [c for c in selected if c in snap][:self.params.get("top_n", 5)]
            # 现有持仓中不在新选股池的 → 标记卖出 (周度换仓)
            # (卖出在 ExecutionEngine 中根据持仓与 buys 决定)
        return SignalEvent(date, buys, sells) if (buys or sells) else None


# 价格触发再平衡: 单一标的相对"上次建仓/调仓价"涨跌达到该幅度 → 调回目标权重
# (仓位占比 75% 时, 价格变动 4% 仅带来约 1% 的权重变化, 单靠权重阈值会长期不调仓)
PRICE_REBAL_THRESHOLD = 0.04

# 建仓趋势确认: 周 MA30 上升之外, 还要求最近 N 个完整周为阳线 (收盘>开盘)
MA30_BULL_WEEKS = 2
# 不追高: 最新价相对周 MA30 的溢价上限 (10%); None/0 = 关闭
MA30_MAX_PREMIUM = 0.10





def _entry_confirm_ok(ma30_cache: dict, code: str, date,
                      bull_weeks: int = None, max_premium: float = None) -> bool:
    """建仓确认的后三道门槛: 连续 N 周阳线 + 不追高 + 长期趋势向上

    与「周K MA30 连续上升」共同构成建仓确认, 用于过滤假突破/死猫反弹导致的
    "建仓后数日即被 MA30 走弱清仓"的草率建仓。仅拦买入, 不影响存量持仓。
    数据不足时一律放行 (与 MA30 选股过滤的放行口径一致)。
    """
    bw = MA30_BULL_WEEKS if bull_weeks is None else int(bull_weeks)
    mp = MA30_MAX_PREMIUM if max_premium is None else float(max_premium)
    if weekly_bull_weeks(ma30_cache, code, date, bw) is False:
        return False
    # 长期趋势向上: 价格站上最长可用周均线(MA120→MA60), 且周MA30在长均线之上
    # 过滤下跌趋势中的短期反弹 (如 2023 年中的 510050 空头排列)
    if weekly_long_trend_ok(ma30_cache, code, date) is False:
        return False
    if mp:
        prem = weekly_ma30_premium(ma30_cache, code, date)
        if prem is not None and prem > mp:
            return False
    return True


