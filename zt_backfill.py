# -*- coding: utf-8 -*-
"""涨停事件研究 · 阶段1 数据补全脚本 (v2: Tushare 按交易日批量拉取)

子命令:
  bars     全历史日线 (Tushare pro.daily 按日, 1990-今, 含退市股) -> zt_daily_bar
  basic    换手率/市值 (Tushare daily_basic 按日) -> 更新 zt_daily_bar.turn + zt_daily_basic
  limits   涨跌停价 (stk_limit 2011-今) + 名称变更 (namechange, 推历史ST) -> zt_stk_limit/zt_namechange
  ann      依次跑 forecast/express/suspend/toplist
  forecast 业绩预告 (forecast_vip 按报告期) -> zt_forecast
  express  业绩快报 (express 按报告期) -> zt_express
  express_yoy 业绩快报同比 (东财 stock_yjkb_em 回填, Tushare 不回 yoy)
  suspend  停复牌 (suspend_d 按年) -> zt_suspend
  toplist  龙虎榜 (top_list 按交易日) -> zt_toplist
  is_st    按 zt_namechange 区间回填 zt_daily_bar.is_st (0/1, issue #40 P0-2)
  verify   与独立来源交叉验证收盘价 (默认对比生产库 stock.db; ZT_REF_DB=baostock 走在线)
  stats    各表行数与日期覆盖汇总

要点:
- 全部写 data/stock.db 的 zt_* 独立表, 不触碰生产 daily_bar;
- 断点续传: zt_day_progress(dataset, date) 记录已完成日, 重跑自动跳过;
- 单位统一: vol(手)->股 ×100, amount(千元)->元 ×1000, 与 baostock 口径一致;
- preclose 即交易所口径前收 (除权日为除权后前收), 涨停价=round(preclose×(1+pct))。
"""
from __future__ import annotations

import os
import sqlite3
import sys
import time

BASE = os.path.dirname(os.path.abspath(__file__))
# 研究库独立于生产 stock.db; NAS 上脚本与库同放 data/zt_research/
def _default_db() -> str:
    """容器内研究库在 data/zt_research/ 子目录; 本地旧布局直接放 data/ 下"""
    sub = os.path.join(BASE, "data", "zt_research", "zt_research.db")
    return sub if os.path.exists(sub) else os.path.join(BASE, "data", "zt_research.db")


DB_PATH = os.environ.get("ZT_DB_PATH") or _default_db()

MAIN_STAR_PREFIXES = ("600", "601", "603", "605", "000", "001", "002", "003",
                      "688", "689")
START_DAY = "19901219"   # 上证指数首个交易日
SLEEP = 0.30             # Tushare 限频缓冲 (~170次/分钟)


def get_conn() -> sqlite3.Connection:
    conn = sqlite3.connect(DB_PATH, timeout=120)
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("PRAGMA synchronous=NORMAL")
    return conn


def get_pro():
    import tushare as ts
    from dotenv import load_dotenv
    # 依次尝试: 脚本目录 .env / 项目根 .env / 容器 /app/.env
    for p in (os.path.join(BASE, ".env"),
              os.path.join(BASE, "..", "..", ".env"),
              "/app/.env"):
        if os.path.exists(p):
            load_dotenv(p)
            break
    return ts.pro_api(os.environ["TUSHARE_TOKEN"])


def ts_to_symbol(ts_code: str) -> str:
    num, ex = ts_code.split(".")
    return ex.lower() + num


def in_scope(symbol: str) -> bool:
    return symbol[2:5] in MAIN_STAR_PREFIXES


DDL = """
CREATE TABLE IF NOT EXISTS zt_daily_bar (
    symbol   TEXT NOT NULL,
    date     TEXT NOT NULL,
    open REAL, high REAL, low REAL, close REAL, preclose REAL,
    volume REAL, amount REAL, turn REAL, pct_chg REAL,
    is_st INTEGER,          -- issue #40 P0-2: namechange 区间推导 (0/1), 旧库 ALTER 补列
    PRIMARY KEY (symbol, date)
);
CREATE INDEX IF NOT EXISTS idx_ztbar_date ON zt_daily_bar(date);
CREATE TABLE IF NOT EXISTS zt_daily_basic (
    symbol TEXT NOT NULL, date TEXT NOT NULL,
    turnover_rate REAL, volume_ratio REAL, pe_ttm REAL, pb REAL,
    total_mv REAL, circ_mv REAL,
    PRIMARY KEY (symbol, date)
);
CREATE TABLE IF NOT EXISTS zt_stk_limit (
    symbol TEXT NOT NULL, date TEXT NOT NULL,
    up_limit REAL, down_limit REAL,
    PRIMARY KEY (symbol, date)
);
CREATE TABLE IF NOT EXISTS zt_namechange (
    symbol TEXT, start_date TEXT, end_date TEXT, name TEXT
);
CREATE TABLE IF NOT EXISTS zt_stock_list (
    symbol TEXT PRIMARY KEY, name TEXT, ipo_date TEXT, out_date TEXT, status INTEGER
);
CREATE TABLE IF NOT EXISTS zt_forecast (
    ts_code TEXT, ann_date TEXT, end_date TEXT, type TEXT,
    p_change_min REAL, p_change_max REAL,
    net_profit_min REAL, net_profit_max REAL, summary TEXT, change_reason TEXT,
    PRIMARY KEY (ts_code, ann_date, end_date, type)
);
CREATE TABLE IF NOT EXISTS zt_express (
    ts_code TEXT, ann_date TEXT, end_date TEXT,
    revenue REAL, operate_profit REAL, n_income REAL,
    revenue_yoy REAL, n_income_yoy REAL,
    PRIMARY KEY (ts_code, ann_date, end_date)
);
CREATE TABLE IF NOT EXISTS zt_suspend (
    ts_code TEXT, trade_date TEXT, suspend_type TEXT, suspend_timing TEXT,
    PRIMARY KEY (ts_code, trade_date, suspend_type, suspend_timing)
);
CREATE TABLE IF NOT EXISTS zt_toplist (
    trade_date TEXT, ts_code TEXT, name TEXT, close REAL, pct_change REAL,
    turnover_rate REAL, amount REAL, l_sell REAL, l_buy REAL, l_amount REAL,
    net_amount REAL, net_rate REAL, amount_rate REAL, float_values REAL,
    reason TEXT
);
CREATE INDEX IF NOT EXISTS idx_toplist_date ON zt_toplist(trade_date);
-- issue #41: 历史多轮重拉(清进度未删旧行)造成 5 倍重复 (1,173,583 行 /
-- 234,159 唯一键)。唯一键 + INSERT OR REPLACE 使重拉幂等, 防重复再犯;
-- 建索引前须先去重 (保留含 reason 行), 由 NAS 一次性脚本完成。
CREATE UNIQUE INDEX IF NOT EXISTS uq_toplist_key ON zt_toplist(trade_date, ts_code);
CREATE TABLE IF NOT EXISTS zt_day_progress (
    dataset TEXT NOT NULL, day TEXT NOT NULL, rows INTEGER,
    updated_at TEXT, PRIMARY KEY (dataset, day)
);
"""


def _n(x):
    """sqlite 兼容化: None/NaN → None; numpy 数值 → python 原生; 字符串原样。

    旧版对不可 float 化的值一律返回 None —— '000001.SZ' → None、
    '20100428' → 20100428.0, 导致事件表 ts_code 全空（issue #12 实查根因）。
    """
    if x is None:
        return None
    if isinstance(x, str):
        return x
    try:
        if x != x:                      # NaN
            return None
    except (TypeError, ValueError):
        pass
    if isinstance(x, (bool, int)):
        return int(x)
    if isinstance(x, float):
        return float(x)
    try:
        return x.item()                 # numpy 标量
    except AttributeError:
        return x


def trading_days(pro, start=START_DAY):
    cal = pro.trade_cal(exchange='SSE', start_date=start,
                        end_date=time.strftime("%Y%m%d"), is_open='1')
    return sorted(cal['cal_date'].tolist())


def mark(conn, dataset, day, rows):
    conn.execute("INSERT OR REPLACE INTO zt_day_progress VALUES (?,?,?,?)",
                 (dataset, day, rows, time.strftime("%Y-%m-%d %H:%M:%S")))


def done_days(conn, dataset):
    return {r[0] for r in conn.execute(
        "SELECT day FROM zt_day_progress WHERE dataset=?", (dataset,))}


def call_retry(fn, attempts=6, **kw):
    """带背压重试; 全部失败返回 None (调用方不得把 None 记为已完成)"""
    for attempt in range(attempts):
        try:
            df = fn(**kw)
            time.sleep(SLEEP)
            return df
        except Exception as e:
            msg = str(e)
            low = msg.lower()
            if "每分钟" in msg or "最多访问" in msg or "抱歉" in msg:
                wait = 65
            elif ("remote" in low or "connection" in low or "read timed out" in low
                  or "incompleteread" in low or "aborted" in low):
                wait = min(15 * (attempt + 1), 90)   # 连接类错误: 15/30/45/60/75/90s
            else:
                wait = min(5 * (attempt + 1), 30)
            print(f"  retry{attempt+1}/{attempts} ({wait}s): {msg[:90]}", flush=True)
            time.sleep(wait)
    return None


# ---------------- bars ----------------

def backfill_bars():
    """按交易日拉全市场日线, 过滤主板+科创板, 含退市股"""
    pro = get_pro()
    conn = get_conn()
    conn.executescript(DDL)
    days = trading_days(pro)
    done = done_days(conn, "bars")
    todo = [d for d in days if d not in done]
    print(f"bars: 总交易日 {len(days)}, 待拉 {len(todo)}", flush=True)

    for i, d in enumerate(todo, 1):
        df = call_retry(pro.daily, trade_date=d)
        n = 0
        if df is not None and not df.empty:
            rows = []
            for r in df.itertuples(index=False):
                sym = ts_to_symbol(r.ts_code)
                if not in_scope(sym):
                    continue
                rows.append((sym, f"{d[:4]}-{d[4:6]}-{d[6:]}",
                             _n(r.open), _n(r.high), _n(r.low), _n(r.close),
                             _n(r.pre_close),
                             (_n(r.vol) or 0) * 100,
                             (_n(r.amount) or 0) * 1000,
                             None, _n(r.pct_chg)))
            conn.executemany(
                "INSERT OR REPLACE INTO zt_daily_bar "
                "(symbol,date,open,high,low,close,preclose,volume,amount,turn,pct_chg) "
                "VALUES (?,?,?,?,?,?,?,?,?,?,?)", rows)
            n = len(rows)
        if df is None:
            print(f"  bars {d} 拉取失败, 留待下次重试", flush=True)
            continue
        mark(conn, "bars", d, n)
        conn.commit()
        if i % 250 == 0:
            print(f"bars [{i}/{len(todo)}] {d} 累计行数~", flush=True)
    conn.close()
    print("bars 完成")


# ---------------- basic ----------------

def backfill_basic():
    """按日拉 daily_basic (换手率/量比/市值), 并回填 zt_daily_bar.turn"""
    pro = get_pro()
    conn = get_conn()
    conn.executescript(DDL)
    days = trading_days(pro)
    done = done_days(conn, "basic")
    todo = [d for d in days if d not in done]
    print(f"basic: 待拉 {len(todo)}", flush=True)

    for i, d in enumerate(todo, 1):
        df = call_retry(pro.daily_basic, trade_date=d)
        n = 0
        if df is not None and not df.empty:
            rows = []
            for r in df.itertuples(index=False):
                sym = ts_to_symbol(r.ts_code)
                if not in_scope(sym):
                    continue
                rows.append((sym, f"{d[:4]}-{d[4:6]}-{d[6:]}",
                             _n(r.turnover_rate), _n(r.volume_ratio),
                             _n(r.pe_ttm), _n(r.pb),
                             _n(r.total_mv), _n(r.circ_mv)))
            conn.executemany("INSERT OR REPLACE INTO zt_daily_basic VALUES "
                             "(?,?,?,?,?,?,?,?)", rows)
            # 回填 turn
            conn.executemany("UPDATE zt_daily_bar SET turn=? "
                             "WHERE symbol=? AND date=?",
                             [(x[2], x[0], x[1]) for x in rows if x[2] is not None])
            n = len(rows)
        if df is None:
            print(f"  basic {d} 拉取失败, 留待下次重试", flush=True)
            continue
        mark(conn, "basic", d, n)
        conn.commit()
        if i % 250 == 0:
            print(f"basic [{i}/{len(todo)}] {d}", flush=True)
    conn.close()
    print("basic 完成")


# ---------------- limits ----------------

def backfill_limits():
    """stk_limit 按日 (2011起有数据) + namechange 按票"""
    pro = get_pro()
    conn = get_conn()
    conn.executescript(DDL)

    days = [d for d in trading_days(pro, start="20110101")]
    done = done_days(conn, "limits")
    todo = [d for d in days if d not in done]
    print(f"stk_limit: 待拉 {len(todo)}", flush=True)
    for i, d in enumerate(todo, 1):
        df = call_retry(pro.stk_limit, trade_date=d)
        n = 0
        if df is not None and not df.empty:
            rows = [(ts_to_symbol(r.ts_code), f"{d[:4]}-{d[4:6]}-{d[6:]}",
                     _n(r.up_limit), _n(r.down_limit))
                    for r in df.itertuples(index=False)
                    if in_scope(ts_to_symbol(r.ts_code))]
            conn.executemany("INSERT OR REPLACE INTO zt_stk_limit VALUES (?,?,?,?)",
                             rows)
            n = len(rows)
        if df is None:
            print(f"  limits {d} 拉取失败, 留待下次重试", flush=True)
            continue
        mark(conn, "limits", d, n)
        conn.commit()
        if i % 250 == 0:
            print(f"limits [{i}/{len(todo)}] {d}", flush=True)

    # namechange: 按票循环 (全量单次上限1万行会截断)
    done_nc = done_days(conn, "namechange")
    syms = [r[0] for r in conn.execute("SELECT symbol FROM zt_stock_list")
            if r[0] not in done_nc]
    if not syms:
        # 列表为空则从 tushare stock_list (含退市) 重建
        for status in ("L", "D"):
            df = call_retry(pro.stock_list, list_status=status,
                            fields="ts_code,name,ipo_date,out_date")
            if df is not None:
                rows = [(ts_to_symbol(r.ts_code), r.name, r.ipo_date,
                         r.out_date, 1 if status == "L" else 0)
                        for r in df.itertuples(index=False)
                        if in_scope(ts_to_symbol(r.ts_code))]
                conn.executemany("INSERT OR REPLACE INTO zt_stock_list VALUES (?,?,?,?,?)",
                                 rows)
        conn.commit()
        syms = [r[0] for r in conn.execute("SELECT symbol FROM zt_stock_list")]
    print(f"namechange: 待拉 {len(syms)} 只", flush=True)
    for i, sym in enumerate(syms, 1):
        ts_code = f"{sym[2:]}.{sym[:2].upper()}"
        df = call_retry(pro.namechange, ts_code=ts_code,
                        fields="ts_code,start_date,end_date,name")
        n = 0
        if df is not None and not df.empty:
            rows = [(ts_to_symbol(r.ts_code), r.start_date, r.end_date, r.name)
                    for r in df.itertuples(index=False)]
            conn.executemany("INSERT INTO zt_namechange VALUES (?,?,?,?)", rows)
            n = len(rows)
        mark(conn, "namechange", sym, n)
        conn.commit()
        if i % 500 == 0:
            print(f"namechange [{i}/{len(syms)}]", flush=True)
    conn.close()
    print("limits 完成")


# ---------------- ann ----------------

def _periods():
    return ([f"{y}0331" for y in range(2010, 2027)] +
            [f"{y}0630" for y in range(2010, 2027)] +
            [f"{y}0930" for y in range(2010, 2027)] +
            [f"{y}1231" for y in range(2010, 2027)])


def _insert_df(conn, table, df, cols_want):
    """按列名取交集写入; 列不齐时缺列补 NULL, 避免列数错位。

    防呆（issue #12）: 需要 ts_code 的表若返回缺该列或全空 → 拒绝写入并返回 -1
    （调用方不 mark day_progress, 留待重试）。背景: 2026-12-14 实查发现分析方
    侧补数曾把 ts_code 全写成 NULL —— 行数>0 但数据不可用, 属静默失败。
    防呆（issue #40 P1-4）: cols_want 中不在 df.columns 的列必须显式告警计数,
    禁止静默丢列 —— zt_toplist.explain 100% NULL 即源字段名错配 (reason) 被
    本函数静默吞掉所致。返回值语义不变 (行数 / -1 拒绝)。
    空日区分 (issue #40 回填实证): API 返回 0 行 (如 2005-2009 龙虎榜无数据)
    属「无数据」而非坏数据 → 返回 0 并 mark 进度, 否则空日天天重试;
    行数>0 且 ts_code 全 NULL 才是真坏数据 → 拒绝 (-1)。
    """
    if len(df) == 0:
        return 0
    if "ts_code" in cols_want and ("ts_code" not in df.columns
                                   or df["ts_code"].notna().sum() == 0):
        print(f"  [防呆] {table}: 返回缺 ts_code 或全空, 拒绝写入 "
              f"(返回列: {list(df.columns)[:8]})", flush=True)
        return -1
    missing = [c for c in cols_want if c not in df.columns]
    if missing:
        print(f"  [告警] {table}: cols_want 缺列 {missing} "
              f"(源返回列: {list(df.columns)[:12]})", flush=True)
    cols = [c for c in cols_want if c in df.columns]
    rows = [tuple(_n(x) for x in r) for r in df[cols].itertuples(index=False)]
    if rows:
        conn.executemany(f"INSERT OR REPLACE INTO {table} ({','.join(cols)}) "
                         f"VALUES ({','.join('?' * len(cols))})", rows)
    return len(rows)


def backfill_forecast():
    """业绩预告: 按报告期批量用 forecast_vip; 无权限时降级为按公告日逐日拉"""
    pro = get_pro()
    conn = get_conn()
    conn.executescript(DDL)
    today = time.strftime("%Y%m%d")
    done = done_days(conn, "forecast")
    todo = [p for p in _periods() if p <= today and p not in done]
    print(f"forecast: 待拉 {len(todo)} 期", flush=True)

    for p in todo:
        # forecast 接口不接受 period 参数, 必须用 forecast_vip
        df = call_retry(pro.forecast_vip, period=p)
        if df is None:
            print(f"  forecast {p} 失败, 留待下次重试", flush=True)
            continue
        n = _insert_df(conn, "zt_forecast", df,
                       ["ts_code", "ann_date", "end_date", "type", "p_change_min",
                        "p_change_max", "net_profit_min", "net_profit_max",
                        "summary", "change_reason"])
        if n < 0:
            continue                     # 防呆拦截, 不 mark, 留待重试
        mark(conn, "forecast", p, n)
        conn.commit()
        print(f"forecast {p}: +{n}", flush=True)
    conn.close()
    print("forecast 完成")


def backfill_express():
    """业绩快报: 按报告期"""
    pro = get_pro()
    conn = get_conn()
    conn.executescript(DDL)
    today = time.strftime("%Y%m%d")
    done = done_days(conn, "express")
    todo = [p for p in _periods() if p <= today and p not in done]
    print(f"express: 待拉 {len(todo)} 期", flush=True)
    for p in todo:
        df = call_retry(pro.express, period=p)
        if df is None:
            print(f"  express {p} 失败, 留待下次重试", flush=True)
            continue
        n = _insert_df(conn, "zt_express", df,
                       ["ts_code", "ann_date", "end_date", "revenue",
                        "operate_profit", "n_income", "revenue_yoy",
                        "n_income_yoy"])
        if n < 0:
            continue
        mark(conn, "express", p, n)
        conn.commit()
        print(f"express {p}: +{n}", flush=True)
    conn.close()
    print("express 完成")


def _em_suffix(code6: str) -> str | None:
    """东财 6 位代码 → 交易所后缀; 研究范围外 (北交所等) 返回 None"""
    if code6.startswith("6"):
        return "SH"
    if code6.startswith(("0", "3")):
        return "SZ"
    return None


def backfill_express_yoy():
    """业绩快报同比回填 (东财 stock_yjkb_em)。

    背景 (issue #12): Tushare express 接口的 revenue_yoy/n_income_yoy 字段
    2019~2026 各年全部为空, v5 特征集 ex_income_yoy/ex_rev_yoy 因此全空。
    东财接口按报告期提供「营业收入-同比增长」「净利润-同比增长」(单位 %),
    按 ts_code+end_date 回填 UPDATE 到 zt_express (不新增行, 只补同比列);
    断点续传走 zt_day_progress(dataset='express_yoy')。
    """
    import akshare as ak

    conn = get_conn()
    conn.executescript(DDL)
    periods = [r[0] for r in conn.execute(
        "SELECT DISTINCT end_date FROM zt_express ORDER BY end_date")]
    done = done_days(conn, "express_yoy")
    todo = [p for p in periods if p not in done]
    print(f"express_yoy: 报告期 {len(periods)}, 待回填 {len(todo)}", flush=True)
    for p in todo:
        try:
            df = ak.stock_yjkb_em(date=p)
        except Exception as e:
            print(f"  express_yoy {p} 拉取失败: {str(e)[:80]}, 留待重试",
                  flush=True)
            time.sleep(5)
            continue
        n = 0
        if df is not None and not df.empty:
            need = {"股票代码": "code", "营业收入-同比增长": "rev_yoy",
                    "净利润-同比增长": "inc_yoy"}
            if all(c in df.columns for c in need):
                sub = df[list(need)].rename(columns=need).copy()
                sub["code"] = sub["code"].astype(str).str.split(".").str[0].str.zfill(6)
                sub["ts_code"] = sub["code"].map(
                    lambda c: f"{c}.{_em_suffix(c)}" if _em_suffix(c) else None)
                sub = sub.dropna(subset=["ts_code"])
                rows = [(_n(v), _n(w), tc, p) for tc, v, w in
                        zip(sub["ts_code"], sub["rev_yoy"], sub["inc_yoy"])]
                before = conn.total_changes
                conn.executemany("UPDATE zt_express SET revenue_yoy=?, n_income_yoy=? "
                                 "WHERE ts_code=? AND end_date=?", rows)
                n = conn.total_changes - before   # changes() 只报最后一条语句
            else:
                print(f"  express_yoy {p}: 返回缺同比列, 跳过", flush=True)
        mark(conn, "express_yoy", p, n)
        conn.commit()
        print(f"express_yoy {p}: 更新 {n} 行", flush=True)
        time.sleep(1)
    conn.close()
    print("express_yoy 完成")


def backfill_suspend():
    """停复牌: 按年"""
    pro = get_pro()
    conn = get_conn()
    conn.executescript(DDL)
    done = done_days(conn, "suspend")
    for y in [str(y) for y in range(2010, 2027) if str(y) not in done]:
        df = call_retry(pro.suspend_d, start_date=y + "0101", end_date=y + "1231")
        if df is None:
            print(f"  suspend {y} 失败, 留待下次重试", flush=True)
            continue
        n = _insert_df(conn, "zt_suspend", df,
                       ["ts_code", "trade_date", "suspend_type", "suspend_timing"])
        if n < 0:
            continue
        mark(conn, "suspend", y, n)
        conn.commit()
        print(f"suspend {y}: +{n}", flush=True)
    conn.close()
    print("suspend 完成")


def backfill_toplist():
    """龙虎榜: 按交易日

    issue #40 P1-4: 字段名修正 explain→reason (Tushare top_list 官方字段为
    reason「上榜理由」doc_id=106)。旧库列迁移: 已有表补 reason 列; 历史
    273,101 行 explain 全 NULL 无值可搬, 需清 zt_day_progress('toplist')
    重拉 (NAS 后台执行)。
    """
    pro = get_pro()
    conn = get_conn()
    conn.executescript(DDL)
    cols = {r[1] for r in conn.execute("PRAGMA table_info(zt_toplist)")}
    if "reason" not in cols:
        conn.execute("ALTER TABLE zt_toplist ADD COLUMN reason TEXT")
        print("zt_toplist: 已补 reason 列 (旧 explain 全 NULL, 待重拉)", flush=True)
    days = trading_days(pro, start="20050101")
    done = done_days(conn, "toplist")
    todo = [d for d in days if d not in done]
    print(f"toplist: 待拉 {len(todo)} 交易日", flush=True)
    for i, d in enumerate(todo, 1):
        df = call_retry(pro.top_list, trade_date=d)
        if df is None:
            print(f"  toplist {d} 失败, 留待下次重试", flush=True)
            time.sleep(5)
            continue
        n = _insert_df(conn, "zt_toplist", df,
                       ["trade_date", "ts_code", "name", "close", "pct_change",
                        "turnover_rate", "amount", "l_sell", "l_buy", "l_amount",
                        "net_amount", "net_rate", "amount_rate", "float_values",
                        "reason"])
        if n < 0:
            continue
        mark(conn, "toplist", d, n)
        conn.commit()
        if i % 100 == 0:
            print(f"toplist [{i}/{len(todo)}] {d}", flush=True)
    conn.close()
    print("toplist 完成")


# 四个事件接口的降级说明（issue #12: 无权限必须明确报错, 禁止静默写 0 行）
ANN_FALLBACK = {
    "forecast": "forecast_vip 需 2000 积分; 无权限可临时用 announcement 接口逐条拉取(慢 10 倍以上), 或给 Tushare 账号提积分",
    "express": "express 需 2000 积分; 无权限可临时用 announcement 接口筛「业绩快报」标题, 或提积分",
    "suspend": "suspend_d 为基础接口, 连续失败多为限频, 稍后自动重试即可",
    "toplist": "top_list 为基础接口, 连续失败多为限频, 稍后自动重试即可",
}


def check_ann_permissions(pro) -> dict:
    """逐一探测四个事件接口权限: 失败打印明确报错 + 降级方案, 返回可用集合。

    不预检就全量跑的话, 无权限的子任务会在 call_retry 里空转 6 次重试后
    静默留下 0 行 —— 这正是 2026-12-14 核查发现的「整张表 0 行」根因之一。
    """
    probes = {
        "forecast": lambda: pro.forecast_vip(period="20250331"),
        "express": lambda: pro.express(period="20250331"),
        "suspend": lambda: pro.suspend_d(start_date="20250101", end_date="20250110"),
        "toplist": lambda: pro.top_list(trade_date="20250110"),
    }
    ok = {}
    for key, fn in probes.items():
        try:
            fn()
            ok[key] = True
        except Exception as e:
            ok[key] = False
            print(f"[ann 预检] {key} 不可用: {type(e).__name__}: {str(e)[:160]}", flush=True)
            print(f"[ann 预检]   降级方案: {ANN_FALLBACK.get(key, '无')}", flush=True)
    return ok


def backfill_ann():
    pro = get_pro()
    ok = check_ann_permissions(pro)
    if ok.get("forecast"):
        backfill_forecast()
    else:
        print("[ann] forecast 跳过（接口不可用, 见上方降级方案）", flush=True)
    if ok.get("express"):
        backfill_express()
    else:
        print("[ann] express 跳过（接口不可用, 见上方降级方案）", flush=True)
    # 同比列补源: Tushare express 不回 yoy, 用东财回填 (表空则自动空跑)
    backfill_express_yoy()
    if ok.get("suspend"):
        backfill_suspend()
    else:
        print("[ann] suspend 跳过（接口不可用, 见上方降级方案）", flush=True)
    if ok.get("toplist"):
        backfill_toplist()
    else:
        print("[ann] toplist 跳过（接口不可用, 见上方降级方案）", flush=True)
    conn = get_conn()
    try:
        counts = {t: conn.execute(f"SELECT COUNT(*) FROM {t}").fetchone()[0]
                  for t in ("zt_toplist", "zt_forecast", "zt_express", "zt_suspend")}
    finally:
        conn.close()
    print(f"ann 完成, 各表行数: {counts}", flush=True)
    return counts


# ---------------- verify / stats ----------------

def verify(n=20):
    """交叉验证: Tushare 入库收盘价 vs 独立来源 (生产库 stock.db, 由 baostock 系采集)

    容器内 baostock 直连不通 (端口被隔离), 因此默认对比生产库 daily_bar;
    设 ZT_REF_DB=baostock 可切回 baostock 在线校验 (需能连通外网 10030)。
    """
    import random
    ref = os.environ.get("ZT_REF_DB", "/app/data/stock.db")
    conn = get_conn()
    syms = [r[0] for r in conn.execute(
        "SELECT symbol, COUNT(*) c FROM zt_daily_bar GROUP BY symbol HAVING c>1000")]
    sample = random.sample(syms, min(n, len(syms)))
    bad = tot = miss = 0

    if ref == "baostock":
        import baostock as bs
        bs.login()
        for sym in sample:
            row = conn.execute("SELECT date, close FROM zt_daily_bar "
                               "WHERE symbol=? AND date<'2026-11-27' "
                               "ORDER BY date DESC LIMIT 1", (sym,)).fetchone()
            if not row:
                continue
            d, close = row
            rs = bs.query_history_k_data_plus(f"{sym[:2]}.{sym[2:]}", "date,close",
                                              start_date=d, end_date=d, frequency="d",
                                              adjustflag="3")
            data = []
            while rs.error_code == '0' and rs.next():
                data.append(rs.get_row_data())
            if not data:
                print(f"?? {sym} {d}: baostock 无数据")
                miss += 1
                continue
            b_close = float(data[0][1])
            tot += 1
            ok = abs(b_close - close) / max(b_close, 1e-9) < 0.001
            bad += 0 if ok else 1
            print(f"{'OK ' if ok else 'DIFF'} {sym} {d}: tushare={close} ref={b_close}")
        bs.logout()
    else:
        if not os.path.exists(ref):
            print(f"参考库不存在: {ref}")
            conn.close()
            return
        rc = sqlite3.connect(ref, timeout=60)
        for sym in sample:
            rows = conn.execute(
                "SELECT date, close FROM zt_daily_bar WHERE symbol=? "
                "AND date BETWEEN '2022-01-01' AND '2026-06-30' "
                "ORDER BY date LIMIT 8", (sym,)).fetchall()
            for d, close in rows:
                r = rc.execute("SELECT close FROM daily_bar WHERE symbol=? AND date=?",
                               (sym, d)).fetchone()
                if not r or r[0] is None or close is None:
                    miss += 1
                    continue
                tot += 1
                ok = abs(r[0] - close) / max(abs(r[0]), 1e-9) < 0.002
                bad += 0 if ok else 1
                if not ok:
                    print(f"DIFF {sym} {d}: tushare={close} ref={r[0]}")
        rc.close()
    conn.close()
    print(f"\n对比 {tot} 条 (参考库缺 {miss} 条), 异常 {bad} 条")


def progress():
    """轻量进度查询: 只查 zt_day_progress 小表, 不扫大表, 补拉运行中也能秒出"""
    conn = get_conn()
    total = {
        "bars": 8777, "basic": 8777, "limits": 3866,
        "toplist": 5273, "forecast": 68, "express": 68, "suspend": 17,
    }
    print(f"[{time.strftime('%H:%M:%S')}] 补拉进度 (dataset: 已完成/总数, 最新日期)")
    rows = conn.execute(
        "SELECT dataset, COUNT(*), MAX(day), MAX(updated_at) "
        "FROM zt_day_progress GROUP BY dataset ORDER BY dataset").fetchall()
    if not rows:
        print("  (尚无进度记录)")
    for ds, n, last_day, last_at in rows:
        tot = total.get(ds)
        pct = f" ({n * 100 // tot}%)" if tot else ""
        extra = f" 最新: {last_day}" if last_day and len(last_day) == 8 else ""
        print(f"  {ds:10s} {n}{pct}{extra}  最后更新 {last_at}")
    conn.close()


def backfill_is_st():
    """issue #40 P0-2: 按 zt_namechange 区间回填 zt_daily_bar.is_st (0/1)

    背景: 原注释宣称「namechange 推历史ST」但从未落库 → 15,124,232 行仅
    1,128 行非空, build.py 的 ST 过滤形同虚设。
    口径: 名称含 ST (含 *ST, 与 zt_limit_up_events.is_st 一致) 的
    [start_date, end_date] 区间内交易日 → 1; 其余 → 0 (不留 NULL)。
    日期格式: namechange 为 Tushare 原始 YYYYMMDD, daily_bar 为 YYYY-MM-DD。
    PIT 边界: end_date 为空 (现行名) 视为无上限。
    注意: bars 子命令 INSERT OR REPLACE 重拉会把 is_st 清 NULL, 重拉后需重跑本命令。
    结束打印非空率与 ST 行数, 非空率 <99.9% 抛错 (禁止静默)。
    """
    conn = get_conn()
    conn.executescript(DDL)
    cols = {r[1] for r in conn.execute("PRAGMA table_info(zt_daily_bar)")}
    if "is_st" not in cols:
        conn.execute("ALTER TABLE zt_daily_bar ADD COLUMN is_st INTEGER")
        print("zt_daily_bar: 已补 is_st 列", flush=True)
    segs = conn.execute(
        "SELECT symbol, start_date, end_date, name FROM zt_namechange "
        "WHERE name LIKE '%ST%'").fetchall()
    print(f"is_st: ST 名称段 {len(segs)} 条", flush=True)
    n1 = 0

    def _iso(v):
        """归一为 YYYY-MM-DD; 支持 YYYYMMDD / YYYY-MM-DD, 其它返回 None"""
        s = str(v or "").strip()
        if len(s) == 8 and s.isdigit():
            return f"{s[:4]}-{s[4:6]}-{s[6:]}"
        if len(s) == 10 and s[4] == "-":
            return s
        return None

    for sym, sd, ed, _nm in segs:
        d0 = _iso(sd)
        if not d0:
            continue
        d1 = _iso(ed) or "9999-12-31"
        cur = conn.execute(
            "UPDATE zt_daily_bar SET is_st=1 "
            "WHERE symbol=? AND date>=? AND date<=? AND (is_st IS NULL OR is_st=0)",
            (sym, d0, d1))
        n1 += cur.rowcount
        conn.commit()
    cur = conn.execute("UPDATE zt_daily_bar SET is_st=0 WHERE is_st IS NULL")
    n0 = cur.rowcount
    conn.commit()
    tot, nn = conn.execute(
        "SELECT COUNT(*), COUNT(is_st) FROM zt_daily_bar").fetchone()
    rate = nn / tot if tot else 0
    print(f"is_st 完成: 置1 {n1} 行 · 置0 {n0} 行 · 非空率 {rate:.4%}", flush=True)
    if rate < 0.999:
        raise RuntimeError(f"is_st 回填非空率不达标: {rate:.4%}")
    conn.close()


def stats():
    conn = get_conn()
    for t in ("zt_daily_bar", "zt_daily_basic", "zt_stk_limit", "zt_namechange",
              "zt_forecast", "zt_express", "zt_suspend", "zt_toplist",
              "zt_stock_list"):
        try:
            if t == "zt_daily_bar":
                r = conn.execute("SELECT COUNT(*), COUNT(DISTINCT symbol), "
                                 "MIN(date), MAX(date) FROM " + t).fetchone()
            elif t == "zt_toplist":
                r = conn.execute("SELECT COUNT(*), COUNT(DISTINCT trade_date), "
                                 "MIN(trade_date), MAX(trade_date) FROM " + t).fetchone()
            else:
                r = conn.execute("SELECT COUNT(*) FROM " + t).fetchone()
            print(f"{t}: {r}")
        except Exception as e:
            print(f"{t}: ERR {e}")
    conn.close()


if __name__ == "__main__":
    cmd = sys.argv[1] if len(sys.argv) > 1 else ""
    {"bars": backfill_bars, "basic": backfill_basic, "limits": backfill_limits,
     "ann": backfill_ann, "forecast": backfill_forecast,
     "express": backfill_express, "express_yoy": backfill_express_yoy,
     "suspend": backfill_suspend,
     "toplist": backfill_toplist, "verify": verify, "stats": stats,
     "is_st": backfill_is_st,
     "progress": progress}.get(cmd, lambda: print(__doc__))()
