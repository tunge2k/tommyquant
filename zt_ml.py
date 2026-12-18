# -*- coding: utf-8 -*-
"""涨停 ML 因子（阶段 4）

标签: y = 次日(T+1) 是否涨停（T 日收盘可得特征 → 预测次日）
样本: 全部正样本 + 负样本按比例抽样（默认 10%）
特征: T 日收盘可知的量价/换手/波动/均线/环境/市值/ST/板块（无前视）
验证: walk-forward 按年滚动（2010 起，训练集用当年之前全部历史）
     输出分年 AUC / 日度 Rank IC / Top-K 命中率
回测: 每日按分数取 Top-K，T+1 开盘买入（剔除涨停买不进）→ T+2 开盘卖出，
     双边成本 0.4%，与当日全市场等权基准比较

两套口径（对应业务原则「低买高卖」）:
- all         全样本：含 T 日已涨停样本（连板接力，追涨，仅作对照）
- first_board T 日未涨停：预判次日首板（买在起涨前，符合低买高卖）

用法: python zt_ml.py build     # 构建 ml_dataset.parquet
      python zt_ml.py train     # 两种口径 walk-forward 训练 + 回测 → ml_result.json
      python zt_ml.py all       # 两步连跑
      python zt_ml.py env       # 导出市场情绪序列 ml_env_daily.csv (供引擎在线打分)
      python zt_ml.py fit [cutoff]  # 首板口径全量训练 → ml_first_board*.txt + meta
                                    # cutoff 形如 2022-12-31, 用于样本外 A/B; 省略=全部历史
"""
from __future__ import annotations

import json
import os
import sqlite3
import sys
import time

import numpy as np
import pandas as pd

from zt_features import add_env, compute_features, load_bars
from research.env_probe import lgb_threads

# issue #22 T1: 线程数由 env_probe 自适应（ZT_ML_THREADS/ZT_ML_AUTO_ENV 可覆盖）,
# 替代原硬编码 num_threads=8
_THREADS = lgb_threads()

DB = os.environ.get("ZT_DB_PATH") or "/app/data/zt_research/zt_research.db"
OUT_DIR = os.path.dirname(DB)
PARQ = f"{OUT_DIR}/ml_dataset.parquet"
RESULT = f"{OUT_DIR}/ml_result.json"

COST = 0.004          # 双边成本（佣金+印花税+滑点）
TOP_K = 5
FIRST_TEST_YEAR = 2010

FEATURES = [
    "ret1", "amp", "mom5", "mom10", "mom20", "mom60",
    "ma5_dev", "ma10_dev", "ma20_dev", "ma60_dev", "ret1_lag",
    "vol20", "vol60", "turn5", "turn20", "turn_ratio", "volume_ratio",
    "high60_dist", "low60_dist", "up_days20", "limit20", "limit60", "amp20",
    "env_up", "env_max_streak", "env_up_ma5", "env_up_ratio",
    "log_circ_mv", "log_close", "is_st", "is_star",
]


def conn():
    c = sqlite3.connect(DB, timeout=300)
    c.execute("PRAGMA journal_mode=WAL")
    c.execute("PRAGMA cache_size=-2000000")
    return c


def add_st(feats, c):
    """按 namechange 历史 ST 区间给每日打 ST 标记"""
    nc = pd.read_sql(
        "SELECT symbol, start_date, end_date, name FROM zt_namechange", c)
    nc = nc[nc["name"].fillna("").str.contains("ST")].copy()
    st = np.zeros(len(feats), dtype="int8")
    if nc.empty:
        return st
    nc["start"] = nc["start_date"].fillna("19000101").astype(str)
    nc["end"] = nc["end_date"].fillna("99991231").astype(str)
    nc["start"] = nc["start"].str[:4] + "-" + nc["start"].str[4:6] + "-" + nc["start"].str[6:8]
    nc["end"] = nc["end"].str[:4] + "-" + nc["end"].str[4:6] + "-" + nc["end"].str[6:8]

    dates = feats["date"].to_numpy()
    idx = feats.groupby("symbol", sort=False).indices
    for sym, sub in nc.groupby("symbol"):
        pos = idx.get(sym)
        if pos is None:
            continue
        d = dates[pos]
        m = np.zeros(len(pos), dtype=bool)
        for s, e in zip(sub["start"].to_numpy(), sub["end"].to_numpy()):
            m |= (d >= s) & (d <= e)
        st[pos[m]] = 1
    return st


def build(neg_rate=0.10):
    t0 = time.time()
    c = conn()
    bars = load_bars(c)
    limits = pd.read_sql("SELECT symbol, date FROM zt_limit_up_events", c)
    limits["date"] = limits["date"].astype(str)
    feats = compute_features(bars, limits)
    del bars
    feats = add_env(feats, c)

    print("合并流通市值...", flush=True)
    basic = pd.read_sql("SELECT symbol, date, circ_mv FROM zt_daily_basic", c)
    basic["date"] = basic["date"].astype(str)
    basic = basic.drop_duplicates(["symbol", "date"])
    feats = feats.merge(basic, on=["symbol", "date"], how="left")
    del basic
    feats["log_circ_mv"] = np.log(feats["circ_mv"].clip(lower=1e4)).astype("float32")
    feats["log_close"] = np.log(feats["close"].clip(lower=0.01)).astype("float32")
    feats["is_star"] = feats["symbol"].str[2:5].isin(("688", "689")).astype("int8")
    print("标记历史 ST...", flush=True)
    feats["is_st"] = add_st(feats, c)

    ev = pd.read_sql("SELECT symbol, date, is_tradable FROM zt_limit_up_events", c)
    ev["date"] = ev["date"].astype(str)
    feats = feats.merge(ev, on=["symbol", "date"], how="left")

    print("计算次日标签与可交易性...", flush=True)
    feats = feats.sort_values(["symbol", "date"], kind="stable")
    g = feats.groupby("symbol", sort=False)
    feats["y"] = g["is_limit"].shift(-1).astype("float32")
    feats["nxt_open"] = g["open"].shift(-1).astype("float32")
    feats["nxt2_open"] = g["open"].shift(-2).astype("float32")
    feats["nxt_tradable"] = g["is_tradable"].shift(-1).astype("float32")
    feats["t_close"] = feats["close"].astype("float32")
    del g

    keep = ["symbol", "date"] + FEATURES + [
        "is_limit", "y", "nxt_open", "nxt2_open", "nxt_tradable", "t_close"]
    sub = feats[keep]
    mask = sub["mom60"].notna() & sub["y"].notna() & sub["nxt_open"].notna()
    sub = sub[mask]
    pos = sub[sub["y"] > 0.5]
    neg = sub[sub["y"] < 0.5]
    rng = np.random.default_rng(42)
    n = int(len(neg) * neg_rate)
    pick = rng.choice(len(neg), size=n, replace=False)
    out = pd.concat([pos, neg.iloc[pick]], ignore_index=True)
    out = out.sort_values(["date", "symbol"], kind="stable").reset_index(drop=True)
    for col in FEATURES:
        out[col] = out[col].astype("float32")
    out.to_parquet(PARQ, index=False)

    c.close()
    print(f"ml_dataset.parquet: {len(out)} 行 x {out.shape[1]} 列, "
          f"正样本 {len(pos)} ({len(pos)/len(out):.2%}), "
          f"日期 {out['date'].min()} ~ {out['date'].max()}", flush=True)
    print(f"完成, 用时 {time.time()-t0:.0f}s", flush=True)


def _lgb_params():
    """LightGBM 训练参数 (walk-forward 与最终 fit 共用, 保证口径一致)"""
    return dict(objective="binary", metric="auc", learning_rate=0.05,
                num_leaves=63, min_child_samples=200, feature_fraction=0.8,
                bagging_fraction=0.8, bagging_freq=1, lambda_l2=5.0,
                num_threads=_THREADS, verbose=-1)



def export_env():
    """导出市场情绪序列 (T-1 口径) 供回测引擎在线打分读取

    输出 ml_env_daily.csv: date, env_up, env_max_streak, env_up_ma5, env_up_ratio
    口径与 add_env 完全一致: 训练时已整体 shift(1), 因此这里导出的是「每个交易日
    实际可用」的值, 引擎按当日 date 直接查表即可, 无需再次 shift。
    """
    c = conn()
    env = pd.read_sql("SELECT date, up_count, max_streak FROM zt_market_daily", c)
    c.close()
    env["date"] = env["date"].astype(str)
    env = env.sort_values("date")
    env["up_ma5"] = env["up_count"].rolling(5, min_periods=2).mean()
    env["up_ma20"] = env["up_count"].rolling(20, min_periods=5).mean()
    env["up_ratio20"] = env["up_count"] / env["up_ma20"].replace(0, np.nan)
    env = env.rename(columns={"up_count": "env_up", "max_streak": "env_max_streak",
                              "up_ma5": "env_up_ma5", "up_ratio20": "env_up_ratio"})
    env = env[["date", "env_up", "env_max_streak", "env_up_ma5", "env_up_ratio"]]
    env = env.shift(1).assign(date=env["date"])
    out = f"{OUT_DIR}/ml_env_daily.csv"
    env.to_csv(out, index=False, encoding="utf-8")
    print(f"环境序列已导出 {out}: {len(env)} 行, "
          f"{env['date'].min()} ~ {env['date'].max()}", flush=True)


def fit(cutoff: str | None = None):
    """首板口径全量训练 → 导出 LightGBM 模型文本 + meta (供引擎在线打分)

    cutoff: 训练集截止日 (含, 形如 "2022-12-31"); None=用全部历史。
            做样本外 A/B 时必须传入早于评估区间的 cutoff, 否则是在样本内自评。
    """
    import lightgbm as lgb
    df = pd.read_parquet(PARQ)
    df = df[df["y"].notna() & (df["is_limit"] == 0)].copy()
    if cutoff:
        df = df[df["date"] <= str(cutoff)]
    df["y"] = df["y"].astype("int8")
    params = _lgb_params()
    model = lgb.train(params, lgb.Dataset(df[FEATURES], label=df["y"]),
                      num_boost_round=300)

    tag = f"_cut{str(cutoff).replace('-', '')}" if cutoff else ""
    mpath = f"{OUT_DIR}/ml_first_board{tag}.txt"
    model.save_model(mpath)
    meta = dict(mode="first_board", features=FEATURES,
                train_start=str(df["date"].min()), train_end=str(df["date"].max()),
                rows=int(len(df)), pos=int(df["y"].sum()),
                params=params, cost=COST, top_k=TOP_K,
                lgb_version=lgb.__version__,
                # 训练用 Tushare circ_mv(万元); 引擎 cap_yi(亿元) → 万元 需 +log(1e4)
                circ_log_offset=float(np.log(1e4)),
                log_circ_mv_mean=float(df["log_circ_mv"].mean()),
                env_file="ml_env_daily.csv",
                model_file=os.path.basename(mpath))
    with open(f"{OUT_DIR}/ml_first_board{tag}_meta.json", "w", encoding="utf-8") as f:
        json.dump(meta, f, ensure_ascii=False, indent=1)
    print(f"模型已导出 {mpath} ({os.path.getsize(mpath)/1e6:.1f} MB)", flush=True)
    print(f"训练区间 {meta['train_start']} ~ {meta['train_end']}, "
          f"{meta['rows']} 行, 正样本 {meta['pos']}", flush=True)


if __name__ == "__main__":
    cmd = sys.argv[1] if len(sys.argv) > 1 else "all"
    if cmd == "build":
        build()
    elif cmd == "all":
        build()
        fit()
    elif cmd == "env":
        export_env()
    elif cmd == "fit":
        fit(sys.argv[2] if len(sys.argv) > 2 else None)
    else:
        print(__doc__)
