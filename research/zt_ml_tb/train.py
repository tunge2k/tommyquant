# -*- coding: utf-8 -*-
"""涨停前择时 ML · 训练与评估 (从 zt_ml_tb.py 拆分, 行为不变)

train(): walk-forward 训练 + 样本外打分 → OOS parquet/json;
holdout(): 75/25 终判; feat(): 单因子诊断 (Rank IC / 十分位分层)。
"""
from __future__ import annotations

import json
import os
import time

import numpy as np
import pandas as pd

from .config import (OOS_PARQ, RESULT, ROLL_RESULT, CV_RESULT, EQUITY,
                     TRADES, MODEL, META, FEATURES, TAG, _SFX, TRAIN_RATIO,
                     FIRST_TEST_YEAR, START_DATE, PHASE, VAL_RATIO, COST,
                     COST_SENS, WINDOW, DATA_PARQ, DN_PCT, LABEL_MODE, MIN_AMOUNT,
                     MONO, MONO_DOWN, OUT_DIR, RANK_BUFFER, TARGET_POS, TOP_N, UP_PCT,
                     MIN_HOLD)
from . import config
from .build import (_status, _lgb_train_valid, _purge_days, _train_cutoff,
                    _label_weights, load_out)
from ..env_probe import lgb_threads

# issue #22 T1: 线程数由 env_probe 自适应（ZT_ML_THREADS/ZT_ML_AUTO_ENV 可覆盖）,
# 模块级取一次, 替代原硬编码 num_threads=8
_THREADS = lgb_threads()

FEAT_CHECK = ["vr5", "turn", "turn_accel", "vp_state", "low_pos",
              "volume_ratio", "turn_ratio", "pos120", "pos60",
              "first_surge", "amount_ratio5"]

# walk-forward 年度段样本门槛（模块级常量便于测试注入; 值与改前一致）
MIN_TEST_ROWS = 5000
MIN_TRAIN_ROWS = 200000
MIN_TARGET_ROWS = 200000          # issue #18: 截面目标模式训练集有效行门槛
# issue #37 P1: Optuna 搜索空间内的 6 个可调键（其余 LGB 参数一律钉死）
_LGB_TUNABLE = ("num_leaves", "min_data_in_leaf", "feature_fraction",
                "bagging_fraction", "lambda_l2", "learning_rate")


def _make_variant_target(df, variant):
    """issue #19 阶段三: 标签变体训练目标（只改 target, 不动 sim 口径）。
      t1_limit_up    = T+2（首个可卖日）是否涨停, 二分类 0/1（需数据集 t1_limit_up 列）
      ret5_net_close = 到期涨幅 CL/entry-1 >= LABEL_NET_RET, 二分类 0/1
                       （需数据集 cl_ret 列; issue #19 原文口径不另减成本,
                       COST 敏感性交给 LABEL_NET_RET 阈值调）
      ret5_max_real  = ver=4 新口径 max_ret（T+2~T+W+1 最高价, 已剔买入日冲高, 连续）
      pos_bucket_rank= T 日 pos60 分位桶（LABEL_POS_BUCKETS 桶）内 label_ret
                       rank(pct)-0.5; 桶内样本 < 10 → NaN（训练侧剔除）
    缺列 = 数据集未按对应变体构建 → RuntimeError, 不猜值。
    """
    if variant == "t1_limit_up":
        if "t1_limit_up" not in df.columns:
            raise RuntimeError(
                "LABEL_VARIANT=t1_limit_up 需要数据集含 t1_limit_up 列 "
                "(重建: ZT_ML_LABEL_VARIANT=t1_limit_up)")
        t = df["t1_limit_up"].astype("float64")
    elif variant == "ret5_net_close":
        if "cl_ret" not in df.columns:
            raise RuntimeError(
                "LABEL_VARIANT=ret5_net_close 需要数据集含 cl_ret 列 "
                "(重建: ZT_ML_LABEL_VARIANT=ret5_net_close)")
        t = (df["cl_ret"].astype("float64")
             >= config.LABEL_NET_RET).astype("float64")
    elif variant == "ret5_max_real":
        t = df["max_ret"].astype("float64")
    elif variant == "pos_bucket_rank":
        nb = max(2, int(config.LABEL_POS_BUCKETS))
        bucket = df.groupby("date")["pos60"].transform(
            lambda s: pd.qcut(s, nb, labels=False, duplicates="drop"))
        grp = df.assign(_bkt=bucket).groupby(["date", "_bkt"], dropna=True)["label_ret"]
        n_b = grp.transform("size")
        t = (grp.rank(pct=True) - 0.5).where(n_b >= 10)
    else:                              # 非法值已在 config 校验兜底, 理论不可达
        raise ValueError(f"未知 LABEL_VARIANT: {variant}")
    n_nan = int(t.isna().sum())
    print(f"label_variant={variant}: 目标 NaN {n_nan} 行 "
          f"({n_nan / max(len(df), 1):.2%})", flush=True)
    return t, {"label_variant": variant, "rows_nan_target": n_nan}


def _make_target(df):
    """issue #18 3.1: 训练目标变体（只改训练 target; label_ret/ret_tb/exit_price
    与 sim 口径一律不动）。默认 demean 与改前逐字段一致。
      demean        = label_ret − 当日截面均值（原基线, 全部交易日参与）
      cs_rank       = 当日截面 rank(pct) − 0.5; 当日样本 < TARGET_CS_MIN(30) 不算 → NaN
      cs_sign       = 当日截面 rank 前 30% → +1 / 后 30% → −1 / 中间 → 0; 样本不足 → NaN
      industry_rank = fun_industry 组内 rank(pct) − 0.5; 组内样本 < 30 回退当日
                      cs_rank; 行业字段缺失不猜值 → NaN（走数据需求）
    返回 (target Series, 说明 dict)。
    issue #19 阶段三: LABEL_VARIANT != none 时优先走标签变体目标（并列于
    #18 截面目标, 见 _make_variant_target）。
    """
    mode = config.TARGET_MODE
    # issue #29: compound 复合二分类目标（LightGBM binary, 概率→TopK 排序映射）
    if config.LABEL_MODE == "compound":
        if "y_comp" not in df.columns:
            raise RuntimeError(
                "LABEL_MODE=compound 需要数据集含 y_comp 列 "
                "(以同 LABEL_MODE 重建数据集)")
        t = df["y_comp"].astype("float64")
        n_nan = int(t.isna().sum())
        print(f"target=ret5_dd6_compound(binary): NaN {n_nan} 行 "
              f"({n_nan / max(len(df), 1):.2%}, 未来数据不足, 训练时剔除)", flush=True)
        return t, {"target_mode": "binary", "label": config.LABEL_NAME,
                   "rows_nan_target": n_nan,
                   "compound_ret": config.COMPOUND_RET,
                   "compound_dd": config.COMPOUND_DD}
    if config.LABEL_VARIANT != "none":
        return _make_variant_target(df, config.LABEL_VARIANT)
    if mode == "demean":
        t = df["label_ret"] - df.groupby("date")["label_ret"].transform("mean")
        return t, {"target_mode": mode, "rows_nan_target": 0}
    g = df.groupby("date")["label_ret"]
    n_day = g.transform("size")
    day_ok = n_day >= config.TARGET_CS_MIN
    pct = g.rank(pct=True)
    cs_rank = pct - 0.5
    if mode == "cs_rank":
        t = cs_rank.where(day_ok)
    elif mode == "cs_sign":
        t = pd.Series(np.nan, index=df.index, dtype="float64")
        hi, lo = pct >= 0.7, pct <= 0.3
        t[day_ok & hi] = 1.0
        t[day_ok & lo] = -1.0
        t[day_ok & ~hi & ~lo] = 0.0
    elif mode == "industry_rank":
        if "fun_industry" not in df.columns:
            raise RuntimeError(
                "TARGET_MODE=industry_rank 需要数据集含 fun_industry 列"
                "（重建数据集: FEATSET=v7_dyn 或设置 ZT_ML_NEUTRAL=industry 触发财报合并）")
        ind = df["fun_industry"]
        grp = df.groupby(["date", "fun_industry"], dropna=True)["label_ret"]
        n_ind = grp.transform("size")
        ind_rank = grp.rank(pct=True) - 0.5
        t = pd.Series(np.nan, index=df.index, dtype="float64")
        ok = ind.notna() & (n_ind >= config.TARGET_CS_MIN)
        t[ok] = ind_rank[ok]
        # 组内样本不足 → 回退当日截面 rank; 行业缺失 → 保持 NaN（不猜值）
        fb = ind.notna() & ~ok & day_ok
        t[fb] = cs_rank[fb]
    else:                                  # 非法值已在 config 校验兜底, 理论不可达
        raise ValueError(f"未知 TARGET_MODE: {mode}")
    n_nan = int(t.isna().sum())
    print(f"target_mode={mode}: 截面目标 NaN {n_nan} 行 "
          f"({n_nan / max(len(df), 1):.2%}, 样本不足日/行业缺失, 训练时剔除)", flush=True)
    return t, {"target_mode": mode, "rows_nan_target": n_nan,
               "cs_min": config.TARGET_CS_MIN}


def _neutralize_col(df, f):
    """单特征 T 日横截面中性化（issue #18 3.4, 只用当日截面, 无全样本拟合）:
      size     = 对 log_cap 的当日 OLS 残差（斜率/截距仅取当日截面统计量）
      industry = 减去当日 fun_industry 组内均值
      both     = 先 size 残差化, 再行业组内去均值
    log_cap 缺失或行业缺失的行 → NaN（LightGBM 原生处理缺失）。
    """
    mode = config.NEUTRAL
    y = df[f]
    if mode in ("size", "both"):
        gd = df.groupby("date")
        mx = gd["log_cap"].transform("mean")
        my = gd[f].transform("mean")
        dx = df["log_cap"] - mx
        dy = y - my
        varx = dx.pow(2).groupby(df["date"]).transform("mean")
        cov = (dx * dy).groupby(df["date"]).transform("mean")
        slope = cov / varx.replace(0, np.nan)
        y = y - my - slope * dx          # 残差 = y − 截距 − slope·log_cap
    if mode in ("industry", "both"):
        if "fun_industry" not in df.columns:
            raise RuntimeError(
                "NEUTRAL=industry/both 需要数据集含 fun_industry 列（重建数据集）")
        # both 路径下 y 已是 size 残差（Series name 可能为 None），直接对 y 分组去均值
        gm = y.groupby([df["date"], df["fun_industry"]]).transform("mean")
        y = y - gm
    return y


def _neutral_ic_compare(df0, df1):
    """中性化前后对照: 抽样交易日上逐因子的日度 Rank IC(对 target)均值/IR。
    df0/df1 = 中性化前/后的同尺寸帧（同一批抽样日, target 不中性化）。"""
    days = np.sort(df0["date"].unique())
    if len(days) > 400:
        days = days[np.linspace(0, len(days) - 1, 400).astype(int)]
    keep = ["date", "target"]
    sub0 = df0[np.isin(df0["date"].to_numpy(), days)][keep + FEATURES].copy()
    sub1 = df1[np.isin(df1["date"].to_numpy(), days)][keep + FEATURES].copy()
    out = {}
    for f in FEATURES:
        ics0, ics1 = [], []
        r0 = sub0.groupby("date")[f].rank()
        r1 = sub1.groupby("date")[f].rank()
        rt = sub0.groupby("date")["target"].rank()
        c0 = r0.groupby(sub0["date"]).corr(rt)
        c1 = r1.groupby(sub1["date"]).corr(rt)
        out[f] = dict(ic_before=round(float(c0.mean()), 4),
                      ic_after=round(float(c1.mean()), 4))
    return out

def _lgb_overrides() -> dict:
    """issue #37 P1: 模型超参外部覆盖（Optuna 实验臂注入）。

    ZT_ML_LGB_PARAMS = JSON, 只接受 6 个可调键（搜索空间见 optuna_tune.SPACE）;
    未设置/非法 JSON/未知键 → 不覆盖, 与改前行为完全一致。默认关闭时该函数
    恒返回 {}, ``_lgb_params()`` 的现值一字不改。
    """
    raw = os.environ.get("ZT_ML_LGB_PARAMS", "").strip()
    if not raw:
        return {}
    try:
        obj = json.loads(raw)
    except ValueError:
        print(f"[lgb] ZT_ML_LGB_PARAMS 非法 JSON, 忽略覆盖: {raw[:120]}", flush=True)
        return {}
    if not isinstance(obj, dict):
        return {}
    return {k: obj[k] for k in _LGB_TUNABLE if k in obj}


def _lgb_params():
    # seed 固定: feature_fraction/bagging 的行列采样默认 seed=0=按时间随机,
    # 不钉 seed 则同数据同线程两次训练结果也不可复现（issue #22 T3 前置修复）。
    # force_row_wise: LightGBM 默认按首轮实测耗时自动选 col/row-wise 直方图,
    # 两轮系统负载不同会选不同方案 → 浮点求和顺序不同 → score 出现 ~1e-7 微差
    # （T3 首轮 t3a 实测 281166 行差 max 1.6e-7）; 显式钉死构造方案保证 bit 级复现。
    # deterministic: 部分直方图/梯度循环默认 schedule(dynamic), 线程抢块顺序随
    # 系统负载变 → 归约顺序随负载漂移; 该参数强制静态划分（T3 实测: 钉 seed +
    # force_row_wise 后, 串行轮与并行轮的 t3a score 仍差同一批 281166 行,
    # 且两轮各自内部 bit 全等 → 负载相关动态调度所致）。
    p = dict(objective="regression", metric="rmse", learning_rate=0.03,
             num_leaves=63, min_data_in_leaf=800, feature_fraction=0.8,
             bagging_fraction=0.8, bagging_freq=1, lambda_l2=10.0,
             max_bin=127, num_threads=_THREADS, seed=42,
             force_row_wise=True, deterministic=True, verbose=-1)
    p.update(_lgb_overrides())      # issue #37 P1: Optuna 臂注入; 默认空=现值不变
    if config.LABEL_MODE == "compound":        # issue #29: 二分类概率目标
        p["objective"] = "binary"
        p["metric"] = "auc"
    if MONO:
        p["monotone_constraints"] = [-1 if f in MONO_DOWN else 0 for f in FEATURES]
        p["monotone_constraints_method"] = "advanced"
    return p


def _year_metrics(te, p):
    """单年样本外诊断: Rank IC / Top-K 收益 / 胜率 AUC / 涨停命中"""
    from sklearn.metrics import roc_auc_score
    te = te.assign(score=p)
    ics, t5, t10, univ = [], [], [], []
    t5_hit, u_hit, t5_lim, u_lim = [], [], [], []
    for _, g_ in te.groupby("date", sort=False):
        if len(g_) < 30:
            continue
        ics.append(g_["score"].rank().corr(g_["ret_tb"].rank()))
        univ.append(g_["ret_tb"].mean())
        u_hit.append(float((g_["ret_tb"] >= UP_PCT - 0.001).mean()))
        u_lim.append(float(g_["fut_limit"].mean()))
        if len(g_) >= 5:
            top = g_.nlargest(5, "score")
            t5.append(top["ret_tb"].mean())
            t5_hit.append(float((top["ret_tb"] >= UP_PCT - 0.001).mean()))
            t5_lim.append(float(top["fut_limit"].mean()))
        if len(g_) >= 10:
            t10.append(g_.nlargest(10, "score")["ret_tb"].mean())
    auc = float(roc_auc_score((te["ret_tb"] > 0).astype("int8"), te["score"])) \
        if te["ret_tb"].gt(0).nunique() > 1 else float("nan")
    # issue #29: compound 臂的 AUC 对 y_comp（与训练目标同源, 验收「或 AUC」口径）
    auc_lbl = float("nan")
    if config.LABEL_MODE == "compound" and "y_comp" in te.columns:
        yb = te["y_comp"]
        ok = yb.notna().to_numpy()
        if ok.sum() > 1 and len(np.unique(yb[ok].astype("int8"))) > 1:
            auc_lbl = float(roc_auc_score(yb[ok].astype("int8"),
                                          te.loc[ok, "score"]))
    return dict(rows=int(len(te)), days=len(ics),
                ic=round(float(np.nanmean(ics)) if ics else float("nan"), 4),
                auc_win=round(auc, 4),
                auc_label=(round(auc_lbl, 4) if config.LABEL_MODE == "compound"
                           else None),
                top5=round(float(np.nanmean(t5)) if t5 else float("nan"), 5),
                top10=round(float(np.nanmean(t10)) if t10 else float("nan"), 5),
                univ=round(float(np.nanmean(univ)) if univ else float("nan"), 5),
                top5_hit=round(float(np.nanmean(t5_hit)) if t5_hit else float("nan"), 4),
                univ_hit=round(float(np.nanmean(u_hit)) if u_hit else float("nan"), 4),
                top5_limit=round(float(np.nanmean(t5_lim)) if t5_lim else float("nan"), 4),
                univ_limit=round(float(np.nanmean(u_lim)) if u_lim else float("nan"), 4))


def _rank_avg(x):
    """平均秩(并列值取平均), 手写 Spearman 避免引入 scipy 依赖"""
    x = np.asarray(x, dtype="float64")
    r = x.argsort().argsort().astype("float64") + 1.0
    for v in np.unique(x):
        m = x == v
        if m.sum() > 1:
            r[m] = r[m].mean()
    return r


def _alpha_metrics(te, p):
    """选股层面的 alpha 诊断(与成本、组合执行无关):
      - ic_mean/ic_std/ic_ir: 逐日 Rank IC 的均值/标准差/信息比率
      - ic_pos_ratio: IC > 0 的交易日占比
      - decile_monotonic: 当日 score 分 5 档(Q1 最低~Q5 最高)后, 各档平均 ret_tb
        与档位 1..5 的 Spearman 秩相关(越接近 1 分层越单调)
      - top5_excess: mean(top5 - univ), 选股层面超额
      - ls_spread: 多空价差 mean(top5 - bottom5)
    全部返回 float, 缺失时返回 None(不返回 NaN 字面量, 便于 JSON 与自动循环判定)"""
    te = te.assign(score=p)
    ics, q_means, t5, b5, univ = [], [], [], [], []
    for _, g_ in te.groupby("date", sort=False):
        if len(g_) < 30:
            continue
        ics.append(g_["score"].rank().corr(g_["ret_tb"].rank()))
        univ.append(float(g_["ret_tb"].mean()))
        try:
            q = pd.qcut(g_["score"], 5, labels=False, duplicates="drop")
        except ValueError:
            q = None
        if q is not None and q.nunique() == 5:
            q_means.append([float(g_.loc[q == qi, "ret_tb"].mean()) for qi in range(5)])
        if len(g_) >= 5:
            t5.append(float(g_.nlargest(5, "score")["ret_tb"].mean()))
            b5.append(float(g_.nsmallest(5, "score")["ret_tb"].mean()))
    if not ics:
        return dict(ic_mean=None, ic_std=None, ic_ir=None, ic_pos_ratio=None,
                    decile_monotonic=None, top5_excess=None, ls_spread=None,
                    days=0)
    ics = np.asarray(ics, dtype="float64")
    ic_mean, ic_std = float(np.nanmean(ics)), float(np.nanstd(ics))
    mono = None
    if q_means:
        qm = np.nanmean(np.asarray(q_means, dtype="float64"), axis=0)
        if np.isfinite(qm).all() and float(np.std(qm)) > 0:
            mono = float(np.corrcoef(_rank_avg(qm), np.arange(5.0))[0, 1])
    t5m = float(np.nanmean(t5)) if t5 else None
    b5m = float(np.nanmean(b5)) if b5 else None
    unm = float(np.nanmean(univ))

    def _r(v, n=5):
        return round(float(v), n) if v is not None and np.isfinite(v) else None

    return dict(ic_mean=_r(ic_mean, 4),
                ic_std=_r(ic_std, 4),
                ic_ir=_r(ic_mean / ic_std, 4) if ic_std > 0 else None,
                ic_pos_ratio=_r(float((ics > 0).mean()), 4),
                decile_monotonic=_r(mono, 4),
                top5_excess=_r(t5m - unm, 5) if t5m is not None else None,
                ls_spread=_r(t5m - b5m, 5) if (t5m is not None and b5m is not None) else None,
                days=len(ics))


def _event_study(df):
    """涨停前因子画像: 单特征区分「未来5日有涨停」的 AUC 与标准化均值差"""
    from sklearn.metrics import roc_auc_score
    rng = np.random.default_rng(42)
    n = min(len(df), 400000)
    idx = rng.choice(len(df), size=n, replace=False)
    s = df.iloc[idx]
    y = s["fut_limit"].to_numpy()
    rows = []
    for col in FEATURES:
        x = s[col].to_numpy(dtype="float64")
        m = np.isfinite(x)
        if m.sum() < 1000 or len(np.unique(y[m])) < 2:
            continue
        auc = float(roc_auc_score(y[m], x[m]))
        xm, xs = x[m & (y == 0)], x[m & (y == 1)]
        sd = float(np.sqrt((xm.var() + xs.var()) / 2)) or 1.0
        smd = (xs.mean() - xm.mean()) / sd
        rows.append(dict(name=col, auc=round(auc, 4), smd=round(float(smd), 3)))
    rows.sort(key=lambda r: -abs(r["auc"] - 0.5))
    return rows[:15]


def _wf_test_years(df) -> tuple[list, dict]:
    """issue #14 改动二: walk-forward 年度 OOS 段排除不完整年度。

    数据内最大年份视为「进行中」——数据管道每日增量, 半年度/未满年样本的
    IC 噪声大, 会污染「各年 IC 方向一致」门槛判定（zt_ml_auto._wf_ic_gate）。
    不按交易日数阈值判定: 阈值法在 12 月中下旬会误放行接近满年的进行中年份,
    「排除最大年份」确定性最强。max_year == FIRST_TEST_YEAR（数据过短, 无
    历史 OOS 年可排）时不排除, 避免年度段清空。

    返回 (参与 walk-forward 的年份列表, 排除明细 {年份: 原因/数据末端/行数})
    """
    max_year = int(df["year"].max())
    if max_year > FIRST_TEST_YEAR:
        excluded = {str(max_year): dict(
            reason="不完整年度(issue #14)", last_date=str(df["date"].max()),
            bars=int((df["year"] == max_year).sum()))}
        return list(range(FIRST_TEST_YEAR, max_year)), excluded
    return list(range(FIRST_TEST_YEAR, max_year + 1)), {}


def train():
    df = load_out()
    df["year"] = df["date"].str[:4].astype(int)
    # 排序目标（issue #18 3.1）: 默认 demean = 当日截面超额收益（与改前一致）;
    # TARGET_MODE 变体见 _make_target, 只影响训练 target。
    df["target"], target_info = _make_target(df)
    print(f"数据集 {len(df)} 行, {df['date'].min()} ~ {df['date'].max()}", flush=True)

    # issue #18 3.4: 特征 T 日横截面中性化（默认 none 不做任何事）
    neutral_ic = None
    if config.NEUTRAL != "none":
        print(f"特征中性化: {config.NEUTRAL}（T 日截面, 无全样本拟合）", flush=True)
        days = np.sort(df["date"].unique())
        if len(days) > 400:
            days = days[np.linspace(0, len(days) - 1, 400).astype(int)]
        _cols = ["date", "target"] + FEATURES
        sub0 = df[np.isin(df["date"].to_numpy(), days)][_cols].copy()
        for f in FEATURES:
            df[f] = _neutralize_col(df, f)
        sub1 = df[np.isin(df["date"].to_numpy(), days)][_cols].copy()
        neutral_ic = _neutral_ic_compare(sub0, sub1)
        print(f"  中性化前后逐因子 IC 对照: {len(neutral_ic)} 因子", flush=True)

    event = _event_study(df)
    print("\n=== 涨停前因子画像（OOS 无关, 全样本抽样; 按 |AUC-0.5| 排序）===")
    for r in event:
        print(f"  {r['name']:<18} AUC {r['auc']:.3f}  SMD {r['smd']:+.2f}")

    params = _lgb_params()
    dates = np.sort(df["date"].unique())
    years = {}
    oos_parts = []
    importances = []
    # issue #14 改动二: 排除不完整年度（数据内最大年份）, 半年样本不进年度门槛
    test_years, excluded_years = _wf_test_years(df)
    if excluded_years:
        print(f"排除不完整年度: {json.dumps(excluded_years, ensure_ascii=False)}",
              flush=True)
    years_total = len(test_years)
    _status(running=True, stage="wf", progress=5,
            message=f"walk-forward 主评估: {years_total} 个年度 OOS 段")
    for ty in test_years:
        cutoff, gap = _train_cutoff(dates, ty)
        tr = df[df["date"] <= cutoff]
        te = df[df["year"] == ty]
        if len(te) < MIN_TEST_ROWS or len(tr) < MIN_TRAIN_ROWS:
            print(f"{ty}: 样本不足 (train {len(tr)}, test {len(te)}), 跳过", flush=True)
            continue
        # issue #18 3.1: 截面目标模式(cs_rank/cs_sign/industry_rank)在行业覆盖
        # 不足的年份训练集目标大面积 NaN（industry 数据 2014 年起才密集）——
        # 有效行不足则跳过该年度, 避免 LightGBM 空数据崩溃; 其余年度正常训练。
        if (config.TARGET_MODE != "demean" or config.LABEL_VARIANT != "none"
                or config.LABEL_MODE == "compound") \
                and int(tr["target"].notna().sum()) < MIN_TARGET_ROWS:
            print(f"{ty}: 截面目标有效行不足 "
                  f"({int(tr['target'].notna().sum())}), 跳过", flush=True)
            continue
        # issue #18 3.2: embargo 隔离带报告 —— 排除日期 = (cutoff, 年度 OOS 段开始)
        prior = dates[dates < f"{ty}-01-01"]
        band = prior[prior > cutoff]
        m_embargo = dict(purge_days=int(config.WINDOW) + 1,
                         embargo_days=int(config.EMBARGO_DAYS),
                         gap_days=int(gap), cutoff=str(cutoff),
                         band_first=str(band[0]) if len(band) else None,
                         band_last=str(band[-1]) if len(band) else None,
                         band_days=int(len(band)))
        t1 = time.time()
        model = _lgb_train_valid(params, tr)
        p = model.predict(te[FEATURES], num_threads=_THREADS)
        m = _year_metrics(te, p)
        m["best_iter"] = int(model.best_iteration)
        m["embargo"] = m_embargo
        years[ty] = m
        oos_parts.append(pd.DataFrame({"date": te["date"].to_numpy(),
                                       "symbol": te["symbol"].to_numpy(),
                                       "score": p.astype("float32")}))
        imp = model.feature_importance("gain")
        importances.append(imp / imp.sum())
        prog = 5 + int(85 * (ty - FIRST_TEST_YEAR + 1) / max(years_total, 1))
        _status(stage="wf", progress=prog,
                message=f"walk-forward {ty}/{FIRST_TEST_YEAR + years_total - 1}: "
                        f"IC {m['ic']:+.3f}")
        print(f"{ty}: cutoff {cutoff} (隔离 {gap} 交易日) | IC {m['ic']:+.3f} "
              f"AUC胜率 {m['auc_win']:.3f} | Top5 {m['top5']:+.2%} "
              f"Top10 {m['top10']:+.2%} 全市场 {m['univ']:+.2%} | "
              f"best_iter {model.best_iteration} [{time.time()-t1:.0f}s]", flush=True)

    oos = pd.concat(oos_parts, ignore_index=True)
    oos.to_parquet(OOS_PARQ, index=False)
    # issue #10: 全跨度 overall alpha 指标（_metrics 需要 ov.ic_ir/days 算 alpha_score）,
    # 只 merge ret_tb 一列, 避免复制全特征面板
    full = oos.merge(df[["date", "symbol", "ret_tb"]],
                     on=["date", "symbol"], how="inner")
    overall = _alpha_metrics(full, full["score"].to_numpy())
    imp = np.mean(importances, axis=0) if importances else np.zeros(len(FEATURES))
    order = np.argsort(imp)[::-1][:15]
    importance = [dict(name=FEATURES[i], gain=round(float(imp[i]), 4)) for i in order]
    print("\n特征重要度 Top15:")
    for x in importance:
        print(f"  {x['name']:<18} {x['gain']:.3f}")

    res = dict(phase="wf", mode="walk_forward",   # issue #10: 主评估标识, _val_done 据此续跑
               cost=COST, cost_source=config.COST_SOURCE, top_n=TOP_N,
               # issue #23 P0-1: 口径徽标所需字段, 随结果落盘供界面同源读取
               label_logic_ver=config.LABEL_LOGIC_VER, fill_mode=config.FILL_MODE,
               saved_at=time.strftime("%Y-%m-%d %H:%M:%S"),
               min_amount=MIN_AMOUNT,
               tag=TAG, window=WINDOW, label=config.LABEL_NAME, up=UP_PCT, dn=DN_PCT,
               first_test_year=FIRST_TEST_YEAR,
               featset=config.FEATSET,
               target_mode=config.TARGET_MODE_OUT, label_weight=bool(config.LABEL_WEIGHT),
               label_variant=config.LABEL_VARIANT,
               neutral=config.NEUTRAL, fin_risk=bool(config.FIN_RISK),
               lgb_overrides=_lgb_overrides(),   # issue #37: 超参搜索臂溯源
               embargo=dict(purge_days=int(config.WINDOW) + 1,
                            embargo_days=int(config.EMBARGO_DAYS)),
               target_info=target_info, neutral_ic=neutral_ic,
               data_path=DATA_PARQ, oos_path=OOS_PARQ,
               excluded_years=excluded_years,   # issue #14 改动二: 分年报告标注排除
               dataset=dict(rows=int(len(df)),
                            start=str(df["date"].min()), end=str(df["date"].max()),
                            pos_rate=round(float((df["ret_tb"] > 0).mean()), 4),
                            hit_up=round(float((df["ret_tb"] >= UP_PCT - 0.001).mean()), 4),
                            hit_dn=round(float((df["ret_tb"] <= -DN_PCT + 0.001).mean()), 4),
                            max_ret_mean=round(float(df["max_ret"].mean()), 4),
                            fut_limit=round(float(df["fut_limit"].mean()), 4)),
               overall=overall, event_study=event, importance=importance,
               years={str(k): v for k, v in years.items()})
    with open(RESULT, "w", encoding="utf-8") as f:
        json.dump(res, f, ensure_ascii=False, indent=1)
    _status(running=False, stage="wf_done", progress=100,
            message=f"walk-forward 完成: {len(years)} 个年度 OOS 段")
    print(f"\nOOS 打分 {len(oos)} 行 → {OOS_PARQ}", flush=True)


def holdout():
    """按用户口径: 前 75% 时间训练, 后 25% 回测; 边界留 _purge_days()(≥WINDOW) 个交易日 purge

    ZT_ML_PHASE=val 时只用训练段内部：前 (75%-VAL_RATIO) 训练、val 段验证，
    完全不碰最后 25% 留出段（供自动循环调参）；默认 holdout 才是终判。
    """
    import lightgbm as lgb
    _status(running=True, stage="holdout", progress=5, message="加载数据集")
    df = load_out()
    # 目标在切段前于全量 df 上计算（逐日截面, 与在 tr 上计算等值）; 样本不足日
    # 的 NaN 目标行仅在训练侧剔除, 不影响回测评估
    df["target"], target_info = _make_target(df)
    # issue #18 3.4: 特征 T 日横截面中性化（默认 none 不做任何事, 行为不变）;
    # holdout 只终判一次的机制不变, 中性化只作用于开关开启时的对照实验
    neutral_ic = None
    if config.NEUTRAL != "none":
        print(f"特征中性化: {config.NEUTRAL}（T 日截面, 无全样本拟合）", flush=True)
        days = np.sort(df["date"].unique())
        if len(days) > 400:
            days = days[np.linspace(0, len(days) - 1, 400).astype(int)]
        _cols = ["date", "target"] + FEATURES
        _m = np.isin(df["date"].to_numpy(), days)
        sub0 = df[_m][_cols].copy()
        for f in FEATURES:
            df[f] = _neutralize_col(df, f)
        sub1 = df[_m][_cols].copy()
        neutral_ic = _neutral_ic_compare(sub0, sub1)
    dates = np.sort(df["date"].unique())
    i_out = int(len(dates) * TRAIN_RATIO)
    purge_n = _purge_days()          # purge 交易日数(≥WINDOW), 防标签重叠泄漏
    if PHASE == "val":
        i_te0 = int(len(dates) * max(TRAIN_RATIO - VAL_RATIO, 0.1))
        cut, purge = dates[i_te0], dates[max(0, i_te0 - purge_n)]
        te = df[(df["date"] >= cut) & (df["date"] < dates[i_out])].copy()
    else:
        cut, purge = dates[i_out], dates[max(0, i_out - purge_n)]
        te = df[df["date"] >= cut].copy()
    tr = df[df["date"] <= purge].copy()
    print(f"[{PHASE}] 训练 {len(tr)} 行 (≤{purge}), 回测 {len(te)} 行 (≥{cut}), "
          f"purge {purge_n} 日 (purge_end {purge})", flush=True)
    _status(stage="holdout", progress=15,
            message=f"[{PHASE}] 训练 {len(tr)} 行 / 回测 {len(te)} 行",
            split=dict(train_end=purge, test_start=cut, phase=PHASE,
                       purge_days=int(purge_n), purge_end_date=str(purge),
                       train_rows=int(len(tr)), test_rows=int(len(te))))

    vd = np.sort(tr["date"].unique())
    vcut = vd[int(len(vd) * 0.92)]
    fit, val = tr[tr["date"] < vcut], tr[tr["date"] >= vcut]
    # 目标变体在样本不足日产生 NaN 目标 → 训练侧剔除（回测评估不受影响）
    if (config.TARGET_MODE != "demean" or config.LABEL_VARIANT != "none"
            or config.LABEL_MODE == "compound"):
        fit = fit[fit["target"].notna()]
        val = val[val["target"].notna()]
    params = _lgb_params()
    t1 = time.time()
    _status(stage="holdout_train", progress=25, message="LightGBM 训练中")
    w = _label_weights(tr)           # issue #18 3.2: 标签重叠加权（默认关闭）
    dtr = lgb.Dataset(fit[FEATURES], label=fit["target"],
                      weight=None if w is None else w.loc[fit.index].to_numpy())
    dva = lgb.Dataset(val[FEATURES], label=val["target"], reference=dtr)
    model = lgb.train(params, dtr, num_boost_round=800, valid_sets=[dva],
                      callbacks=[lgb.early_stopping(80, verbose=False),
                                 lgb.log_evaluation(0)])
    p = model.predict(te[FEATURES], num_threads=_THREADS)
    print(f"训练完成 {time.time()-t1:.0f}s, best_iter={model.best_iteration}", flush=True)
    _status(stage="holdout_score", progress=85, message="样本外打分与评估")

    years = {}
    for y in sorted(te["date"].str[:4].unique()):
        sub = te[te["date"].str[:4] == y]
        ps = model.predict(sub[FEATURES], num_threads=_THREADS)
        years[y] = {**_year_metrics(sub, ps), **_alpha_metrics(sub, ps)}
    overall = {**_year_metrics(te, p), **_alpha_metrics(te, p)}
    event = _event_study(df)
    imp = model.feature_importance("gain")
    imp = imp / imp.sum()
    order = np.argsort(imp)[::-1][:20]
    importance = [dict(name=FEATURES[i], gain=round(float(imp[i]), 4)) for i in order]

    pd.DataFrame({"date": te["date"].to_numpy(), "symbol": te["symbol"].to_numpy(),
                  "score": p.astype("float32")}).to_parquet(OOS_PARQ, index=False)
    model.save_model(MODEL)
    with open(META, "w", encoding="utf-8") as f:
        json.dump(dict(features=FEATURES, params=params,
                       best_iter=model.best_iteration, train_end=purge, test_start=cut,
                       train_rows=int(len(tr)), cost=COST, top_n=TOP_N,
                       tag=TAG, window=WINDOW, label=config.LABEL_NAME,
                       up=UP_PCT, dn=DN_PCT, target_pos=TARGET_POS,
                       purge=purge_n, target_mode=config.TARGET_MODE_OUT,
                       label_variant=config.LABEL_VARIANT,
                       neutral=config.NEUTRAL, data_path=DATA_PARQ,
                       lgb_overrides=_lgb_overrides()), f,
                  ensure_ascii=False, indent=1)

    res = dict(mode="holdout_75_25", phase=PHASE, cost=COST,
               cost_source=config.COST_SOURCE, top_n=TOP_N,
               # issue #23 P0-1: 口径徽标字段(同 wf 分支)
               label_logic_ver=config.LABEL_LOGIC_VER, fill_mode=config.FILL_MODE,
               saved_at=time.strftime("%Y-%m-%d %H:%M:%S"),
               min_amount=MIN_AMOUNT,
               tag=TAG, window=WINDOW, label=config.LABEL_NAME, up=UP_PCT, dn=DN_PCT,
               target_pos=TARGET_POS, min_hold=MIN_HOLD, rank_buffer=RANK_BUFFER,
               featset=config.FEATSET,
               target_mode=config.TARGET_MODE_OUT, label_weight=bool(config.LABEL_WEIGHT),
               label_variant=config.LABEL_VARIANT,
               neutral=config.NEUTRAL, fin_risk=bool(config.FIN_RISK),
               lgb_overrides=_lgb_overrides(),   # issue #37: 超参搜索臂溯源
               target_info=target_info, neutral_ic=neutral_ic,
               data_path=DATA_PARQ, oos_path=OOS_PARQ,
               dataset=dict(rows=int(len(df)), start=str(df["date"].min()),
                            end=str(df["date"].max()),
                            pos_rate=round(float((df["ret_tb"] > 0).mean()), 4),
                            hit_up=round(float((df["ret_tb"] >= UP_PCT - 0.001).mean()), 4),
                            hit_dn=round(float((df["ret_tb"] <= -DN_PCT + 0.001).mean()), 4),
                            max_ret_mean=round(float(df["max_ret"].mean()), 4),
                            fut_limit=round(float(df["fut_limit"].mean()), 4)),
               split=dict(train_end=str(purge), test_start=str(cut),
                          purge_days=int(purge_n), purge_end_date=str(purge),
                          train_rows=int(len(tr)), test_rows=int(len(te))),
               overall=overall, years=years, event_study=event, importance=importance)
    with open(RESULT, "w", encoding="utf-8") as f:
        json.dump(res, f, ensure_ascii=False, indent=1)

    print("\n=== 75/25 样本外 ===")
    print(json.dumps(overall, ensure_ascii=False))
    print("分年 IC / Top5 / 全市场 / Top5涨停率 / 全市场涨停率:")
    for y, m in years.items():
        print(f"  {y}: IC {m['ic']:+.3f}  Top5 {m['top5']:+.2%}  全市场 {m['univ']:+.2%}  "
              f"涨停 {m['top5_limit']:.1%} vs {m['univ_limit']:.1%}")
    print("\n特征重要度 Top20:")
    for x in importance:
        print(f"  {x['name']:<18} {x['gain']:.3f}")
    _status(running=False, stage="holdout_done", progress=100,
            message="训练完成, 可运行 sim 查看组合结果",
            overall=overall, years=years, importance=importance)



def feat():
    """单因子诊断: 每日横截面 Rank IC(对 ret_tb / max_ret) + 十分位分层收益。

    ZT_ML_FEAT_CHECK=<逗号分隔> 覆盖因子清单; ZT_ML_FEAT_OUT=<路径> 覆盖输出文件
    （issue #6: 放巨量候选 → data/zt_research/vol_spike_ic.json）。"""
    t0 = time.time()
    check = ([x.strip() for x in
              os.environ.get("ZT_ML_FEAT_CHECK", "").split(",") if x.strip()]
             or FEAT_CHECK)
    df = load_out()
    print(f"载入 {len(df)} 行 / {df['date'].min()} ~ {df['date'].max()}", flush=True)
    if "vp_state" in df.columns:
        vc = df["vp_state"].value_counts().sort_index()
        print("vp_state 分布:", {str(k): int(v) for k, v in vc.items()}, flush=True)
    out = {}
    # 共线检查（issue #6 筛选标准）: 与参照因子的横截面平均 spearman 相关;
    # ZT_ML_FEAT_REFS 可覆盖（v7_dyn 用自身同源因子: 市值/换手/成交额/波动/涨停频率/估值）
    ref_env = os.environ.get("ZT_ML_FEAT_REFS", "")
    ref_names = ([x.strip() for x in ref_env.split(",") if x.strip()]
                 if ref_env else ("vr5", "volume_ratio"))
    refs = [f for f in ref_names if f in df.columns]
    ic_thr = float(os.environ.get("ZT_ML_FEAT_IC_MIN", "0.02"))     # 入模门槛沿用 #6
    icir_thr = float(os.environ.get("ZT_ML_FEAT_ICIR_MIN", "0.3"))  # issue #24 Step 1: |ICIR|>=0.3
    corr_thr = float(os.environ.get("ZT_ML_FEAT_CORR_MAX", "0.7"))  # issue #24 Step 1: 0.9→0.7
    for f in check:
        if f not in df.columns:
            continue
        d = df[["date", f, "ret_tb", "max_ret"]].dropna()
        if len(d) < 1000:
            continue
        nonnull = float(df[f].notna().mean())
        grp = d.groupby("date", sort=False)
        fr = grp[f].rank()
        tr = grp["ret_tb"].rank()
        tm = grp["max_ret"].rank()
        ic_r = fr.groupby(d["date"]).corr(tr)
        ic_m = fr.groupby(d["date"]).corr(tm)
        pct = grp[f].rank(pct=True).to_numpy()
        dec = np.clip((pct * 10).astype(int), 0, 9)
        dec_ret = {int(k): float(v) for k, v in d.groupby(dec)["ret_tb"].mean().items()}
        di = np.array(sorted(dec_ret))
        dv = np.array([dec_ret[i] for i in di])
        mono = (float(pd.Series(di).corr(pd.Series(dv), method="spearman"))
                if len(di) > 2 else float("nan"))
        # 与参照因子的日截面 spearman 相关均值（issue #24 Step 1 共线剔除标准 >0.7）
        corr_ref = {}
        for r in refs:
            if r not in d.columns:
                continue
            dd = d[[r]].rename(columns={r: "_r"}).join(
                d[[f]].rename(columns={f: "_f"}))
            dd = dd.dropna()
            if len(dd) < 1000:
                continue
            cr = (dd.groupby("date")
                  .apply(lambda x: x["_f"].corr(x["_r"], method="spearman"),
                         include_groups=False))
            corr_ref[r] = round(float(cr.mean()), 3)
        ic_ret = round(float(ic_r.mean()), 4)
        # 入模门槛（issue #6, 单因子诊断标注, 不自动改 FEATURES）:
        # |IC|>=0.02 且 |ICIR|>=0.3 且 十分位单调方向与 IC 一致 且 与参照因子相关 <= 0.7
        mono_ok = (np.isfinite(mono) and ic_ret != 0
                   and np.sign(mono) == np.sign(ic_ret))
        corr_max = max((abs(v) for v in corr_ref.values()), default=0.0)
        icir = (round(float(ic_r.mean() / ic_r.std()), 3)
                if ic_r.std() > 0 else None)
        enabled = bool(abs(ic_ret) >= ic_thr and mono_ok
                       and (icir is not None and abs(icir) >= icir_thr)
                       and corr_max <= corr_thr)
        note = "" if enabled else (
            f"|IC|<{ic_thr}" if abs(ic_ret) < ic_thr else
            f"|ICIR|<{icir_thr}" if (icir is None or abs(icir) < icir_thr) else
            "十分位方向不一致" if not mono_ok else
            f"与参照因子相关>{corr_thr}")
        out[f] = dict(
            nonnull_rate=round(nonnull, 4),
            ic_ret=ic_ret,
            icret_ir=(round(float(ic_r.mean() / ic_r.std()), 3)
                      if ic_r.std() > 0 else None),
            ic_ret_pos=round(float((ic_r > 0).mean()), 3),
            ic_max=round(float(ic_m.mean()), 4),
            decile_ret={str(k): round(v, 4) for k, v in dec_ret.items()},
            decile_mono=round(mono, 3) if np.isfinite(mono) else None,
            corr_ref=corr_ref,
            enabled=enabled, note=note,
        )
        print(f"  {f:<14} IC(ret) {out[f]['ic_ret']:+.4f}  ICIR {out[f]['icret_ir']}  "
              f"正占比 {out[f]['ic_ret_pos']:.0%}  IC(max) {out[f]['ic_max']:+.4f}  "
              f"分层单调 {out[f]['decile_mono']}  共线 {corr_ref}  "
              f"启用 {enabled}{' ' + note if note else ''}", flush=True)
    path = os.environ.get("ZT_ML_FEAT_OUT") or f"{OUT_DIR}/ml_feature_ic{_SFX}.json"
    with open(path, "w", encoding="utf-8") as fh:
        json.dump(dict(rows=int(len(df)), tag=TAG,
                       date_start=str(df["date"].min()), date_end=str(df["date"].max()),
                       ic_threshold=ic_thr, icir_threshold=icir_thr,
                       corr_threshold=corr_thr,
                       refs=refs, factors=out), fh,
                  ensure_ascii=False, indent=1)
    print(f"结果写入 {path}, 用时 {time.time()-t0:.0f}s", flush=True)


