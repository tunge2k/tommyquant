# i43 Step3 A/B 基线: 旧代码(当前镜像)对 scratch tag i43ab 跑单配置 sim
set -e
echo "== feat/oos/lbl 文件清点 =="
docker exec tommyquant sh -c 'ls -lh /app/data/zt_research/ml_tb_feat*.parquet 2>/dev/null | tail -5; ls -lh /app/data/zt_research/ml_tb_oos_*triple_v2.parquet 2>/dev/null | head -5'
docker exec tommyquant sh -c '
D=/app/data/zt_research
TAG_SRC=w10_u20_d10_triple_v2
ls -lh $D/ml_tb_oos_${TAG_SRC}.parquet $D/ml_tb_lbl_${TAG_SRC}.parquet $D/ml_tb_feat_v2.parquet
ln -f $D/ml_tb_oos_${TAG_SRC}.parquet  $D/ml_tb_oos_i43ab.parquet
ln -f $D/ml_tb_lbl_${TAG_SRC}.parquet  $D/ml_tb_lbl_i43ab.parquet
rm -f $D/ml_tb_result_i43ab.json
echo '{}' > $D/ml_tb_result_i43ab.json
echo "== 基线 sim (旧代码) 开始 =="
'
time docker exec tommyquant env \
  ZT_ML_TAG=i43ab ZT_ML_WINDOW=10 ZT_ML_UP=20 ZT_ML_DN=10 ZT_ML_LABEL=triple \
  ZT_ML_FEATSET=v2 ZT_ML_TOPN=3 ZT_ML_GATE=0.90 ZT_ML_MINHOLD=3 ZT_ML_BUFFER=2 \
  ZT_ML_POS=0.9 ZT_ML_EXIT=fixed ZT_ML_ROTATE=0 ZT_ML_TP=0.0 \
  ZT_ML_FILL_MODE=barrier ZT_ML_LIMIT_FILTER=0 \
  python3 -c "
import sys, time
sys.path.insert(0, '/app')
t0=time.time()
from research.zt_ml_tb import sim as S
S.sim(True); S.sim(False)
print(f'BASELINE_TOTAL {time.time()-t0:.1f}s')
"
docker exec tommyquant sh -c '
D=/app/data/zt_research
cp $D/ml_tb_result_i43ab.json $D/ml_tb_result_i43ab_base.json
python3 - <<EOF
import json
r = json.load(open("/app/data/zt_research/ml_tb_result_i43ab_base.json"))
for k in ("sim_gated", "sim"):
    m = r.get(k) or {}
    print(k, "annual=", m.get("annual_return"), "excess=", m.get("excess_annual"),
          "mdd=", m.get("max_drawdown"), "turnover=", m.get("turnover_annual"),
          "trades=", m.get("trades"), "daily=", m.get("daily_mean_ret"))
EOF
echo "== 基线完成 =="
'
