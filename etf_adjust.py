# -*- coding: utf-8 -*-
"""ETF 复权统一模块（任务 #4）：份额折算 + 分红复权的唯一实现

背景：项目内曾有三套折算复权口径——
  - engine/factors.py `_adjust_fund_splits`：|单日涨跌幅| > 25%（up 1.25 / down 0.80）
  - etf_grid.py / etf_rebalance.py `_adjust_splits`：ratio < 0.4 或 > 2.5
同一 ETF 跨策略价格序列不同、绩效不可比。本模块把算法收敛为单点实现，
阈值参数化：`adjust_fund_splits(df, up_ratio, down_ratio)`。

阈值现状（2026-12-11 统计，research/_split_threshold_stats.py，本地全量 1158 只 ETF）：
  - A 口径 (1.25/0.80) 检出折算 99 天/93 只；B 口径 (2.5/0.4) 仅 40 天/38 只；
    B 漏检 59 天真实折算（含 sh512690 2021-12-31 文档点名的假暴跌案例）。
  - ETF 单日真实涨跌幅上限 10%（跨境 QDII 同为 10%），超过 25% 只可能是折算/数据错误。
  - 默认阈值取 A 口径（更保守、漏检更少）；是否统一为 A 待用户拍板后定稿。

调用顺序约束（重要）：分红复权必须在原始价上、且先于折算复权调用——
先折算后分红会把「大额现金分红造成的跌超 20%」误判为份额折算，同一次分红
被算两遍，除息日出现假涨（实测 sh512690 2021-12-31 原始 -27% 被复权成 +57%）。
"""
from __future__ import annotations

import numpy as np
import pandas as pd


def adjust_fund_splits(df: pd.DataFrame, up_ratio: float = 1.25,
                       down_ratio: float = 0.80) -> pd.DataFrame:
    """ETF/LOF 份额折算复权（新浪源为不复权价）

    ETF 大比例分红或 1拆N / N合1 时价格会出现 -60%~-80% 的跳变,
    不复权直接回测会把这些折算当成真实暴跌 (例如 561980 2026-06-26 4.147→0.842)。
    A股/ETF 单日涨跌幅上限最多 20%, 因此把单日 ratio 越界视为份额折算,
    用当日比例因子回溯调整之前的价格 (价格×因子, 成交量÷因子, 成交额不变)。

    up_ratio/down_ratio: ratio = 当日收盘/前收; ratio > up_ratio 或 < down_ratio
    视为折算。默认 1.25/0.80 (|涨跌幅| > 25%)。
    """
    if df is None or len(df) < 2 or "close" not in df.columns:
        return df
    close = pd.to_numeric(df["close"], errors="coerce").to_numpy(dtype=float)
    ratio = close[1:] / close[:-1]
    bad = ~np.isfinite(ratio) | (ratio <= 0)
    flag = (~bad) & ((ratio > up_ratio) | (ratio < down_ratio))
    if not flag.any():
        return df
    fac = np.ones(len(close), dtype=float)
    for i in np.where(flag)[0]:
        fac[:i + 1] *= ratio[i]
    df = df.copy()
    for c in ("open", "high", "low", "close"):
        if c in df.columns:
            df[c] = pd.to_numeric(df[c], errors="coerce") * fac
    if "volume" in df.columns:
        df["volume"] = pd.to_numeric(df["volume"], errors="coerce") / fac
    return df


def adjust_fund_dividends(df: pd.DataFrame, events) -> pd.DataFrame:
    """ETF 分红后复权 (除息日价差抹平)

    必须在原始(不复权)价上调用, 且先于 adjust_fund_splits (见 add_factors)。
    新浪 ETF 日线是不复权价, 除息日会凭空掉一个「分红额」的缺口, 回测会把它当成
    真实下跌 (误触发补仓/止损)。这里按后复权口径构造乘法因子 (交易所除权因子):
        f(t) = Π_{除息日 ≤ t} 前收 / (前收 - 每份分红)
        P_hfq(t) = P_raw(t) × f(t)
    后复权只放大除息日之后的价格, 历史K线不随新分红变化 → 增量下载不会产生跳空。

    events: [(date_str, 累计分红), ...] (升序, 来自 data_store.etf_dividend_map)
    """
    if df is None or len(df) < 2 or not events or "close" not in df.columns:
        return df
    df = df.copy()
    close = pd.to_numeric(df["close"], errors="coerce").to_numpy(dtype=float)
    dates = pd.to_datetime(df["date"]).to_numpy()
    evs = []
    prev_cum = 0.0
    for ds, cum in events:
        try:
            evs.append((np.datetime64(pd.Timestamp(ds)), float(cum) - prev_cum))
            prev_cum = float(cum)
        except Exception:
            continue
    if not evs:
        return df
    fac = np.ones(len(df), dtype=float)
    cur, j = 1.0, 0
    for i in range(len(df)):
        while j < len(evs) and evs[j][0] <= dates[i]:
            pay = evs[j][1]
            j += 1
            if pay > 1e-9 and i > 0 and np.isfinite(close[i - 1]) and close[i - 1] > pay:
                cur *= close[i - 1] / (close[i - 1] - pay)
        fac[i] = cur
    for c in ("open", "high", "low", "close"):
        if c in df.columns:
            df[c] = pd.to_numeric(df[c], errors="coerce") * fac
    return df


def longest_run(directions, target: str) -> int:
    """方向序列中最长 target 连续段长度（网格引擎 nb/ns 盘前统计用）"""
    longest = current = 0
    for direction in directions:
        current = current + 1 if direction == target else 0
        longest = max(longest, current)
    return longest


def align_to_calendar(s: pd.Series, calendar: pd.DatetimeIndex) -> pd.Series:
    """单列序列对齐到回测交易日历：reindex + 向前填充（只向前，无未来函数）"""
    s = s.copy()
    s.index = pd.DatetimeIndex(s.index)
    return s.reindex(calendar).ffill()


def count_bars(df: pd.DataFrame, calendar: pd.DatetimeIndex) -> pd.Series:
    """截至每个交易日的可用 K 线根数（min_history 过滤用）"""
    raw_idx = pd.DatetimeIndex(pd.to_datetime(df["date"]))
    counts = np.searchsorted(raw_idx.values, calendar.values, side="right")
    return pd.Series(counts, index=calendar)
