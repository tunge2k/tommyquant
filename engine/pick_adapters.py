# -*- coding: utf-8 -*-
"""今日选股适配层: 3 个新增策略的「今日买入候选 + 优先级」

只回答「今天买什么、按什么顺序」, 不做任何额外门槛 (不叠建仓确认),
不产生卖出信号; 排序口径与各策略回测引擎的当日候选口径一致:
  - ML涨停概率:   ml_limit_up 打分, 次日涨停概率降序;
  - ETF调仓策略:  复用 etf_rebalance 候选口径, 综合动量分数降序;
  - ETF网格策略:  复用 etf_grid 候选口径, 20日均成交额降序。
"""
import numpy as np
import pandas as pd

import price_limits

# ETF 类候选参数: 与 etf_rebalance.default_params / etf_grid.default_grid_params
# 的候选过滤口径一致 (min_amount / min_history)
_MIN_AMOUNT = 0.01      # 亿元, 20日均成交额下限
_MIN_HISTORY = 250      # 截至当日可用 K 线根数
_CALENDAR_TAIL = 620    # 日历只取最近 N 个交易日对齐 (满足 ret_250 与滚动因子)


def _latest_date(feat: dict):
    """feat 中所有标的的最新交易日 (各标的共享同一最新日期)"""
    if not feat:
        return None
    ds = [df["date"].iloc[-1] for df in feat.values() if len(df)]
    return max(ds) if ds else None


def _etf_calendar(feat: dict) -> pd.DatetimeIndex:
    """全部 feat 日期并集的最近 _CALENDAR_TAIL 个交易日"""
    all_dates = []
    for df in feat.values():
        if df is not None and len(df) and "date" in df.columns:
            all_dates.append(pd.to_datetime(df["date"]).values)
    if not all_dates:
        return pd.DatetimeIndex([])
    cal = pd.DatetimeIndex(np.unique(np.concatenate(all_dates))).sort_values()
    return cal[-_CALENDAR_TAIL:]


def ml_pick_codes(feat: dict, limit: int = 15) -> list:
    """ML 涨停概率: 返回按次日涨停概率降序的代码列表 (feat 键名, 如 sh600000)"""
    import ml_limit_up
    d = _latest_date(feat)
    if d is None:
        return []
    # 只对当日有 K 线的股票打分 (ETF/LOF 无涨停口径)
    codes = [c for c, df in feat.items()
             if len(df) and df["date"].iloc[-1] == d and not price_limits.is_etf(c)]
    if not codes:
        return []
    sc = ml_limit_up.load().score(feat, d, codes)
    ranked = sorted(sc, key=lambda c: (-sc[c], c))
    return ranked[:limit]


def rebalance_rank(feat: dict, limit: int = 15) -> list:
    """ETF调仓策略: 按 etf_rebalance 候选口径 (流动性+历史长度+动量分数) 降序"""
    import etf_rebalance
    from backtest_engine import _etf_name_map
    d = _latest_date(feat)
    if d is None:
        return []
    d = pd.Timestamp(d)
    calendar = _etf_calendar(feat)
    if d not in calendar:
        return []
    try:
        name_map = _etf_name_map() or {}
    except Exception:
        name_map = {}
    # 排序指标固定 momentum (引擎 default_params 的默认指标)
    symbols = etf_rebalance._build_symbols(feat, calendar, True, name_map)
    floor = _MIN_AMOUNT * 1e8   # 亿元 -> 元
    out = []
    for s in symbols:
        if s["nbar"].get(d, 0) < _MIN_HISTORY:
            continue
        amt = s["amount_ma20"].get(d, np.nan)
        if not np.isfinite(amt) or float(amt) < floor:
            continue
        sc = etf_rebalance._score(s, d, "momentum", {})
        if np.isfinite(sc):
            out.append((float(sc), s["code"]))
    out.sort(key=lambda x: (-x[0], x[1]))
    return [c for _, c in out[:limit]]


def grid_rank(feat: dict, limit: int = 15) -> list:
    """ETF网格策略: 按 etf_grid 候选口径 (流动性+历史长度) 20日均成交额降序"""
    import etf_grid
    from backtest_engine import _etf_name_map
    d = _latest_date(feat)
    if d is None:
        return []
    d = pd.Timestamp(d)
    calendar = _etf_calendar(feat)
    if d not in calendar:
        return []
    try:
        name_map = _etf_name_map() or {}
    except Exception:
        name_map = {}
    symbols = etf_grid._build_symbols(feat, calendar, True, name_map)
    floor = _MIN_AMOUNT * 1e8   # 亿元 -> 元
    out = []
    for s in symbols:
        if s["nbar"].get(d, 0) < _MIN_HISTORY:
            continue
        px = s["close"].get(d, np.nan)
        if not (np.isfinite(px) and px > 0):
            continue
        amount = s["amount_ma20"].get(d, np.nan)
        if np.isfinite(amount) and float(amount) >= floor:
            out.append((float(amount), s["code"]))
    out.sort(key=lambda x: (-x[0], x[1]))
    return [c for _, c in out[:limit]]
