# -*- coding: utf-8 -*-
"""涨停前择时 ML · 特征工程 (从 zt_ml_tb.py 拆分, 行为不变)

与回测引擎 backtest_engine.add_factors 口径对齐 (不复权价, pct=close.pct_change,
涨停=板块阈值-0.5, turnover_pct=turn, cap=流通市值亿)。
"""
from __future__ import annotations

import re

from .config import VOL_SPIKE_ALL

import numpy as np
import pandas as pd

def _board_limit(sym: pd.Series) -> np.ndarray:
    """板块涨停阈值(%): 主板 10 / 创业·科创 20 / 北交 30"""
    pure = sym.str[2:]
    cond = [pure.str.startswith(("30", "688", "689")),
            pure.str.startswith(("8", "4", "92"))]
    return np.select(cond, [20.0, 30.0], default=10.0).astype("float32")


def _is_main(sym: pd.Series) -> np.ndarray:
    pure = sym.str[2:]
    return (~pure.str.startswith(("30", "688", "689", "8", "4", "92"))).to_numpy()


def _add_v2_features(df: pd.DataFrame) -> pd.DataFrame:
    """v2 扩展特征: 涨停事件强度、估值/换手分位、市场情绪"""
    df["streak"] = pd.to_numeric(df["streak"], errors="coerce").fillna(0).astype("float32")
    one = (pd.to_numeric(df["is_one_price"], errors="coerce").fillna(0) > 0)
    df["_one"] = one.astype("float32")
    df["_lu"] = (df["streak"] > 0).astype("float32")
    df["_first"] = (df["streak"] == 1).astype("float32")
    g = df.groupby("symbol", sort=False)
    df["one_price20"] = g["_one"].transform(lambda s: s.rolling(20, min_periods=5).sum())
    df["lu_cnt20"] = g["_lu"].transform(lambda s: s.rolling(20, min_periods=5).sum())
    df["lu_cnt60"] = g["_lu"].transform(lambda s: s.rolling(60, min_periods=10).sum())
    df["first_board20"] = g["_first"].transform(lambda s: s.rolling(20, min_periods=5).sum())
    df["high_streak20"] = g["streak"].transform(lambda s: s.rolling(20, min_periods=5).max())
    tma = g["turn"].transform(lambda s: s.rolling(20, min_periods=5).mean())
    tsd = g["turn"].transform(lambda s: s.rolling(20, min_periods=5).std())
    df["turn_z20"] = ((df["turn"] - tma) / tsd.replace(0, np.nan)).astype("float32")
    df = df.drop(columns=["_one", "_lu", "_first"])

    for src, dst in (("pe_ttm", "pe_rank"), ("pb", "pb_rank"),
                     ("circ_mv", "mv_rank"), ("turnover_rate", "turn_rank")):
        v = pd.to_numeric(df[src], errors="coerce")
        df[dst] = v.groupby(df["date"]).rank(pct=True).astype("float32")
    return df


def _add_v3_features(df: pd.DataFrame) -> pd.DataFrame:
    """v3 扩展特征: 首板回调 / Alpha158 衍生 / 市场炸板率（均只用 T 日及以前数据）

    来源: 华安证券《涨停板背后的Alpha: 首板回调策略》(2026-03)、Qlib Alpha158。
    """
    sym = df["symbol"].values
    close = df["close"]
    lu = (df["limit_up"] == 1).to_numpy()
    idx = np.arange(len(df), dtype="float64")
    g = df.groupby("symbol", sort=False)

    # 距最近一次涨停天数 / 涨停后累计收益 / 涨停当日量能强度（首板回调核心变量）
    lu_idx = pd.Series(np.where(lu, idx, np.nan)).groupby(sym, sort=False).ffill()
    df["days_since_lu"] = (idx - lu_idx).clip(upper=60).astype("float32")
    lu_close = close.where(lu).groupby(sym, sort=False).ffill()
    df["lu_ret_since"] = (close / lu_close - 1).astype("float32")
    amt20 = g["amount"].transform(lambda s: s.rolling(20, min_periods=5).mean())
    lu_turn = df["turn"].where(lu).groupby(sym, sort=False).ffill()
    df["lu_turn_ratio"] = (lu_turn / df["turn20"].replace(0, np.nan)).astype("float32")
    lu_amt = df["amount"].where(lu).groupby(sym, sort=False).ffill()
    df["lu_amt_ratio"] = (lu_amt / amt20.replace(0, np.nan)).astype("float32")

    # 距 20 日最高点的交易日数（0=当日创新高，越大越久未创新高）
    hmax = g["high"].transform(lambda s: s.rolling(20, min_periods=5).max())
    dist = pd.Series(np.nan, index=df.index, dtype="float64")
    for k in range(20):
        m = dist.isna() & (g["high"].shift(k) >= hmax)
        dist[m] = k
    df["days_since_high20"] = (dist / 20.0).astype("float32")

    # Alpha158 衍生: RSV20 / 涨跌强度差 / 成交量波动
    lmin20 = g["low"].transform(lambda s: s.rolling(20, min_periods=5).min())
    rmax20 = g["high"].transform(lambda s: s.rolling(20, min_periods=5).max())
    df["rsvr20"] = ((close - lmin20) / (rmax20 - lmin20).replace(0, np.nan)).astype("float32")
    up_gain = g["pct"].transform(
        lambda s: s.clip(lower=0).rolling(20, min_periods=5).sum())
    dn_loss = g["pct"].transform(
        lambda s: (-s.clip(upper=0)).rolling(20, min_periods=5).sum())
    df["sumd20"] = ((up_gain - dn_loss) / (up_gain + dn_loss).replace(0, np.nan)).astype("float32")
    vma20 = g["volume"].transform(lambda s: s.rolling(20, min_periods=5).mean())
    vstd20 = g["volume"].transform(lambda s: s.rolling(20, min_periods=5).std())
    df["vstd20"] = (vstd20 / vma20.replace(0, np.nan)).astype("float32")

    # 市场情绪（T-1 口径）: 炸板率 / 炸板率 5 日均 / 涨停家数 3 日变化
    day = pd.DataFrame({"fail": df.groupby("date")["limit_fail"].sum(),
                        "up": df.groupby("date")["limit_up"].sum()}).sort_index()
    up = day["up"].astype("float64")
    fr = day["fail"].astype("float64") / (day["fail"] + up).replace(0, np.nan)
    day["env_fail_ratio"] = fr
    day["env_fail_ma5"] = fr.rolling(5, min_periods=2).mean()
    day["env_up_chg3"] = up / up.shift(3).replace(0, np.nan) - 1
    day = day.shift(1)
    for col in ("env_fail_ratio", "env_fail_ma5", "env_up_chg3"):
        df[col] = df["date"].map(day[col]).astype("float32")
    return df


def _add_v4_features(df: pd.DataFrame) -> pd.DataFrame:
    """v4（issue #6）: 放巨量极端事件因子。只用 T 日及之前日线量价（PIT）,
    在 build 的 mask 过滤【之前】对全量日线计算——涨停日样本不在数据集内,
    limit_up_spike 等因子必须在全量序列上滚动, 否则窗口被过滤打散。
    诊断阶段全部 6 个候选都写入数据集列; 模型特征列表 FEATURES 只含筛选通过项。"""
    g = df.groupby("symbol", sort=False)
    vma5 = g["volume"].transform(lambda s: s.rolling(5, min_periods=2).mean())
    vma20 = g["volume"].transform(lambda s: s.rolling(20, min_periods=5).mean())
    ama20 = g["amount"].transform(lambda s: s.rolling(20, min_periods=5).mean())
    df["vol_spike5"] = np.maximum(0.0, df["volume"] / vma5.replace(0, np.nan) - 1)
    df["vol_spike20"] = np.maximum(0.0, df["volume"] / vma20.replace(0, np.nan) - 1)
    df["amt_spike20"] = np.maximum(0.0, df["amount"] / ama20.replace(0, np.nan) - 1)
    # 巨量×方向 / 巨量×位置: 区分启动(放量上涨/低位)与出货(放量下跌/高位)
    df["vol_spike_x_ret"] = df["vol_spike20"] * np.sign(df["pct"])
    df["vol_spike_x_pos"] = df["vol_spike20"] * df["pos60"]
    # 巨量涨停事件: 涨停 且 量比>3（首板启动强度）
    df["limit_up_spike"] = ((df["limit_up"] == 1)
                            & (df["volume"] / vma20.replace(0, np.nan) > 3)
                            ).astype("float32")
    for c in VOL_SPIKE_ALL:
        df[c] = df[c].astype("float32")
    return df


def _add_v5_features(df: pd.DataFrame) -> pd.DataFrame:
    """v5（issue #12）: 事件特征滚动聚合。

    输入 df 已由 build._merge_events_v5 按 PIT 对齐合并逐行事件列
    （fc_days/fc_pc_mid/fc_pre_inc/ex_income_yoy/ex_rev_yoy/ex_days/
    lhb_evt_cnt/lhb_net_ratio_evt/susp_evt）。此处只做滚动:
    - 近 5/20 日事件次数（当前行的事件已是 T-1 及更早 trade_date, 无前视）
    - 龙虎榜净买占比取最近一次事件值（ffill 限 20 日, 过旧则回 NaN）
    - 距公告日 <= 20 日的标志位（「无事件 ≠ 0」: 数值列保留 NaN, 标志位区分）
    """
    g = df.groupby("symbol", sort=False)
    df["lhb_cnt5"] = g["lhb_evt_cnt"].transform(
        lambda s: s.rolling(5, min_periods=1).sum()).astype("float32")
    df["lhb_cnt20"] = g["lhb_evt_cnt"].transform(
        lambda s: s.rolling(20, min_periods=1).sum()).astype("float32")
    df["lhb_net_ratio"] = g["lhb_net_ratio_evt"].transform(
        lambda s: s.ffill(limit=20)).astype("float32")
    df["susp20"] = (g["susp_evt"].transform(
        lambda s: s.rolling(20, min_periods=1).sum()) > 0).astype("float32")
    df["has_forecast_20"] = (df["fc_days"].notna()
                             & (df["fc_days"] <= 20)).astype("float32")
    df["has_express_20"] = (df["ex_days"].notna()
                            & (df["ex_days"] <= 20)).astype("float32")
    return df

