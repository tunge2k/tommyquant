# -*- coding: utf-8 -*-
"""issue #41 诊断三: nav 覆盖结构 + 商誉 NULL 上市前/退市后/遗漏 三分类."""
import sqlite3

PROD = "file:/app/data/stock.db?mode=ro"


def q(sql, args=()):
    c = sqlite3.connect(PROD, uri=True)
    try:
        return c.execute(sql, args).fetchall()
    finally:
        c.close()


print("== H. etf_share_daily nav 覆盖结构 ==")
n_sym, n_sym_nav = q("SELECT COUNT(DISTINCT symbol), "
                     "COUNT(DISTINCT CASE WHEN nav IS NOT NULL THEN symbol END) "
                     "FROM etf_share_daily")[0]
print(f"distinct_symbols={n_sym} symbols_with_nav={n_sym_nav}")
print("有 nav 标的的按年 nav 覆盖:")
for r in q("""SELECT substr(date,1,4) y, COUNT(*), COUNT(nav),
              COUNT(DISTINCT CASE WHEN nav IS NOT NULL THEN symbol END)
              FROM etf_share_daily GROUP BY 1 ORDER BY 1"""):
    print(f"  {r[0]} rows={r[1]} nav={r[2]} ({r[2]/r[1]:.2%}) nav_symbols={r[3]}")
mn, mx = q("SELECT MIN(date), MAX(date) FROM etf_share_daily WHERE nav IS NOT NULL")[0]
print(f"nav 日期范围: {mn}..{mx}")

print("== I. 商誉 NULL 三分类 (上市前 / 在市遗漏 / 退市后) ==")
print("goodwill | goodwill_ratio | total")
for col in ("goodwill", "goodwill_ratio"):
    pre, post, miss = q(f"""WITH fb AS (SELECT symbol, MIN(date) f, MAX(date) l
            FROM daily_bar WHERE asset_type='stock' GROUP BY symbol)
        SELECT
          SUM(CASE WHEN f.report_date < fb.f THEN 1 ELSE 0 END),
          SUM(CASE WHEN fb.l IS NOT NULL AND f.report_date > fb.l THEN 1 ELSE 0 END),
          SUM(CASE WHEN f.report_date >= fb.f AND (fb.l IS NULL OR f.report_date <= fb.l)
              THEN 1 ELSE 0 END)
        FROM fundamental f LEFT JOIN fb ON fb.symbol=f.symbol
        WHERE f.{col} IS NULL""")[0]
    tot = q(f"SELECT COUNT(*) FROM fundamental WHERE {col} IS NULL")[0][0]
    print(f"  {col}: NULL={tot} 上市前={pre} 在市遗漏={miss} 退市后={post}")
