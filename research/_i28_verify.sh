#!/bin/sh
cd /app
D=/app/data/zt_research
echo "== A1: configs(1) 默认无 cont =="
python - <<'EOF'
import zt_ml_auto as z
print("LABEL_MODES=", z.LABEL_MODES)
print("configs(1) labels=", sorted({c["label"] for c in z.configs(1)}))
EOF
echo "== A1b: 显式开关可复现 cont =="
ZT_ML_LABEL_MODES="cont triple" python - <<'EOF'
import zt_ml_auto as z
print("LABEL_MODES=", z.LABEL_MODES)
print("configs(1) labels=", sorted({c["label"] for c in z.configs(1)}))
EOF
echo "== A2/A3/A4: 主 KPI 选择 + 徽标 + 证伪判定 =="
python - <<'EOF'
import os, json
import ml_monitor as m
d = m._research_dir()
names = [n for n in os.listdir(d)
         if n.startswith("ml_tb_result") and n.endswith(".json")]
names.sort(key=lambda n: os.path.getmtime(os.path.join(d, n)), reverse=True)
cands = []
for n in names:
    try:
        cands.append((n, json.load(open(os.path.join(d, n), encoding="utf-8"))))
    except Exception:
        pass
main = m._pick_main_result(cands)
mr = dict(cands).get(main) or {}
print("picked:", main, "| label=", mr.get("label"), "| mode=", mr.get("mode"))
print("cont_v1 refuted:", m._is_refuted(dict(cands).get("ml_tb_result_w20_u9_d6_cont_v1.json") or {}, "ml_tb_result_w20_u9_d6_cont_v1.json"))
bdg = m._caliber_badge(mr, main, mr.get("sim") or {})
print("badge keys:", {k: bdg.get(k) for k in ("label","featset","target_mode","excess_annual","excess_pool_annual","benchmark_annual","benchmark_pool_annual")})
EOF
echo "== A5: auto.json message + champion md5 =="
python - <<'EOF'
import json
d = json.load(open('/app/data/zt_research/ml_tb_auto.json'))
print("status=", d.get("status"), "| message=", repr(d.get("message")))
EOF
md5sum $D/ml_tb_champion.json
echo "== loop proc =="
for p in /proc/[0-9]*; do
  c=$(tr '\0' ' ' < $p/cmdline 2>/dev/null)
  case "$c" in *zt_ml_auto*) echo "${p#/proc/}: $c";; esac
done
echo I28_VERIFY_DONE
