# -*- coding: utf-8 -*-
"""issue #41: 商誉在市遗漏按年拆分 (归因: 上市前/在市遗漏/退市后 × 按年)."""
import sqlite3

PROD = "file:/app/data/stock.db?mode=ro"
c = sqlite3.connect(PROD, uri=True)
print("year | rows | goodwill_null_pre | goodwill_null_miss | ratio_null_pre | ratio_null_miss")
for r in c.execute("""
WITH fb AS (SELECT symbol, MIN(date) f, MAX(date) l
    FROM daily_bar WHERE asset_type='stock' GROUP BY symbol)
SELECT substr(f.report_date,1,4) y, COUNT(*),
  SUM(CASE WHEN f.goodwill IS NULL AND f.report_date < fb.f THEN 1 ELSE 0 END),
  SUM(CASE WHEN f.goodwill IS NULL AND f.report_date >= fb.f
      AND (fb.l IS NULL OR f.report_date <= fb.l) THEN 1 ELSE 0 END),
  SUM(CASE WHEN f.goodwill_ratio IS NULL AND f.report_date < fb.f THEN 1 ELSE 0 END),
  SUM(CASE WHEN f.goodwill_ratio IS NULL AND f.report_date >= fb.f
      AND (fb.l IS NULL OR f.report_date <= fb.l) THEN 1 ELSE 0 END)
FROM fundamental f LEFT JOIN fb ON fb.symbol=f.symbol
GROUP BY 1 ORDER BY 1"""):
    print(f"{r[0]} | {r[1]} | {r[2]} | {r[3]} | {r[4]} | {r[5]}")
c.close()
