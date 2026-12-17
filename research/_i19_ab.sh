#!/bin/sh
# issue #19 阶段二/三 A/B 矩阵（基线 = w10_u20_d10_triple_v2 VER=4, 已完成）
# 纪律: 不改默认冠军; 每臂 holdout 只终判一次; 产物全部走新 TAG, 不覆盖基线
cd /app || exit 1
export ZT_DB_PATH=/app/data/zt_research/zt_research.db
export ZT_ML_FILL_MODE=barrier
export ZT_ML_COST_SENS=0.00064,0.002
D=/app/data/zt_research
BASE=w10_u20_d10_triple_v2
DS=$D/ml_tb_dataset_$BASE.parquet
COMMON="ZT_ML_WINDOW=10 ZT_ML_LABEL=triple ZT_ML_FEATSET=v2 ZT_ML_UP=0.20 ZT_ML_DN=0.10"

# ---- 臂A: POS_CAP=1 高位过滤（分数不变, 仅 sim 进场过滤; 复用基线 OOS=holdout 段）----
LOGA=$D/i19_ab_pcap.log
echo "=== A pcap sim start $(date) ===" > "$LOGA"
cp "$D/ml_tb_oos_$BASE.parquet" "$D/ml_tb_oos_w10t2_pcap.parquet" >> "$LOGA" 2>&1
# sim() 向既有 RESULT 追加字段: 先复制基线 holdout RESULT 作骨架
cp "$D/ml_tb_result_$BASE.json" "$D/ml_tb_result_w10t2_pcap.json" >> "$LOGA" 2>&1
env ZT_ML_TAG=w10t2_pcap ZT_ML_DATA="$DS" ZT_ML_POS_CAP=1 $COMMON \
  python -u -m research.zt_ml_tb sim >> "$LOGA" 2>&1
RA=$?
echo "A rc=$RA" >> "$LOGA"
cp "$D/ml_tb_result_w10t2_pcap.json" "$D/ml_tb_result_w10t2_pcap_holdout.json" >> "$LOGA" 2>&1

# ---- 臂B/C: 标签变体（复用基线数据集, 不重建; max_ret/pos60 列已存在）----
run_variant() {
  T=$1; V=$2
  LOG=$D/i19_ab_$T.log
  echo "=== $T($V) train start $(date) ===" > "$LOG"
  env ZT_ML_TAG="$T" ZT_ML_DATA="$DS" ZT_ML_LABEL_VARIANT="$V" $COMMON \
    python -u -m research.zt_ml_tb train >> "$LOG" 2>&1 || { echo "FAIL train $T" >> "$LOG"; return 1; }
  env ZT_ML_TAG="$T" ZT_ML_DATA="$DS" ZT_ML_LABEL_VARIANT="$V" $COMMON \
    python -u -m research.zt_ml_tb sim >> "$LOG" 2>&1 || { echo "FAIL sim $T" >> "$LOG"; return 1; }
  cp "$D/ml_tb_result_$T.json" "$D/ml_tb_result_${T}_wf.json" || return 1
  env ZT_ML_TAG="$T" ZT_ML_DATA="$DS" ZT_ML_LABEL_VARIANT="$V" $COMMON \
    python -u -m research.zt_ml_tb holdout >> "$LOG" 2>&1 || { echo "FAIL holdout $T" >> "$LOG"; return 1; }
  env ZT_ML_TAG="$T" ZT_ML_DATA="$DS" ZT_ML_LABEL_VARIANT="$V" $COMMON \
    python -u -m research.zt_ml_tb sim >> "$LOG" 2>&1 || { echo "FAIL sim2 $T" >> "$LOG"; return 1; }
  cp "$D/ml_tb_result_$T.json" "$D/ml_tb_result_${T}_holdout.json" || return 1
  echo "=== $T DONE $(date) ===" >> "$LOG"
  return 0
}
run_variant w10t2_maxreal ret5_max_real
RB=$?
run_variant w10t2_posbucket pos_bucket_rank
RC=$?
echo "AB_DONE ra=$RA rb=$RB rc=$RC $(date)" > "$D/i19_ab_done.flag"
