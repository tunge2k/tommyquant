# -*- coding: utf-8 -*-
"""从 backtest_engine.py 自动拆出的模块 (重构 v1.0.0)"""
import pandas as pd
import numpy as np
import os

"""通用工具函数"""


CACHE_DIR = os.path.join(os.path.dirname(os.path.abspath(__file__)), os.pardir, "cache")
CACHE_DIR = os.path.normpath(CACHE_DIR)


def sina_code(code: str) -> str:
    """股票代码 -> 新浪格式"""
    return f"sh{code}" if code.startswith("6") else f"sz{code}"


def load_cache() -> dict:
    """加载所有缓存的日线数据"""
    raw = {}
    if not os.path.isdir(CACHE_DIR):
        return raw
    for fname in os.listdir(CACHE_DIR):
        if not fname.endswith(".csv"):
            continue
        try:
            df = pd.read_csv(os.path.join(CACHE_DIR, fname))
            df["date"] = pd.to_datetime(df["date"])
            raw[fname.replace(".csv", "")] = df.sort_values("date").reset_index(drop=True)
        except Exception:
            pass
    return raw

