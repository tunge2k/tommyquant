# -*- coding: utf-8 -*-
"""今日选股适配层: 3 个新增策略的「今日买入候选 + 优先级」

只回答「今天买什么、按什么顺序」, 不做任何额外门槛 (不叠建仓确认),
不产生卖出信号; 排序口径与各策略回测引擎的当日候选口径一致:
  - ML涨停概率:   ml_limit_up 打分, 次日涨停概率降序;
  - ETF调仓策略:  复用 etf_rebalance 候选口径, 综合动量分数降序;
  - ETF网格策略:  复用 etf_grid 候选口径, 20日均成交额降序。
"""
import os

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


def ml_judge_status() -> dict:
    """issue #32: 生产 ML 模型的终判证据(读 models/ml_first_board_meta.json)。

    历史 meta 无 promote_source/final_judge → 返回「终判证据未记录」,
    绝不默认显示为「已通过」。promote_source=manual_override 表示手工晋升绕过终判。
    """
    import json
    import ml_limit_up
    path = os.path.join(ml_limit_up.MODEL_DIR, "ml_first_board_meta.json")
    meta = {}
    try:
        with open(path, encoding="utf-8") as f:
            meta = json.load(f)
    except Exception:
        meta = {}
    fj = (meta or {}).get("final_judge") or {}
    if not meta:
        judge_text = "模型文件缺失"
    elif not fj:
        judge_text = "终判证据未记录（历史模型）"
    elif fj.get("passed"):
        judge_text = "通过"
    else:
        judge_text = "未通过"
    return dict(exists=bool(meta), judge_text=judge_text,
                promote_source=(meta or {}).get("promote_source") or "未记录",
                champion_file=(meta or {}).get("champion_file") or "-",
                exported_at=((meta or {}).get("exported_at")
                             or (meta or {}).get("saved_at") or "-"),
                final_judge=fj)


def ml_data_health() -> dict:
    """issue #34: 换手/市值数据健康度 (回填覆盖率 + 训练源一致性校验)。

    读取容器内两份只读报告:
      i34_turnover_repair.json —— daily_bar 最近 250 日股票口径换手/股本覆盖率;
      i34_consistency.json     —— 打分链路 vs 研究库(训练源) 特征一致性校验。
    报告缺失时返回「未记录」, 不伪装为健康。
    """
    import json
    base = os.environ.get("ZT_DIR") or "/app/data/zt_research"
    out = {"turn_cov": None, "os_cov": None, "repair_at": None,
           "consistency": None, "consistency_at": None, "overlap_med": None}
    try:
        with open(os.path.join(base, "i34_turnover_repair.json"), encoding="utf-8") as f:
            r = json.load(f)
        out["turn_cov"] = (r.get("after") or {}).get("turn_cov")
        out["os_cov"] = (r.get("after") or {}).get("os_cov")
        out["repair_at"] = r.get("updated_at")
    except Exception:
        pass
    try:
        with open(os.path.join(base, "i34_consistency.json"), encoding="utf-8") as f:
            c = json.load(f)
        out["consistency"] = bool(c.get("passed"))
        out["consistency_at"] = c.get("checked_at")
        out["overlap_med"] = (c.get("overlap_check") or {}).get("rel_med_median")
    except Exception:
        pass
    return out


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
