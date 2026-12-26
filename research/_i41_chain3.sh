#!/bin/sh
# issue #41 chain3: fund_ext 全量重跑（修复进度表崩溃后; 断点续传跳过已完成 120 只）
H=/volume1/docker/limit-up-hunter
L=$H/data/zt_research/i41_task3.log
echo "[$(date '+%F %T')] chain3 启动" >> $L
docker cp $H/research/_i41_fund_ext.py tommyquant:/app/research/_i41_fund_ext.py >> $L 2>&1
docker exec tommyquant python -X utf8 /app/research/_i41_fund_ext.py >> $L 2>&1
echo "[$(date '+%F %T')] fund_ext 全量 rc=$?" >> $L
docker exec tommyquant python -X utf8 /app/research/_i41_fund_ext.py --report >> $L 2>&1
echo "[$(date '+%F %T')] chain3 完成" >> $L
