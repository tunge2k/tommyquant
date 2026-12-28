# -*- coding: utf-8 -*-
"""issue #44 只读探针: 确认 experiments 字段名 / 回放合格集 / 高水位刷新间隔分布。
不改任何文件。用法: docker exec tommyquant python -X utf8 /app/research/_i44_probe.py
"""
import json
import os

D = os.environ.get("ZT_RESEARCH_DIR") or "/app/data/zt_research"
LOG = os.path.join(D, "ml_tb_auto.json")

with open(LOG, encoding="utf-8") as f:
    log = json.load(f)
rows = log.get("experiments") or []
print(f"experiments rows: {len(rows)}")

# 字段确认: 首行 + 末行
for tagline, r in (("first", rows[0] if rows else None),
                   ("last", rows[-1] if rows else None)):
    if r:
        keys = sorted(r.keys())
        print(f"[{tagline}] round={r.get('round')} label={r.get('label')} keys={keys}")
        for k in ("cost", "cost_source", "fill_mode", "label_logic_ver",
                  "mode", "phase", "refuted", "reject_reason",
                  "excess_annual", "annual_return", "max_drawdown",
                  "turnover_annual", "trades", "file"):
            print(f"    {k} = {r.get(k)!r}")

# cost 分布
from collections import Counter
print("cost dist:", Counter(str(r.get("cost")) for r in rows))
print("label dist:", Counter(str(r.get("mode")) for r in rows))

# L0 准入（与 issue #44 第二章一致, 逐行判, 记录拒因分布）
COST, T, DD_FLOOR = 0.00216, 25, -0.28


def l0_reason(r):
    if r.get("refuted"):
        return "refuted"
    if r.get("mode") == "holdout_75_25":
        return "archived"
    if r.get("label_logic_ver") not in (None, 4):
        return "label_ver"
    fm = r.get("fill_mode")
    if fm is not None and fm != "barrier":
        return "fill_mode"
    c = r.get("cost")
    if c is None or abs(float(c) - COST) > 1e-9:
        return "cost"
    if r.get("reject_reason"):
        return "reject_reason"
    ex = r.get("excess_annual")
    if ex is None or float(ex) <= 0:
        return "excess<=0"
    tv = r.get("turnover_annual")
    if tv is None or float(tv) > T:
        return "turnover"
    dd = r.get("max_drawdown")
    if dd is None or float(dd) < DD_FLOOR:
        return "dd"
    return None


rejects = Counter()
qual = []
for r in rows:
    why = l0_reason(r)
    if why:
        rejects[why] += 1
    else:
        qual.append(r)
print(f"qualified: {len(qual)}  reject dist: {dict(rejects)}")

# 高水位回放: 排序键 (excess_annual, annual_return), 记录刷新间隔
best = None
last_refresh_round = 0
gaps = []
for r in sorted(qual, key=lambda x: x.get("round") or 0):
    k = (float(r["excess_annual"]), float(r["annual_return"]))
    if best is None or k > best:
        if best is not None:
            gaps.append((r.get("round") or 0) - last_refresh_round)
        best = k
        last_refresh_round = r.get("round") or 0
print(f"refresh gaps (round diff): {gaps}")
if gaps:
    import statistics
    print(f"gaps n={len(gaps)} min={min(gaps)} median={statistics.median(gaps)} "
          f"p90={sorted(gaps)[int(0.9 * (len(gaps) - 1))]} max={max(gaps)}")

# 合格集最优行详情
if qual:
    b = max(qual, key=lambda r: (float(r["excess_annual"]), float(r["annual_return"])))
    print("best qualified row:")
    for k in ("round", "label", "file", "annual_return", "excess_annual",
              "max_drawdown", "turnover_annual", "trades", "cost"):
        print(f"    {k} = {b.get(k)!r}")

# 同值并列检查
if qual:
    bmax = max(float(r["excess_annual"]) for r in qual)
    ties = [r for r in qual if abs(float(r["excess_annual"]) - bmax) < 1e-12]
    print(f"ties at max excess: {[r.get('label') for r in ties]} "
          f"rounds={[r.get('round') for r in ties]}")

# 状态文件不应已存在
p = os.path.join(D, "ml_tb_best_achievement.json")
print(f"state file exists: {os.path.exists(p)}")
