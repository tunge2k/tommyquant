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
from .build import _status, _lgb_train_valid, _purge_days, _train_cutoff

FEAT_CHECK = ["vr5", "turn", "turn_accel", "vp_state", "low_pos",
              "volume_ratio", "turn_ratio", "pos120", "pos60",
              "first_surge", "amount_ratio5"]

def _lgb_params():
    p = dict(objective="regression", metric="rmse", learning_rate=0.03,
             num_leaves=63, min_data_in_leaf=800, feature_fraction=0.8,
             bagging_fraction=0.8, bagging_freq=1, lambda_l2=10.0,
             max_bin=127, num_threads=8, verbose=-1)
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
    return dict(rows=int(len(te)), days=len(ics),
                ic=round(float(np.nanmean(ics)) if ics else float("nan"), 4),
                auc_win=round(auc, 4),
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
    df = pd.read_parquet(DATA_PARQ)
    df["year"] = df["date"].str[:4].astype(int)
    # 排序目标 = 当日截面超额收益（训练标签: 连续 max_ret 或三重障碍）。
    # 截面常数（大盘情绪）被剔除, 模型专注选股而非择时。
    df["target"] = df["label_ret"] - df.groupby("date")["label_ret"].transform("mean")
    print(f"数据集 {len(df)} 行, {df['date'].min()} ~ {df['date'].max()}", flush=True)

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
        if len(te) < 5000 or len(tr) < 200000:
            print(f"{ty}: 样本不足 (train {len(tr)}, test {len(te)}), 跳过", flush=True)
            continue
        t1 = time.time()
        model = _lgb_train_valid(params, tr)
        p = model.predict(te[FEATURES], num_threads=8)
        m = _year_metrics(te, p)
        m["best_iter"] = int(model.best_iteration)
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
               cost=COST, top_n=TOP_N, min_amount=MIN_AMOUNT,
               tag=TAG, window=WINDOW, label=LABEL_MODE, up=UP_PCT, dn=DN_PCT,
               first_test_year=FIRST_TEST_YEAR,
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
    df = pd.read_parquet(DATA_PARQ)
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
    tr["target"] = tr["label_ret"] - tr.groupby("date")["label_ret"].transform("mean")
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
    params = _lgb_params()
    t1 = time.time()
    _status(stage="holdout_train", progress=25, message="LightGBM 训练中")
    dtr = lgb.Dataset(fit[FEATURES], label=fit["target"])
    dva = lgb.Dataset(val[FEATURES], label=val["target"], reference=dtr)
    model = lgb.train(params, dtr, num_boost_round=800, valid_sets=[dva],
                      callbacks=[lgb.early_stopping(80, verbose=False),
                                 lgb.log_evaluation(0)])
    p = model.predict(te[FEATURES], num_threads=8)
    print(f"训练完成 {time.time()-t1:.0f}s, best_iter={model.best_iteration}", flush=True)
    _status(stage="holdout_score", progress=85, message="样本外打分与评估")

    years = {}
    for y in sorted(te["date"].str[:4].unique()):
        sub = te[te["date"].str[:4] == y]
        ps = model.predict(sub[FEATURES], num_threads=8)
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
                       tag=TAG, window=WINDOW, label=LABEL_MODE,
                       up=UP_PCT, dn=DN_PCT, target_pos=TARGET_POS,
                       purge=purge_n), f,
                  ensure_ascii=False, indent=1)

    res = dict(mode="holdout_75_25", phase=PHASE, cost=COST, top_n=TOP_N,
               min_amount=MIN_AMOUNT,
               tag=TAG, window=WINDOW, label=LABEL_MODE, up=UP_PCT, dn=DN_PCT,
               target_pos=TARGET_POS, min_hold=MIN_HOLD, rank_buffer=RANK_BUFFER,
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
    df = pd.read_parquet(DATA_PARQ)
    print(f"载入 {len(df)} 行 / {df['date'].min()} ~ {df['date'].max()}", flush=True)
    if "vp_state" in df.columns:
        vc = df["vp_state"].value_counts().sort_index()
        print("vp_state 分布:", {str(k): int(v) for k, v in vc.items()}, flush=True)
    out = {}
    # 共线检查（issue #6 筛选标准）: 与现有量能因子的横截面平均 spearman 相关
    refs = [f for f in ("vr5", "volume_ratio") if f in df.columns]
    for f in check:
        if f not in df.columns:
            continue
        d = df[["date", f, "ret_tb", "max_ret"]].dropna()
        if len(d) < 1000:
            continue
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
        # 与现有量能因子的日截面 spearman 相关均值（issue #6 共线剔除标准 >0.9）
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
        out[f] = dict(
            ic_ret=round(float(ic_r.mean()), 4),
            icret_ir=(round(float(ic_r.mean() / ic_r.std()), 3)
                      if ic_r.std() > 0 else None),
            ic_ret_pos=round(float((ic_r > 0).mean()), 3),
            ic_max=round(float(ic_m.mean()), 4),
            decile_ret={str(k): round(v, 4) for k, v in dec_ret.items()},
            decile_mono=round(mono, 3) if np.isfinite(mono) else None,
            corr_ref=corr_ref,
        )
        print(f"  {f:<14} IC(ret) {out[f]['ic_ret']:+.4f}  ICIR {out[f]['icret_ir']}  "
              f"正占比 {out[f]['ic_ret_pos']:.0%}  IC(max) {out[f]['ic_max']:+.4f}  "
              f"分层单调 {out[f]['decile_mono']}  共线 {corr_ref}", flush=True)
    path = os.environ.get("ZT_ML_FEAT_OUT") or f"{OUT_DIR}/ml_feature_ic{_SFX}.json"
    with open(path, "w", encoding="utf-8") as fh:
        json.dump(dict(rows=int(len(df)), tag=TAG, factors=out), fh,
                  ensure_ascii=False, indent=1)
    print(f"结果写入 {path}, 用时 {time.time()-t0:.0f}s", flush=True)


