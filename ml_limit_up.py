# -*- coding: utf-8 -*-
"""涨停概率打分器 (阶段 5 接入)

加载阶段 4 训练的首板口径 LightGBM 模型, 对回测引擎的 feat[code] 做
「T 日收盘 → 次日(T+1) 涨停概率」打分, 供 MarketCapStrategy 的选品排序使用。

特征口径严格对齐 zt_features.compute_features + zt_ml.build:
- ret1 = pct/100                 (引擎 pct 为 %)
- amp  = (high-low)/preclose     (preclose 由 pct 反推)
- mom5/10/20/60 = close 的 w 日涨跌幅
- maX_dev = close/maX - 1
- ret1_lag = pct.shift(1)/100
- vol20/60 = ret1.rolling(w).std(min_periods)
- turn5/20, turn_ratio: turnover_pct (= Tushare turn, %)
- volume_ratio / high60_dist / low60_dist / up_days20 / limit20 / limit60 / amp20
- env_* : 读 models/ml_env_daily.csv (已含 T-1 口径, 按当日 date 直接查表)
- log_circ_mv = log(cap_yi) + circ_log_offset(=log(1e4))   # cap_yi 亿元 → 万元
- log_close = log(close); is_st=0; is_star=0 (引擎股票池已排除 ST 与 30/688)

用法: from ml_limit_up import load; sc = load(); sc.score(feat, date, codes)
"""
from __future__ import annotations

import json
import os

import numpy as np
import pandas as pd

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
MODEL_DIR = os.path.join(BASE_DIR, "models")

ENV_COLS = ("env_up", "env_max_streak", "env_up_ma5", "env_up_ratio")


class Scorer:
    """首板模型打分器: 懒加载模型 + 按 code 缓存特征矩阵"""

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

        self._cache: dict[str, tuple | None] = {}

    # ---- 单标的特征矩阵 (截至每日收盘, 全部为后向窗口, 无前视) ----
    def prepare(self, df: pd.DataFrame) -> tuple | None:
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
        amp = (df["high"] - df["low"]).astype("float64") / preclose

        o = {
            "ret1": ret1,
            "amp": amp,
            "mom5": close.pct_change(5),
            "mom10": close.pct_change(10),
            "mom20": close.pct_change(20),
            "mom60": close.pct_change(60),
            "ma5_dev": close / df["ma5"] - 1,
            "ma10_dev": close / df["ma10"] - 1,
            "ma20_dev": close / df["ma20"] - 1,
            "ma60_dev": close / df["ma60"] - 1,
            "ret1_lag": ret1.shift(1),
            "vol20": ret1.rolling(20, min_periods=10).std(),
            "vol60": ret1.rolling(60, min_periods=20).std(),
        }
        turn = pd.to_numeric(df["turnover_pct"], errors="coerce").astype("float64")
        o["turn5"] = turn.rolling(5, min_periods=2).mean()
        o["turn20"] = turn.rolling(20, min_periods=5).mean()
        o["turn_ratio"] = turn / o["turn20"].replace(0, np.nan)
        vol = pd.to_numeric(df["volume"], errors="coerce").astype("float64")
        vma20 = vol.rolling(20, min_periods=5).mean()
        o["volume_ratio"] = vol / vma20.replace(0, np.nan)
        high60 = pd.to_numeric(df["high"], errors="coerce").rolling(
            60, min_periods=20).max()
        o["high60_dist"] = close / high60 - 1
        low60 = pd.to_numeric(df["low"], errors="coerce").rolling(
            60, min_periods=20).min()
        o["low60_dist"] = close / low60 - 1
        o["up_days20"] = (ret1 > 0).rolling(20, min_periods=5).sum()
        lu = pd.to_numeric(df["limit_up"], errors="coerce").fillna(0).astype("float64")
        o["limit20"] = lu.rolling(20, min_periods=5).sum()
        o["limit60"] = lu.rolling(60, min_periods=10).sum()
        o["amp20"] = amp.rolling(20, min_periods=5).mean()
        cap = pd.to_numeric(df["cap_yi"], errors="coerce").astype("float64")
        o["log_circ_mv"] = np.log(cap.clip(lower=1.0)) + self.circ_offset
        o["log_close"] = np.log(close.clip(lower=0.01))
        o["is_st"] = pd.Series(0.0, index=df.index)
        o["is_star"] = pd.Series(0.0, index=df.index)

        env = self._env.reindex(dates, method="ffill")
        for c in ENV_COLS:
            o[c] = env[c].to_numpy() if c in env.columns else np.nan

        X = np.column_stack([np.asarray(o[f], dtype="float32") for f in self.features])
        dts = dates.to_numpy().astype("datetime64[ns]")
        return dts, X

    def _get(self, feat: dict, code: str):
        if code in self._cache:
            return self._cache[code]
        m = self.prepare(feat.get(code)) if feat else None
        self._cache[code] = m
        return m

    def score(self, feat: dict, date, codes) -> dict:
        """返回 {code: 次日涨停概率}; date 无对应K线的标的跳过"""
        if not codes:
            return {}
        d = np.datetime64(pd.Timestamp(date).to_datetime64(), "ns")
        keep, rows = [], []
        for c in codes:
            m = self._get(feat, c)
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


_DEFAULT: dict[str, Scorer] = {}


def load(tag: str | None = None) -> Scorer:
    """按 tag 取单例打分器; tag=None 用生产模型 models/ml_first_board.txt"""
    key = tag or "default"
    if key not in _DEFAULT:
        _DEFAULT[key] = Scorer(tag=tag)
    return _DEFAULT[key]
