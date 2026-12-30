# -*- coding: utf-8 -*-
"""issue #45 验收实测: 真实 ml_tb_auto.json 上新旧 _pbo_cscv 等价 + 耗时。
1) 基线复现: 取前 4271 行(取证时点)回放, 期望 (0.0670995670995671,924,3549,12)
2) 当前全量: 新旧四元组逐字段相等
3) _dsr_pbo_report 单次墙钟 ≤5s
4) ml_dsr_pbo.json 除 generated_at 外字段一致(重算前后快照比对)
用法: docker exec tommyquant python -X utf8 /app/research/_i45_check.py
"""
import json
import os
import sys
import time

sys.path.insert(0, "/app")
import numpy as np  # noqa: E402
import zt_ml_auto as auto  # noqa: E402

D = "/app/data/zt_research"


def pbo_ref(year_matrix):
    """旧实现基准(与改造前逐行一致)"""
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


def build_per_cfg(exps):
    """与 _dsr_pbo_report 相同的 per_cfg 构造(只取 PBO 需要的 series)"""
    per = {}
    for e in exps:
        wf = e.get("wf_report") or {}
        series = {y: (v or {}).get("annual_return") for y, v in wf.items()}
        if sum(1 for v in series.values() if v is not None) < 2:
            continue
        key = f"{e.get('label')}#r{e.get('round')}"
        per[key] = {y: v for y, v in series.items() if v is not None}
    return per


with open(f"{D}/ml_tb_auto.json", encoding="utf-8") as f:
    log = json.load(f)
exps = log.get("experiments") or []
print("total rows:", len(exps))

# 1) 基线复现: 前 4271 行
base_exps = exps[:4271]
per_b = build_per_cfg(base_exps)
t0 = time.perf_counter()
r_ref = pbo_ref(per_b)
t_ref = time.perf_counter() - t0
t0 = time.perf_counter()
r_new = auto._pbo_cscv(per_b)
t_new = time.perf_counter() - t0
print(f"[baseline 4271] ref={r_ref} ({t_ref:.2f}s) new={r_new} ({t_new:.2f}s)")
print("[baseline] equal:", r_ref == r_new)
print("[baseline] target match:",
      r_new is not None and abs(r_new[0] - 0.0670995670995671) < 1e-12
      and r_new[1:] == (924, 3549, 12))

# 2) 当前全量等价
per_c = build_per_cfg(exps)
t0 = time.perf_counter()
c_ref = pbo_ref(per_c)
t_ref = time.perf_counter() - t0
t0 = time.perf_counter()
c_new = auto._pbo_cscv(per_c)
t_new = time.perf_counter() - t0
print(f"[current {len(exps)}] ref={c_ref} ({t_ref:.2f}s) new={c_new} ({t_new:.2f}s)")
print("[current] equal:", c_ref == c_new)

# 3) _dsr_pbo_report 整函数墙钟(用内存副本, 不落盘: 临时改 OUT 路径不可行,
#    这里直接调用会写 ml_dsr_pbo.json + log['dsr_pbo'], 与循环内行为一致)
snap_path = f"{D}/ml_dsr_pbo.json"
before = None
if os.path.exists(snap_path):
    with open(snap_path, encoding="utf-8") as f:
        before = json.load(f)
log2 = dict(log)
t0 = time.perf_counter()
auto._dsr_pbo_report(log2)
t_rep = time.perf_counter() - t0
print(f"[timing] _dsr_pbo_report wall: {t_rep:.2f}s (gate <=5s:"
      f" {'PASS' if t_rep <= 5 else 'FAIL'})")

# 4) ml_dsr_pbo.json 字段一致性: 用新报告与磁盘旧快照比对(除 generated_at)。
#    注意: 循环在持续追加行, 磁盘快照可能比本次 log2 旧几行, 差异若仅在
#    n_trials/rows 相关字段属正常, 需人工判读输出。
after = log2.get("dsr_pbo") or {}
if before:
    diff_keys = [k for k in set(before) | set(after)
                 if json.dumps(before.get(k), sort_keys=True, ensure_ascii=False)
                 != json.dumps(after.get(k), sort_keys=True, ensure_ascii=False)]
    print("[fields] diff keys vs disk snapshot:", diff_keys)
else:
    print("[fields] no disk snapshot to compare")
