#!/bin/sh
echo "== fix verify: etf_ext_stats =="
docker exec tommyquant python -c "import sys; sys.path.insert(0,'/app'); from etf_store import etf_ext_stats; s=etf_ext_stats(); print('nav_rate=', s['nav_rate'], 'nav_bars=', s['nav_bars'], 'share_bars=', s['share_bars'])"
echo "== cp'd files survived? =="
docker exec tommyquant sh -c "ls /app/zt_events.py /app/research/_i41_fund_ext.py /app/.env 2>&1"
echo "== nav process alive? =="
docker exec tommyquant python -c "
import os
ns = [p for p in os.listdir('/proc') if p.isdigit()]
cmds = []
for p in ns:
    try:
        with open(f'/proc/{p}/cmdline') as f:
            cmds.append(f.read().replace(chr(0),' ').strip())
    except Exception: pass
hits = [c for c in cmds if 'backfill' in c or 'data_manager' in c]
print('procs:', len(cmds), 'nav hits:', hits if hits else '无（已被容器重建杀掉）')"
echo "== nav log last =="
tail -2 /volume1/docker/limit-up-hunter/data/zt_research/i41_task.log
