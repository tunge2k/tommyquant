# -*- coding: utf-8 -*-
"""issue #41 Step 1a: zt_toplist 去重 (保留含 reason 行) + 唯一索引, 一次性执行."""
import sqlite3
import time

DB = "/app/data/zt_research/zt_research.db"
c = sqlite3.connect(DB, timeout=60)
c.execute("PRAGMA busy_timeout=60000")
t0 = time.time()
tot, uniq = c.execute("SELECT COUNT(*), COUNT(DISTINCT trade_date||'|'||ts_code) "
                      "FROM zt_toplist").fetchone()
print(f"去重前: rows={tot} unique={uniq}")

# 每键保留一行: 含 reason 的行优先, 再取 rowid 最小
c.execute("""
DELETE FROM zt_toplist WHERE rowid NOT IN (
  SELECT rowid FROM (
    SELECT rowid, trade_date, ts_code, reason,
           ROW_NUMBER() OVER (
             PARTITION BY trade_date, ts_code
             ORDER BY CASE WHEN reason IS NOT NULL AND reason<>'' THEN 0 ELSE 1 END,
                      rowid) rn
    FROM zt_toplist) WHERE rn=1)""")
c.commit()
n_after = c.execute("SELECT COUNT(*) FROM zt_toplist").fetchone()[0]
print(f"去重后: rows={n_after} (删除 {tot-n_after} 行, 用时 {time.time()-t0:.0f}s)")

# 唯一索引 (与 zt_backfill.DDL 的 uq_toplist_key 同名, INSERT OR REPLACE 幂等)
c.execute("CREATE UNIQUE INDEX IF NOT EXISTS uq_toplist_key "
          "ON zt_toplist(trade_date, ts_code)")
c.commit()
print("唯一索引 uq_toplist_key 已建")

# 验证: reason 非空率 (整体 + 按年最低)
n, nr = c.execute("SELECT COUNT(*), COUNT(reason) FROM zt_toplist").fetchone()
print(f"reason 非空率: {nr}/{n} = {nr/n:.4%}")
worst = c.execute("""
  SELECT y, SUM(CASE WHEN reason IS NOT NULL AND reason<>'' THEN 1.0 END)/COUNT(*)
  FROM (SELECT substr(trade_date,1,4) y, reason FROM zt_toplist)
  GROUP BY y ORDER BY 2 LIMIT 3""").fetchall()
print("按年最低 3:", worst)
c.close()
