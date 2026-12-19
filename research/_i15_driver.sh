#!/bin/sh
# issue #15: v3 vs v5 同标签同窗口对照（冠军标签参数 w10_u20_d10_triple, 真实成本口径）
# 顺序: v3 build→train→sim, 再 v5 build→train→sim; 全程日志落盘
cd /app
D=/app/data/zt_research
export ZT_DB_PATH=$D/zt_research.db
export ZT_ML_WINDOW=10
export ZT_ML_LABEL=triple
export ZT_ML_UP=0.20
export ZT_ML_DN=0.10
for FS in v3 v5; do
  echo "=== $FS build 开始 $(date '+%F %T') ==="
  ZT_ML_TAG=c15_$FS ZT_ML_FEATSET=$FS python -m research.zt_ml_tb build \
    > $D/i15_build_$FS.log 2>&1 || { echo "$FS build FAILED"; exit 1; }
  echo "=== $FS train 开始 $(date '+%F %T') ==="
  ZT_ML_TAG=c15_$FS ZT_ML_FEATSET=$FS python -m research.zt_ml_tb train \
    > $D/i15_train_$FS.log 2>&1 || { echo "$FS train FAILED"; exit 1; }
  echo "=== $FS sim 开始 $(date '+%F %T') ==="
  ZT_ML_TAG=c15_$FS ZT_ML_FEATSET=$FS python -m research.zt_ml_tb sim \
    > $D/i15_sim_$FS.log 2>&1 || { echo "$FS sim FAILED"; exit 1; }
  echo "=== $FS 完成 $(date '+%F %T') ==="
done
echo ALL_DONE
