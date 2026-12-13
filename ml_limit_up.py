# -*- coding: utf-8 -*-
"""涨停概率打分器 (生产契约版)

加载生产模型 models/ml_first_board.txt, 对回测引擎的 feat[code] 做打分,
供今日选股「ML涨停概率」按分数降序展示。

生产特征契约 (2026-12-13 用户口径 B 方案): 冠军特征中引擎 feat 可得者全上,
低权重因子由 prod_export 重训后按 gain 剔除。契约 = PROD_FEATURES:
  - 单只时间序列特征 (旧 32 + V1 扩展 + V2 事件 + V3 首板回调 + V4 量能)
  - 截面特征 (mv_rank / turn_rank / 市场情绪 env_*), 在 feat 全集内按 date 计算
引擎 feat 缺列的特征 (pe_rank/pb_rank/env_fail_*) 不入契约。

用法: from ml_limit_up import load; sc = load(); sc.score(feat, date, codes)
"""
from __future__ import annotations

import json
import os

import numpy as np
import pandas as pd

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
MODEL_DIR = os.path.join(BASE_DIR, "models")

# 市场情绪列 (来自 ml_env_daily.csv, T-1 口径, 旧模型用)
LEGACY_ENV_COLS = ("env_up", "env_max_streak", "env_up_ma5", "env_up_ratio")

# 批量内计算的截面/市场特征
_XSEC = ("mv_rank", "turn_rank", "env_up_z20", "env_star_ratio", "env_up_chg3")

# 生产契约特征全集 (顺序即列序; prod_export 重训后按 gain 剔除低权重写回 meta)
PROD_FEATURES = [
    # 旧 32 特征
    "ret1", "amp", "mom5", "mom10", "mom20", "mom60", "ma5_dev", "ma10_dev",
    "ma20_dev", "ma60_dev", "ret1_lag", "vol20", "vol60", "turn5", "turn20",
    "turn_ratio", "volume_ratio", "high60_dist", "low60_dist", "up_days20",
    "limit20", "limit60", "amp20", "log_circ_mv", "log_close", "is_st",
    "is_star", "env_up", "env_max_streak", "env_up_ma5", "env_up_ratio",
    # V1 扩展
    "pct_lag", "ret_10", "ret_120", "ret_250", "amp5", "amp_ratio",
    "ma120_dev", "ma20_slope5", "vol5", "vol_ratio_5_20", "vol_ratio_20_60",
    "turn5_ratio", "vol_ma5_ratio", "pos60", "range20", "close_pos",
    "upper_shadow", "lower_shadow", "gap", "vwap_dev", "amount_ratio5",
    "log_amount20", "turn_cv20", "big_up20", "down_vol20", "ret_skew20",
    "ma5_ma20_spread", "new_high20_dist", "pos120", "ma_spread",
    "higher_low20", "vr5", "vp_state",
    # V2 事件强度 + 换手分位
    "streak", "one_price20", "lu_cnt20", "lu_cnt60", "first_board20",
    "high_streak20", "turn_z20",
    # V3 首板回调 / Alpha158 衍生
    "days_since_lu", "lu_ret_since", "lu_turn_ratio", "lu_amt_ratio",
    "days_since_high20", "rsvr20", "sumd20", "vstd20",
    # V4 量能极端事件 (依赖 amount, 引擎 feat 有 amount 列)
    "vol_spike5", "vol_spike20", "amt_spike20", "vol_spike_x_ret",
    "vol_spike_x_pos", "limit_up_spike",
    # 截面 (批量内算)
    "mv_rank", "turn_rank", "env_up_z20", "env_star_ratio", "env_up_chg3",
]


class Scorer:
    """生产契约打分器: 批量算特征 (时间序列 + 截面 + 市场情绪) → 预测"""

    def __init__(self, tag: str | None = None, model_dir: str | None = None):
        self.model_dir = model_dir or MODEL_DIR
        suffix = f"_{tag}" if tag else ""
        model_path = os.path.join(self.model_dir, f"ml_first_board{suffix}.txt")
        meta_path = os.path.join(self.model_dir, f"ml_first_board{suffix}_meta.json")
        env_path = os.path.join(self.model_dir, "ml_env_daily.csv")
        for p in (model_path, meta_path, env_path):
            if not os.path.exists(p):
                raise FileNotFoundError(
                    f"缺少模型产物 {p}; 请先在 NAS 容器执行 "
                    f"`python zt_ml.py fit` 与 `python zt_ml.py env` 并回传 models/")

        import lightgbm as lgb
        self._booster = lgb.Booster(model_file=model_path)
        with open(meta_path, encoding="utf-8") as f:
            self.meta = json.load(f)
        self.features = list(self.meta["features"])
        self.circ_offset = float(self.meta.get("circ_log_offset", np.log(1e4)))
        if self._booster.num_feature() != len(self.features):
            raise ValueError("模型特征数与 meta 不一致")

        env = pd.read_csv(env_path)
        env["date"] = pd.to_datetime(env["date"])
        env = env.drop_duplicates("date").set_index("date").sort_index()
        self._env = env
        self._cache: dict = {}

    # ---- 单只时间序列特征 (截至每日收盘, 全部后向窗口, 无前视) ----
    def _series(self, df: pd.DataFrame):
        return compute_series(df, self.circ_offset)


def compute_series(df: pd.DataFrame, circ_offset: float):
    """单只标的的契约时间序列特征 (训练与打分同源, 无前视)。

    返回 {特征名: pd.Series} 或 None (数据不足/缺列)。
    """
    if df is None or len(df) < 70:
        return None
    need = ("date", "close", "high", "low", "volume", "turnover_pct",
            "cap_yi", "limit_up", "ma5", "ma10", "ma20", "ma60", "pct")
    if any(c not in df.columns for c in need):
        return None

    dates = pd.to_datetime(df["date"])
    close = pd.to_numeric(df["close"], errors="coerce").astype("float64")
    ret1 = pd.to_numeric(df["pct"], errors="coerce").astype("float64") / 100.0
    preclose = close / (1.0 + ret1)
    high = pd.to_numeric(df["high"], errors="coerce").astype("float64")
    low = pd.to_numeric(df["low"], errors="coerce").astype("float64")
    vol = pd.to_numeric(df["volume"], errors="coerce").astype("float64")
    turn = pd.to_numeric(df["turnover_pct"], errors="coerce").astype("float64")
    lu = pd.to_numeric(df["limit_up"], errors="coerce").fillna(0).astype("float64")
    open_ = _open(df)
    amt = pd.to_numeric(df.get("amount"), errors="coerce")
    amp = (high - low) / preclose.replace(0, np.nan)

    o = {
        "ret1": ret1, "amp": amp,
        "mom5": close.pct_change(5), "mom10": close.pct_change(10),
        "mom20": close.pct_change(20), "mom60": close.pct_change(60),
        "ret_10": close.pct_change(10), "ret_120": close.pct_change(120),
        "ret_250": close.pct_change(250),
        "ma5_dev": close / df["ma5"] - 1, "ma10_dev": close / df["ma10"] - 1,
        "ma20_dev": close / df["ma20"] - 1, "ma60_dev": close / df["ma60"] - 1,
        "ma120_dev": close / close.rolling(120).mean() - 1,
        "ma20_slope5": (df["ma20"] - df["ma20"].shift(5)) / df["ma20"].shift(5),
        "ret1_lag": ret1.shift(1), "pct_lag": ret1.shift(1),
        "vol20": ret1.rolling(20, min_periods=10).std(),
        "vol60": ret1.rolling(60, min_periods=20).std(),
        "vol5": ret1.rolling(5, min_periods=2).std(),
        "vol_ratio_5_20": ret1.rolling(5, min_periods=2).std()
        / ret1.rolling(20, min_periods=10).std(),
        "vol_ratio_20_60": ret1.rolling(20, min_periods=10).std()
        / ret1.rolling(60, min_periods=20).std(),
        "turn5": turn.rolling(5, min_periods=2).mean(),
        "turn20": turn.rolling(20, min_periods=5).mean(),
        "turn_ratio": turn / turn.rolling(20, min_periods=5).mean().replace(0, np.nan),
        "turn5_ratio": turn.rolling(5, min_periods=2).mean()
        / turn.rolling(20, min_periods=5).mean(),
        "turn_cv20": turn.rolling(20, min_periods=5).std()
        / turn.rolling(20, min_periods=5).mean(),
        "volume_ratio": vol / vol.rolling(20, min_periods=5).mean(),
        "vol_ma5_ratio": vol / vol.rolling(5, min_periods=2).mean(),
        "vr5": vol / vol.rolling(5, min_periods=2).mean(),
        "high60_dist": close / high.rolling(60, min_periods=20).max() - 1,
        "low60_dist": close / low.rolling(60, min_periods=20).min() - 1,
        "pos60": (close - low.rolling(60, min_periods=20).min())
        / (high.rolling(60, min_periods=20).max()
           - low.rolling(60, min_periods=20).min()),
        "pos120": (close - low.rolling(120, min_periods=30).min())
        / (high.rolling(120, min_periods=30).max()
           - low.rolling(120, min_periods=30).min()),
        "range20": high.rolling(20, min_periods=5).max()
        / low.rolling(20, min_periods=5).min() - 1,
        "up_days20": (ret1 > 0).rolling(20, min_periods=5).sum(),
        "limit20": lu.rolling(20, min_periods=5).sum(),
        "limit60": lu.rolling(60, min_periods=10).sum(),
        "amp20": amp.rolling(20, min_periods=5).mean(),
        "amp5": amp.rolling(5, min_periods=2).mean(),
        "amp_ratio": amp / amp.rolling(5, min_periods=2).mean(),
        "big_up20": (ret1 >= 0.095).rolling(20, min_periods=5).sum(),
        "down_vol20": (-ret1.clip(upper=0)).rolling(20, min_periods=5).sum(),
        "ret_skew20": ret1.rolling(20, min_periods=5).skew(),
        "ma5_ma20_spread": df["ma5"] / df["ma20"] - 1,
        "new_high20_dist": close / high.rolling(20, min_periods=5).max() - 1,
        "ma_spread": (df["ma5"] - df["ma20"]) / df["ma20"],
        "higher_low20": (low.rolling(20, min_periods=5).min()
                         > low.rolling(40, min_periods=10).min()
                         ).astype(float),
        "close_pos": (close - low) / (high - low).replace(0, np.nan),
        "upper_shadow": (high - np.maximum(close, open_))
        / preclose.replace(0, np.nan),
        "lower_shadow": (np.minimum(close, open_) - low)
        / preclose.replace(0, np.nan),
        "gap": open_ / preclose - 1,
        "log_circ_mv": np.log(pd.to_numeric(df["cap_yi"],
                             errors="coerce").clip(lower=1.0)) + self.circ_offset,
        "log_close": np.log(close.clip(lower=0.01)),
        "is_st": pd.Series(0.0, index=df.index),
        "is_star": pd.Series(0.0, index=df.index),
    }
    if amt is not None and amt.notna().any():
        vwap = amt / vol.replace(0, np.nan)
        o["vwap_dev"] = close / vwap - 1
        o["amount_ratio5"] = amt / amt.rolling(5, min_periods=2).mean()
        o["log_amount20"] = np.log(amt.rolling(20, min_periods=5).mean().clip(lower=1.0))
    else:
        o["vwap_dev"] = pd.Series(np.nan, index=df.index)
        o["amount_ratio5"] = pd.Series(np.nan, index=df.index)
        o["log_amount20"] = pd.Series(np.nan, index=df.index)

    # V2 事件强度: streak = 连续涨停段长 (非涨停日为 0)
    is_lu = (lu > 0).astype(float)
    streak = is_lu * (is_lu.groupby((is_lu == 0).cumsum()).cumcount() + 1)
    o["streak"] = streak
    o["one_price20"] = _one_price20(df)
    o["lu_cnt20"] = is_lu.rolling(20, min_periods=5).sum()
    o["lu_cnt60"] = is_lu.rolling(60, min_periods=10).sum()
    o["first_board20"] = (is_lu * (streak == 1)).rolling(20, min_periods=5).sum()
    o["high_streak20"] = streak.rolling(20, min_periods=5).max()
    tmean = turn.rolling(20, min_periods=5).mean()
    tstd = turn.rolling(20, min_periods=5).std()
    o["turn_z20"] = (turn - tmean) / tstd.replace(0, np.nan)

    # V3 首板回调 / Alpha158 衍生
    idx = np.arange(len(df), dtype=float)
    lu_idx = pd.Series(np.where(is_lu > 0, idx, np.nan)).ffill()
    o["days_since_lu"] = (idx - lu_idx).clip(upper=60)
    lu_close = close.where(is_lu > 0).ffill()
    o["lu_ret_since"] = close / lu_close - 1
    lu_turn = turn.where(is_lu > 0).ffill()
    o["lu_turn_ratio"] = lu_turn / tmean.replace(0, np.nan)
    if amt is not None and amt.notna().any():
        lu_amt = amt.where(is_lu > 0).ffill()
        o["lu_amt_ratio"] = lu_amt / amt.rolling(20, min_periods=5).mean().replace(0, np.nan)
    else:
        o["lu_amt_ratio"] = pd.Series(np.nan, index=df.index)
    hmax20 = high.rolling(20, min_periods=5).max()
    lmin20 = low.rolling(20, min_periods=5).min()
    o["days_since_high20"] = (close >= hmax20 * 0.999).astype(float)
    o["rsvr20"] = (close - lmin20) / (hmax20 - lmin20).replace(0, np.nan)
    up_gain = ret1.clip(lower=0).rolling(20, min_periods=5).sum()
    dn_loss = (-ret1.clip(upper=0)).rolling(20, min_periods=5).sum()
    o["sumd20"] = (up_gain - dn_loss) / (up_gain + dn_loss).replace(0, np.nan)
    o["vstd20"] = vol.rolling(20, min_periods=5).std() \
        / vol.rolling(20, min_periods=5).mean().replace(0, np.nan)

    # V4 量能极端事件
    if amt is not None and amt.notna().any():
        vma5 = vol.rolling(5, min_periods=2).mean()
        vma20 = vol.rolling(20, min_periods=5).mean()
        ama20 = amt.rolling(20, min_periods=5).mean()
        o["vol_spike5"] = np.maximum(0.0, vol / vma5.replace(0, np.nan) - 1)
        o["vol_spike20"] = np.maximum(0.0, vol / vma20.replace(0, np.nan) - 1)
        o["amt_spike20"] = np.maximum(0.0, amt / ama20.replace(0, np.nan) - 1)
        o["vol_spike_x_ret"] = o["vol_spike20"] * np.sign(ret1)
        o["vol_spike_x_pos"] = o["vol_spike20"] * o["pos60"]
        o["limit_up_spike"] = ((is_lu > 0)
                              & (vol / vma20.replace(0, np.nan) > 3)
                              ).astype(float)
    else:
        for k in ("vol_spike5", "vol_spike20", "amt_spike20",
                  "vol_spike_x_ret", "vol_spike_x_pos", "limit_up_spike"):
            o[k] = pd.Series(np.nan, index=df.index)

    # vp_state: 量比放大且换手抬升 (Scorer 契约口径)
    o["vp_state"] = ((o["vr5"] > 1.2) & (turn > tmean)).astype(float)
    return o, dates

    # ---- 批量: 单只时间序列 + 截面 rank/市场情绪 ----
    def prepare_batch(self, feat: dict, codes):
        """返回 {code: (dts, X)}; X 列序 = self.features。
        截面与市场情绪在 codes 全集内按 date 计算 (市场情绪近似全市场口径)。"""
        ser = {}
        for c in codes:
            m = self._series(feat.get(c))
            if m is not None:
                ser[c] = m
        if not ser:
            return None

        # 截面: 各 code 的 log_circ_mv / turn20 按 date 分组排名
        cap_piv = pd.DataFrame({c: v[0]["log_circ_mv"] for c, v in ser.items()})
        turn_piv = pd.DataFrame({c: v[0]["turn20"] for c, v in ser.items()})
        mv_rank = cap_piv.rank(pct=True)
        turn_rank = turn_piv.rank(pct=True)

        # 市场情绪: 候选池内每日上涨占比 / 涨停占比, z-score 20 日
        all_dates = pd.DatetimeIndex(sorted({d for v in ser.values() for d in v[1]}))
        up_days = pd.DataFrame({c: (v[0]["ret1"] > 0).astype(float)
                                for c, v in ser.items()})
        lu_days = pd.DataFrame({c: (v[0]["streak"] > 0).astype(float)
                                for c, v in ser.items()})
        up_ratio = up_days.sum(axis=1).reindex(all_dates).ffill()
        star_ratio = lu_days.sum(axis=1).reindex(all_dates).ffill()
        env_up_z20 = ((up_ratio - up_ratio.rolling(20, min_periods=5).mean())
                      / up_ratio.rolling(20, min_periods=5).std())
        env_star_ratio = star_ratio
        env_up_chg3 = star_ratio / star_ratio.shift(3).replace(0, np.nan) - 1

        xsec = {"mv_rank": mv_rank, "turn_rank": turn_rank,
                "env_up_z20": env_up_z20, "env_star_ratio": env_star_ratio,
                "env_up_chg3": env_up_chg3}
        # 旧模型的市场情绪列: 来自 ml_env_daily.csv (T-1 口径), ffill 到各日期
        env_xsec = {}
        for f in LEGACY_ENV_COLS:
            if f in self.features:
                env_xsec[f] = self._env[f].reindex(all_dates).ffill()

        out = {}
        for c, (o, dates) in ser.items():
            dts = dates.to_numpy().astype("datetime64[ns]")
            cols = {}
            for f in self.features:
                if f in o:
                    cols[f] = np.asarray(o[f], dtype="float32")
                elif f in xsec:
                    cols[f] = np.asarray(xsec[f][c].reindex(dates),
                                         dtype="float32")
                elif f in env_xsec:
                    cols[f] = np.asarray(env_xsec[f].reindex(dates),
                                         dtype="float32")
                else:
                    cols[f] = np.full(len(dates), np.nan, dtype="float32")
            X = np.column_stack([cols[f] for f in self.features])
            out[c] = (dts, X)
        return out

    def score(self, feat: dict, date, codes) -> dict:
        """返回 {code: 次日涨停概率}; date 无对应K线的标的跳过"""
        if not codes:
            return {}
        key = (id(feat), tuple(codes))
        batch = self._cache.get(key)
        if batch is None:
            batch = self.prepare_batch(feat, codes)
            if batch is None:
                return {}
            self._cache[key] = batch
        d = np.datetime64(pd.Timestamp(date).to_datetime64(), "ns")
        keep, rows = [], []
        for c in codes:
            m = batch.get(c)
            if m is None:
                continue
            dts, X = m
            i = int(np.searchsorted(dts, d, side="right")) - 1
            if i < 0 or dts[i] != d:
                continue
            rows.append(X[i])
            keep.append(c)
        if not rows:
            return {}
        p = self._booster.predict(np.vstack(rows))
        return {c: float(v) for c, v in zip(keep, p)}


def _open(df):
    if "open" in df.columns:
        return pd.to_numeric(df["open"], errors="coerce").astype("float64")
    return pd.Series(np.nan, index=df.index)


def _one_price20(df):
    """近 20 日一字板天数 (开盘=最高=最低=收盘)"""
    o = _open(df)
    one = ((o == df["high"]) & (o == df["low"]) & (o == df["close"])).astype(float)
    return one.rolling(20, min_periods=5).sum()


_DEFAULT: dict[str, Scorer] = {}


def load(tag: str | None = None) -> Scorer:
    """按 tag 取单例打分器; tag=None 用生产模型 models/ml_first_board.txt"""
    key = tag or "default"
    if key not in _DEFAULT:
        _DEFAULT[key] = Scorer(tag=tag)
    return _DEFAULT[key]
