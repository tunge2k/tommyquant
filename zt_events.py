# -*- coding: utf-8 -*-
"""涨停事件表构建（阶段 2·第一步）

数据源: zt_daily_bar（1990-2026 全历史含退市股）、zt_stk_limit（2011+ 官方涨跌停价）、
       zt_namechange（历史 ST 区间）、zt_daily_basic（流通市值）、zt_suspend（停复牌）
产出:   zt_limit_up_events（涨停事件表）、zt_market_daily（每日涨停家数/最高连板）

口径:
- 标的: 沪深主板 + 科创板（zt_backfill 入库时已过滤）
- 涨停: 收盘价触及涨停价（容差 0.0051 元），官方 up_limit 优先，2011 前按规则计算
- 涨跌幅: 主板 10%、科创板 20%、主板 ST 2026-07-06 前 5%
- 一字板: 开高低收四价合一；不可成交 = 开盘价即涨停价（买不进）
- 起点 1997-01-01（1996-12-16 涨跌停制度确立，更早无限制）
- streak: 截至当日连续涨停天数（按交易日历连续计算）

用法: python zt_events.py build   # 重建事件表
      python zt_events.py stats   # 打印分布
"""
from __future__ import annotations

import os
import sqlite3
import sys
import time

import numpy as np
import pandas as pd

DB = os.environ.get("ZT_DB_PATH") or "/app/data/zt_research/zt_research.db"
TOL = 0.0051
ST_CHANGE_DATE = "2026-07-06"
START_DATE = "1997-01-01"
STAR_PREFIX = ("688", "689")

DDL = """
DROP TABLE IF EXISTS zt_limit_up_events;
CREATE TABLE zt_limit_up_events (
    symbol      TEXT NOT NULL,
    date        TEXT NOT NULL,
    preclose    REAL,
    up_limit    REAL,
    open        REAL,
    high        REAL,
    low         REAL,
    close       REAL,
    volume      REAL,
    amount      REAL,
    turnover    REAL,
    circ_mv     REAL,
    pct_chg     REAL,
    is_st       INTEGER,
    board       TEXT,
    limit_pct   REAL,
    is_one_price INTEGER,
    is_tradable INTEGER,
    streak      INTEGER,
    PRIMARY KEY (symbol, date)
);
CREATE INDEX IF NOT EXISTS idx_lue_date ON zt_limit_up_events(date);
CREATE INDEX IF NOT EXISTS idx_lue_symbol ON zt_limit_up_events(symbol, date);
DROP TABLE IF EXISTS zt_market_daily;
CREATE TABLE zt_market_daily (
    date       TEXT PRIMARY KEY,
    up_count   INTEGER,
    max_streak INTEGER,
    star_count INTEGER,
    st_count   INTEGER
);
"""


def conn():
    c = sqlite3.connect(DB, timeout=180)
    c.execute("PRAGMA journal_mode=WAL")
    c.execute("PRAGMA synchronous=NORMAL")
    return c


def load_st_periods(c):
    """历史 ST 区间: symbol -> (start, end)

    issue #41: zt_namechange 日期是 Tushare 原始 YYYYMMDD, zt_daily_bar 是
    YYYY-MM-DD, 旧实现直接字符串比较 —— 同年段 start<=date 恒 False ('0'>'-')
    漏标 ST, 同年段 date<=end 恒 True ('-'<'0') 摘帽后仍标 ST。两个方向的
    差异合计 15,011 行 (94.26% 一致率的主因)。这里统一归一成 ISO 再比较。
    """
    df = pd.read_sql(
        "SELECT symbol, start_date, end_date, name FROM zt_namechange "
        "WHERE name LIKE '%ST%'", c)
    if df.empty:
        return pd.DataFrame(columns=["symbol", "start", "end"])

    def _iso(v):
        s = str(v or "").strip()
        if len(s) == 8 and s.isdigit():
            return f"{s[:4]}-{s[4:6]}-{s[6:]}"
        if len(s) == 10 and s[4] == "-":
            return s
        return None

    df["start"] = df["start_date"].map(_iso).fillna("1900-01-01")
    df["end"] = df["end_date"].map(_iso).fillna("9999-12-31")
    return df[["symbol", "start", "end"]]


def year_events(c, year, st_all):
    """单年度涨停事件 (向量化)"""
    y0, y1 = f"{year}-01-01", f"{year}-12-31"
    bars = pd.read_sql(
        "SELECT symbol, date, open, high, low, close, preclose, volume, amount, "
        "turn, pct_chg FROM zt_daily_bar WHERE date BETWEEN ? AND ?",
        c, params=(y0, y1))
    if bars.empty:
        return pd.DataFrame()

    # 官方涨跌停价 (2011+)
    lim = pd.read_sql(
        "SELECT symbol, date, up_limit FROM zt_stk_limit WHERE date BETWEEN ? AND ?",
        c, params=(y0, y1))
    bars = bars.merge(lim, on=["symbol", "date"], how="left")

    # ST 标记
    st_y = st_all[(st_all["start"] <= f"{year}-12-31") &
                  (st_all["end"] >= f"{year}-01-01")]
    if not st_y.empty:
        m = bars[["symbol", "date"]].merge(st_y, on="symbol", how="inner")
        m["hit"] = (m["start"] <= m["date"]) & (m["date"] <= m["end"])
        st_days = m[m["hit"]][["symbol", "date"]].drop_duplicates()
        bars["is_st"] = bars.set_index(["symbol", "date"]).index.isin(
            st_days.set_index(["symbol", "date"]).index).astype(int)
    else:
        bars["is_st"] = 0

    # 涨跌幅规则
    prefix = bars["symbol"].str[2:5]
    board = np.where(prefix.isin(STAR_PREFIX), "star", "main")
    base = np.where(board == "star", 0.20, 0.10)
    st_main = (bars["is_st"] == 1) & (board == "main") & (bars["date"] < ST_CHANGE_DATE)
    pct = np.where(st_main, 0.05, base)

    prev = bars["preclose"].to_numpy(dtype=float)
    calc_up = np.floor(prev * (1 + pct) * 100 + 0.5) / 100
    up = bars["up_limit"].to_numpy(dtype=float)
    up = np.where(np.isfinite(up) & (up > 0), up, calc_up)

    close = bars["close"].to_numpy(dtype=float)
    openp = bars["open"].to_numpy(dtype=float)
    high = bars["high"].to_numpy(dtype=float)
    low = bars["low"].to_numpy(dtype=float)
    ok = (np.isfinite(up) & (up > 0) & np.isfinite(close) &
          (np.abs(close - up) <= TOL))
    bars = bars[ok].copy()
    if bars.empty:
        return bars
    bars["up_limit"] = up[ok]
    bars["limit_pct"] = pct[ok]
    bars["board"] = board[ok]
    bars["is_one_price"] = (high[ok] - low[ok] <= 1e-4).astype(int)
    bars["is_tradable"] = (~(np.abs(openp[ok] - up[ok]) <= TOL)).astype(int)
    return bars[["symbol", "date", "preclose", "up_limit", "open", "high", "low",
                 "close", "volume", "amount", "turn", "pct_chg", "is_st", "board",
                 "limit_pct", "is_one_price", "is_tradable"]]


def build():
    t0 = time.time()
    c = conn()
    c.executescript(DDL)
    st_all = load_st_periods(c)
    print(f"ST 区间 {len(st_all)} 条", flush=True)

    total = 0
    ins_cols = ["symbol", "date", "preclose", "up_limit", "open", "high", "low",
                "close", "volume", "amount", "turnover", "circ_mv", "pct_chg",
                "is_st", "board", "limit_pct", "is_one_price", "is_tradable"]
    ins_sql = (f"INSERT OR REPLACE INTO zt_limit_up_events ({','.join(ins_cols)}) "
               f"VALUES ({','.join('?' * len(ins_cols))})")
    for year in range(1997, 2027):
        df = year_events(c, year, st_all)
        if df.empty:
            continue
        basic = pd.read_sql(
            "SELECT symbol, date, circ_mv, turnover_rate FROM zt_daily_basic "
            "WHERE date BETWEEN ? AND ?", c,
            params=(f"{year}-01-01", f"{year}-12-31"))
        if not basic.empty:
            df = df.merge(basic, on=["symbol", "date"], how="left")
            df["turn"] = df["turn"].fillna(df["turnover_rate"])
        else:
            df["circ_mv"] = np.nan
        df = df.rename(columns={"turn": "turnover"})
        c.executemany(ins_sql, df[ins_cols].itertuples(index=False, name=None))
        total += len(df)
        print(f"{year}: {len(df)} 事件 (累计 {total})", flush=True)
        c.commit()

    print("计算涨停连板高度...", flush=True)
    add_streak(c)
    print("汇总每日市场情绪...", flush=True)
    build_market_daily(c)
    c.close()
    print(f"完成, 用时 {time.time()-t0:.0f}s", flush=True)


def add_streak(c):
    """按交易日历连续计算连板高度"""
    cal = [r[0] for r in c.execute("SELECT DISTINCT date FROM zt_daily_bar ORDER BY date")]
    idx = {d: i for i, d in enumerate(cal)}
    rows = c.execute("SELECT symbol, date FROM zt_limit_up_events "
                     "ORDER BY symbol, date").fetchall()
    out = []
    last_sym, last_i, streak = None, -10, 0
    for sym, d in rows:
        i = idx[d]
        if sym == last_sym and i == last_i + 1:
            streak += 1
        else:
            streak = 1
        out.append((streak, sym, d))
        last_sym, last_i = sym, i
    c.executemany("UPDATE zt_limit_up_events SET streak=? WHERE symbol=? AND date=?", out)
    c.commit()
    print(f"  连板高度已更新 {len(out)} 条", flush=True)


def build_market_daily(c):
    c.execute("DELETE FROM zt_market_daily")
    c.execute("""
        INSERT INTO zt_market_daily (date, up_count, max_streak, star_count, st_count)
        SELECT date, COUNT(*), MAX(streak),
               SUM(CASE WHEN board='star' THEN 1 ELSE 0 END),
               SUM(CASE WHEN is_st=1 THEN 1 ELSE 0 END)
        FROM zt_limit_up_events GROUP BY date
    """)
    c.commit()


def stats():
    c = conn()
    n, d0, d1 = c.execute("SELECT COUNT(*), MIN(date), MAX(date) FROM zt_limit_up_events").fetchone()
    print(f"涨停事件: {n} 条, {d0} ~ {d1}")
    print("按年份:")
    for r in c.execute("SELECT substr(date,1,4) y, COUNT(*) FROM zt_limit_up_events "
                       "GROUP BY y ORDER BY y"):
        print(f"  {r[0]}: {r[1]}")
    print("按板块:", c.execute("SELECT board, COUNT(*) FROM zt_limit_up_events "
                            "GROUP BY board").fetchall())
    print("一字板占比:", c.execute("SELECT AVG(is_one_price), AVG(is_tradable) "
                              "FROM zt_limit_up_events").fetchone())
    print("连板高度分布:", c.execute("SELECT streak, COUNT(*) FROM zt_limit_up_events "
                               "WHERE streak<=5 GROUP BY streak ORDER BY streak").fetchall())
    print("最高连板:", c.execute("SELECT MAX(streak) FROM zt_limit_up_events").fetchone())
    print("每日涨停家数区间:", c.execute(
        "SELECT MIN(up_count), MAX(up_count), AVG(up_count) FROM zt_market_daily").fetchone())
    print("市场日数:", c.execute("SELECT COUNT(*) FROM zt_market_daily").fetchone())
    c.close()


if __name__ == "__main__":
    cmd = sys.argv[1] if len(sys.argv) > 1 else "build"
    {"build": build, "stats": stats}.get(cmd, lambda: print(__doc__))()
