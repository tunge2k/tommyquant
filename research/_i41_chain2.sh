#!/bin/sh
# issue #41 chain2: 补齐容器缺文件后, 重跑 events 重建 + fund_ext 全量（与 nav 深补并行, 写不同库）
H=/volume1/docker/limit-up-hunter
L=$H/data/zt_research/i41_task2.log
echo "[$(date '+%F %T')] chain2 启动" >> $L
grep -c TUSHARE_TOKEN $H/data/zt_research/.env >> $L 2>&1
docker cp $H/zt_events.py tommyquant:/app/zt_events.py >> $L 2>&1
docker cp $H/research/_i41_fund_ext.py tommyquant:/app/research/_i41_fund_ext.py >> $L 2>&1
if ! docker exec tommyquant test -f /app/.env; then
  docker cp $H/data/zt_research/.env tommyquant:/app/.env >> $L 2>&1
  echo "[$(date '+%F %T')] 已补 /app/.env" >> $L
fi
echo "[$(date '+%F %T')] events 重建开始" >> $L
docker exec tommyquant python -X utf8 /app/zt_events.py >> $L 2>&1
echo "[$(date '+%F %T')] events 重建 rc=$?" >> $L
echo "[$(date '+%F %T')] fund_ext 全量开始" >> $L
docker exec tommyquant python -X utf8 /app/research/_i41_fund_ext.py >> $L 2>&1
echo "[$(date '+%F %T')] fund_ext 全量 rc=$?" >> $L
docker exec tommyquant python -X utf8 /app/research/_i41_fund_ext.py --report >> $L 2>&1
echo "[$(date '+%F %T')] chain2 完成" >> $L
