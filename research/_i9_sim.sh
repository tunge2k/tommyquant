#!/bin/sh
cd /app
export ZT_ML_TAG=w30_u20_d10_triple_v1 ZT_ML_WINDOW=30 ZT_ML_UP=0.2 ZT_ML_DN=0.1
export ZT_ML_LABEL=triple ZT_ML_FEATSET=v1 ZT_ML_EXIT=fixed ZT_ML_ROTATE=0 ZT_ML_TP=0
export ZT_ML_PHASE=val
python _i9_sim.py > /app/data/zt_research/i9_sim.log 2>&1
echo "I9_DONE rc=$? $(date)" >> /app/data/zt_research/i9_sim.log
