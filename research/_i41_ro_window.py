# -*- coding: utf-8 -*-
"""issue #41 Step 1d: 临时只读查库窗口操作记录 (复现 #40 的 db.get_ro_conn 白名单口径)

两库表清单 + fundamental / zt_toplist 预览, 全程 mode=ro + query_only + LIMIT 200。
"""
import sqlite3

PROD = "file:/app/data/stock.db?mode=ro&immutable=0"
RES = "file:/app/data/zt_research/zt_research.db?mode=ro"


def ro(db):
    c = sqlite3.connect(db, uri=True)
    c.execute("PRAGMA query_only=ON")   # 只读护栏 (与 views/data.py 查库窗口同口径)
    return c


for name, db in (("stock.db(生产)", PROD), ("zt_research.db(研究)", RES)):
    c = ro(db)
    tabs = [t[0] for t in c.execute(
        "SELECT name FROM sqlite_master WHERE type='table' ORDER BY name")]
    print(f"== {name} 表清单 ({len(tabs)}) ==")
    print(", ".join(tabs))
    c.close()

c = ro(PROD)
print("\n== fundamental 预览 (LIMIT 5, 白名单列) ==")
cols = [d[1] for d in c.execute("PRAGMA table_info(fundamental)")][:12]
print("cols:", cols)
for r in c.execute(f"SELECT {', '.join(cols)} FROM fundamental LIMIT 5"):
    print(r)
print("\n== etf_share_daily nav 抽样 (LIMIT 3) ==")
for r in c.execute("SELECT symbol, date, nav FROM etf_share_daily "
                   "WHERE nav IS NOT NULL LIMIT 3"):
    print(r)
c.close()

c = ro(RES)
print("\n== zt_toplist 预览 (LIMIT 5) ==")
for r in c.execute("SELECT trade_date, ts_code, substr(reason,1,40) "
                   "FROM zt_toplist LIMIT 5"):
    print(r)
c.close()
print("\n[ok] 全程 query_only=ON + LIMIT 分页, 无写操作")
