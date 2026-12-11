# -*- coding: utf-8 -*-
"""两套 ETF 份额折算复权阈值触发差异统计（任务 #4 前置）

口径 A (engine/factors.py): ratio > 1.25 或 < 0.80 (|涨跌幅| > 25%)
口径 B (etf_grid.py / etf_rebalance.py): ratio < 0.4 或 > 2.5

统计: 全市场 ETF 日线中, 单日 ratio 落在两口径差异区
  (0.4, 0.8) 与 (1.25, 2.5) 的天数/标的数 —— 这些天在 A 口径被当作折算复权,
  在 B 口径被当作真实价格变动, 是跨策略不可比的最大来源。
另统计两口径各自触发的折算事件是否都能被分红调整解释(排除误判)。

用法: py -3.13 -X utf8 research/_split_threshold_stats.py [--db data/stock.db]
"""
import argparse
import sqlite3
import sys
from collections import defaultdict

import pandas as pd

ROOT = __file__.rsplit("research", 1)[0]
sys.path.insert(0, ROOT)

# 口径 A 阈值 (engine/constants.py)
A_UP, A_DOWN = 1.25, 0.80
# 口径 B 阈值 (etf_grid / etf_rebalance)
B_UP, B_DOWN = 2.5, 0.4

# 真实涨跌幅上限: ETF 与股票同为 10% (跨境 QDII 亦 10%), 超过 25% 只可能是折算/数据错误
ETF_CODE_SQL = """
    SELECT DISTINCT symbol FROM daily_bar
    WHERE (substr(symbol,1,3)='sh5' OR substr(symbol,1,4)='sz159')
"""


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--db", default=ROOT + "/data/stock.db")
    args = parser.parse_args()

    conn = sqlite3.connect(args.db)
    symbols = [r[0] for r in conn.execute(ETF_CODE_SQL).fetchall()]
    print(f"ETF 标的数: {len(symbols)}")

    # 差异区统计
    gray_low = defaultdict(list)   # ratio in (0.4, 0.8): A 复权 / B 当真实跌
    gray_high = defaultdict(list)  # ratio in (1.25, 2.5): A 复权 / B 当真实涨
    a_events = defaultdict(list)   # A 口径全部折算事件
    b_events = defaultdict(list)   # B 口径全部折算事件
    real_move = 0                  # 两口径都不触发但 |ratio-1|>10% 的真实异常(数据错误嫌疑)

    for i in range(0, len(symbols), 50):
        chunk = symbols[i:i + 50]
        ph = ",".join("?" * len(chunk))
        df = pd.read_sql_query(
            f"SELECT symbol,date,close FROM daily_bar "
            f"WHERE symbol IN ({ph}) ORDER BY symbol,date", conn, params=chunk)
        for sym, g in df.groupby("symbol", sort=False):
            g = g.sort_values("date")
            close = g["close"].to_numpy(dtype=float)
            ratio = close[1:] / close[:-1]
            dates = g["date"].to_numpy()
            for k, r in enumerate(ratio):
                if not (r > 0) or not pd.notna(r):
                    continue
                d = str(dates[k + 1])[:10]
                if A_UP < r or r < A_DOWN:
                    a_events[sym].append((d, round(float(r), 4)))
                if B_UP < r or r < B_DOWN:
                    b_events[sym].append((d, round(float(r), 4)))
                if B_DOWN < r < A_DOWN:
                    gray_low[sym].append((d, round(float(r), 4)))
                if A_UP < r < B_UP:
                    gray_high[sym].append((d, round(float(r), 4)))
                if 0.9 < r < 1.1:
                    pass
                elif not (A_UP < r or r < A_DOWN) and abs(r - 1) > 0.10:
                    real_move += 1
    conn.close()

    n_a = sum(len(v) for v in a_events.values())
    n_b = sum(len(v) for v in b_events.values())
    n_gl = sum(len(v) for v in gray_low.values())
    n_gh = sum(len(v) for v in gray_high.values())
    print(f"\n口径 A (>{A_UP}/<{A_DOWN}) 触发折算事件: {n_a} 天 / "
          f"{sum(1 for v in a_events.values() if v)} 只")
    print(f"口径 B (> {B_UP}/<{B_DOWN}) 触发折算事件: {n_b} 天 / "
          f"{sum(1 for v in b_events.values() if v)} 只")
    print(f"差异区 (0.4,0.8)  A 当折算/B 当真实跌: {n_gl} 天 / "
          f"{sum(1 for v in gray_low.values() if v)} 只")
    print(f"差异区 (1.25,2.5) A 当折算/B 当真实涨: {n_gh} 天 / "
          f"{sum(1 for v in gray_high.values() if v)} 只")
    print(f"两口径都不触发但 |ratio-1|>10%: {real_move} 天 (数据错误嫌疑)")

    print("\n-- 差异区明细 (最多各 30 条) --")
    for tag, store in (("跌 (0.4,0.8)", gray_low), ("涨 (1.25,2.5)", gray_high)):
        rows = []
        for sym, evs in store.items():
            for d, r in evs:
                rows.append((sym, d, r))
        rows.sort(key=lambda x: x[1])
        print(f"\n[{tag}] 共 {len(rows)} 条")
        for sym, d, r in rows[:30]:
            print(f"  {sym} {d} ratio={r}")

    print("\n-- A 独有折算事件 (B 不触发) 样本 --")
    only_a = {s: v for s, v in a_events.items()
              if not any(e[0] in {x[0] for x in b_events.get(s, [])} for e in v)}
    cnt = sum(len(v) for v in only_a.values())
    print(f"A 独有事件: {cnt} 天 / {len(only_a)} 只")
    for s, evs in list(only_a.items())[:10]:
        print(f"  {s}: {evs[:5]}")

    # 导出供 NAS 全量复核
    out = ROOT + "/research/_split_threshold_stats.csv"
    rows = []
    for sym in set(a_events) | set(b_events) | set(gray_low) | set(gray_high):
        for d, r in a_events.get(sym, []):
            rows.append({"symbol": sym, "date": d, "ratio": r, "zone": "A_only"})
        for d, r in b_events.get(sym, []):
            rows.append({"symbol": sym, "date": d, "ratio": r, "zone": "B_only"})
        for d, r in gray_low.get(sym, []):
            rows.append({"symbol": sym, "date": d, "ratio": r, "zone": "gray_down"})
        for d, r in gray_high.get(sym, []):
            rows.append({"symbol": sym, "date": d, "ratio": r, "zone": "gray_up"})
    pd.DataFrame(rows).to_csv(out, index=False, encoding="utf-8-sig")
    print(f"\n明细已导出: {out}")


if __name__ == "__main__":
    main()
