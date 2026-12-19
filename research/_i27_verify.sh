#!/bin/sh
# issue #27 容器侧验收驱动（独立 tag 产物, 不覆盖 i24s1_feat_*; 不动冠军/研究循环）
cd /app
D=/app/data/zt_research
export ZT_DB_PATH=$D/zt_research.db

# 1) 冠军/自动状态基线（部署后即时）
md5sum $D/ml_tb_champion.json $D/ml_tb_auto.json > $D/i27_md5_before.txt
echo "== md5 before =="; cat $D/i27_md5_before.txt

# 2) 验收2: 注释同步检查
echo "== comments check =="
grep -n "共线剔除标准" research/zt_ml_tb/train.py
grep -n "ICIR" research/zt_ml_tb/train.py | grep "入模门槛" 
sed -n '677,679p' research/zt_ml_tb/train.py
grep -c "0.9" research/zt_ml_tb/train.py

# 3) 验收4: 生产代码无改动（features.py/build.py 与 main 基线一致性由本地 git 证明; 容器侧验证 compileall）
python -m compileall -q research/zt_ml_tb/train.py research/zt_ml_tb/features.py research/zt_ml_tb/build.py && echo COMPILEALL_OK

# 4) 验收3: 容器内跑 issue24 单测（14 项）
python -m unittest tests.test_ml_issue24 -v 2>&1 | tail -4

# 5) 验收1: 重跑 v8_rel 筛选表（新字段 icir_threshold; 独立输出文件, 不覆盖旧产物）
echo "== feat rerun start $(date '+%F %T') =="
ZT_ML_TAG=i24s1_v8_rel ZT_ML_FEAT_CHECK="rel_strength_20,rel_strength_60,ind_mom_20" \
  python -m research.zt_ml_tb feat > $D/i27_feat_v8.log 2>&1
echo "feat exit=$?"
python - <<'EOF'
import json
new = json.load(open('/app/data/zt_research/ml_feature_ic_i24s1_v8_rel.json'))
old = json.load(open('/app/data/zt_research/i24s1_feat_v8.json'))
print("top keys:", sorted(k for k in new if k != "factors"))
print("icir_threshold:", new.get("icir_threshold"),
      "ic_threshold:", new.get("ic_threshold"),
      "corr_threshold:", new.get("corr_threshold"))
same = all(new["factors"][f][k] == old["factors"][f][k]
           for f in old["factors"] for k in old["factors"][f])
print("factors_identical_vs_i24s1:", same, "| factor names:", list(new["factors"]))
for f, m in new["factors"].items():
    print(f"  {f}: IC {m['ic_ret']} ICIR {m['icret_ir']} enabled {m['enabled']} {m['note']}")
EOF

# 6) 验收5: 冠军 md5 前后 + 研究循环状态
md5sum $D/ml_tb_champion.json $D/ml_tb_auto.json > $D/i27_md5_after.txt
echo "== md5 after =="; cat $D/i27_md5_after.txt
diff $D/i27_md5_before.txt $D/i27_md5_after.txt && echo MD5_UNCHANGED || echo "MD5_CHANGED(auto.json 若研究循环在跑属预期, 看 champion 行)"
python - <<'EOF'
import json
d = json.load(open('/app/data/zt_research/ml_tb_auto.json'))
st = d.get("status", d)
for k in ("running", "cycle", "round", "stage", "updated", "updated_at"):
    if isinstance(st, dict) and k in st:
        print("loop", k, "=", st[k])
print("paused flag:", __import__('os').path.exists('/app/data/zt_research/ml_tb_paused'))
EOF
echo I27_VERIFY_DONE
