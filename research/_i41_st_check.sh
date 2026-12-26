#!/bin/sh
docker exec tommyquant python -c "import sqlite3; c=sqlite3.connect('/app/data/zt_research/zt_research.db'); tot=c.execute('select count(*) from zt_limit_up_events').fetchone()[0]; st=c.execute('select count(*) from zt_limit_up_events where is_st=1').fetchone()[0]; print('total', tot, 'is_st=1', st, 'rate', round(st/tot*100,2))"
