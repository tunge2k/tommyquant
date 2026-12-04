# -*- coding: utf-8 -*-
"""涨停事件特征矩阵（阶段 2·第二步）

输入: zt_daily_bar（全历史）、zt_limit_up_events、zt_market_daily
产出: events_features.parquet      每个涨停事件一行（含 T-60~T 窗口特征）
      controls_features.parquet    对照组随机抽样（未涨停日，同一特征口径）

特征口径:
- 后向 60 个交易日内（截至 T 日）的动量/波动/换手/均线/量比/一字板邻域特征
- pre_* 前缀: 截至 T-1 日（不含涨停当日），用于"涨停前发生了什么"的事件研究
- 环境特征: 前一日涨停家数、最高连板、市场情绪 5 日均值

用法: python zt_features.py [control_rate]   默认控制组抽样率 0.01
"""
from __future__ import annotations

import os
import sqlite3
import sys
import time

import numpy as np
import pandas as pd

DB = os.environ.get("ZT_DB_PATH") or "/app/data/zt_research/zt_research.db"
OUT_DIR = os.path.dirname(DB)


def conn():
    c = sqlite3.connect(DB, timeout=300)
    c.execute("PRAGMA journal_mode=WAL")
    return c


def load_bars(c):
    print("读取日线...", flush=True)
    df = pd.read_sql(
        "SELECT symbol, date, open, high, low, close, preclose, volume, amount, turn "
        "FROM zt_daily_bar ORDER BY symbol, date", c)
    df["date"] = df["date"].astype(str)
    print(f"  {len(df)} 行, {df.symbol.nunique()} 标的", flush=True)
    return df


def compute_features(df, limits):
    """全量日线 → 特征列（窗口截至 T 日）"""
    df = df.merge(limits.assign(is_limit=1), on=["symbol", "date"], how="left")
    df["is_limit"] = df["is_limit"].fillna(0).astype("int8")

    g = df.groupby("symbol", sort=False)
    close = df["close"]
    prev = df["preclose"]

    df["ret1"] = close / prev - 1
    df["amp"] = (df["high"] - df["low"]) / prev

    for w in (5, 10, 20, 60):
        df[f"mom{w}"] = g["close"].pct_change(w)

    close_g = g["close"]
    for w in (5, 10, 20, 60):
        ma = close_g.transform(lambda s, w=w: s.rolling(w, min_periods=max(2, w // 2)).mean())
        df[f"ma{w}_dev"] = close / ma - 1

    df["ret1_lag"] = g["ret1"].shift(1)
    df["vol20"] = df.groupby("symbol", sort=False)["ret1"].transform(
        lambda s: s.rolling(20, min_periods=10).std())
    df["vol60"] = df.groupby("symbol", sort=False)["ret1"].transform(
        lambda s: s.rolling(60, min_periods=20).std())

    df["turn5"] = g["turn"].transform(lambda s: s.rolling(5, min_periods=2).mean())
    df["turn20"] = g["turn"].transform(lambda s: s.rolling(20, min_periods=5).mean())
    df["turn_ratio"] = df["turn"] / df["turn20"].replace(0, np.nan)

    df["vol_ma20"] = g["volume"].transform(lambda s: s.rolling(20, min_periods=5).mean())
    df["volume_ratio"] = df["volume"] / df["vol_ma20"].replace(0, np.nan)
    df["amount_ma20"] = g["amount"].transform(lambda s: s.rolling(20, min_periods=5).mean())

    df["high60"] = g["high"].transform(lambda s: s.rolling(60, min_periods=20).max())
    df["high60_dist"] = close / df["high60"] - 1
    df["low60"] = g["low"].transform(lambda s: s.rolling(60, min_periods=20).min())
    df["low60_dist"] = close / df["low60"] - 1

    df["up_days20"] = g["ret1"].transform(
        lambda s: (s > 0).rolling(20, min_periods=5).sum())
    df["limit20"] = g["is_limit"].transform(
        lambda s: s.rolling(20, min_periods=5).sum())
    df["limit60"] = g["is_limit"].transform(
        lambda s: s.rolling(60, min_periods=10).sum())
    df["amp20"] = g["amp"].transform(lambda s: s.rolling(20, min_periods=5).mean())

    return df


def add_env(df, c):
    """市场情绪特征（T-1 日，避免使用 T 日事后信息）"""
    env = pd.read_sql("SELECT date, up_count, max_streak FROM zt_market_daily", c)
    env["date"] = env["date"].astype(str)
    env = env.sort_values("date")
    env["up_ma5"] = env["up_count"].rolling(5, min_periods=2).mean()
    env["up_ma20"] = env["up_count"].rolling(20, min_periods=5).mean()
    env["up_ratio20"] = env["up_count"] / env["up_ma20"].replace(0, np.nan)
    env = env.rename(columns={"up_count": "env_up", "max_streak": "env_max_streak",
                              "up_ma5": "env_up_ma5", "up_ratio20": "env_up_ratio"})
    env = env[["date", "env_up", "env_max_streak", "env_up_ma5", "env_up_ratio"]]
    env = env.shift(1).assign(date=env["date"])
    return df.merge(env, on="date", how="left")


def build(control_rate=0.01):
    t0 = time.time()
    c = conn()
    bars = load_bars(c)
    limits = pd.read_sql("SELECT symbol, date FROM zt_limit_up_events", c)
    limits["date"] = limits["date"].astype(str)

    feats = compute_features(bars, limits)
    feats = add_env(feats, c)

    # pre_* : 截至 T-1（事件发生前）的量价状态
    pre_cols = ["mom5", "mom10", "mom20", "mom60", "vol20", "vol60", "turn5",
                "turn20", "turn_ratio", "volume_ratio", "ma5_dev", "ma10_dev",
                "ma20_dev", "ma60_dev", "high60_dist", "up_days20", "limit20",
                "limit60", "amp20", "ret1_lag"]
    gp = feats.groupby("symbol", sort=False)
    for col in pre_cols:
        feats[f"pre_{col}"] = gp[col].shift(1)

    ev = pd.read_sql(
        "SELECT symbol, date, preclose, up_limit, open, high, low, close, volume, "
        "amount, turnover, circ_mv, pct_chg, is_st, board, limit_pct, is_one_price, "
        "is_tradable, streak FROM zt_limit_up_events", c)
    ev["date"] = ev["date"].astype(str)

    feat_cols = [x for x in feats.columns
                 if x not in ("symbol", "date", "open", "high", "low", "close",
                              "preclose", "volume", "amount", "turn", "is_limit",
                              "high60", "low60", "vol_ma20", "amount_ma20", "ret1")]
    out = ev.merge(feats[["symbol", "date"] + feat_cols],
                   on=["symbol", "date"], how="left")
    out["circ_mv"] = out["circ_mv"].astype(float)
    out["log_circ_mv"] = np.log(out["circ_mv"].clip(lower=1e4))
    out["is_early"] = (out["date"] < "2007-01-01").astype("int8")
    out.to_parquet(f"{OUT_DIR}/events_features.parquet", index=False)
    print(f"events_features.parquet: {len(out)} 行 x {out.shape[1]} 列", flush=True)

    if control_rate > 0:
        rng = np.random.default_rng(42)
        mask = (feats["is_limit"] == 0) & feats["mom60"].notna()
        cand = feats[mask]
        n = int(len(cand) * control_rate)
        idx = rng.choice(len(cand), size=n, replace=False)
        ctrl = cand.iloc[idx].copy()
        ctrl["log_circ_mv"] = np.nan   # 对照组补流通市值
        basic = pd.read_sql("SELECT symbol, date, circ_mv FROM zt_daily_basic", c)
        basic["date"] = basic["date"].astype(str)
        ctrl = ctrl.merge(basic, on=["symbol", "date"], how="left")
        ctrl["log_circ_mv"] = np.log(ctrl["circ_mv"].clip(lower=1e4))
        keep = ["symbol", "date"] + feat_cols + ["log_circ_mv"]
        ctrl[keep].to_parquet(f"{OUT_DIR}/controls_features.parquet", index=False)
        print(f"controls_features.parquet: {len(ctrl)} 行", flush=True)

    c.close()
    print(f"完成, 用时 {time.time()-t0:.0f}s", flush=True)


if __name__ == "__main__":
    rate = float(sys.argv[1]) if len(sys.argv) > 1 else 0.01
    build(rate)
