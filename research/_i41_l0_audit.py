# -*- coding: utf-8 -*-
"""issue #41 Step 2 L0/L1 只读审计: ml_tb_auto.json experiments cost 口径 + 门禁候选评估.

判据声明 (先于看结果, 2026-12-26):
  G1 成本回收: excess_annual > 0 且 cost_drag = turnover_annual*2*COST ≤ 0.8*(excess_annual+cost_drag)
  G2 换手上限: turnover_annual ≤ T, T ∈ {20,25,30,35}, 选用规则 = 满足 G1 的最小候选 T
  G3 诊断: net_excess/turnover 只输出不设门槛
  异口径 cost (≠0.00216) → 不得晋级, 留痕不删除
"""
import json

P = "/app/data/zt_research/ml_tb_auto.json"
COST = 0.00216
CANDS = [20, 25, 30, 35]
KEEP_RATIO = 0.8

log = json.load(open(P, encoding="utf-8"))
exps = log.get("experiments") or []
print(f"experiments={len(exps)} best_cost={((log.get('best') or {}).get('cost'))} "
      f"best_label={(log.get('best') or {}).get('label')}")

dist = {}
for e in exps:
    c = e.get("cost")
    k = repr(c)
    dist.setdefault(k, [0, 0])
    dist[k][0] += 1
    if e.get("kept"):
        dist[k][1] += 1
print("cost 分布 (值: n, kept数):")
for k, (n, nk) in sorted(dist.items()):
    print(f"  {k}: n={n} kept={nk}")

bad = [e for e in exps if e.get("cost") is None
       or abs(float(e.get("cost") or 0) - COST) > 1e-9]
print(f"异口径行={len(bad)} 其中 kept={sum(1 for e in bad if e.get('kept'))} "
      f"含wf_report(参与DSR)={sum(1 for e in bad if e.get('wf_report'))}")
print("异口径行样本(前10):")
for e in bad[:10]:
    print(f"  r{e.get('round')} {e.get('label')} cost={e.get('cost')} "
          f"excess={e.get('excess_annual')} turnover={e.get('turnover_annual')} "
          f"kept={e.get('kept')}")

dsr = log.get("dsr_pbo") or {}
print(f"当前 dsr_pbo: n_trials={dsr.get('n_trials')} top1_dsr={dsr.get('top1_dsr')} "
      f"pbo={dsr.get('pbo')} ems={dsr.get('expected_max_sharpe')}")

def g1(e):
    ex, tv = e.get("excess_annual"), e.get("turnover_annual")
    if ex is None or tv is None or ex <= 0:
        return False
    drag = tv * 2 * COST
    return drag <= KEEP_RATIO * (ex + drag)

def ok_row(e):
    return (abs(float(e.get("cost") or 0) - COST) <= 1e-9
            and g1(e) and (e.get("max_drawdown") is not None)
            and e.get("max_drawdown") > -0.28)

for T in CANDS:
    passing = [e for e in exps if ok_row(e) and (e.get("turnover_annual") or 0) <= T]
    if passing:
        top = max(passing, key=lambda e: e.get("alpha_score") or -9e9)
        kept_n = sum(1 for e in passing if e.get("kept"))
        g3 = ((top.get("excess_annual") or 0) / (top.get("turnover_annual") or 1))
        print(f"T={T}: passing={len(passing)} kept内={kept_n} "
              f"top_alpha={top.get('alpha_score')} (r{top.get('round')} {top.get('label')} "
              f"excess={top.get('excess_annual')} tv={top.get('turnover_annual')} "
              f"dd={top.get('max_drawdown')} g3={g3:.4f})")
    else:
        print(f"T={T}: passing=0")

# 各候选 T 下换手分箱复核 (val 段分箱证据)
import collections
for T in CANDS:
    ps = [e for e in exps if ok_row(e) and (e.get("turnover_annual") or 0) <= T]
    yrs = collections.Counter()
    for e in ps:
        for y in (e.get("wf_report") or {}):
            yrs[y] += 1
    print(f"T={T} passing年度覆盖: {dict(sorted(yrs.items()))}")

print("全池换手分位: ", end="")
tvs = sorted(float(e["turnover_annual"]) for e in exps
             if e.get("turnover_annual") is not None)
import statistics
n = len(tvs)
print(f"n={n} p10={tvs[int(0.10*n)]:.2f} p50={tvs[n//2]:.2f} p90={tvs[int(0.90*n)]:.2f} "
      f"max={tvs[-1]:.2f}")
