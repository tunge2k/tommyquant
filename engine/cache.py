# -*- coding: utf-8 -*-
"""从 backtest_engine.py 自动拆出的模块 (重构 v1.0.0)"""
import pandas as pd
import numpy as np
import os

"""回测缓存：键计算 / 序列化 (UI 与 Worker 共用)"""


# ==================== 回测缓存 (键/序列化, UI 与 Worker 共用) ====================
def bt_cache_key(strategy_key, initial, hold, top, lu_pct, start_d, end_d,
                 fingerprint, cost_str="") -> tuple:
    """返回 (可读参数串, sha1 缓存键)。参数或数据指纹变化 → 缓存自动失效"""
    import hashlib
    key_raw = f"v18|{strategy_key}|{initial}|{hold}|{top}|{lu_pct}|{start_d}|{end_d}|{cost_str}"
    return key_raw, hashlib.sha1((key_raw + "|" + fingerprint).encode()).hexdigest()


def _py_scalar(v):
    """numpy 标量 -> Python 原生类型 (否则 json 会退化成字符串)。
    递归处理 dict / list, 使 cost_summary 等嵌套结构也能正确序列化。"""
    if isinstance(v, dict):
        return {k: _py_scalar(val) for k, val in v.items()}
    if isinstance(v, (list, tuple)):
        return [_py_scalar(x) for x in v]
    return v.item() if hasattr(v, "item") and not isinstance(v, (str, bytes)) else v


def _num(v):
    """历史缓存里可能是 "1000000" 这样的字符串, 读回时还原成数字"""
    if isinstance(v, str):
        try:
            f = float(v)
            return int(f) if v.lstrip("-").isdigit() else f
        except ValueError:
            return v
    return v


def serialize_result(r) -> dict:
    curve = r["curve"].copy()
    curve["date"] = curve["date"].astype(str)
    return {
        "curve": curve.to_dict(orient="records"),
        "trades": [_py_scalar(t) for t in (r.get("trades") or [])],
        "fills": [_py_scalar(f) for f in (r.get("fills") or [])],
        "holdings_log": [_py_scalar(h) for h in (r.get("holdings_log") or [])],
        "performance": {k: _py_scalar(v) for k, v in (r.get("performance") or {}).items()},
        "selection_dates": [str(d)[:10] for d in r.get("selection_dates", [])],
        "trade_dates": [str(d)[:10] for d in r.get("trade_dates", [])],
        "lu_dates": [str(d)[:10] for d in r.get("lu_dates", [])],
        "all_trade_days": [str(d)[:10] for d in r.get("all_trade_days", [])],
        "fill_blocks": r.get("fill_blocks") or {},
        # ETF调仓策略的校验元信息 (排序指标/换股次数/初始仓位等), 其余策略为空
        "meta": _py_scalar(r.get("meta") or {}),
    }


def deserialize_result(d) -> dict:
    curve = pd.DataFrame(d["curve"])
    curve["date"] = pd.to_datetime(curve["date"])
    return {
        "curve": curve,
        "trades": d.get("trades") or [],
        "fills": d.get("fills") or [],
        "holdings_log": d.get("holdings_log") or [],
        "performance": {k: _num(v) for k, v in (d.get("performance") or {}).items()},
        "selection_dates": d.get("selection_dates", []),
        "trade_dates": d.get("trade_dates", []),
        "lu_dates": d.get("lu_dates", []),
        "all_trade_days": d.get("all_trade_days", []),
        "fill_blocks": d.get("fill_blocks") or {},
        "meta": d.get("meta") or {},
    }

