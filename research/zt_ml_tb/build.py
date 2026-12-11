# -*- coding: utf-8 -*-
"""涨停前择时 ML · 数据集构建 (从 zt_ml_tb.py 拆分, 行为不变)

build(): 读研究库行情 → 域过滤 → 标签 (三重障碍/连续) → 特征 → 落 parquet。
训练辅助 (_purge_days/_train_cutoff/_lgb_train_valid) 与状态写入 (_status) 同居。
"""
from __future__ import annotations

import json
import os
import sqlite3
import time

import numpy as np
import pandas as pd

from .config import (DB, OUT_DIR, DATA_PARQ, STATUS, FEATURES, WINDOW,
                     LABEL_MODE, UP_PCT, DN_PCT, TAG, _SFX, MIN_AMOUNT,
                     START_DATE, TRAIN_RATIO, FIRST_TEST_YEAR)
from . import config
from .config import (CV_PURGE, FEATSET, LABEL_LOGIC_VER, TARGET_POS,
                     VOL_SPIKE_ALL, _V2_SETS)
from .features import (_add_v2_features, _add_v3_features,
                        _add_v4_features, _board_limit, _is_main)

def _purge_days() -> int:
    """purge 交易日数：必须 >= 标签 horizon (config.WINDOW)，否则训练集末尾标签会伸进测试段"""
    return max(CV_PURGE, config.WINDOW)


def _train_cutoff(dates, ty):
    """逐年 walk-forward 的训练截止日: 取 ty-01-01 之前的交易日, 倒数第 config.WINDOW 个
    作为 cutoff —— cutoff 行的标签恰好在 ty 年开始前结束, 中间留出隔离交易日。
    config.WINDOW 大于可用历史时 max(0,...) 保护(早年样本不足由调用方跳过)。
    返回 (cutoff 日期, 隔离交易日数)"""
    prior = dates[dates < f"{ty}-01-01"]
    if not len(prior):
        return None, 0
    idx = max(0, len(prior) - config.WINDOW)
    return prior[idx], len(prior) - idx - 1


def _lgb_train_valid(params, tr):
    """统一早停训练: 训练集内部最后 8% 的交易日做验证集, 1200 轮 + early_stopping(80)。

    取舍说明: 早停验证集从训练集尾部切出, 验证行自身的标签会伸进训练期内部
    (验证行截至训练期末尾之后)——但真正要紧的是 train_end 与 test_start 的距离,
    这一点由 purge(_purge_days) 保证; 验证集只用于选 best_iteration, 不参与评估,
    因此内部少量标签重叠不影响样本外结论的干净程度。"""
    import lightgbm as lgb
    tdates = np.sort(tr["date"].unique())
    vcut = tdates[int(len(tdates) * 0.92)]
    fit, val = tr[tr["date"] < vcut], tr[tr["date"] >= vcut]
    dtr = lgb.Dataset(fit[FEATURES], label=fit["target"])
    dva = lgb.Dataset(val[FEATURES], label=val["target"], reference=dtr)
    return lgb.train(params, dtr, num_boost_round=1200, valid_sets=[dva],
                    callbacks=[lgb.early_stopping(80, verbose=False),
                               lgb.log_evaluation(0)])



def conn():
    c = sqlite3.connect(DB, timeout=300)
    c.execute("PRAGMA journal_mode=WAL")
    c.execute("PRAGMA cache_size=-2000000")
    return c

def _status(**kw):
    """写入训练状态, 供容器界面实时观察 (stage/progress/message/result)"""
    try:
        cur = {}
        if os.path.exists(STATUS):
            with open(STATUS, encoding="utf-8") as f:
                cur = json.load(f)
        cur.update(kw)
        cur["updated_at"] = time.strftime("%Y-%m-%d %H:%M:%S")
        with open(STATUS, "w", encoding="utf-8") as f:
            json.dump(cur, f, ensure_ascii=False, indent=1)
    except Exception:
        pass




def _label_prices(E, UP, DN, UPO, OP, CL, up_pct, dn_pct):
    """三重障碍结算价（LABEL_LOGIC_VER=3）: 返回 (ret_tb, exit_price)。

    - 止盈先触: 成交价 = max(止盈触发日开盘价, 障碍价)。跳空高开直接越过障碍价时
      按开盘价成交（高于障碍价）；旧版一律记障碍价, 会使该日成交价低于当日最低价,
      违反「成交价 ∈ [最低价, 最高价]」的可验证约束。
    - 止损先触: 成交价 = min(止损触发日开盘价, 止损价)。跳空低开穿越时按开盘价成交。
    - 都没触: 窗口末收盘价。
    - UP==DN 且都触发: 归入止损（保守）。

    E=入场开盘价; UP/DN=窗口内首次触发止盈/止损的序号(9=未触发);
    UPO/OP=对应触发日开盘价; CL=窗口末收盘价。
    """
    up_mask = (UP < DN)
    dn_mask = ((DN < UP) | ((UP == DN) & (UP < 9)))
    stop_px = np.minimum(OP, E * (1 - dn_pct))
    tp_px = np.where(np.isnan(UPO), E * (1 + up_pct),
                      np.maximum(UPO, E * (1 + up_pct)))
    exit_price = np.where(up_mask, tp_px, np.where(dn_mask, stop_px, CL))
    # 止损日开盘价缺失(停牌等): 用止损价保守成交, 与 ret_tb 口径保持一致
    exit_price = np.where(dn_mask & np.isnan(stop_px), E * (1 - dn_pct), exit_price)
    ret_tb = np.where(up_mask, tp_px / E - 1,
              np.where(dn_mask, -dn_pct, CL / E - 1))
    ret_tb = np.where(dn_mask & ~np.isnan(stop_px), stop_px / E - 1, ret_tb)
    return ret_tb, exit_price


def build():
    t0 = time.time()
    _status(running=True, stage="build", progress=5, message="读取研究库行情")
    c = conn()
    print("读取日线...", flush=True)
    bars = pd.read_sql(
        "SELECT symbol,date,open,high,low,close,preclose,volume,amount,turn,is_st "
        "FROM zt_daily_bar WHERE date >= ? ORDER BY symbol,date",
        c, params=(START_DATE,))
    bars["date"] = bars["date"].astype(str)
    print(f"  {len(bars)} 行 / {bars.symbol.nunique()} 标的", flush=True)

    lim = pd.read_sql(
        "SELECT symbol,date,is_one_price,streak FROM zt_limit_up_events", c)
    lim["date"] = lim["date"].astype(str)
    lim = lim.drop_duplicates(["symbol", "date"])
    basic = pd.read_sql(
        "SELECT symbol,date,circ_mv,turnover_rate,pe_ttm,pb FROM zt_daily_basic", c)
    basic["date"] = basic["date"].astype(str)
    basic = basic.drop_duplicates(["symbol", "date"])
    env = pd.read_sql(
        "SELECT date,up_count,max_streak,star_count,st_count FROM zt_market_daily", c)
    env["date"] = env["date"].astype(str)
    c.close()

    # ---- 市场情绪（T-1 口径）----
    env = env.sort_values("date")
    env["env_up_ma5"] = env["up_count"].rolling(5, min_periods=2).mean()
    env["env_up_ma20"] = env["up_count"].rolling(20, min_periods=5).mean()
    env["env_up_ratio"] = env["up_count"] / env["env_up_ma20"].replace(0, np.nan)
    env["env_up_z20"] = ((env["up_count"] - env["env_up_ma20"])
                         / env["up_count"].rolling(20, min_periods=5).std()
                         .replace(0, np.nan))
    env["env_star_ratio"] = env["star_count"] / env["up_count"].replace(0, np.nan)
    env = env.rename(columns={"up_count": "env_up", "max_streak": "env_max_streak"})
    env = env[["date", "env_up", "env_max_streak", "env_up_ma5", "env_up_ratio",
               "env_up_z20", "env_star_ratio"]]
    env = env.shift(1).assign(date=env["date"])

    print("合并事件/市值/情绪...", flush=True)
    df = bars.merge(lim, on=["symbol", "date"], how="left")
    df = df.merge(basic, on=["symbol", "date"], how="left")
    df = df.merge(env, on="date", how="left")
    del bars, lim, basic, env


    df["is_one_price"] = pd.to_numeric(df["is_one_price"], errors="coerce").fillna(0)
    df["is_st"] = pd.to_numeric(df["is_st"], errors="coerce").fillna(0).astype("int8")
    for col in ("open", "high", "low", "close", "preclose", "volume", "amount", "turn"):
        df[col] = pd.to_numeric(df[col], errors="coerce")

    print("计算特征（引擎口径）...", flush=True)
    df = df.sort_values(["symbol", "date"], kind="stable").reset_index(drop=True)
    g = df.groupby("symbol", sort=False)
    close = df["close"]

    df["pct"] = g["close"].pct_change() * 100
    df["pct_lag"] = g["pct"].shift(1)
    for w in (5, 10, 20, 60, 120, 250):
        df[f"ret_{w}"] = g["close"].pct_change(w) * 100
    df["amp"] = (df["high"] - df["low"]) / df["preclose"].replace(0, np.nan)
    df["amp5"] = g["amp"].transform(lambda s: s.rolling(5, min_periods=2).mean())
    df["amp20"] = g["amp"].transform(lambda s: s.rolling(20, min_periods=5).mean())
    df["amp_ratio"] = df["amp5"] / df["amp20"].replace(0, np.nan)

    for w in (5, 10, 20, 60, 120):
        df[f"_ma{w}"] = g["close"].transform(
            lambda s, w=w: s.rolling(w, min_periods=max(2, w // 2)).mean())
        df[f"ma{w}_dev"] = close / df[f"_ma{w}"] - 1
    df["ma20_slope5"] = df["_ma20"] / g["_ma20"].shift(5) - 1
    df["ma60_slope"] = df["_ma60"] / g["_ma60"].shift(20) - 1

    roll_max250 = g["close"].transform(lambda s: s.rolling(250, min_periods=60).max())
    df["max_dd_250"] = close / roll_max250 - 1

    df["vol5"] = g["pct"].transform(lambda s: s.rolling(5, min_periods=2).std())
    df["vol20"] = g["pct"].transform(lambda s: s.rolling(20, min_periods=10).std())
    df["vol60"] = g["pct"].transform(lambda s: s.rolling(60, min_periods=20).std())
    df["vol_ratio_5_20"] = df["vol5"] / df["vol20"].replace(0, np.nan)
    df["vol_ratio_20_60"] = df["vol20"] / df["vol60"].replace(0, np.nan)

    df["turn5"] = g["turn"].transform(lambda s: s.rolling(5, min_periods=2).mean())
    df["turn20"] = g["turn"].transform(lambda s: s.rolling(20, min_periods=5).mean())
    df["turn_ratio"] = df["turn"] / df["turn20"].replace(0, np.nan)
    df["turn5_ratio"] = df["turn5"] / df["turn20"].replace(0, np.nan)

    vma20 = g["volume"].transform(lambda s: s.rolling(20, min_periods=5).mean())
    vma5 = g["volume"].transform(lambda s: s.rolling(5, min_periods=2).mean())
    df["volume_ratio"] = df["volume"] / vma20.replace(0, np.nan)
    df["vol_ma5_ratio"] = vma5 / vma20.replace(0, np.nan)

    high60 = g["high"].transform(lambda s: s.rolling(60, min_periods=20).max())
    low60 = g["low"].transform(lambda s: s.rolling(60, min_periods=20).min())
    df["high60_dist"] = close / high60 - 1
    df["low60_dist"] = close / low60 - 1
    df["pos60"] = (close - low60) / (high60 - low60).replace(0, np.nan)
    rmax20 = g["high"].transform(lambda s: s.rolling(20, min_periods=5).max())
    rmin20 = g["low"].transform(lambda s: s.rolling(20, min_periods=5).min())
    df["range20"] = (rmax20 - rmin20) / close.replace(0, np.nan)

    df["up_days20"] = g["pct"].transform(
        lambda s: (s > 0).rolling(20, min_periods=5).sum())
    df["limit_up"] = (df["pct"] >= _board_limit(df["symbol"]) - 0.5).astype("int8")
    df["limit20"] = g["limit_up"].transform(
        lambda s: s.rolling(20, min_periods=5).sum())
    df["limit60"] = g["limit_up"].transform(
        lambda s: s.rolling(60, min_periods=10).sum())

    df["log_cap"] = np.log((df["circ_mv"] / 1e4).clip(lower=1.0)).astype("float32")
    df["is_main"] = _is_main(df["symbol"]).astype("int8")
    df["listed_n"] = g.cumcount()

    print("计算新增量价/形态因子...", flush=True)
    rng = (df["high"] - df["low"]).replace(0, np.nan)
    df["close_pos"] = (close - df["low"]) / rng
    df["upper_shadow"] = (df["high"] - np.maximum(df["open"], close)) / df["preclose"].replace(0, np.nan)
    df["lower_shadow"] = (np.minimum(df["open"], close) - df["low"]) / df["preclose"].replace(0, np.nan)
    df["gap"] = df["open"] / df["preclose"].replace(0, np.nan) - 1
    vwap = df["amount"] / (df["volume"].replace(0, np.nan) * 100)
    df["vwap_dev"] = close / vwap.replace(0, np.nan) - 1
    amt_ma5 = g["amount"].transform(lambda s: s.rolling(5, min_periods=2).mean())
    amt_ma20 = g["amount"].transform(lambda s: s.rolling(20, min_periods=5).mean())
    df["amount_ratio5"] = amt_ma5 / amt_ma20.replace(0, np.nan)
    df["log_amount20"] = np.log(amt_ma20.clip(lower=1.0))
    df["turn_cv20"] = (g["turn"].transform(lambda s: s.rolling(20, min_periods=5).std())
                       / g["turn"].transform(lambda s: s.rolling(20, min_periods=5).mean())
                       .replace(0, np.nan))
    df["big_up20"] = g["pct"].transform(
        lambda s: (s > 5).rolling(20, min_periods=5).sum())
    lim_px = df["preclose"] * (1 + _board_limit(df["symbol"]) / 100 - 0.005)
    df["limit_fail"] = ((df["high"] >= lim_px) & (df["limit_up"] == 0)).astype("int8")
    df["limit_fail20"] = g["limit_fail"].transform(
        lambda s: s.rolling(20, min_periods=5).sum())
    df["down_vol20"] = g["pct"].transform(
        lambda s: s.where(s < 0, 0).rolling(20, min_periods=5).std())
    df["ret_skew20"] = g["pct"].transform(lambda s: s.rolling(20, min_periods=10).skew())
    df["ma5_ma20_spread"] = df["_ma5"] / df["_ma20"].replace(0, np.nan) - 1
    df["new_high20_dist"] = close / rmax20.replace(0, np.nan) - 1

    # ---- 低位启动特征（§6.5）----
    high120 = g["high"].transform(lambda s: s.rolling(120, min_periods=40).max())
    low120 = g["low"].transform(lambda s: s.rolling(120, min_periods=40).min())
    df["pos120"] = (close - low120) / (high120 - low120).replace(0, np.nan)
    _ma = df[["_ma5", "_ma10", "_ma20", "_ma60"]]
    df["ma_spread"] = _ma.std(axis=1) / df["_ma20"].replace(0, np.nan)
    low20 = g["low"].transform(lambda s: s.rolling(20, min_periods=5).min())
    low20_prev = g["low"].transform(
        lambda s: s.shift(20).rolling(20, min_periods=5).min())
    df["higher_low20"] = low20 / low20_prev.replace(0, np.nan) - 1

    # ---- 量比 × 换手率 × 位置（把用户经验规则可计算化）----
    df["vr5"] = df["volume"] / vma5.replace(0, np.nan)            # 量比代理(日频)
    df["low_pos"] = 1.0 - df["pos120"]                            # 越大=位置越低(仅用于 vp_state)
    _turn = df["turn"].to_numpy(dtype="float64")
    _vr = df["vr5"].to_numpy(dtype="float64")
    _lp = df["low_pos"].to_numpy(dtype="float64")
    vp = np.zeros(len(df), dtype="float32")
    vp[(_turn > 5) & (_vr >= 2) & (_vr < 3)] = 1.0                    # 规则1 启动
    vp[(_turn >= 5) & (_turn <= 10) & (_vr >= 3) & (_vr <= 5)] = 2.0  # 规则2 蓄势
    vp[(_turn > 10) & (_vr > 5) & (_lp >= 0.5)] = 2.0                 # 规则3a 低位吸筹
    vp[(_turn > 10) & (_vr > 5) & (_lp < 0.5)] = -2.0                 # 规则3b 高位出货
    vp[(_turn > 5) & (_vr < 2)] = -2.0                               # 规则4 陷阱
    df["vp_state"] = vp

    if FEATSET in _V2_SETS:
        print("计算扩展特征（涨停事件/估值分位/市场情绪）...", flush=True)
        df = _add_v2_features(df)
        g = df.groupby("symbol", sort=False)
    if FEATSET == "v3":
        print("计算 v3 扩展特征（首板回调/Alpha158/炸板率）...", flush=True)
        df = _add_v3_features(df)
        g = df.groupby("symbol", sort=False)
    if FEATSET == "v4":
        print("计算 v4 放巨量事件因子（issue #6）...", flush=True)
        df = _add_v4_features(df)
        g = df.groupby("symbol", sort=False)

    print("计算标签（三重障碍 + 连续 max_ret）...", flush=True)
    g = df.groupby("symbol", sort=False)
    W = config.WINDOW
    entry = g["open"].shift(-1)
    E = entry.to_numpy(dtype="float64")
    up = entry * (1 + UP_PCT)
    dn = entry * (1 - DN_PCT)
    n = len(df)
    UP = np.full(n, 9, dtype="int8")
    DN = np.full(n, 9, dtype="int8")
    OP = np.full(n, np.nan, dtype="float32")
    UPO = np.full(n, np.nan, dtype="float32")   # 止盈触发日开盘价（跳空高开穿越用）
    LIMF = np.zeros(n, dtype="int8")
    BAD = (np.abs(df["pct"].to_numpy(dtype="float64")) > 11.5)
    hi_max = np.full(n, np.nan, dtype="float64")   # 连续标签: 窗口内最高价
    for k in range(1, W + 1):
        hi = g["high"].shift(-k).to_numpy(dtype="float64")
        lo = g["low"].shift(-k).to_numpy(dtype="float64")
        op = g["open"].shift(-k).to_numpy(dtype="float64")
        up_hit = (hi >= up.to_numpy(dtype="float64")) & ~np.isnan(E)
        dn_hit = (lo <= dn.to_numpy(dtype="float64")) & ~np.isnan(E)
        # 首触才写入（LABEL_LOGIC_VER=2 修复）: 旧版 UP[up_hit]=k 会被窗口内
        # 后续触碰覆盖成「最后触碰日」, 使 UP<DN 竞赛与 exit_date 错位,
        # triple 标签 ret_tb 系统性乐观（实测每笔 +3.1pp, 胜率 +10pp）。
        up_first = up_hit & (UP == 9)
        dn_first = dn_hit & (DN == 9)
        UP[up_first] = k
        DN[dn_first] = k
        OP[dn_first] = op[dn_first]
        UPO[up_first] = op[up_first]
        LIMF |= g["limit_up"].shift(-k).fillna(0).to_numpy(dtype="int8")
        # 主板单日涨跌不可能超过 11.5%, 超出即为拆股/复权异常, 丢弃该样本
        BAD |= (np.abs(g["pct"].shift(-k).to_numpy(dtype="float64")) > 11.5)
        hi_max = np.where(np.isnan(hi_max), hi, np.maximum(hi_max, hi))
    df["bad_adj"] = BAD.astype("int8")
    CL = g["close"].shift(-W).to_numpy(dtype="float64")   # 窗口末收盘（到期价）

    # 三重障碍结算（止盈跳空高开按开盘价 / 止损跳空低开按开盘价）
    ret_tb, exit_price = _label_prices(E, UP, DN, UPO, OP, CL, UP_PCT, DN_PCT)
    max_ret = hi_max / E - 1

    df["entry_open"] = E
    df["ret_tb"] = ret_tb            # 可交易结果（模拟出场用）
    df["max_ret"] = max_ret          # 连续标签（训练排序用）
    df["label_ret"] = max_ret if LABEL_MODE == "cont" else ret_tb
    df["days_held"] = np.where(np.minimum(UP, DN) < 9, np.minimum(UP, DN), W)
    df["fut_limit"] = LIMF
    df["exit_price"] = exit_price
    df["entry_date"] = g["date"].shift(-1)
    df["exit_date"] = g["date"].shift(-W)
    # 到期/障碍的实际离场日
    for k in range(1, W + 1):
        m = (np.minimum(UP, DN) == k)
        df.loc[m, "exit_date"] = g["date"].shift(-k)[m]
    df["t1_one_price"] = g["is_one_price"].shift(-1).fillna(0)
    df["t1_gap"] = entry / df["close"] - 1   # T+1 开盘相对 T 日收盘涨幅（可执行性过滤）

    del g
    print("过滤训练/交易域...", flush=True)
    df["amount_ma20"] = df.groupby("symbol", sort=False)["amount"].transform(
        lambda s: s.rolling(20, min_periods=5).mean())
    mask = (
        (df["is_main"] == 1)
        & (df["is_st"] == 0)
        & (df["limit_up"] == 0)
        & (df["listed_n"] >= 250)
        & (df["amount_ma20"] >= MIN_AMOUNT)
        & (df["close"] >= 2.0)
        & (df["entry_open"] > 0)
        & (df["t1_one_price"] != 1)
        & (df["t1_gap"] < 0.09)          # T+1 高开≥9% 买不进/追高, 剔除假正例
        & (df["bad_adj"] == 0)
        & np.isfinite(df["ret_tb"])
        & np.isfinite(df["max_ret"])
        & df["ma60_dev"].notna()
        & df["ret_60"].notna()
    )
    # v4 诊断: 全部 6 个候选因子列都保留（供 feat 单因子 IC）, 模型只用 FEATURES
    keep = (["symbol", "date", "entry_date", "exit_date", "entry_open", "exit_price",
             "days_held", "ret_tb", "max_ret", "label_ret", "fut_limit", "close",
             "amount_ma20", "limit_up", "env_up_ma5", "env_up_ratio", "t1_gap"]
            + FEATURES
            + ([f for f in VOL_SPIKE_ALL if f not in FEATURES]
               if FEATSET == "v4" else []))
    keep = list(dict.fromkeys(keep))   # 去重保序（v4 时 FEATURES_V4 已含通过项, 避免重复列）
    out = df.loc[mask, keep].copy()
    for col in FEATURES:
        out[col] = out[col].astype("float32")
    for col in ("entry_open", "exit_price", "ret_tb", "max_ret", "label_ret", "close",
                "amount_ma20", "env_up_ma5", "env_up_ratio", "t1_gap"):
        out[col] = out[col].astype("float32")
    out = out.sort_values(["date", "symbol"], kind="stable").reset_index(drop=True)
    out.to_parquet(DATA_PARQ, index=False)
    with open(DATA_PARQ.replace(".parquet", ".meta.json"), "w", encoding="utf-8") as f:
        json.dump(dict(tag=TAG, window=config.WINDOW, label=LABEL_MODE, featset=FEATSET,
                       up=UP_PCT, dn=DN_PCT, purge=_purge_days(),
                       logic_ver=LABEL_LOGIC_VER, rows=int(len(out)),
                       start=str(out["date"].min()), end=str(out["date"].max())),
                  f, ensure_ascii=False, indent=1)

    print(f"ml_tb_dataset.parquet: {len(out)} 行 x {out.shape[1]} 列", flush=True)
    print(f"  日期 {out['date'].min()} ~ {out['date'].max()}, "
          f"标的 {out['symbol'].nunique()}", flush=True)
    print(f"  正收益 {float((out['ret_tb'] > 0).mean()):.2%}, "
          f"止盈 {float((out['ret_tb'] >= UP_PCT - 0.001).mean()):.2%}, "
          f"止损 {float((out['ret_tb'] <= -DN_PCT + 0.001).mean()):.2%}", flush=True)
    print(f"  连续标签 max_ret 均值 {float(out['max_ret'].mean()):+.2%}, "
          f"≥10% 占比 {float((out['max_ret'] >= 0.10).mean()):.2%}", flush=True)
    print(f"  未来{W}日出现涨停 {float(out['fut_limit'].mean()):.2%}", flush=True)
    print(f"完成, 用时 {time.time()-t0:.0f}s", flush=True)
    _status(running=False, stage="build_done", progress=100,
            message=f"数据集 {len(out)} 行 / {out['symbol'].nunique()} 标的",
            mode=dict(tag=TAG, window=config.WINDOW, label=LABEL_MODE,
                      up=UP_PCT, dn=DN_PCT, target_pos=TARGET_POS),
            dataset=dict(rows=int(len(out)), start=str(out["date"].min()),
                         end=str(out["date"].max()),
                         symbols=int(out["symbol"].nunique())))


