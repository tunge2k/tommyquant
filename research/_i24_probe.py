# -*- coding: utf-8 -*-
"""issue #24 Step 0: 结构探查(只读) —— years 年度字段 / sim 字段 / dsr_pbo 基线。"""
import json

D = "/app/data/zt_research"
d = json.load(open(f"{D}/ml_tb_result_i24_a0.json", encoding="utf-8"))
print("years.2014 =", json.dumps(d["years"]["2014"], ensure_ascii=False)[:900])
print()
print("sim keys =", sorted(d["sim"].keys()))
print()
print("sim =", json.dumps({k: v for k, v in d["sim"].items()
                           if not isinstance(v, (list, dict))}, ensure_ascii=False))
print()
print("sim.exit_breakdown =", json.dumps(d["sim"].get("exit_breakdown"), ensure_ascii=False))
print("overall =", json.dumps(d["overall"], ensure_ascii=False))
print("event_study =", json.dumps(d.get("event_study"), ensure_ascii=False)[:600])
print("importance(top15) =", json.dumps(d.get("importance"), ensure_ascii=False)[:800])
try:
    r = json.load(open(f"{D}/ml_dsr_pbo.json", encoding="utf-8"))
    print()
    print("dsr_pbo n_trials =", r.get("n_trials"), "sr0 =", r.get("expected_max_sharpe"),
          "pbo =", json.dumps(r.get("pbo"), ensure_ascii=False)[:200])
except Exception as e:
    print("dsr_pbo read fail:", e)
