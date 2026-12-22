# -*- coding: utf-8 -*-
"""从 backtest_engine.py 自动拆出的模块 (重构 v1.0.0)"""
import pandas as pd
import numpy as np
import os

from concurrent.futures import ThreadPoolExecutor, as_completed
import price_limits

from .event_driven import EventDrivenBacktest, calc_performance
from .strategy_base import BaseStrategy, FunctionStrategyAdapter
from .barindex import build_date_index
from .ma30 import fundamental_asof
from .strategies import _est_pe_pb

"""兼容入口：run_backtest / calc_performance / get_today_picks"""


# ==================== 回测引擎 (兼容入口) ====================

def run_backtest(feat: dict, select_fn, strategy_params: dict = None,
                 initial_capital: float = 1_000_000, top_n: int = 5,
                 hold_days: int = 5, limit_up_pct: float = 9.5,
                 start_date=None, end_date=None, cost_params: dict = None,
                 use_strategy_class: bool = False,
                 limit_rules: dict = None) -> dict:
    """
    完整资金曲线回测

    Args:
        select_fn: 选股函数 或 BaseStrategy 实例 (use_strategy_class=True 时)
        use_strategy_class: True 时 select_fn 是 BaseStrategy 实例, 直接使用

    Returns:
        dict with: curve_df, performance dict, trades list,
                  selection_dates (list), trade_dates (list), lu_dates (list)
    """
    if strategy_params is None:
        strategy_params = {}
    strategy_params.setdefault("top_n", top_n)
    # 持仓数可能与 run_backtest 形参不同 (UI 通过 strategy_params 传入), 以策略参数为准
    try:
        top_n = int(strategy_params.get("top_n", top_n))
    except (TypeError, ValueError):
        pass

    # 日期区间合法性检查 (交易天数不足直接返回空)
    bars = build_date_index(feat)
    all_trade_days = list(bars.all_dates)
    if start_date is not None:
        sd = pd.Timestamp(start_date)
        all_trade_days = [d for d in all_trade_days if d >= sd]
    if end_date is not None:
        ed = pd.Timestamp(end_date)
        all_trade_days = [d for d in all_trade_days if d <= ed]

    if len(all_trade_days) < 20:
        return {"curve": pd.DataFrame(), "trades": [], "performance": {},
                "selection_dates": [], "trade_dates": [], "lu_dates": [],
                "all_trade_days": all_trade_days}

    # 构造策略实例
    if use_strategy_class and isinstance(select_fn, BaseStrategy):
        strategy = select_fn
    else:
        # 函数式策略 → BaseStrategy 适配器
        strategy = FunctionStrategyAdapter(
            select_fn, name=getattr(select_fn, "__name__", "adaptive"),
            **strategy_params)

    # 事件驱动引擎 (T+1 开盘撮合 + A 股真实成本模型)
    engine = EventDrivenBacktest(
        feat, strategy,
        initial_capital=initial_capital,
        top_n=top_n,
        hold_days=hold_days,
        limit_up_pct=limit_up_pct,
        start_date=start_date,
        end_date=end_date,
        cost_params=cost_params,
        limit_rules=limit_rules,
    )
    return engine.run()


# ==================== 今日选股 ====================

def get_today_picks(feat: dict, select_fn=None, strategy_params: dict = None,
                    top_n: int = 10, selected=None) -> pd.DataFrame:
    """获取今日（或最新一个交易日）的选股

    selected: 外部已按策略优先级排好的代码列表 (feat 键名, 来自
    engine.pick_adapters); 传入时跳过 select_fn, 返回顺序 = 传入顺序
    (即策略优先级), 不做任何重排。
    """
    if not feat:
        return pd.DataFrame()

    # 取所有股票最新日期 (数据已按日期升序, 直接看最后一行)
    latest_date = max(df["date"].iloc[-1] for df in feat.values() if len(df))
    latest_snap = {}
    for sc, df in feat.items():
        if len(df) and df["date"].iloc[-1] == latest_date:
            latest_snap[sc] = df.iloc[-1].to_dict()

    # 注入财务上下文 (今日选股用最新可见财报)
    _ctx = fundamental_asof(latest_date)
    if _ctx["map"]:
        for _sc, _row in latest_snap.items():
            _row["_f"] = _ctx["map"].get(_sc)
            _row["_fmed"] = _ctx["median"]

    if selected is None:
        if select_fn is None:
            return pd.DataFrame()
        if strategy_params is None:
            strategy_params = {}
        strategy_params["top_n"] = 50  # 多取一些
        selected = select_fn(latest_snap, **strategy_params)

    # 构造结果 (保持 selected 顺序, 顺序即策略优先级)
    rows = []
    for sc in selected[:top_n]:
        row = latest_snap.get(sc)
        if row is None:
            continue
        code = sc[2:]
        f = row.get("_f") or {}
        rows.append({
            "code": code,
            "sina_code": sc,
            "date": latest_date.strftime("%Y-%m-%d"),
            "close": row["close"],
            "ret_5": row.get("ret_5", 0),
            "ret_20": row.get("ret_20", 0),
            "turnover_pct": row.get("turnover_pct", 0),
            "cap_yi": row.get("cap_yi", 0),
            "above_ma20": row.get("above_ma20", 0),
            "vol_expand": row.get("vol_expand", 0),
            "industry": f.get("industry") or "-",
            "pe_ttm": f.get("pe_ttm") or _est_pe_pb(row.get("close"), f)[0],
            "eps": f.get("eps"),
            "profit_yoy": f.get("profit_yoy"),
            "roe": f.get("roe"),
            "debt_ratio": f.get("debt_ratio"),
        })

    return pd.DataFrame(rows)

