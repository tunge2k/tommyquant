# -*- coding: utf-8 -*-
"""issue #34 P1: 回填 daily_bar 的换手率/流通股本 (最近 N 个交易日)。

口径 (与训练源一致, 已实测校验):
    turnover(小数) = volume(股) / outstanding_share(股)
    outstanding_share 取该标的最近一个非空值 (股本变动频率极低),
    股票池内缺失时用研究库 zt_daily_basic.circ_mv(万元) / 当日收盘价 反推。
只填空值 (turnover/outstanding_share IS NULL), 已有非空值不动。

用法 (容器内):
    python -X utf8 research/i34_repair_turnover.py [days=250] [--dry]
"""
from __future__ import annotations

import os
import sqlite3
import sys
import time

STOCK_DB = os.environ.get("STOCK_DB") or "/app/data/stock.db"
ZT_DB = os.environ.get("ZT_DB_PATH") or "/app/data/zt_research/zt_research.db"
REPORT = "/app/data/zt_research/i34_turnover_repair.json"


def _log(msg: str) -> None:
    print(time.strftime("%H:%M:%S ") + msg, flush=True)


def float_shares_map(s: sqlite3.Connection, z: sqlite3.Connection) -> tuple[dict, dict]:
    """{symbol: 流通股本(股)}: 生产库最近非空值优先, 研究库 circ_mv/close 兜底"""
    out = {}
    rows = s.execute(
        "SELECT b.symbol, b.outstanding_share FROM daily_bar b "
        "JOIN (SELECT symbol, MAX(date) md FROM daily_bar "
        "      WHERE outstanding_share IS NOT NULL GROUP BY symbol) x "
        "  ON b.symbol = x.symbol AND b.date = x.md")
    for sym, sh in rows:
        if sh and sh > 0:
            out[sym] = float(sh)
    src = {"stock": len(out), "research": 0}
    try:
        dmax = z.execute("SELECT MAX(date) FROM zt_daily_basic WHERE circ_mv>0").fetchone()[0]
        rows = z.execute(
            "SELECT s.symbol, s.circ_mv, b.close FROM zt_daily_basic s "
            "JOIN zt_daily_bar b ON b.symbol=s.symbol AND b.date=s.date "
            "WHERE s.date=? AND s.circ_mv>0 AND b.close>0", (dmax,))
        for sym, mv, close in rows:
            if sym in out:
                continue
            sh = float(mv) * 1e4 / float(close)
            if sh > 0:
                out[sym] = sh
                src["research"] += 1
        src["research_date"] = dmax
    except Exception as e:
        print(f"  研究库兜底不可用: {e}", flush=True)
        src["research_date"] = None
    return out, src


def coverage(s: sqlite3.Connection, dates: list[str]) -> dict:
    """股票口径覆盖率 (ETF 无换手/股本口径, 不计入)"""
    q = "SELECT COUNT(*) n, SUM(turnover IS NOT NULL) t, " \
        "SUM(outstanding_share IS NOT NULL) o FROM daily_bar " \
        "WHERE date >= ? AND date <= ? AND asset_type='stock'"
    n, t, o = s.execute(q, (dates[0], dates[-1])).fetchone()
    return {"rows": n, "turn_cov": (t or 0) / n if n else 0.0,
            "os_cov": (o or 0) / n if n else 0.0}


def main() -> None:
    days = 250
    dry = "--dry" in sys.argv
    for a in sys.argv[1:]:
        if a.isdigit():
            days = int(a)
    s = sqlite3.connect(STOCK_DB, timeout=300)
    s.execute("PRAGMA journal_mode=WAL")
    s.execute("PRAGMA synchronous=NORMAL")
    z = sqlite3.connect(f"file:{ZT_DB}?mode=ro", uri=True, timeout=120)
    dates = [r[0] for r in s.execute(
        "SELECT DISTINCT date FROM daily_bar ORDER BY date DESC LIMIT ?", (days,))]
    dates.sort()
    before = coverage(s, dates)
    _log(f"区间 {dates[0]}~{dates[-1]} ({len(dates)} 天) 回填前: "
         f"换手 {before['turn_cov']:.2%} / 股本 {before['os_cov']:.2%}")

    shares, src = float_shares_map(s, z)
    z.close()
    _log(f"流通股本来源: 生产库 {src['stock']} 只 + 研究库 {src['research']} 只 "
         f"(研究库日期 {src.get('research_date')})")

    total = 0
    for i, d in enumerate(dates, 1):
        rows = s.execute(
            "SELECT symbol, volume FROM daily_bar "
            "WHERE date=? AND (turnover IS NULL OR outstanding_share IS NULL) "
            "AND volume > 0", (d,)).fetchall()
        upd = []
        for sym, vol in rows:
            sh = shares.get(sym)
            if not sh:
                continue
            t = float(vol) / sh
            if 0 <= t <= 1:
                upd.append((sh, t, sym, d))
        if upd and not dry:
            s.executemany(
                "UPDATE daily_bar SET outstanding_share=?, turnover=? "
                "WHERE symbol=? AND date=?", upd)
            s.commit()
        total += len(upd)
        if i % 25 == 0 or i == len(dates):
            _log(f"[{i}/{len(dates)}] {d} 累计回填 {total} 行")

    after = coverage(s, dates)
    s.close()
    print(f"回填后: 换手 {after['turn_cov']:.2%} / 股本 {after['os_cov']:.2%} "
          f"(区间 {after['rows']} 行) | 写入 {total} 行"
          + (" [dry]" if dry else ""), flush=True)
    import json
    with open(REPORT, "w", encoding="utf-8") as f:
        json.dump({"days": len(dates), "start": dates[0], "end": dates[-1],
                   "before": before, "after": after, "rows_filled": total,
                   "shares_src": src, "dry": dry,
                   "updated_at": time.strftime("%Y-%m-%d %H:%M:%S")},
                  f, ensure_ascii=False, indent=1)


if __name__ == "__main__":
    main()