# -*- coding: utf-8 -*-
"""issue #42 Step 2: A/B 四臂汇总 + DSR/PBO 校正（链路跑完后在容器执行）。

- 判据按 research/_i42_ab_report.md 预注册版执行, 本脚本只算不改判据;
- DSR 公式/期望最大 Sharpe/PBO-CSCV 与 zt_ml_auto._dsr_pbo_report 同源复刻,
  分母 = 全部实验行(3280) + 3 个新臂(base 臂为参照系不计新试验) → 3283;
- PBO: 全局沿用 log["dsr_pbo"] 语境; 另做 4 臂年度序列局部 CSCV 对照(K=4,
  小样本仅作方向参考)。
"""
import json
import math
import time

import numpy as np

RD = "/app/data/zt_research"
ARMS = ["base", "a", "b", "c"]
ARMS_NEW = ["a", "b", "c"]          # 计入多重检验分母的新试验
EULER_GAMMA = 0.5772156649015329


def _norm_cdf(x):
    return 0.5 * (1.0 + math.erf(x / math.sqrt(2.0)))


def _norm_ppf(p):
    from statistics import NormalDist
    return NormalDist().inv_cdf(p)


def _ann_sharpe(annual_rets):
    a = np.asarray([x for x in annual_rets if x is not None], dtype="float64")
    if len(a) < 2:
        return None, None, None, None
    mu, sd = float(a.mean()), float(a.std(ddof=1))
    if sd <= 0:
        return None, None, None, None
    z = (a - mu) / sd
    return mu / sd, float((z ** 3).mean()), float((z ** 4).mean()), len(a)


def _expected_max_sharpe(sr_list):
    a = np.asarray([s for s in sr_list if s is not None], dtype="float64")
    if len(a) < 2:
        return 0.0
    g = EULER_GAMMA
    return float(a.std(ddof=1)
                 * ((1 - g) * _norm_ppf(1 - 1.0 / len(a))
                    + g * _norm_ppf(1 - 1.0 / (len(a) * math.e))))


def _dsr(sr, skew, kurt, n, sr0):
    denom2 = 1.0 - skew * sr + (kurt - 1.0) / 4.0 * sr * sr
    if denom2 <= 0 or n is None or n < 2 or sr is None:
        return None
    return _norm_cdf((sr - sr0) * math.sqrt(n - 1) / math.sqrt(denom2))


def _pbo_cscv(year_matrix):
    labels = sorted(year_matrix)
    if len(labels) < 2:
        return None
    years = sorted(set.intersection(*(set(year_matrix[l]) for l in labels)))
    if len(years) < 4:
        return None
    M = np.array([[year_matrix[l][y] for y in years] for l in labels],
                 dtype="float64")
    if not np.isfinite(M).all():
        return None
    S = min(12, len(years) - len(years) % 2)
    if S < 4:
        return None
    blocks = np.array_split(np.arange(len(years)), S)
    from itertools import combinations
    K = len(labels)
    n_over = n_tot = 0
    for combo in combinations(range(S), S // 2):
        is_idx = np.concatenate([blocks[i] for i in combo])
        oos_idx = np.concatenate([blocks[i] for i in range(S) if i not in combo])
        is_sh = [r.mean() / r.std(ddof=1) if r.std(ddof=1) > 0 else -1e9
                 for r in M[:, is_idx]]
        i_best = int(np.argmax(is_sh))
        oos_sh = np.array([r.mean() / r.std(ddof=1) if r.std(ddof=1) > 0 else -1e9
                           for r in M[:, oos_idx]])
        order = np.argsort(oos_sh)[::-1]
        rank_of = np.empty(K, dtype=int)
        rank_of[order] = np.arange(1, K + 1)
        rel = 1.0 - rank_of[i_best] / K
        n_tot += 1
        if rel < 0.5:
            n_over += 1
    return (n_over / n_tot if n_tot else None), n_tot, K, len(years)


def main():
    out = {"generated_at": time.strftime("%Y-%m-%d %H:%M:%S"), "arms": {}}

    with open(f"{RD}/ml_tb_auto.json", encoding="utf-8") as f:
        auto = json.load(f)
    exps = auto.get("experiments") or []
    sr_list = []
    for e in exps:
        wf = e.get("wf_report") or {}
        series = {y: (v or {}).get("annual_return") for y, v in wf.items()}
        if sum(1 for v in series.values() if v is not None) < 2:
            continue
        sr, _, _, _ = _ann_sharpe(list(series.values()))
        if sr is not None:
            sr_list.append(sr)
    out["n_experiments"] = len(exps)
    out["n_sr_from_experiments"] = len(sr_list)
    out["global_dsr_pbo_ctx"] = auto.get("dsr_pbo")

    # 四臂结果
    series_by_arm = {}
    for arm in ARMS:
        with open(f"{RD}/ml_tb_result_i42_{arm}.json", encoding="utf-8") as f:
            res = json.load(f)
        g = res.get("sim_gated") or {}
        u = res.get("sim") or {}
        py = g.get("per_year") or {}
        series = {str(y): v.get("ret") for y, v in py.items() if v}
        sr, skew, kurt, n = _ann_sharpe(list(series.values()))
        series_by_arm[arm] = series
        out["arms"][arm] = dict(
            years={y: {k: (yv or {}).get(k) for k in
                       ("ic", "ic_ir", "decile_monotonic", "top5", "univ")}
                   for y, yv in (res.get("years") or {}).items()},
            overall={k: (res.get("overall") or {}).get(k)
                     for k in ("ic", "ic_ir", "ic_pos_ratio",
                               "decile_monotonic", "top5_excess")},
            sim_gated={k: g.get(k) for k in
                       ("annual_return", "benchmark_annual", "excess_annual",
                        "max_drawdown", "turnover_annual", "sharpe", "trades",
                        "win_rate")},
            sim_ungated={k: u.get(k) for k in
                         ("annual_return", "excess_annual", "max_drawdown",
                          "turnover_annual")},
            fund_ext=res.get("featset"),
            importance=res.get("importance", [])[:12],
            dsr=dict(sr=sr, skew=skew, kurt=kurt, n_years=n))

    # DSR: 分母 = 既有实验行 SR + 3 个新臂(base 为参照不计)
    for arm in ARMS_NEW:
        d = out["arms"][arm]["dsr"]
        if d["sr"] is not None:
            sr_list.append(d["sr"])
    sr0 = _expected_max_sharpe(sr_list)
    out["n_trials_total"] = len(sr_list)
    out["expected_max_sharpe"] = round(sr0, 4)
    for arm in ARMS:
        d = out["arms"][arm]["dsr"]
        v = _dsr(d["sr"], d["skew"], d["kurt"], d["n_years"], sr0)
        d["dsr"] = round(v, 4) if v is not None else None

    # 局部 PBO（4 臂 CSCV, K=4 小样本仅方向参考）
    try:
        r = _pbo_cscv({a: s for a, s in series_by_arm.items() if s})
        out["pbo_local_4arms"] = (dict(pbo=r[0], combos=r[1], configs=r[2],
                                       years=r[3]) if r else "insufficient")
    except Exception as e:
        out["pbo_local_4arms"] = f"error: {e}"

    with open(f"{RD}/i42_dsr_pbo.json", "w", encoding="utf-8") as f:
        json.dump(out, f, ensure_ascii=False, indent=1)
    print(json.dumps(out, ensure_ascii=False, indent=1))


if __name__ == "__main__":
    main()
