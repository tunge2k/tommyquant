"""ETF 存储层 (data_store 拆分: etf_store 模块) —— 从 data_store.py 迁出, 行为不变

覆盖: ETF 清单/名称/跟踪指数估值/分红/份额/两融/资金流/增强因子,
以及掘金分红事件、份额折算校验告警、复权因子表 (gm_* 域)。
掘金行情补洞 (gm_update_bars/tickplus/tdx 下载器) 在 downloaders.py。
"""
import sys
import json
import time
import sqlite3
import pandas as pd
from datetime import datetime, timedelta
from concurrent.futures import ThreadPoolExecutor, as_completed

from db import get_conn

_ETF_CACHE = {"ts": 0.0, "data": None}
_ETF_CACHE_TTL = 3600.0     # 清单缓存 1 小时, 避免页面/worker 反复请求


def _to_etf_symbol(code) -> str | None:
    """代码归一化为 sh510300 / sz159915, 非场内 ETF 返回 None"""
    s = str(code or "").strip().lower()
    if s[:2] in ("sh", "sz"):
        s = s[2:]
    if len(s) != 6 or not s.isdigit():
        return None
    if not s.startswith(("51", "56", "58", "15")):
        return None
    return ("sh" if s.startswith(("51", "56", "58")) else "sz") + s


def _etf_codes_em() -> list[tuple[str, str]]:
    """东财 ETF 快照 (首选源)"""
    import akshare as ak
    df = ak.fund_etf_spot_em()
    out = []
    for _, r in df.iterrows():
        sym = _to_etf_symbol(r.get("代码", ""))
        if sym:
            out.append((sym, str(r.get("名称", ""))))
    return out


def _etf_codes_sina() -> list[tuple[str, str]]:
    """新浪 ETF 分类行情 (备用源): 东财 push2 限流时仍可用"""
    import akshare as ak
    df = ak.fund_etf_category_sina(symbol="ETF基金")
    out = []
    for _, r in df.iterrows():
        sym = _to_etf_symbol(r.get("代码", ""))
        if sym:
            out.append((sym, str(r.get("名称", ""))))
    return out


def _etf_codes_from_db() -> list[tuple[str, str]]:
    """兜底: 库内已存在的 ETF (两个网络源都失败时至少保证增量补全不断档)"""
    conn = get_conn()
    rows = conn.execute(
        "SELECT DISTINCT symbol FROM daily_bar WHERE asset_type='etf' ORDER BY symbol").fetchall()
    conn.close()
    return [(r[0], "") for r in rows]


def get_etf_codes(use_cache: bool = True) -> list[tuple[str, str]]:
    """全部场内 ETF 列表 [(sh510300, 名称)]

    东财 fund_etf_spot_em 实测会抛 Push2RateLimitError, 因此:
      1) 优先东财快照; 2) 失败退新浪分类行情; 3) 再失败退库内已知 ETF
    成功结果缓存 1 小时, 避免限流时反复重试。
    """
    now = time.time()
    if use_cache and _ETF_CACHE["data"] and now - _ETF_CACHE["ts"] < _ETF_CACHE_TTL:
        return list(_ETF_CACHE["data"])
    out = []
    for fetcher in (_etf_codes_em, _etf_codes_sina):
        try:
            out = fetcher()
        except Exception:
            out = []
        if out:
            break
    if not out:
        out = _etf_codes_from_db()
    if out:
        _ETF_CACHE.update(ts=now, data=out)
        return list(out)
    return list(_ETF_CACHE["data"] or [])


def etf_stats() -> dict:
    """ETF 数据覆盖概览 (数据管理页展示)"""
    conn = get_conn()
    row = conn.execute(
        "SELECT COUNT(DISTINCT symbol), COUNT(*), MIN(date), MAX(date) "
        "FROM daily_bar WHERE asset_type='etf'").fetchone()
    conn.close()
    return {"symbols": row[0] or 0, "bars": row[1] or 0,
            "first_date": row[2] or "-", "last_date": row[3] or "-"}

# ==================== ETF 名称 / 分红 (选品分类 + 后复权) ====================

def sync_etf_names(use_cache: bool = True) -> int:
    """同步 ETF 名称到库 (选品池按名称识别「跨境/港股」), 返回写入条数"""
    from datetime import datetime
    pairs = [(s, n) for s, n in get_etf_codes(use_cache=use_cache) if s and n]
    if not pairs:
        return 0
    ts = datetime.now().isoformat(timespec="seconds")
    conn = get_conn()
    conn.executemany(
        "INSERT OR REPLACE INTO etf_name (symbol, name, updated_at) VALUES (?,?,?)",
        [(s, n, ts) for s, n in pairs])
    conn.commit()
    conn.close()
    return len(pairs)


def etf_name_map() -> dict[str, str]:
    """{sh513100: '国泰纳斯达克100ETF'} — 缺失时返回空字典 (调用方需容错)"""
    conn = get_conn()
    try:
        rows = conn.execute(
            "SELECT symbol, name FROM etf_name WHERE name IS NOT NULL AND name != ''").fetchall()
    except sqlite3.OperationalError:
        rows = []
    conn.close()
    return {r[0]: r[1] for r in rows}

def upsert_etf_index_map(rows: list[dict]) -> int:
    """写入 ETF→跟踪指数映射 (symbol/index_code/index_name/source)"""
    return _upsert_rows("etf_index_map",
                        ["symbol", "index_code", "index_name", "source", "updated_at"],
                        rows)


def etf_index_map_all() -> dict[str, dict]:
    """{symbol: {index_code, index_name, source, updated_at}}"""
    conn = get_conn()
    try:
        rows = conn.execute(
            "SELECT symbol, index_code, index_name, source, updated_at "
            "FROM etf_index_map").fetchall()
    except sqlite3.OperationalError:
        rows = []
    finally:
        conn.close()
    return {r[0]: {"index_code": r[1], "index_name": r[2],
                   "source": r[3], "updated_at": r[4]} for r in rows}


def upsert_etf_index_val(symbol: str, rows: list[dict]) -> int:
    """整段覆盖某 ETF 的指数估值序列

    先删后写: 指数口径若被人工调整, 旧口径的日期不能残留。
    """
    if not rows:
        return 0
    now = datetime.now().isoformat(timespec="seconds")
    payload = [(symbol, r.get("date"), r.get("pe"), r.get("pb"), r.get("index_code"), now)
               for r in rows if r.get("date")]
    if not payload:
        return 0
    conn = get_conn()
    try:
        conn.execute("DELETE FROM etf_index_val WHERE symbol = ?", (symbol,))
        conn.executemany(
            "INSERT OR REPLACE INTO etf_index_val "
            "(symbol, date, pe, pb, index_code, updated_at) VALUES (?,?,?,?,?,?)",
            payload)
        conn.commit()
    finally:
        conn.close()
    return len(payload)


def etf_index_val_maps() -> dict:
    """{pe: {date: {symbol: 值}}, pb: {date: {symbol: 值}}}，供回测 as-of 查询"""
    pe, pb = {}, {}
    conn = get_conn()
    try:
        rows = conn.execute("SELECT symbol, date, pe, pb FROM etf_index_val").fetchall()
    except sqlite3.OperationalError:
        rows = []
    finally:
        conn.close()
    for sym, d, v_pe, v_pb in rows:
        if v_pe is not None and v_pe > 0:
            pe.setdefault(d, {})[sym] = float(v_pe)
        if v_pb is not None and v_pb > 0:
            pb.setdefault(d, {})[sym] = float(v_pb)
    return {"pe": pe, "pb": pb}


def etf_index_val_stats() -> dict:
    """指数估值覆盖概览 (数据管理页展示 / 判断是否需补数)"""
    conn = get_conn()
    try:
        syms, rows_n, last = conn.execute(
            "SELECT COUNT(DISTINCT symbol), COUNT(*), MAX(date) FROM etf_index_val").fetchone()
        mapped = conn.execute("SELECT COUNT(*) FROM etf_index_map").fetchone()[0]
    except sqlite3.OperationalError:
        syms, rows_n, last, mapped = 0, 0, None, 0
    finally:
        conn.close()
    return {"mapped_symbols": mapped or 0, "symbols": syms or 0,
            "rows": rows_n or 0, "last_date": last or "-"}

def sync_etf_dividends(symbols: list[str] | None = None, max_age_days: int = 30,
                       workers: int = 6, force: bool = False,
                       progress_cb=None) -> dict:
    """同步 ETF 分红记录 (后复权的除息事件), 返回 {synced, events, skipped}

    新浪 fund_etf_dividend_sina 给「日期 + 累计分红」; 无分红的 ETF 也写入同步表,
    避免每轮重复请求。max_age_days 内的记录视为新鲜, 不再重拉。
    """
    import akshare as ak
    from datetime import datetime
    if symbols is None:
        symbols = [s for s, _ in get_etf_codes()]
    symbols = [s for s in dict.fromkeys(symbols) if s]
    if not symbols:
        return {"synced": 0, "events": 0, "skipped": 0}

    fresh = {}
    if not force:
        cutoff = (datetime.now() - timedelta(days=max_age_days)).isoformat(timespec="seconds")
        conn = get_conn()
        try:
            fresh = {r[0] for r in conn.execute(
                "SELECT symbol FROM etf_dividend_sync WHERE updated_at >= ?", (cutoff,))}
        except sqlite3.OperationalError:
            fresh = set()
        conn.close()
    todo = [s for s in symbols if s not in fresh]
    if not todo:
        return {"synced": 0, "events": 0, "skipped": len(symbols)}

    def _one(sym):
        try:
            df = ak.fund_etf_dividend_sina(symbol=sym)
        except Exception:
            return sym, None
        if df is None or df.empty:
            return sym, []
        out = []
        for _, r in df.iterrows():
            try:
                out.append((pd.Timestamp(r["日期"]).strftime("%Y-%m-%d"),
                            float(r["累计分红"])))
            except Exception:
                continue
        return sym, out

    ts = datetime.now().isoformat(timespec="seconds")
    rows, sync_rows = [], []
    done = 0
    with ThreadPoolExecutor(max_workers=workers) as ex:
        futs = {ex.submit(_one, s): s for s in todo}
        for fut in as_completed(futs):
            sym, evs = fut.result()
            done += 1
            if evs is None:            # 请求失败: 不留痕, 下轮重试
                if progress_cb:
                    progress_cb(done, len(todo), sym)
                continue
            rows.extend([(sym, d, v, ts) for d, v in evs])
            sync_rows.append((sym, len(evs), ts))
            if progress_cb:
                progress_cb(done, len(todo), sym)
    conn = get_conn()
    if rows:
        conn.executemany(
            "INSERT OR REPLACE INTO etf_dividend (symbol, date, cum_div, updated_at) "
            "VALUES (?,?,?,?)", rows)
    if sync_rows:
        conn.executemany(
            "INSERT OR REPLACE INTO etf_dividend_sync (symbol, events, updated_at) "
            "VALUES (?,?,?)", sync_rows)
    conn.commit()
    conn.close()
    import data_store
    data_store.invalidate_stats()
    return {"synced": len(sync_rows), "events": len(rows),
            "skipped": len(symbols) - len(todo)}


def etf_dividend_map() -> dict[str, list[tuple[str, float]]]:
    """{sh510500: [(date, cum_div), ...]} — 后复权用, 无记录返回空字典"""
    conn = get_conn()
    try:
        rows = conn.execute(
            "SELECT symbol, date, cum_div FROM etf_dividend "
            "WHERE cum_div IS NOT NULL ORDER BY symbol, date").fetchall()
    except sqlite3.OperationalError:
        rows = []
    conn.close()
    out: dict[str, list] = {}
    for sym, d, v in rows:
        out.setdefault(sym, []).append((str(d), float(v)))
    return out

def _upsert_rows(table: str, cols: list[str], rows: list[dict]) -> int:
    """通用批量写入 (INSERT OR REPLACE); rows 的键与 cols 同名, 缺省写 NULL"""
    if not rows:
        return 0
    now = datetime.now().isoformat(timespec="seconds")
    payload = []
    for r in rows:
        payload.append([r.get(c) for c in cols[:-1]] + [now])
    conn = get_conn()
    conn.executemany(
        f"INSERT OR REPLACE INTO {table} ({','.join(cols)}) "
        f"VALUES ({','.join(['?'] * len(cols))})", payload)
    conn.commit()
    n = len(payload)
    conn.close()
    return n

def upsert_etf_meta(symbol: str, secu_code: str, inner_code: str | None,
                    fund_name: str = "") -> None:
    """记录 ETF 代码映射 (symbol ↔ 6位代码 ↔ 基金内码)"""
    conn = get_conn()
    conn.execute(
        "INSERT OR REPLACE INTO etf_meta (symbol, secu_code, inner_code, fund_name, updated_at) "
        "VALUES (?,?,?,?,?)",
        (symbol, secu_code, inner_code, fund_name,
         datetime.now().isoformat(timespec="seconds")))
    conn.commit()
    conn.close()


def etf_meta_map() -> dict:
    """{symbol: inner_code} (仅包含已解析出内码的标的)"""
    conn = get_conn()
    rows = conn.execute(
        "SELECT symbol, inner_code FROM etf_meta WHERE inner_code IS NOT NULL").fetchall()
    conn.close()
    return {r[0]: r[1] for r in rows}

def upsert_etf_quote_ext(symbol: str, rows: list[dict]) -> int:
    cols = ["symbol", "date", "turnover_value", "turnover_volume", "turnover_rate",
            "avg_price", "change_pct", "range_pct", "discount_ratio", "premium_ratio",
            "is_suspend", "updated_at"]
    for r in rows:
        r["symbol"] = symbol
    return _upsert_rows("etf_quote_ext", cols, rows)


def upsert_etf_capital(symbol: str, rows: list[dict]) -> int:
    cols = ["symbol", "date", "unit_nv", "close_price", "exchange_shares",
            "market_scale", "net_sub_shares", "finance_net_buy", "finance_balance",
            "near3_netbuy", "near5_netbuy", "near20_netbuy", "near60_netbuy", "updated_at"]
    for r in rows:
        r["symbol"] = symbol
    return _upsert_rows("etf_capital", cols, rows)


def upsert_etf_margin(symbol: str, rows: list[dict]) -> int:
    cols = ["symbol", "date", "finance_buy", "finance_refund", "finance_net_buy",
            "security_sell_vol", "security_refund_vol", "security_net_sell_vol",
            "finance_balance", "security_balance", "security_volume",
            "finance_pct", "security_pct", "updated_at"]
    for r in rows:
        r["symbol"] = symbol
    return _upsert_rows("etf_margin", cols, rows)


def upsert_etf_share_daily(rows: list[dict]) -> int:
    """写入官方份额 / 东财净值

    份额与净值来自两个接口, 同一天会分两次写入, 因此按 COALESCE 合并,
    不能用 INSERT OR REPLACE (会互相把对方的列清成 NULL)。
    """
    if not rows:
        return 0
    now = datetime.now().isoformat(timespec="seconds")
    payload = [(r.get("symbol"), r.get("date"), r.get("shares"), r.get("nav"), now)
               for r in rows if r.get("symbol") and r.get("date")]
    if not payload:
        return 0
    conn = get_conn()
    conn.executemany(
        "INSERT INTO etf_share_daily (symbol, date, shares, nav, updated_at) "
        "VALUES (?,?,?,?,?) ON CONFLICT(symbol, date) DO UPDATE SET "
        "shares=COALESCE(excluded.shares, shares), "
        "nav=COALESCE(excluded.nav, nav), "
        "updated_at=excluded.updated_at", payload)
    conn.commit()
    n = len(payload)
    conn.close()
    return n


def etf_share_max_date() -> str | None:
    """已有份额数据的最后日期 (回补缺口判断)"""
    conn = get_conn()
    try:
        row = conn.execute(
            "SELECT MAX(date) FROM etf_share_daily WHERE shares IS NOT NULL").fetchone()
    except sqlite3.OperationalError:
        row = (None,)
    conn.close()
    return row[0] if row else None


def etf_share_dates() -> set:
    """已有份额数据的交易日集合"""
    conn = get_conn()
    try:
        rows = conn.execute(
            "SELECT DISTINCT date FROM etf_share_daily WHERE shares IS NOT NULL").fetchall()
    except sqlite3.OperationalError:
        rows = []
    conn.close()
    return {r[0] for r in rows}


def etf_share_symbols() -> list[str]:
    """已有份额数据的标的 (净值回补用)"""
    conn = get_conn()
    try:
        rows = conn.execute(
            "SELECT DISTINCT symbol FROM etf_share_daily WHERE shares IS NOT NULL "
            "ORDER BY symbol").fetchall()
    except sqlite3.OperationalError:
        rows = []
    conn.close()
    return [r[0] for r in rows]


def upsert_etf_market_flow(rows: list[dict]) -> int:
    cols = ["date", "category", "buy_value", "sell_value", "net_value",
            "etf_count", "updated_at"]
    return _upsert_rows("etf_market_flow", cols, rows)


def upsert_etf_valuation(symbol: str, rows: list[dict]) -> int:
    cols = ["symbol", "report_date", "total_mv", "negotiable_mv", "pe_ttm", "pb",
            "dividend_ratio", "updated_at"]
    for r in rows:
        r["symbol"] = symbol
    return _upsert_rows("etf_valuation", cols, rows)


def etf_ext_stats() -> dict:
    """ETF 增强数据覆盖 (数据管理页展示)"""
    conn = get_conn()
    q = lambda s: conn.execute(s).fetchone()
    quote_n, quote_sym, quote_last = q(
        "SELECT COUNT(*), COUNT(DISTINCT symbol), MAX(date) FROM etf_quote_ext")
    cap_n, cap_sym, cap_last = q(
        "SELECT COUNT(*), COUNT(DISTINCT symbol), MAX(date) FROM etf_capital")
    mg_n, mg_last = q("SELECT COUNT(*), MAX(date) FROM etf_margin")
    fl_n, fl_last = q("SELECT COUNT(*), MAX(date) FROM etf_market_flow")
    sh_n, sh_sym, sh_last = q(
        "SELECT COUNT(*), COUNT(DISTINCT symbol), MAX(date) FROM etf_share_daily "
        "WHERE shares IS NOT NULL")
    nav_n, nav_last = q(
        "SELECT COUNT(*), MAX(date) FROM etf_share_daily WHERE nav IS NOT NULL")
    nav_tot = q("SELECT COUNT(*) FROM etf_share_daily")[0][0]
    meta_n = q("SELECT COUNT(*) FROM etf_meta")[0]
    conn.close()
    return {"meta_symbols": meta_n or 0,
            "quote_bars": quote_n or 0, "quote_symbols": quote_sym or 0,
            "quote_last": quote_last or "-",
            "capital_bars": cap_n or 0, "capital_symbols": cap_sym or 0,
            "capital_last": cap_last or "-",
            "margin_bars": mg_n or 0, "margin_last": mg_last or "-",
            "flow_bars": fl_n or 0, "flow_last": fl_last or "-",
            "share_bars": sh_n or 0, "share_symbols": sh_sym or 0,
            "share_last": sh_last or "-",
            "nav_bars": nav_n or 0, "nav_last": nav_last or "-",
            "nav_rate": (round(nav_n / nav_tot, 4) if nav_tot else 0.0)}

def _has_year(table: str, symbol: str, year: int, min_rows: int = 200) -> bool:
    """该标的是否已有某年的完整年度数据 (回补缺口判断)

    规则: 行数 >= min_rows 视为完整; 当年数据从年初附近开始也视为完整,
    避免只同步了近几日就把整年跳过。
    """
    b, e = f"{year}-01-01", f"{year}-12-31"
    conn = get_conn()
    n, first = conn.execute(
        f"SELECT COUNT(*), MIN(date) FROM {table} WHERE symbol=? AND date BETWEEN ? AND ?",
        (symbol, b, e)).fetchone()
    conn.close()
    if (n or 0) >= min_rows:
        return True
    return bool(year == datetime.now().year and first and str(first)[5:10] <= "02-15")


def has_etf_quote_year(symbol: str, year: int) -> bool:
    return _has_year("etf_quote_ext", symbol, year)


def has_etf_capital_year(symbol: str, year: int) -> bool:
    return _has_year("etf_capital", symbol, year)

def _apply_official_flow(conn, flow: dict, window: int = 5) -> None:
    """用交易所官方份额覆盖资金流因子: 近 5 个交易日净申购 / 当前份额 × 100"""
    try:
        rows = conn.execute(
            "SELECT symbol, date, shares FROM etf_share_daily "
            "WHERE shares IS NOT NULL ORDER BY symbol, date").fetchall()
    except sqlite3.OperationalError:
        return
    hist = {}
    for sym, d, sh in rows:
        h = hist.setdefault(sym, [])
        if len(h) >= window:
            base = h[-window]
            if base and sh and sh > 0:
                flow.setdefault(d, {})[sym] = (float(sh) - float(base)) / float(sh) * 100.0
        h.append(sh)


def _apply_official_premium(conn, premium: dict) -> None:
    """官方份额 + 东财净值 → 本地算溢价率, 仅补华泰柏瑞缺失的日期

    单位净值口径与 IOPV 有差异, 且 QDII 净值滞后 T-1/T-2,
    因此只做兜底, 不覆盖已有数据。
    """
    try:
        rows = conn.execute(
            "SELECT s.symbol, s.date, b.close, s.nav FROM etf_share_daily s "
            "JOIN daily_bar b ON b.symbol = s.symbol AND b.date = s.date "
            "WHERE s.nav > 0 AND b.close > 0").fetchall()
    except sqlite3.OperationalError:
        return
    for sym, d, close, nav in rows:
        day = premium.setdefault(d, {})
        if sym not in day:
            day[sym] = (float(close) / float(nav) - 1.0) * 100.0


def load_etf_factor_maps() -> dict:
    """ETF 增强因子 (按日期索引, 供回测 as-of 查询)

    返回:
      premium: {date: {symbol: 溢价率%}}      — 华泰柏瑞实测值, 缺失时用「收盘价/净值」兜底
      flow:    {date: {symbol: 净申购强度%}}  — 近5日净申购 / 规模 × 100
      market:  {date: {"stock": 亿元, "all": 亿元}} — 全市场 ETF 当日净流入
    """
    conn = get_conn()
    premium, flow, market = {}, {}, {}
    try:
        for sym, d, v in conn.execute(
                "SELECT symbol, date, premium_ratio FROM etf_quote_ext "
                "WHERE premium_ratio IS NOT NULL"):
            premium.setdefault(d, {})[sym] = float(v)
        for sym, d, sub, scale in conn.execute(
                "SELECT symbol, date, near5_netbuy, market_scale FROM etf_capital "
                "WHERE near5_netbuy IS NOT NULL AND market_scale > 0"):
            flow.setdefault(d, {})[sym] = float(sub) / float(scale) * 100.0
        # 交易所官方份额覆盖面更广, 覆盖华泰柏瑞的净申购因子
        _apply_official_flow(conn, flow)
        _apply_official_premium(conn, premium)
        for d, cat, v in conn.execute(
                "SELECT date, category, net_value FROM etf_market_flow "
                "WHERE category IN ('all','stock') AND net_value IS NOT NULL"):
            market.setdefault(d, {})[cat] = float(v) / 1e8
    except sqlite3.OperationalError:
        # 旧库未建增强表: 返回空因子, 策略保持原有行为
        pass
    finally:
        conn.close()
    return {"premium": premium, "flow": flow, "market": market}

def _merge_div_events(lib_rows, gm_events):
    """只补不覆盖合并分红事件 → 返回应新增的 (date, cum_div) 行

    库内口径为准 (红线): lib_rows 已有的日期一律保留原值, 只插入缺失日期。
    新增行的累计分红按时间轴推进:
      - 走到库内已有日期 → 运行累计同步为库内 cum (库内权威, 原值不动)
      - 新的现金分红日   → 运行累计 + 单次现金分红
      - 新的折算日(无现金) → 记一条 cum 不变的 marker 行, 与库内折算起点行口径一致
    lib_rows: [(date, cum_div), ...] 升序; gm_events: [(date, cash, share_ratio), ...]
    返回 [(date, cum_div), ...] 升序, 仅含库内缺失的日期。
    """
    lib_map = dict(lib_rows)
    gm_cash = {d: c for d, c, _ in gm_events if c > 0}
    gm_split = {d for d, _, sr in gm_events if sr > 0}
    dates = sorted(set(lib_map) | set(gm_cash) | gm_split)
    out = []
    cum = 0.0
    for d in dates:
        if d in lib_map:
            cum = float(lib_map[d])                    # 库内日期: 同步累计, 原值不动
        else:
            cum = round(cum + gm_cash.get(d, 0.0), 6)
            out.append((d, cum))
    return out


def gm_update_dividends(symbols: list[str]) -> int:
    """掘金分红同步 (批量 GetDividendsSnapshot) → 落 gm_dividend_event
    → 只补不覆盖合并进 etf_dividend, 返回新增分红行数

    掘金给「单次每股现金分红」(cash_div), 库内 etf_dividend 是「累计分红」(cum_div),
    合并规则见 _merge_div_events; share_div_ratio (份额折算比例) 存 gm_dividend_event,
    供 gm_split_check 做权威校验 (只告警, 不改 _adjust_fund_splits 推断逻辑)。
    新鲜度写独立的 gm_dividend_sync: 不能写 etf_dividend_sync, 否则会把新浪源的
    30 天新鲜度过滤「喂饱」, 导致新浪分红同步被永久跳过。
    批量接口全库单次请求约 0.3s (旧逐只要 60s+), 故每天全量拉取, 不做增量窗口。
    """
    from downloaders import _gm_source
    from db import mark_gm_source
    gm = _gm_source()
    if gm is None or not gm.available():
        mark_gm_source(False)
        return 0
    syms = [s for s in dict.fromkeys(symbols) if s]
    if not syms:
        return 0
    try:
        events = gm.fetch_dividends_snapshot(syms)
    except Exception as e:
        print(f"[分红同步] 批量拉取失败: {e}", file=sys.stderr)
        mark_gm_source(False)
        return 0
    want = set(syms)
    by_sym: dict[str, list] = {}
    for ev in events or []:
        s = ev.get("symbol")
        if s in want:
            by_sym.setdefault(s, []).append(
                (ev["date"], float(ev.get("cash_div") or 0.0),
                 float(ev.get("share_div_ratio") or 0.0)))
    ts = datetime.now().isoformat(timespec="seconds")
    ev_rows = [(s, d, c, sr, ts) for s, evs in by_sym.items()
               for d, c, sr in evs]
    # 拉取成功即刷新新鲜度 (无事件的标的也留痕, 否则每天重复全量对账)
    synced = [(s, len(by_sym.get(s, [])), ts) for s in syms]
    conn = get_conn()
    added = 0
    try:
        if ev_rows:
            conn.executemany(
                "INSERT OR REPLACE INTO gm_dividend_event "
                "(symbol, date, cash_div, share_ratio, updated_at) VALUES (?,?,?,?,?)",
                ev_rows)
        conn.executemany(
            "INSERT OR REPLACE INTO gm_dividend_sync (symbol, events, updated_at) "
            "VALUES (?,?,?)", synced)
        for s in sorted(by_sym):
            have = conn.execute(
                "SELECT date, cum_div FROM etf_dividend WHERE symbol=? ORDER BY date",
                (s,)).fetchall()
            new_rows = _merge_div_events(have, by_sym[s])
            if new_rows:
                conn.executemany(
                    "INSERT OR IGNORE INTO etf_dividend (symbol, date, cum_div, updated_at) "
                    "VALUES (?,?,?,?)",
                    [(s, d, c, ts) for d, c in new_rows])
                added += len(new_rows)
        conn.commit()
    finally:
        conn.close()
    from db import mark_gm_source
    mark_gm_source(True)
    if added:
        import data_store
        data_store.invalidate_stats()   # n_div 变化 → 因子/回测缓存自动失效
    return added

def gm_split_check() -> dict:
    """份额折算校验: 库内启发式 (_adjust_fund_splits) vs 掘金权威 share_ratio

    只做校验告警 (DD8: 不改 _adjust_fund_splits 推断逻辑), 结果全量重写 gm_split_alert:
      missed_by_heuristic  权威有大幅折算 (1/share_ratio 落在启发式阈值之外) 但启发式漏检
      extra_by_heuristic   启发式检出价格跳变但权威无对应折算 (多半是现金除息缺口/数据缺口)
      ratio_mismatch       双方都检出但价格比与 1/share_ratio 偏差 > 25%
    事件日无行情 (库内未覆盖) 的不告警 —— 无法验证, 不算漏检。
    返回 {"missed": n, "extra": n, "mismatch": n, "events": n}
    """
    conn = get_conn()
    try:
        # 权威事件: 标的须在启发式宇宙内 (纯代码前缀, 与 price_limits.is_etf 同口径)
        auth = conn.execute(
            "SELECT symbol, date, share_ratio FROM gm_dividend_event "
            "WHERE share_ratio > 0 AND substr(symbol, 3, 2) IN "
            "('15','16','50','51','52','56','58')").fetchall()
        # 启发式检出: 与 _adjust_fund_splits 同阈值 (当日收盘/前收 >1.25 或 <0.80)
        heu = conn.execute(
            "SELECT symbol, date, close / prev_close FROM ("
            "  SELECT symbol, date, close, "
            "         LAG(close) OVER (PARTITION BY symbol ORDER BY date) AS prev_close "
            "  FROM daily_bar WHERE substr(symbol, 3, 2) IN "
            "      ('15','16','50','51','52','56','58')"
            ") WHERE prev_close > 0 AND close > 0 "
            "  AND (close / prev_close > 1.25 OR close / prev_close < 0.80)").fetchall()
        heu_by = {(s, d): float(r) for s, d, r in heu}
        auth_by = {(s, d): float(sr) for s, d, sr in auth}
        # 漏检候选: 权威大幅折算 (期望价格比 = 1/share_ratio 落在启发式阈值外)
        cand = [(s, d, sr) for s, d, sr in auth
                if (sr < 0.8 or sr > 1.25) and (s, d) not in heu_by]
        # 事件日必须有行情才可验证 (未覆盖期不算漏检)
        need: dict[str, set] = {}
        for s, d, _ in cand:
            need.setdefault(s, set()).add(d)
        covered = set()
        for s, ds in need.items():
            q = ",".join("?" * len(ds))
            for (dd,) in conn.execute(
                    f"SELECT date FROM daily_bar WHERE symbol=? AND date IN ({q})",
                    (s, *sorted(ds))):
                covered.add((s, dd))
        missed = [(s, d, sr) for s, d, sr in cand if (s, d) in covered]
        extra = [(s, d, r) for (s, d), r in heu_by.items() if (s, d) not in auth_by]
        mismatch = []
        for (s, d), r in heu_by.items():
            sr = auth_by.get((s, d))
            if sr and sr > 0:
                exp = 1.0 / sr
                if abs(r - exp) / exp > 0.25:
                    mismatch.append((s, d, r, exp, sr))
        now = datetime.now().isoformat(timespec="seconds")
        conn.execute("DELETE FROM gm_split_alert")
        rows = ([(s, d, "missed_by_heuristic",
                  json.dumps({"share_ratio": sr, "expected_ratio": round(1.0 / sr, 4),
                              "note": "权威有大幅折算, 启发式未检出"}, ensure_ascii=False), now)
                 for s, d, sr in missed]
                + [(s, d, "extra_by_heuristic",
                    json.dumps({"price_ratio": round(r, 4),
                                "note": "启发式检出跳变, 权威无折算事件 (可能为除息缺口)"},
                               ensure_ascii=False), now)
                   for s, d, r in extra]
                + [(s, d, "ratio_mismatch",
                    json.dumps({"price_ratio": round(r, 4), "expected_ratio": round(exp, 4),
                                "share_ratio": sr}, ensure_ascii=False), now)
                   for s, d, r, exp, sr in mismatch])
        if rows:
            conn.executemany(
                "INSERT OR REPLACE INTO gm_split_alert "
                "(symbol, date, kind, detail, updated_at) VALUES (?,?,?,?,?)", rows)
        conn.commit()
    finally:
        conn.close()
    return {"missed": len(missed), "extra": len(extra),
            "mismatch": len(mismatch), "events": len(auth)}


def gm_split_alert_list(limit: int = 500) -> list[dict]:
    """份额折算校验告警清单 (供数据管理页展示), 按类型、日期倒序"""
    conn = get_conn()
    try:
        rows = conn.execute(
            "SELECT symbol, date, kind, detail, updated_at FROM gm_split_alert "
            "ORDER BY kind, date DESC LIMIT ?", (limit,)).fetchall()
    finally:
        conn.close()
    return [{"symbol": r[0], "date": r[1], "kind": r[2],
             "detail": r[3] or "", "updated_at": r[4] or ""} for r in rows]

def gm_update_adj_factors() -> int:
    """掘金复权因子同步到 gm_adj_factor, 返回写入条数

    标的级快照 (当前值), 一天一次即可。用途: 为 ETF 份额折算提供权威校验,
    替代 _adjust_fund_splits 的启发式推断 (本期只做校验告警, 不改推断逻辑)。
    """
    from downloaders import _gm_source
    from db import mark_gm_source
    gm = _gm_source()
    if gm is None or not gm.available():
        mark_gm_source(False)
        return 0
    try:
        items = gm.fetch_instruments()
    except Exception:
        mark_gm_source(False)
        return 0
    if not items:
        mark_gm_source(False)
        return 0
    ts = datetime.now().isoformat(timespec="seconds")
    rows = [(it["symbol"], it.get("adj_factor"), it.get("sec_type"), ts)
            for it in items if it.get("symbol") and it.get("adj_factor")]
    if not rows:
        return 0
    conn = get_conn()
    try:
        conn.executemany(
            "INSERT OR REPLACE INTO gm_adj_factor (symbol, adj_factor, sec_type, updated_at) "
            "VALUES (?,?,?,?)", rows)
        conn.commit()
    finally:
        conn.close()
    from db import mark_gm_source
    mark_gm_source(True)
    return len(rows)

def gm_adj_factor_map() -> dict[str, float]:
    """{sh600519: adj_factor} — 掘金权威复权因子, 无记录返回空字典"""
    conn = get_conn()
    try:
        rows = conn.execute(
            "SELECT symbol, adj_factor FROM gm_adj_factor "
            "WHERE adj_factor IS NOT NULL").fetchall()
    except sqlite3.OperationalError:
        rows = []
    conn.close()
    return {r[0]: float(r[1]) for r in rows}
