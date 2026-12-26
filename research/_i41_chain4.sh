#!/bin/sh
# issue #41 chain4: 容器重建撞车后补跑（nav 续补 → 商誉 → diag1 → audit 重跑）
H=/volume1/docker/limit-up-hunter
L=$H/data/zt_research/i41_task4.log
echo "[$(date '+%F %T')] chain4 启动" >> $L
ls -la $H/research/_i41_goodwill_year.py $H/research/_i41_diag1.py $H/research/_i40_audit.py >> $L 2>&1

# 1. nav 续补 (backfill_etf_nav 按 stale 判定自动跳过已补标的, 剩 ~250 只)
echo "[$(date '+%F %T')] nav 续补开始" >> $L
docker exec tommyquant python -X utf8 -c "
import sys; sys.path.insert(0, '/app')
import data_manager as dm
r = dm.backfill_etf_nav(max_symbols=0, progress_cb=lambda i, n, m: print(f'{i}/{n} {m}', flush=True) if i % 20 == 0 else None)
print('nav result:', r, flush=True)
" >> $L 2>&1
echo "[$(date '+%F %T')] nav 续补 rc=$?" >> $L

# 2. 商誉按年拆分 + is_st 一致率复核
docker cp $H/research/_i41_goodwill_year.py tommyquant:/app/research/_i41_goodwill_year.py >> $L 2>&1
docker exec tommyquant python -X utf8 /app/research/_i41_goodwill_year.py >> $L 2>&1
docker cp $H/research/_i41_diag1.py tommyquant:/app/research/_i41_diag1.py >> $L 2>&1
docker exec tommyquant python -X utf8 /app/research/_i41_diag1.py >> $L 2>&1

# 3. audit 重跑 (目标 exit=0)
echo "[$(date '+%F %T')] _i40_audit.py 重跑" >> $L
docker cp $H/research/_i40_audit.py tommyquant:/app/research/_i40_audit.py >> $L 2>&1
docker exec tommyquant python -X utf8 /app/research/_i40_audit.py --json > $H/data/zt_research/i40_audit_i41.json 2>&1
echo "[$(date '+%F %T')] _i40_audit.py exit=$?" >> $L
tail -c 2000 $H/data/zt_research/i40_audit_i41.json >> $L
echo "" >> $L
echo "[$(date '+%F %T')] chain4 完成" >> $L
