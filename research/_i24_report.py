# -*- coding: utf-8 -*-
"""issue #24 Step 0 四臂对照汇总（只读）: 指标表 + DSR（沿用 #18 3.3 口径 sr0）+ 冠军 md5 复核。"""
import json
import math

D = "/app/data/zt_research"
TAGS = ("i24_a0", "i24_a1", "i24_a2", "i24_a3")
_EG = 0.5772156649015329


def norm_cdf(x):
    return 0.5 * (1.0 + math.erf(x / math.sqrt(2.0)))


def ann_sharpe(vals):
    a = [v for v in vals if v is not None]
    if len(a) < 2:
        return None
    n = len(a)
    mu = sum(a) / n
    sd = math.sqrt(sum((x - mu) ** 2 for x in a) / (n - 1))
    if sd <= 0:
        return None
    z = [(x - mu) / sd for x in a]
    skew = sum(t ** 3 for t in z) / n
    kurt = sum(t ** 4 for t in z) / n
    return mu / sd, skew, kurt, n


sr0 = None
try:
    sr0 = json.load(open(f"{D}/ml_dsr_pbo.json", encoding="utf-8")).get(
        "expected_max_sharpe")
except Exception as e:
    print("dsr_pbo read fail:", e)

for t in TAGS:
    try:
        d = json.load(open(f"{D}/ml_tb_result_{t}.json", encoding="utf-8"))
    except Exception as e:
        print(f"### {t}: MISSING ({e})", flush=True)
        continue
    o, s, sg = d["overall"], d["sim"], d.get("sim_gated") or {}
    yrs = {int(y): v.get("ic") for y, v in sorted(d["years"].items())}
    py = s.get("per_year")
    print(f"### {t} label={d['label']} variant={d['label_variant']} "
          f"target_mode={d['target_mode']} featset={d['featset']} w={d['window']} "
          f"ver={d['label_logic_ver']} cost={d['cost']}({d['cost_source']}) "
          f"fill={d['fill_mode']}")
    print(f"  OOS: ic={o['ic_mean']:+.4f} icir={o['ic_ir']:.4f} "
          f"pos={o['ic_pos_ratio']:.4f} mono={o['decile_monotonic']} "
          f"top5x={o['top5_excess']:+.5f} ls={o['ls_spread']:+.5f} days={o['days']}")
    print(f"  sim: ann={s['annual_return']:+.4f} gross={s['gross_annual_return']:+.4f} "
          f"exc={s['excess_annual']:+.4f} dd={s['max_drawdown']:+.4f} "
          f"sharpe={s['sharpe']} to={s['turnover_annual']} wr={s['win_rate']} "
          f"tr={s['trades']} bm={s['benchmark_annual']:+.4f} "
          f"exc_pool={s['excess_pool_annual']:+.4f}")
    print(f"  gated: ann={sg.get('annual_return')} exc={sg.get('excess_annual')} "
          f"dd={sg.get('max_drawdown')} sharpe={sg.get('sharpe')}")
    print(f"  exit: {json.dumps(s.get('exit_breakdown'), ensure_ascii=False)}")
    print(f"  yearly_ic: {json.dumps(yrs, ensure_ascii=False)}")
    if isinstance(py, dict):
        print(f"  per_year_type=dict keys={sorted(py)[:3]} "
              f"sample={json.dumps(list(py.items())[:1], ensure_ascii=False)[:300]}")
    elif isinstance(py, list):
        print(f"  per_year_type=list len={len(py)} "
              f"sample={json.dumps(py[:2], ensure_ascii=False)[:300]}")
    rets = []
    if isinstance(py, dict):
        for y, v in py.items():
            if str(y) == "2026":          # #14 口径: 2026 不完整年度不参与评估
                continue
            if isinstance(v, dict):
                rets.append(v.get("annual_return", v.get("ret")))
            elif isinstance(v, (int, float)):
                rets.append(v)
    elif isinstance(py, list):
        for v in py:
            y = v.get("year") if isinstance(v, dict) else None
            if str(y) == "2026":
                continue
            rets.append(v.get("annual_return") if isinstance(v, dict) else v)
    st = ann_sharpe(rets)
    print(f"  per_year_ret(排除2026)={json.dumps(rets, ensure_ascii=False)}")
    if st and sr0 is not None:
        sr, skew, kurt, n = st
        den = 1.0 - skew * sr + (kurt - 1.0) / 4.0 * sr * sr
        dsr = (norm_cdf((sr - sr0) * math.sqrt(n - 1) / math.sqrt(den))
               if den > 0 else None)
        print(f"  DSR(sr0={sr0}): yearly_n={n} sr={sr:.4f} skew={skew:.4f} "
              f"kurt={kurt:.4f} dsr={round(dsr, 4) if dsr else None}")
    else:
        print(f"  DSR: 无法计算(per_year 结构未知 sr0={sr0})")
    print(flush=True)

print("=== md5 before ===")
print(open(f"{D}/i24_md5_before.txt", encoding="utf-8").read())
try:
    print("=== md5 after ===")
    print(open(f"{D}/i24_md5_after.txt", encoding="utf-8").read())
except Exception:
    print("after 未生成(Step 0 未结束)")
