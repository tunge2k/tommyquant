# -*- coding: utf-8 -*-
"""从 backtest_engine.py 自动拆出的模块 (重构 v1.0.0)"""
import pandas as pd
import numpy as np
import os

import random
from concurrent.futures import ThreadPoolExecutor, as_completed
import price_limits

"""基础选股函数：动量 / 筹码 / 突破 / 随机 / 小市值轮动"""


def select_momentum(snap: dict, top_n: int = 5, ret_20_min: float = 5.0,
                    cap_max: float = 200.0, turn_min: float = 1.0, turn_max: float = 15.0,
                    require_ma20: bool = True) -> list:
    """动量 + 均线确认 + 小市值"""
    candidates = []
    for code, row in snap.items():
        if np.isnan(row.get("ret_20", np.nan)) or row["ret_20"] < ret_20_min:
            continue
        if require_ma20 and row.get("above_ma20", 0) != 1:
            continue
        mc = row.get("cap_yi", np.nan)
        if np.isnan(mc) or mc <= 0 or mc > cap_max:
            continue
        to = row.get("turnover_pct", 0)
        if to < turn_min or to > turn_max:
            continue
        candidates.append((code, row["ret_20"]))
    candidates.sort(key=lambda x: x[1], reverse=True)
    return [c[0] for c in candidates[:top_n]]


def select_chip(snap: dict, top_n: int = 5, cap_max: float = 100.0,
                turn_min: float = 3.0) -> list:
    """纯小市值 + 高换手"""
    candidates = []
    for code, row in snap.items():
        mc = row.get("cap_yi", np.nan)
        if np.isnan(mc) or mc <= 0 or mc > cap_max:
            continue
        to = row.get("turnover_pct", 0)
        if to < turn_min:
            continue
        candidates.append((code, 100 - mc + to * 5))
    candidates.sort(key=lambda x: x[1], reverse=True)
    return [c[0] for c in candidates[:top_n]]


def select_breakout(snap: dict, top_n: int = 5, ret_5_min: float = 3.0,
                    vol_expand: bool = True, cap_max: float = 150.0) -> list:
    """短周期突破 + 量能放大"""
    candidates = []
    for code, row in snap.items():
        if np.isnan(row.get("ret_5", np.nan)) or row["ret_5"] < ret_5_min:
            continue
        if vol_expand and row.get("vol_expand", 0) != 1:
            continue
        mc = row.get("cap_yi", np.nan)
        if np.isnan(mc) or mc <= 0 or mc > cap_max:
            continue
        candidates.append((code, row["ret_5"]))
    candidates.sort(key=lambda x: x[1], reverse=True)
    return [c[0] for c in candidates[:top_n]]


def select_random(snap: dict, top_n: int = 5, seed: int = 42) -> list:
    """随机对照"""
    codes = list(snap.keys())
    rng = random.Random(seed)
    return rng.sample(codes, min(top_n, len(codes)))


def _est_pe_pb(close, f: dict) -> tuple:
    """用当日收盘价 + 当时可见的季报 EPS/BPS 估算 PE/PB (point-in-time)
    避免依赖固定的估值快照, 回测任何日期都能得到当时的估值水平
    """
    if not f or not close or close <= 0:
        return None, None
    eps, bps = f.get("eps"), f.get("bps")
    pe = pb = None
    if eps and eps > 0:
        frac = {"0331": 0.25, "0630": 0.5, "0930": 0.75, "1231": 1.0}.get(
            str(f.get("report_date") or "")[4:8], 1.0)
        eps_ttm = eps / frac
        if eps_ttm > 0:
            pe = close / eps_ttm
    if bps and bps > 0:
        pb = close / bps
    return pe, pb


def select_smallcap_rotation(snap: dict, top_n: int = 3, cap_max: float = 30.0,
                             ret_20_min: float = 5.0, ret_60_min: float = 0.0,
                             require_ma20: bool = True, require_ma60: bool = True,
                             turn_min: float = 3.0, turn_max: float = 20.0,
                             volume_ratio_min: float = 0.8,
                             profit_yoy_min: float = 20.0, revenue_yoy_min: float = 10.0,
                             max_debt_ratio: float = 70.0,
                             max_goodwill_ratio: float = 30.0) -> list:
    """
    小市值轮动 · 戴维斯双击
    硬条件:
      1. 小市值: cap_max 亿以下 (弹性)
      2. 高成长: 净利同比 > 20% 且营收同比 > 10% (戴维斯第一击: EPS 提升)
      3. 低估值: 0 < PE < 所属行业中位PE (第二击: PE 扩张空间)
      4. 财务健康: 资产负债率 < 70%, 商誉/净资产 < 30%
      5. 行业竞争力: ROE 高于行业中位
      6. 趋势确认: ret_20 > 5%, 站上 MA20/MA60, 换手 3-20%, 不缩量
    若该日期没有可用的财务数据 (历史早期), 自动退化为纯动量选股。
    """
    candidates = []
    for code, row in snap.items():
        mc = row.get("cap_yi", np.nan)
        ret20 = row.get("ret_20", np.nan)
        ret60 = row.get("ret_60", np.nan)
        to = row.get("turnover_pct", 0)
        vratio = row.get("vol_ma5", 0)
        vol = row.get("volume", 0)

        # --- 行情/趋势条件 ---
        if np.isnan(mc) or mc <= 0 or mc > cap_max:
            continue
        if np.isnan(ret20) or ret20 < ret_20_min:
            continue
        if ret_60_min and (np.isnan(ret60) or ret60 < ret_60_min):
            continue
        if require_ma20 and row.get("above_ma20", 0) != 1:
            continue
        if require_ma60 and row.get("above_ma60", 0) != 1:
            continue
        if to < turn_min or to > turn_max:
            continue
        if vratio > 0 and vol > 0 and (vol / vratio) < volume_ratio_min:
            continue

        # --- 基本面条件 (有数据时生效) ---
        f = row.get("_f")
        fmed = row.get("_fmed") or {}
        if f:
            py = f.get("profit_yoy")
            ry = f.get("revenue_yoy")
            pe = f.get("pe_ttm")
            if not pe:
                pe, _ = _est_pe_pb(row.get("close"), f)
            roe = f.get("roe")
            debt = f.get("debt_ratio")
            gwr = f.get("goodwill_ratio")
            ind = f.get("industry") or "其他"
            med_pe, med_roe = fmed.get(ind, (None, None))

            if py is not None and py < profit_yoy_min:
                continue
            if ry is not None and ry < revenue_yoy_min:
                continue
            if pe is not None and (pe <= 0 or (med_pe and pe > med_pe)):
                continue
            if debt is not None and debt > max_debt_ratio:
                continue
            if gwr is not None and gwr > max_goodwill_ratio:
                continue
            if roe is not None and med_roe is not None and roe < med_roe:
                continue

        # --- 综合评分 ---
        score = ret20 * 0.35 + (ret60 if not np.isnan(ret60) else 0) * 0.15 \
                + (cap_max - mc) / cap_max * 20 * 0.10 + to * 0.10
        if f:
            py = f.get("profit_yoy") or 0
            roe = f.get("roe") or 0
            pe = f.get("pe_ttm")
            if not pe:
                pe, _ = _est_pe_pb(row.get("close"), f)
            pe = pe or 0
            score += min(py, 200) * 0.15 + min(roe, 30) * 0.10
            if pe > 0:
                score += (50.0 / pe) * 5
        candidates.append((code, score))

    candidates.sort(key=lambda x: x[1], reverse=True)
    return [c[0] for c in candidates[:top_n]]



