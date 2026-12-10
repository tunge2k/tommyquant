# -*- coding: utf-8 -*-
"""从 backtest_engine.py 自动拆出的模块 (重构 v1.0.0)"""
import pandas as pd
import numpy as np
import os

from concurrent.futures import ThreadPoolExecutor, as_completed
import price_limits

from .ma30 import fundamental_asof

"""涨跌停撮合约束规则"""


# ==================== 涨跌停撮合约束 ====================

_LIMIT_RULE_DEFAULTS = {"enforce": True, "strict_open": True, "use_st": True}


def normalize_limit_rules(limit_rules: dict | None) -> dict:
    """撮合规则开关: enforce=是否启用, strict_open=开盘触板即拦, use_st=按ST识别5%"""
    rules = dict(_LIMIT_RULE_DEFAULTS)
    if isinstance(limit_rules, dict):
        rules.update(limit_rules)
    return rules


def _is_st_symbol(code, date) -> bool:
    """按公告日取当日可见的 ST 标记; 无财务数据时按非 ST 处理"""
    try:
        f = fundamental_asof(str(date)[:10])["map"].get(code)
        return bool(f and f.get("is_st"))
    except Exception:
        return False


def _order_block_reason(bars, order, date, rules: dict) -> str | None:
    """T+1 开盘撮合被涨跌停拦截的原因; None 表示可成交"""
    if not rules.get("enforce", True):
        return None
    row = bars.row(order.code, date)
    if row is None:
        return None
    is_st = _is_st_symbol(order.code, date) if rules.get("use_st", True) else False
    return price_limits.fill_block_reason(
        row,
        bars.prev_close(order.code, date),
        order.code,
        date,
        order.direction,
        is_st=is_st,
        strict_open=bool(rules.get("strict_open", True)),
    )

