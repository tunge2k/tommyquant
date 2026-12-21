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


def _rolling_rank_np(x: np.ndarray, w: int) -> np.ndarray:
    """窗口内滚动分位（issue #18 改动一, 严格 PIT）:
    值 = (窗口内严格小于当前值的个数 + 0.5 × 并列个数) / (w − 1)，∈ [0, 1]。
    只用 [t−w+1, t] 窗口（含当前行），不足 w 个有效值返回 NaN；
    禁止全样本 rank(pct=True)（全样本拟合 = 前视）。
    sliding_window_view 向量化, 避免逐窗口 Python apply 的性能瓶颈。
    """
    from numpy.lib.stride_tricks import sliding_window_view
    n = len(x)
    out = np.full(n, np.nan)
    if w < 2 or n < w:
        return out
    x = np.asarray(x, dtype="float64")
    sw = sliding_window_view(x, w)          # (n−w+1, w), 每行末元素为当前值
    cur = sw[:, -1]
    prev = sw[:, :-1]
    n_valid = np.isfinite(prev).sum(axis=1) + np.isfinite(cur)
    with np.errstate(invalid="ignore"):
        less = (prev < cur[:, None]).sum(axis=1)
        eq = (prev == cur[:, None]).sum(axis=1)
    r = (less + 0.5 * eq) / (w - 1)
    r[n_valid < w] = np.nan
    out[w - 1:] = r
    return out


def _add_v7_features(df: pd.DataFrame) -> pd.DataFrame:
    """v7_dyn（issue #18 改动一）: 静态因子动态化。

    市值/换手/成交额/估值/波动率等静态量改为「相对自身历史」的滚动分位或
    变化量, 全部只用当日及之前数据（rolling 窗口 [t−w+1, t]）, 不做全样本
    rank/标准化拟合。财报变化量列 (fun_roe_chg 等) 已由 build._load_fundamentals
    按 ann_date PIT 合并, 此处直接透传。
    """
    from .config import FEATURES_V7_EXTRA
    g = df.groupby("symbol", sort=False)

    # 市值: log_cap 的 250 日滚动分位 / 60 日对数变化
    df["cap_pct250"] = g["log_cap"].transform(
        lambda s: pd.Series(_rolling_rank_np(s.to_numpy("float64"), 250),
                            index=s.index))
    df["cap_chg60"] = g["log_cap"].transform(lambda s: s.diff(60))
    # 换手: 250 日滚动分位 / 60 日 z 分（均值/标准差仅取 [t−59, t]）
    df["turn_pct250"] = g["turn"].transform(
        lambda s: pd.Series(_rolling_rank_np(s.to_numpy("float64"), 250),
                            index=s.index))
    _m60 = g["turn"].transform(lambda s: s.rolling(60, min_periods=60).mean())
    _s60 = g["turn"].transform(lambda s: s.rolling(60, min_periods=60).std())
    df["turn_z60"] = (df["turn"] - _m60) / _s60.replace(0, np.nan)
    # 成交额(20日均额, 取对数后滚动分位与 log 差分): log 变换不改变秩
    df["amt_pct250"] = g["log_amount20"].transform(
        lambda s: pd.Series(_rolling_rank_np(s.to_numpy("float64"), 250),
                            index=s.index))
    df["amt_chg20"] = g["log_amount20"].transform(lambda s: s.diff(20))
    # 估值（zt_daily_basic 日频 pe_ttm/pb）: 250 日滚动分位
    df["pe_pct250"] = g["pe_ttm"].transform(
        lambda s: pd.Series(_rolling_rank_np(s.to_numpy("float64"), 250),
                            index=s.index))
    df["pb_pct250"] = g["pb"].transform(
        lambda s: pd.Series(_rolling_rank_np(s.to_numpy("float64"), 250),
                            index=s.index))
    # 波动率(vol20): 250 日滚动分位（相对自身历史, 剥离市场波动水位）
    df["vol_pct250"] = g["vol20"].transform(
        lambda s: pd.Series(_rolling_rank_np(s.to_numpy("float64"), 250),
                            index=s.index))
    # 涨停频率差: 近 20 日频率 − 近 60 日频率（动量加速/减速）
    df["limit_rate20"] = df["limit20"] / 20.0 - df["limit60"] / 60.0

    for col in FEATURES_V7_EXTRA:
        if col in df.columns:        # fun_*_chg 由财报合并提供, 单测帧可缺
            df[col] = pd.to_numeric(df[col], errors="coerce").astype("float32")
    return df


def _add_v9_ta_features(df: pd.DataFrame) -> pd.DataFrame:
    """v9_ta（issue #37 P0）: talib 6 指标的纯 pandas/numpy 等价实现。

    契约（issue #37 硬约束）:
    - 零新依赖, 不引入 TA-Lib C 库;
    - 全部指标按 ``groupby("symbol", sort=False)`` 逐股计算, 禁止跨股票连续
      （否则相邻股票拼接处会产生伪值: 不同标的的价格/量能不可比）;
    - 只用 T 日及之前的 H/L/C/volume, 不含 shift(-N), 无未来函数;
    - Wilder 平滑用 ``ewm(alpha=1/n, adjust=False, min_periods=n)`` —— 与 talib
      的递归定义等价（种子值 talib 用 SMA 起算, 冷启动前 n 行一律 NaN, 不入模）。

    6 列: ta_rsi14 / ta_adx14 / ta_cci14 / ta_macd_norm / ta_atr14_ratio /
    ta_obv_ratio, 量纲见 config.FEATURES_V9_EXTRA 注释。
    """
    n = 14
    alpha = 1.0 / n
    sym = df["symbol"]
    close = pd.to_numeric(df["close"], errors="coerce").astype("float64")
    high = pd.to_numeric(df["high"], errors="coerce").astype("float64")
    low = pd.to_numeric(df["low"], errors="coerce").astype("float64")
    vol = pd.to_numeric(df["volume"], errors="coerce").astype("float64")

    def _wilder(s: pd.Series) -> pd.Series:
        """Wilder 平滑（逐股切片内调用, 不跨股票）"""
        return s.ewm(alpha=alpha, adjust=False, min_periods=n).mean()

    # ---- ta_rsi14: Wilder RSI ----
    d = close.groupby(sym, sort=False).diff()
    gain = d.clip(lower=0.0)
    loss = (-d).clip(lower=0.0)
    au = gain.groupby(sym, sort=False).transform(_wilder)
    ad = loss.groupby(sym, sort=False).transform(_wilder)
    ratio = au / ad.replace(0.0, np.nan)
    rsi = 100.0 - 100.0 / (1.0 + ratio)
    rsi = rsi.mask((ad == 0) & (au > 0), 100.0)     # 全涨: RSI 上界
    rsi = rsi.mask((au == 0) & (ad > 0), 0.0)       # 全跌: RSI 下界
    rsi = rsi.mask((au == 0) & (ad == 0), 50.0)     # 横盘: 中性
    df["ta_rsi14"] = rsi.mask(au.isna() | ad.isna(), np.nan).astype("float32")

    # ---- TR / ±DM（ADX 与 ATR 共用, 逐股 prev_close）----
    prev_close = close.groupby(sym, sort=False).shift(1)
    tr = pd.concat([high - low,
                    (high - prev_close).abs(),
                    (low - prev_close).abs()], axis=1).max(axis=1)
    up_move = high - high.groupby(sym, sort=False).shift(1)
    dn_move = low.groupby(sym, sort=False).shift(1) - low
    plus_dm = up_move.where((up_move > dn_move) & (up_move > 0), 0.0)
    minus_dm = dn_move.where((dn_move > up_move) & (dn_move > 0), 0.0)
    atr = tr.groupby(sym, sort=False).transform(_wilder)
    pdi = 100.0 * plus_dm.groupby(sym, sort=False).transform(_wilder) \
        / atr.replace(0.0, np.nan)
    mdi = 100.0 * minus_dm.groupby(sym, sort=False).transform(_wilder) \
        / atr.replace(0.0, np.nan)
    dx = 100.0 * (pdi - mdi).abs() / (pdi + mdi).replace(0.0, np.nan)
    df["ta_adx14"] = dx.groupby(sym, sort=False).transform(_wilder) \
        .clip(lower=0.0, upper=100.0).astype("float32")
    df["ta_atr14_ratio"] = (atr / close.replace(0.0, np.nan)).astype("float32")

    # ---- ta_cci14: (TP − SMA14(TP)) / (0.015 × MeanDev14(TP)) ----
    tp = (high + low + close) / 3.0
    sma = tp.groupby(sym, sort=False).transform(
        lambda s: s.rolling(n, min_periods=n).mean())
    mdev = tp.groupby(sym, sort=False).transform(
        lambda s: s.rolling(n, min_periods=n).apply(
            lambda x: float(np.abs(x - x.mean()).mean()), raw=True))
    df["ta_cci14"] = ((tp - sma) / (0.015 * mdev.replace(0.0, np.nan))) \
        .astype("float32")

    # ---- ta_macd_norm: MACD(12,26) DIF / close（信号线 9 日不参与, 只取 DIF）----
    ema12 = close.groupby(sym, sort=False).transform(
        lambda s: s.ewm(span=12, adjust=False).mean())
    ema26 = close.groupby(sym, sort=False).transform(
        lambda s: s.ewm(span=26, adjust=False).mean())
    df["ta_macd_norm"] = ((ema12 - ema26) / close.replace(0.0, np.nan)) \
        .astype("float32")

    # ---- ta_obv_ratio: OBV 20 日变化 / 20 日成交量合计（归一, 跨股可比）----
    sgn = np.sign(close.groupby(sym, sort=False).diff().fillna(0.0))
    obv = (sgn * vol).groupby(sym, sort=False).cumsum()
    obv_chg20 = obv - obv.groupby(sym, sort=False).shift(20)
    vsum20 = vol.groupby(sym, sort=False).transform(
        lambda s: s.rolling(20, min_periods=20).sum())
    df["ta_obv_ratio"] = (obv_chg20 / (vsum20 + 1.0)).astype("float32")
    return df


def _add_v8_features(df: pd.DataFrame) -> pd.DataFrame:
    """v8_rel（issue #24 Step 1）: 行业相对强弱。

    rel_strength_w = ret_w − 同日同行业 ret_w 均值; ind_mom_20 = 同日同行业
    ret_20 均值（行业层面动量）。行业身份 fun_industry 由 build._merge_fundamentals
    按 ann_date PIT 前向填充（缺失保持 NaN, 不猜值）; 本函数只做同日截面
    groupby 均值, 只用当日数据, 无全样本拟合、无未来函数。财报链路未加载
    （单测帧/无库）时三列留 NaN, 链路如实为空, 不报错。
    """
    cols = ("rel_strength_20", "rel_strength_60", "ind_mom_20")
    if "fun_industry" not in df.columns or "ret_20" not in df.columns:
        for col in cols:
            df[col] = np.nan
        return df
    ind = df["fun_industry"]
    g = df.groupby(["date", ind], sort=False)
    m20 = g["ret_20"].transform("mean")
    df["rel_strength_20"] = (df["ret_20"] - m20).astype("float32")
    df["ind_mom_20"] = m20.astype("float32")
    if "ret_60" in df.columns:
        m60 = g["ret_60"].transform("mean")
        df["rel_strength_60"] = (df["ret_60"] - m60).astype("float32")
    else:
        df["rel_strength_60"] = np.nan
    return df

