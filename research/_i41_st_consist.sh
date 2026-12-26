#!/bin/sh
docker exec tommyquant python -c "
import sqlite3
c = sqlite3.connect('/app/data/zt_research/zt_research.db')
q = '''select e.is_st, b.is_st, count(*) from zt_limit_up_events e
join zt_daily_bar b on b.symbol=e.symbol and b.date=e.date
where b.is_st is not null and e.is_st is not null
group by e.is_st, b.is_st'''
for r in c.execute(q):
    print(r)
"
