#!/bin/sh
echo "== task3 (fund_ext) =="; tail -5 /volume1/docker/limit-up-hunter/data/zt_research/i41_task3.log
echo "== task (nav) =="; tail -3 /volume1/docker/limit-up-hunter/data/zt_research/i41_task.log
echo "== fund_ext rows =="; docker exec tommyquant python -c "import sqlite3; c=sqlite3.connect('/app/data/zt_research/zt_research.db'); print(c.execute('select count(*), count(distinct symbol) from fundamental_ext').fetchone())"
