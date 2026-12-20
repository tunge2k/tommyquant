# -*- coding: utf-8 -*-
"""issue #29 容器探针（只读）: 磁盘/数据集占用/自动循环/参照臂结果口径。"""
import glob
import json
import os

D = "/app/data/zt_research"

print("== disk ==")
for ln in os.popen("df -h /app/data").read().strip().splitlines()[-1:]:
    print(ln)

print("== top parquet ==")
parqs = sorted(glob.glob(f"{D}/*.parquet"), key=os.path.getsize, reverse=True)
for p in parqs[:10]:
    mb = os.path.getsize(p) / 1e6
    meta = p.replace(".parquet", ".meta.json")
    m = {}
    if os.path.exists(meta):
        try:
            m = json.load(open(meta, encoding="utf-8"))
        except Exception as e:
            m = {"err": str(e)}
    print(f"{os.path.basename(p):<55} {mb:8.0f}MB lv={m.get('logic_ver')} "
          f"w={m.get('window')} lb={m.get('label')} fs={m.get('featset')} "
          f"up={m.get('up')} dn={m.get('dn')} purge={m.get('purge')}")

print("== auto loop proc ==")
found = False
for pid in os.listdir("/proc"):
    if not pid.isdigit():
        continue
    try:
        cl = open(f"/proc/{pid}/cmdline", "rb").read().decode("utf-8", "replace")
    except Exception:
        continue
    if "zt_ml_auto" in cl:
        print(pid, cl.replace("\0", " "))
        found = True
print("LOOP_RUNNING" if found else "LOOP_NOT_RUNNING")

print("== auto.json ==")
try:
    a = json.load(open(f"{D}/ml_tb_auto.json", encoding="utf-8"))
    print("status=", a.get("status"), "| current=", a.get("current_tag"),
          "| msg=", str(a.get("message"))[:120])
except Exception as e:
    print("read fail:", e)

print("== ref arm: w5_u9_d6_triple_v2 ==")
for name in ("ml_tb_result_w5_u9_d6_triple_v2.json",
             "ml_tb_result_w5_u11_d7_triple_v2.json"):
    p = f"{D}/{name}"
    if not os.path.exists(p):
        print(name, "MISSING")
        continue
    d = json.load(open(p, encoding="utf-8"))
    o, s, sg = d.get("overall") or {}, d.get("sim") or {}, d.get("sim_gated") or {}
    print(f"{name}: phase={d.get('phase')} ver={d.get('label_logic_ver')} "
          f"cost={d.get('cost')} fill={d.get('fill_mode')} "
          f"w={d.get('window')} up={d.get('up')} dn={d.get('dn')} fs={d.get('featset')} "
          f"saved={d.get('saved_at')}")
    print(f"  overall: ic={o.get('ic_mean')} icir={o.get('ic_ir')} "
          f"pos={o.get('ic_pos_ratio')} mono={o.get('decile_monotonic')} "
          f"top5x={o.get('top5_excess')} days={o.get('days')}")
    print(f"  sim_gated: ann={sg.get('annual_return')} exc={sg.get('excess_annual')} "
          f"exc_pool={sg.get('excess_pool_annual')} dd={sg.get('max_drawdown')} "
          f"wr={sg.get('win_rate')} to={sg.get('turnover_annual')} "
          f"tr={sg.get('trades')} gate={sg.get('gate')} topn={d.get('top_n')} "
          f"pos={sg.get('target_pos')} mh={sg.get('min_hold')}")
    print(f"  sim keys gate/topn in sim_gated: gate={sg.get('gate')} "
          f"entry_rank={sg.get('entry_rank')} rotate={sg.get('rotate')}")

print("== champion result w10_u20_d10_triple_v2 ==")
p = f"{D}/ml_tb_result_w10_u20_d10_triple_v2.json"
d = json.load(open(p, encoding="utf-8"))
o, s, sg = d.get("overall") or {}, d.get("sim") or {}, d.get("sim_gated") or {}
print(f"phase={d.get('phase')} ver={d.get('label_logic_ver')} cost={d.get('cost')} "
      f"fill={d.get('fill_mode')} w={d.get('window')} up={d.get('up')} "
      f"dn={d.get('dn')} fs={d.get('featset')} saved={d.get('saved_at')}")
print(f"  overall: ic={o.get('ic_mean')} icir={o.get('ic_ir')} mono={o.get('decile_monotonic')}")
print(f"  sim_gated: ann={sg.get('annual_return')} exc={sg.get('excess_annual')} "
      f"exc_pool={sg.get('excess_pool_annual')} dd={sg.get('max_drawdown')} "
      f"wr={sg.get('win_rate')} gate={sg.get('gate')}")
print(f"  years={len(d.get('years') or {})}")

print("== sr0 ==")
try:
    print(json.load(open(f"{D}/ml_dsr_pbo.json", encoding="utf-8")))
except Exception as e:
    print("read fail:", e)

print("== dataset for w5_u9_d6_triple_v2 / champion ==")
for t in ("w5_u9_d6_triple_v2", "w10_u20_d10_triple_v2"):
    dp = f"{D}/ml_tb_dataset_{t}.parquet"
    mp = f"{D}/ml_tb_dataset_{t}.meta.json"
    print(t, "dataset:", os.path.exists(dp), "meta:", os.path.exists(mp),
          f"{os.path.getsize(dp)/1e6:.0f}MB" if os.path.exists(dp) else "")
print("PROBE_DONE")
