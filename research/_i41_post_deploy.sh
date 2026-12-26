#!/bin/sh
# issue #41 部署后 NAS 任务: events 重建(is_st 修复) → nav 深补(长任务) → 商誉按年拆分 → 审计重跑
H=/volume1/docker/limit-up-hunter
L=$H/data/zt_research/i41_task.log
docker cp $H/research/_i41_post_deploy.sh tommyquant:/app/research/_i41_post_deploy.sh 2>/dev/null
echo "[$(date '+%F %T')] i41 任务启动" >> $L

# 1. zt_limit_up_events 重建 (is_st 日期格式修复后重算, 1997-2026 全量)
echo "[$(date '+%F %T')] events 重建开始" >> $L
docker exec tommyquant python -X utf8 /app/zt_events.py >> $L 2>&1
echo "[$(date '+%F %T')] events 重建 rc=$?" >> $L

# 1.5 fundamental_ext 全量取数 (PIT 修正版 + 6 组字段, ~4113 标的 × 2 请求, 约 45 分钟)
echo "[$(date '+%F %T')] fund_ext 全量开始" >> $L
docker exec tommyquant python -X utf8 /app/research/_i41_fund_ext.py >> $L 2>&1
echo "[$(date '+%F %T')] fund_ext 全量 rc=$?" >> $L
docker exec tommyquant python -X utf8 /app/research/_i41_fund_ext.py --report >> $L 2>&1

# 2. nav 深补 (max_symbols=0 不限批次, ~1013 标的 × ~85 页 × 0.6s 限速, 预计 15h)
echo "[$(date '+%F %T')] nav 深补开始" >> $L
docker exec tommyquant python -X utf8 -c "
import sys; sys.path.insert(0, '/app')
import data_manager as dm
r = dm.backfill_etf_nav(max_symbols=0, progress_cb=lambda i, n, m: print(f'{i}/{n} {m}', flush=True) if i % 20 == 0 else None)
print('nav result:', r, flush=True)
" >> $L 2>&1
echo "[$(date '+%F %T')] nav 深补 rc=$?" >> $L

# 3. 商誉在市遗漏按年拆分 (归因留档) + is_st 一致率复核
docker cp $H/research/_i41_goodwill_year.py tommyquant:/app/research/_i41_goodwill_year.py
docker exec tommyquant python -X utf8 /app/research/_i41_goodwill_year.py >> $L 2>&1
docker exec tommyquant python -X utf8 /app/research/_i41_diag1.py >> $L 2>&1

# 4. nav 补完后重跑 #40 审计 (目标 exit=0)
echo "[$(date '+%F %T')] _i40_audit.py 重跑" >> $L
docker cp $H/research/_i40_audit.py tommyquant:/app/research/_i40_audit.py
docker exec tommyquant python -X utf8 /app/research/_i40_audit.py --json > $H/data/zt_research/i40_audit_i41.json 2>&1
echo "[$(date '+%F %T')] _i40_audit.py exit=$?" >> $L
tail -c 2000 $H/data/zt_research/i40_audit_i41.json >> $L
echo "" >> $L
echo "[$(date '+%F %T')] i41 任务全部完成" >> $L
