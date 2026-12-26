# -*- coding: utf-8 -*-
"""issue #41 Step 1c 诊断二: is_st 差异用 zt_namechange 仲裁 + 商誉 NULL 按年拆分."""
import sqlite3

RES = "file:/app/data/zt_research/zt_research.db?mode=ro"
PROD = "file:/app/data/stock.db?mode=ro"


def q(db, sql, args=()):
    c = sqlite3.connect(db, uri=True)
    try:
        return c.execute(sql, args).fetchall()
    finally:
        c.close()


print("== E2. is_st 差异方向分布 ==")
for r in q(RES, """SELECT a.is_st, b.is_st, COUNT(*) FROM zt_daily_bar a
        JOIN zt_limit_up_events b ON a.symbol=b.symbol AND a.date=b.date
        WHERE a.is_st<>b.is_st AND a.is_st IS NOT NULL AND b.is_st IS NOT NULL
        GROUP BY 1,2"""):
    print(f"bar={r[0]} events={r[1]}: {r[2]} 行")

print("== E3. 差异样本仲裁: namechange 是否有该标的 ST 段 ==")
c = sqlite3.connect(RES, uri=True)
samples = c.execute("""SELECT a.symbol, a.date, a.is_st, b.is_st
    FROM zt_daily_bar a JOIN zt_limit_up_events b ON a.symbol=b.symbol AND a.date=b.date
    WHERE a.is_st<>b.is_st AND a.is_st IS NOT NULL AND b.is_st IS NOT NULL
    ORDER BY RANDOM() LIMIT 300""").fetchall()
c.close()
import collections
cat = collections.Counter()
examples = {}
for sym, d, v1, v2 in samples:
    segs = q(RES, "SELECT start_date, end_date, name FROM zt_namechange "
                  "WHERE symbol=? ORDER BY start_date", (sym,))
    st_segs = [s for s in segs if "ST" in (s[2] or "")]
    dnum = d.replace("-", "")
    in_st = any(s[0] <= dnum <= (s[1] or "99999999") for s in st_segs
                if s[0] and len(s[0]) == 8)
    near = any(abs(int(s[0][:8] if s[0] and len(s[0]) == 8 else 0) -
                   int(dnum)) <= 45 for s in st_segs if s[0] and len(s[0]) == 8)
    if v1 == 0 and v2 == 1:
        if in_st:
            k = "bar漏标(区间内应ST)"
        elif near:
            k = "边界±45天"
        elif st_segs:
            k = "日期外(namechange有段但不覆盖该日)"
        else:
            k = "namechange无ST段"
    else:
        k = f"bar=1_events=0"
    cat[k] += 1
    examples.setdefault(k, f"{sym} {d} bar={v1} events={v2} "
                          f"段数={len(st_segs)} 段首尾={st_segs[:3]}")
for k, n in cat.most_common():
    print(f"  {k}: {n}/300  例: {examples.get(k)}")

print("== F2. 商誉/比率 NULL 按年拆分 (生产库 fundamental) ==")
print("year | rows | goodwill_null | ratio_null")
for r in q(PROD, """SELECT substr(report_date,1,4) y, COUNT(*),
        SUM(CASE WHEN goodwill IS NULL THEN 1 ELSE 0 END),
        SUM(CASE WHEN goodwill_ratio IS NULL THEN 1 ELSE 0 END)
        FROM fundamental GROUP BY 1 ORDER BY 1"""):
    print(f"{r[0]} | {r[1]} | {r[2]} | {r[3]}")

print("== F3. 2016起 ratio 仍 NULL 的样本 ==")
for r in q(PROD, """SELECT symbol, report_date FROM fundamental
        WHERE goodwill_ratio IS NULL AND report_date >= '20160101'
        ORDER BY report_date LIMIT 20"""):
    print(" ", r)

print("== G. toplist 每键重复次数分布 ==")
for r in q(RES, """SELECT cnt, COUNT(*) FROM (
        SELECT trade_date||'|'||ts_code k, COUNT(*) cnt FROM zt_toplist
        GROUP BY k) GROUP BY cnt ORDER BY cnt"""):
    print(f"  重复{r[0]}次: {r[1]} 个键")
