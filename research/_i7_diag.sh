#!/bin/sh
cd /app
export ZT_ML_TAG=w30_u20_d10_triple_v1 ZT_ML_WINDOW=30 ZT_ML_UP=0.2 ZT_ML_DN=0.1
export ZT_ML_LABEL=triple ZT_ML_FEATSET=v1 ZT_ML_EXIT=fixed ZT_ML_ROTATE=0 ZT_ML_TP=0
export ZT_ML_PHASE=val
echo "I7_DIAG_START $(date)" > /app/data/zt_research/i7_diag.log
python _i7_diag.py >> /app/data/zt_research/i7_diag.log 2>&1
echo "I7_DIAG_DONE rc=$? $(date)" >> /app/data/zt_research/i7_diag.log
