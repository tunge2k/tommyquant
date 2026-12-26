# -*- coding: utf-8 -*-
"""issue #41 Step 1a/1c 只读诊断: toplist reason 归因 + is_st 差异 + 商誉 NULL 归属."""
import sqlite3

RES = "file:/app/data/zt_research/zt_research.db?mode=ro"
PROD = "file:/app/data/stock.db?mode=ro"


def q(db, sql, args=()):
    c = sqlite3.connect(db, uri=True)
    try:
        return c.execute(sql, args).fetchall()
    finally:
        c.close()


print("== A. zt_toplist 结构与总量 ==")
cols = [d[1] for d in q(RES, "PRAGMA table_info(zt_toplist)")]
print("columns:", cols)
tot, uniq = q(RES, "SELECT COUNT(*), COUNT(DISTINCT trade_date||'|'||ts_code) FROM zt_toplist")[0]
print(f"rows={tot} unique_keys={uniq} dup_ratio={tot/max(uniq,1):.2f}")
mn, mx = q(RES, "SELECT MIN(trade_date), MAX(trade_date) FROM zt_toplist")[0]
print(f"date_range={mn}..{mx}")

print("== B. toplist 按年 (raw vs 去重保留reason) ==")
print("year | raw_rows | raw_reason_rate | uniq_keys | dedup_rows | dedup_reason_rate")
rows = q(RES, """
WITH ranked AS (
  SELECT substr(trade_date,1,4) y, trade_date, ts_code, reason,
         ROW_NUMBER() OVER (
           PARTITION BY trade_date, ts_code
           ORDER BY CASE WHEN reason IS NOT NULL AND reason<>'' THEN 0 ELSE 1 END,
                    rowid) rn,
         MAX(CASE WHEN reason IS NOT NULL AND reason<>'' THEN 1 ELSE 0 END)
           OVER (PARTITION BY trade_date, ts_code) has_reason
  FROM zt_toplist)
SELECT y, COUNT(*), AVG(CASE WHEN reason IS NOT NULL AND reason<>'' THEN 1.0 ELSE 0 END),
       COUNT(DISTINCT trade_date||'|'||ts_code),
       SUM(CASE WHEN rn=1 THEN 1 ELSE 0 END),
       SUM(CASE WHEN rn=1 AND has_reason=1 THEN 1.0 ELSE 0 END)/
         NULLIF(SUM(CASE WHEN rn=1 THEN 1.0 ELSE 0 END),0)
FROM ranked GROUP BY y ORDER BY y""")
for r in rows:
    y, n, rr, uk, dn, dr = r
    print(f"{y} | {n} | {rr:.2%} | {uk} | {dn} | {dr:.2%}" if dr is not None
          else f"{y} | {n} | {rr:.2%} | {uk} | {dn} | n/a")

print("== C. 去重后仍无 reason 的样本 (按年取2条) ==")
miss = q(RES, """
WITH ranked AS (
  SELECT trade_date, ts_code, reason,
         ROW_NUMBER() OVER (PARTITION BY trade_date, ts_code
           ORDER BY CASE WHEN reason IS NOT NULL AND reason<>'' THEN 0 ELSE 1 END, rowid) rn
  FROM zt_toplist)
SELECT substr(trade_date,1,4), trade_date, ts_code
FROM ranked WHERE rn=1 AND (reason IS NULL OR reason='')
ORDER BY trade_date LIMIT 40""")
by_year = {}
for y, d, s in miss:
    by_year.setdefault(y, []).append(f"{d} {s}")
for y in sorted(by_year):
    print(f"{y}: {', '.join(by_year[y][:2])} (样本共{len(by_year[y])}条/截取40)")

print("== D. daily_bar stock 按年 outstanding_share/turnover ==")
for r in q(PROD, """SELECT substr(date,1,4) y, COUNT(*), COUNT(outstanding_share),
                    COUNT(turnover) FROM daily_bar WHERE asset_type='stock'
                    GROUP BY 1 ORDER BY 1"""):
    print(f"{r[0]} rows={r[1]} os={r[2]/r[1]:.2%} turn={r[3]/r[1]:.2%}")

print("== E. is_st 一致性差异按年 + 样本 ==")
tot = q(RES, """SELECT COUNT(*) FROM zt_daily_bar a JOIN zt_limit_up_events b
    ON a.symbol=b.symbol AND a.date=b.date
    WHERE a.is_st IS NOT NULL AND b.is_st IS NOT NULL""")[0][0]
dis = q(RES, """SELECT substr(a.date,1,4), COUNT(*) FROM zt_daily_bar a
    JOIN zt_limit_up_events b ON a.symbol=b.symbol AND a.date=b.date
    WHERE a.is_st<>b.is_st AND a.is_st IS NOT NULL AND b.is_st IS NOT NULL
    GROUP BY 1 ORDER BY 1""")
agree_rate = 1 - sum(x[1] for x in dis) / tot
print(f"joined={tot} disagree_total={sum(x[1] for x in dis)} agree_rate={agree_rate:.4f}")
for y, n in dis:
    print(f"  {y}: {n}")
print("差异样本 (各年最多3条, 附两表值):")
for r in q(RES, """SELECT a.symbol, a.date, a.is_st, b.is_st FROM zt_daily_bar a
    JOIN zt_limit_up_events b ON a.symbol=b.symbol AND a.date=b.date
    WHERE a.is_st<>b.is_st AND a.is_st IS NOT NULL AND b.is_st IS NOT NULL
    ORDER BY a.date LIMIT 400""")[:400]:
    pass
samples = q(RES, """SELECT substr(a.date,1,4), a.symbol, a.date, a.is_st, b.is_st
    FROM zt_daily_bar a JOIN zt_limit_up_events b ON a.symbol=b.symbol AND a.date=b.date
    WHERE a.is_st<>b.is_st AND a.is_st IS NOT NULL AND b.is_st IS NOT NULL
    ORDER BY a.date LIMIT 200""")
seen = set()
for y, sym, d, v1, v2 in samples:
    if y not in seen:
        seen.add(y)
        print(f"  {y}: {sym} {d} bar.is_st={v1} events.is_st={v2}")
    if len(seen) >= 8:
        break

print("== F. 商誉 NULL 归属 (上市前 vs 遗漏) ==")
n_total = q(PROD, "SELECT COUNT(*) FROM fundamental")[0][0]
n_null = q(PROD, "SELECT COUNT(*) FROM fundamental WHERE goodwill IS NULL")[0][0]
n_pre = q(PROD, """SELECT COUNT(*) FROM fundamental f WHERE f.goodwill IS NULL
    AND NOT EXISTS (SELECT 1 FROM daily_bar b WHERE b.symbol=f.symbol
      AND b.asset_type='stock'
      AND b.date >= f.report_date)""")[0][0]
n_ratio_null = q(PROD, "SELECT COUNT(*) FROM fundamental WHERE goodwill_ratio IS NULL")[0][0]
n_ratio_pre = q(PROD, """SELECT COUNT(*) FROM fundamental f WHERE f.goodwill_ratio IS NULL
    AND NOT EXISTS (SELECT 1 FROM daily_bar b WHERE b.symbol=f.symbol
      AND b.asset_type='stock'
      AND b.date >= f.report_date)""")[0][0]
print(f"goodwill NULL={n_null}/{n_total} 其中上市前(无后续行情)={n_pre} 上市后遗漏={n_null-n_pre}")
print(f"goodwill_ratio NULL={n_ratio_null} 其中上市前={n_ratio_pre} 上市后遗漏={n_ratio_null-n_ratio_pre}")
