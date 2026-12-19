#!/bin/sh
# issue #24 Step 0: 训练目标与评估同源 A/B 四臂（NAS 容器, 独立 tag, 不动冠军）
# 统一锁定口径: LABEL_LOGIC_VER=4 / FILL_MODE=barrier / COST 默认系统真实费率(不设 ZT_ML_COST)
#                UP=0.10 DN=0.06 WINDOW=5 FEATSET=v1 FIRST_TEST_YEAR=2014 EMBARGO=默认(=WINDOW=5)
#                —— 除标签 env 外全部走 config 默认值, 不做任何覆盖。
# 硬约束: 不写 ml_tb_champion.json / ml_tb_auto.json; 前后 md5 留证; 磁盘 gate >=6G。
cd /app
D=/app/data/zt_research
export ZT_DB_PATH=$D/zt_research.db

# 1) 等 #15 驱动跑完, 避免训练资源争抢
while ! grep -q ALL_DONE $D/i15_driver.log 2>/dev/null; do sleep 60; done
echo "i15 done, start i24 $(date '+%F %T')"

# 2) 冠军/自动状态基线 + 磁盘 gate
md5sum $D/ml_tb_champion.json $D/ml_tb_auto.json > $D/i24_md5_before.txt
DISK=$(df -k /app | awk 'NR==2{print int($4/1024/1024)}')
echo "disk_free=${DISK}G $(date '+%F %T')"
if [ "$DISK" -lt 6 ]; then echo "DISK GATE FAIL (<6G)"; exit 1; fi

run_arm() {
  TAG=$1; shift
  echo "=== $TAG build 开始 $(date '+%F %T') ==="
  env ZT_ML_TAG=i24_$TAG "$@" python -m research.zt_ml_tb build \
    > $D/i24_${TAG}_build.log 2>&1 || { echo "$TAG build FAILED"; exit 1; }
  echo "=== $TAG train 开始 $(date '+%F %T') ==="
  env ZT_ML_TAG=i24_$TAG "$@" python -m research.zt_ml_tb train \
    > $D/i24_${TAG}_train.log 2>&1 || { echo "$TAG train FAILED"; exit 1; }
  echo "=== $TAG sim 开始 $(date '+%F %T') ==="
  env ZT_ML_TAG=i24_$TAG "$@" python -m research.zt_ml_tb sim \
    > $D/i24_${TAG}_sim.log 2>&1 || { echo "$TAG sim FAILED"; exit 1; }
  echo "=== $TAG 完成 $(date '+%F %T') ==="
}

# A0 基线: cont = max_ret（现状错配口径）
run_arm a0 ZT_ML_LABEL=cont
# A1 主假设: triple = ret_tb, 与 _alpha_metrics/sim 同源
run_arm a1 ZT_ML_LABEL=triple
# A2: 到期 cl_ret>=0.05 二分类（variant 优先于 target_mode, 不设 TARGET_MODE）
run_arm a2 ZT_ML_LABEL_VARIANT=ret5_net_close
# A3: triple + 当日截面 rank 目标, 抗极值
run_arm a3 ZT_ML_LABEL=triple ZT_ML_TARGET_MODE=cs_rank

md5sum $D/ml_tb_champion.json $D/ml_tb_auto.json > $D/i24_md5_after.txt
echo "I24_STEP0_ALL_DONE $(date '+%F %T')"
