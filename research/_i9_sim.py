# -*- coding: utf-8 -*-
"""容器: 重跑 sim(gate=False/True) 生成带 flows 的结果 JSON, 并插桩验证现金流闭合."""
import json

import pandas as pd

import os as _os, sys as _sys
_sys.path.insert(0, _os.path.dirname(_os.path.abspath(__file__)))
import zt_ml_tb as tb

tb.sim(gate=False)
tb.sim(gate=True)

with open(tb.RESULT, encoding="utf-8") as f:
    d = json.load(f)
print("\n==== flows 闭合验证 ====", flush=True)
for key in ("sim", "sim_gated"):
    s = d.get(key) or {}
    flows = s.get("flows") or []
    if not flows:
        print(key, "NO FLOWS")
        continue
    cash = 1e6
    diffs = []
    for i, f in enumerate(flows):
        if f["side"] == "buy":
            cash -= f["notional"] + f["fee"]
        else:
            cash += f["notional"] - f["fee"]
        diffs.append((abs(cash - f["cash_after"]), i))
    efp = tb.EQUITY.replace(".csv", "_gated.csv" if key == "sim_gated" else ".csv")
    eqv = float(pd.read_csv(efp)["equity"].iloc[-1])
    nb = sum(1 for f in flows if f["side"] == "buy")
    ns = len(flows) - nb
    diffs.sort(reverse=True)
    print(f"{key}: buys={nb} sells={ns} trades={s['trades']} "
          f"flows_count={s.get('flows_count')} "
          f"closure_err={cash - eqv:+.4f} max_row_diff={diffs[0][0]:.4f}@row{diffs[0][1]}")
    for md, mi in diffs[:3]:
        fr = flows[mi]
        print("  worst:", {k: fr.get(k) for k in
                           ("side", "sym", "date", "notional", "fee", "cash_after")})
print("I9_SIM_ALL_DONE", flush=True)
