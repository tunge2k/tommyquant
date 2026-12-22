"""SQLite 数据层 —— 历史回测数据 + 实时策略数据 统一存储 (拆分后主模块)

2026-12-11 拆分: 原 3060 行单文件按职责拆为
  db.py          连接/建表 (SCHEMA_SQL_*)/setting/宏观
  etf_store.py   ETF 存储 (清单/名称/指数估值/分红/份额/两融/资金流/gm_* 域)
  downloaders.py 四种下载器 (akshare 个股/ETF, TickPlus, 通达信盘后包, 掘金)
  feat_cache.py  因子缓存 (磁盘 + 进程 memo + flock 单飞)
本文件保留: 日线读写/统计/指纹/回测结果/运行记录/新闻/覆盖索引/财务/实时/任务队列,
并对四个新模块做 re-export 兼容垫片 —— 全部既有 `import data_store` /
`from data_store import X` 导入方零改动。
"""
import json
import os
import sqlite3
import pandas as pd
import numpy as np
from datetime import datetime, timedelta

from db import get_conn, init_db
from db import get_ro_conn, seed_data_stats, rebuild_data_stats
from db import get_setting, set_setting, get_all_settings
from db import macro_upsert, macro_history, macro_latest
from db import SCHEMA_SQL_CORE, SCHEMA_SQL_ETF, SCHEMA_SQL_PAPER

# ==================== 兼容垫片 (动态 re-export) ====================
# 2026-12-11 拆分后, ETF/下载器/因子缓存的实现住在三个新模块; 垫片用 __getattr__
# 动态转发, 使 `data_store.X` 属性访问与 mock.patch(submodule.X) 都作用于
# 实现模块的真实绑定 (测试兼容)。db 的名字仍静态 re-export (核心依赖)。

import db as _db
import etf_store as _etf_store
import downloaders as _downloaders
import feat_cache as _feat_cache

_SHIM_MODULES = (_db, _etf_store, _downloaders, _feat_cache)


def __getattr__(name):
    """data_store 兼容垫片: 本模块未定义的名字按序到四个新模块查找"""
    for mod in _SHIM_MODULES:
        try:
            value = getattr(mod, name)
        except AttributeError:
            continue
        if value is not None or name in dir(mod):
            return value
    raise AttributeError(f"module 'data_store' has no attribute {name!r}")


def __dir__():
    return sorted(set(globals()) | {n for m in _SHIM_MODULES for n in dir(m)})


# ==================== 行情写入/读取 ====================
_DAILY_BAR_COLS = ["symbol", "date", "open", "high", "low", "close",
                   "volume", "amount", "outstanding_share", "turnover", "asset_type"]
# 缺失时必须保留旧值的列 (增量源普遍不提供)
_DAILY_BAR_KEEP = ("outstanding_share", "turnover")


class _DailyBarUpsert:
    """daily_bar UPSERT 语句与行清洗 (issue #34: 不再整行覆盖非空字段)

    增量源(gm/tdx/tickplus/新浪快照)只提供 OHLCV, 旧实现 INSERT OR REPLACE 会把
    早期写入的 turnover / outstanding_share 覆盖成 NULL。改为 ON CONFLICT DO UPDATE:
      - turnover / outstanding_share: COALESCE(新值, 旧值), 即新值缺失时保留旧值;
      - 其它列按现行语义用新值覆盖 (excluded.*)。
    同时做单位断言: turnover 必须落在 [0,1](小数), outstanding_share > 0, 越界置空。
    """
    COLS = _DAILY_BAR_COLS
    _KEEP = _DAILY_BAR_KEEP
    SQL = (
        f"INSERT INTO daily_bar ({','.join(_DAILY_BAR_COLS)}) "
        f"VALUES ({','.join(['?'] * len(_DAILY_BAR_COLS))}) "
        "ON CONFLICT(symbol, date) DO UPDATE SET "
        + ", ".join(
            (f"{c} = COALESCE(excluded.{c}, daily_bar.{c})"
             if c in _DAILY_BAR_KEEP else f"{c} = excluded.{c}")
            for c in _DAILY_BAR_COLS[2:])
    )

    @staticmethod
    def clean(rows):
        """单位断言: turnover∈[0,1] 且 outstanding_share>0, 越界/非数置 None 并计数"""
        bad = 0
        for r in rows:
            for i in (8, 9):                 # outstanding_share, turnover
                v = r[i]
                if v is None:
                    continue
                try:
                    f = float(v)
                except (TypeError, ValueError):
                    r[i] = None
                    bad += 1
                    continue
                ok = (0.0 <= f <= 1.0) if i == 9 else (f > 0)
                if not np.isfinite(f) or not ok:
                    r[i] = None
                    bad += 1
                else:
                    r[i] = f
        return bad


def upsert_bars(symbol: str, df: pd.DataFrame, asset_type: str = "stock"):
    """批量写入日线 (UPSERT, 换手/股本缺失时保留旧值)"""
    if df is None or df.empty:
        return 0
    df = df.copy()
    df["symbol"] = symbol
    df["asset_type"] = asset_type
    df["date"] = pd.to_datetime(df["date"]).dt.strftime("%Y-%m-%d")
    cols = _DailyBarUpsert.COLS
    for c in cols[2:]:
        if c not in df.columns:
            df[c] = np.nan
    rows = df[cols].replace({np.nan: None}).values.tolist()
    bad = _DailyBarUpsert.clean(rows)
    if bad:
        print(f"[upsert_bars] {symbol}: {bad} 个换手/股本值越界已置空", flush=True)
    conn = get_conn()
    conn.executemany(_DailyBarUpsert.SQL, rows)
    conn.commit()
    n = len(rows)
    conn.close()
    fill_turnover_shares([r[1] for r in rows])   # issue #34: 补齐换手/股本
    log_download(symbol, "ok", n, rows[0][1], rows[-1][1])
    return n

def upsert_bars_batch(buckets: dict, asset_type: str = "stock") -> int:
    """多标的单事务批量写日线与下载日志 (TickPlus 按日全市场快补专用)

    逐只 upsert_bars 每只一次 connect+commit, 全市场 2000+ 只实测仅 1-3 只/秒,
    必然超出 worker 时限; 本函数 daily_bar / download_log 各一次 executemany +
    单次 commit, 秒级完成。buckets: {symbol: [record,...]}, record 含
    date/open/high/low/close/volume/amount 等列。返回写入行数。
    """
    if not buckets:
        return 0
    now = datetime.now().isoformat(timespec="seconds")
    bar_rows, log_rows = [], []
    for sym, recs in buckets.items():
        if not recs:
            continue
        dates = []
        for r in recs:
            d = r["date"]
            # 已是 YYYY-MM-DD 直接用 (逐行 pd.to_datetime 对 2000+ 行要 3s)
            if not (isinstance(d, str) and len(d) == 10 and d[4] == "-"):
                d = pd.to_datetime(d).strftime("%Y-%m-%d")
            dates.append(d)
            bar_rows.append([sym, d, r.get("open"), r.get("high"), r.get("low"),
                             r.get("close"), r.get("volume"), r.get("amount"),
                             r.get("outstanding_share"), r.get("turnover"),
                             asset_type])
        log_rows.append((sym, "ok", len(recs), min(dates), max(dates), now))
    if not bar_rows:
        return 0
    bad = _DailyBarUpsert.clean(bar_rows)
    if bad:
        print(f"[upsert_bars_batch] {bad} 个换手/股本值越界已置空", flush=True)
    conn = get_conn()
    try:
        conn.executemany(_DailyBarUpsert.SQL, bar_rows)
        conn.executemany(
            "INSERT OR REPLACE INTO download_log VALUES (?,?,?,?,?,?)", log_rows)
        conn.commit()
    finally:
        conn.close()
    # issue #34: 增量源不带换手/股本 → 落库后按 volume/流通股本 立即补齐
    fill_turnover_shares(sorted({r[1] for r in bar_rows}))
    return len(bar_rows)


_FILL_SHARES_SQL = (
    "UPDATE daily_bar SET outstanding_share = ("
    "  SELECT b.outstanding_share FROM daily_bar b "
    "  WHERE b.symbol = daily_bar.symbol AND b.date < daily_bar.date "
    "    AND b.outstanding_share IS NOT NULL "
    "  ORDER BY b.date DESC LIMIT 1) "
    "WHERE date = ? AND outstanding_share IS NULL AND volume > 0"
)
_FILL_TURN_SQL = (
    "UPDATE daily_bar SET turnover = CAST(volume AS REAL) / outstanding_share "
    "WHERE date = ? AND turnover IS NULL AND volume > 0 AND outstanding_share > 0"
)


def fill_turnover_shares(dates) -> int:
    """issue #34: 为新写入的日期补齐流通股本与换手率 (增量源不提供这两列)。

    口径: turnover(小数) = volume(股) / outstanding_share(股);
    流通股本取该标的最近一个非空值 (变动频率极低)。返回补齐的换手行数。
    """
    dates = [d for d in dict.fromkeys(dates or []) if d]
    if not dates:
        return 0
    conn = get_conn()
    n = 0
    try:
        for d in dates:
            conn.execute(_FILL_SHARES_SQL, (d,))
            cur = conn.execute(_FILL_TURN_SQL, (d,))
            n += cur.rowcount or 0
        conn.commit()
    finally:
        conn.close()
    return n


def load_bars(symbol: str) -> pd.DataFrame | None:
    conn = get_conn()
    df = pd.read_sql(
        "SELECT date,open,high,low,close,volume,amount,outstanding_share,turnover "
        "FROM daily_bar WHERE symbol=? ORDER BY date", conn, params=[symbol])
    conn.close()
    if df.empty:
        return None
    df["date"] = pd.to_datetime(df["date"])
    return df


def list_symbols() -> list[str]:
    conn = get_conn()
    out = [r[0] for r in conn.execute("SELECT DISTINCT symbol FROM daily_bar").fetchall()]
    conn.close()
    return out


_STATS_CACHE = {"ts": 0.0, "data": None}


def last_coverage_date(min_symbols: int = 1000) -> str | None:
    """全市场真正有数据的最后交易日

    MAX(date) 会被个别标的 (如指数或刚补了单根K线的股票) 抬高。
    回测终点/补全起点必须用「当日至少 min_symbols 只标的有K线」的日期,
    否则最后一天大量持仓取不到行情, 净值会假性塌陷。
    """
    conn = get_ro_conn()
    row = conn.execute(
        "SELECT date FROM daily_bar GROUP BY date HAVING COUNT(*) >= ? "
        "ORDER BY date DESC LIMIT 1", (min_symbols,)).fetchone()
    conn.close()
    return row[0] if row else None


def db_stats(ttl: float = 30.0) -> dict:
    """库统计。

    issue #35: symbols / bars 改读 data_symbol 小表与 data_count 计数器 (O(1)),
    不再每次 rerun 对 1,180 万行 daily_bar 做 COUNT(*)（容器冷读实测 28.6 s）。
    计数器由 db.py 的触发器在写库事务内维护, 断电/回滚随事务一起恢复;
    计数器缺失（新库、迁移前）时回退一次精确 COUNT 并落库。
    first_date / last_date 走 idx_bar_date 索引 (MIN/MAX 单点下降, 不扫表)。
    """
    import time
    now = time.time()
    if _STATS_CACHE["data"] is not None and now - _STATS_CACHE["ts"] < ttl:
        return dict(_STATS_CACHE["data"])

    def _read(conn):
        q = lambda sql: conn.execute(sql).fetchone()[0]
        row = conn.execute("SELECT n FROM data_count WHERE name='bars'").fetchone()
        return {
            "symbols": q("SELECT COUNT(*) FROM data_symbol"),
            "bars": row[0] if row else None,
            "first_date": q("SELECT MIN(date) FROM daily_bar") or "-",
            "last_date": q("SELECT MAX(date) FROM daily_bar") or "-",
            "runs": q("SELECT COUNT(*) FROM strategy_run"),
            "picks": q("SELECT COUNT(*) FROM pick_record"),
            "news": q("SELECT COUNT(*) FROM news"),
        }

    conn = get_ro_conn()
    try:
        stats = _read(conn)
    except sqlite3.Error:
        stats = None                       # 老库还没建统计表 (未跑 init_db)
    finally:
        conn.close()
    if stats is None:
        init_db()                          # 幂等补建 data_count/data_symbol 与触发器
        conn = get_ro_conn()
        try:
            stats = _read(conn)
        finally:
            conn.close()
    if stats["bars"] is None or (stats["symbols"] == 0 and stats["last_date"] != "-"):
        seed_data_stats()                 # 计数器未种子 → 精确统计一次并落库
        conn = get_ro_conn()
        try:
            stats = _read(conn)
        finally:
            conn.close()
    stats["bars"] = stats["bars"] or 0
    # 全市场覆盖到的最后一天 (回测终点/增量补全起点都用它)
    stats["coverage_last_date"] = last_coverage_date() or stats["last_date"]
    _STATS_CACHE["ts"] = now
    _STATS_CACHE["data"] = stats
    return dict(stats)


def log_download(symbol, status, rows, first_date, last_date):
    conn = get_conn()
    conn.execute(
        "INSERT OR REPLACE INTO download_log VALUES (?,?,?,?,?,?)",
        (symbol, status, rows, first_date, last_date, datetime.now().isoformat(timespec="seconds")))
    conn.commit()
    conn.close()

# ==================== 数据指纹 (缓存失效依据) ====================

_FP_CACHE = {"value": None, "ts": 0.0}
# 本进程内首次观测到当前指纹的时刻: 盘后补全期间 K 线连续写入, 指纹每隔几十秒就变,
# 用「指纹已稳定多久」判断此刻是否值得重算因子 (否则重算一次还没算完数据又变了)。
_FP_CHANGE = {"value": None, "ts": 0.0}


def fingerprint_age() -> float:
    """当前数据指纹在本进程内已保持不变的秒数 (数据持续写入时接近 0)"""
    import time
    if _FP_CHANGE["value"] is None:
        return 1e9
    return time.time() - _FP_CHANGE["ts"]


def data_fingerprint() -> str:
    """数据指纹: 股票数+K线总数+最早/最新日期。数据一变, 回测/因子缓存自动失效

    必须包含 bars 总数: 只补某一天的数据时 last_date 可能不变 (MAX(date) 早被抬高),
    仅靠日期会让因子缓存沿用旧行情。

    进程级短 TTL: Streamlit 每次交互都 rerun。issue #35 后 db_stats 只读单行计数器
    (毫秒级), 指纹本身仍保持 15 s 进程缓存, 语义与返回值结构不变。
    """
    import time
    now = time.time()
    if _FP_CACHE["value"] is not None and now - _FP_CACHE["ts"] < 15.0:
        return _FP_CACHE["value"]
    s = db_stats()
    # 分红事件数影响 ETF 后复权因子, 名称影响跨境/港股分类, 都必须纳入指纹
    conn = get_ro_conn()
    try:
        n_div = conn.execute("SELECT COUNT(*) FROM etf_dividend").fetchone()[0]
        n_name = conn.execute("SELECT COUNT(*) FROM etf_name").fetchone()[0]
    except sqlite3.OperationalError:
        n_div = n_name = 0
    conn.close()
    fp = (f"{s['symbols']}_{s['bars']}_{s['first_date']}_{s['last_date']}"
          f"_d{n_div}_n{n_name}")
    _FP_CACHE["value"] = fp
    _FP_CACHE["ts"] = now
    if _FP_CHANGE["value"] != fp:
        _FP_CHANGE["value"] = fp
        _FP_CHANGE["ts"] = now
    return fp


def invalidate_stats():
    """写数据之后调用, 让下一次 db_stats() 重新统计"""
    _STATS_CACHE["data"] = None
    _STATS_CACHE["ts"] = 0.0
    _FP_CACHE["value"] = None
    _FP_CACHE["ts"] = 0.0


# ==================== 回测结果缓存 (SQLite 持久化) ====================

def get_backtest_cache(cache_key: str) -> dict | None:
    conn = get_conn()
    row = conn.execute(
        "SELECT payload FROM backtest_cache WHERE cache_key=?", (cache_key,)).fetchone()
    conn.close()
    if not row:
        return None
    import json as _json
    try:
        return _json.loads(row[0])
    except Exception:
        return None


def save_backtest_cache(cache_key: str, strategy: str, params: str,
                        fingerprint: str, payload: dict):
    import json as _json
    conn = get_conn()
    # 只保留当前数据指纹的缓存, 旧指纹缓存自动清理
    conn.execute("DELETE FROM backtest_cache WHERE fingerprint != ?", (fingerprint,))
    conn.execute(
        "INSERT OR REPLACE INTO backtest_cache "
        "(cache_key, strategy, params, fingerprint, payload, created_at) VALUES (?,?,?,?,?,?)",
        (cache_key, strategy, params, fingerprint,
         _json.dumps(payload, ensure_ascii=False, default=str),
         datetime.now().isoformat(timespec="seconds")))
    conn.commit()
    conn.close()


# ==================== 回测结果 (参数不变时长期回显) ====================

def get_backtest_result(strategy: str, param_sig: str) -> dict | None:
    """按 (策略, 参数签名) 取最近一次回测结果 (含成交/持仓明细)"""
    return _query_backtest_result(
        "WHERE strategy=? AND param_sig=?", (strategy, param_sig))


def get_latest_backtest_result(strategy: str) -> dict | None:
    """取该策略最近一次回测结果 (任意参数), 用于参数变更后先回显旧结果"""
    return _query_backtest_result(
        "WHERE strategy=? ORDER BY created_at DESC LIMIT 1", (strategy,))


def _query_backtest_result(where: str, args: tuple) -> dict | None:
    import json as _json
    conn = get_conn()
    row = conn.execute(
        "SELECT payload, params, fingerprint, created_at, param_sig "
        f"FROM backtest_result {where}", args).fetchone()
    conn.close()
    if not row:
        return None
    try:
        payload = _json.loads(row[0])
    except Exception:
        return None
    try:
        params = _json.loads(row[1]) if row[1] else {}
    except Exception:
        params = {}
    return {"payload": payload, "params": params,
            "fingerprint": row[2] or "", "created_at": row[3] or "",
            "param_sig": row[4] or ""}


def save_backtest_result(strategy: str, param_sig: str, params: dict,
                         fingerprint: str, payload: dict):
    """保存回测结果; 同参数重复回测覆盖, 每个策略只保留最近 10 组参数"""
    import json as _json
    conn = get_conn()
    conn.execute(
        "INSERT OR REPLACE INTO backtest_result "
        "(strategy, param_sig, params, fingerprint, payload, created_at) VALUES (?,?,?,?,?,?)",
        (strategy, param_sig, _json.dumps(params, ensure_ascii=False, default=str),
         fingerprint, _json.dumps(payload, ensure_ascii=False, default=str),
         datetime.now().isoformat(timespec="seconds")))
    conn.execute(
        "DELETE FROM backtest_result WHERE strategy=? AND param_sig NOT IN "
        "(SELECT param_sig FROM backtest_result WHERE strategy=? "
        " ORDER BY created_at DESC LIMIT 10)", (strategy, strategy))
    conn.commit()
    conn.close()


def save_best_backtest(strategy: str, metric_name: str, metric_value: float,
                       params: dict, fingerprint: str, payload: dict,
                       settings: dict | None = None):
    """保存/更新某策略的历史最优回测结果 (每策略一条, 含完整配置快照)"""
    import json as _json
    conn = get_conn()
    conn.execute(
        "INSERT OR REPLACE INTO best_backtest "
        "(strategy, metric_name, metric_value, params, settings, fingerprint, "
        " payload, created_at) VALUES (?,?,?,?,?,?,?,?)",
        (strategy, metric_name, float(metric_value),
         _json.dumps(params, ensure_ascii=False, default=str),
         _json.dumps(settings or {}, ensure_ascii=False, default=str),
         fingerprint, _json.dumps(payload, ensure_ascii=False, default=str),
         datetime.now().isoformat(timespec="seconds")))
    conn.commit()
    conn.close()


def get_best_backtest(strategy: str):
    """读取某策略的历史最优回测; 无记录返回 None"""
    import json as _json
    conn = get_conn()
    row = conn.execute(
        "SELECT metric_name, metric_value, params, settings, fingerprint, payload, created_at "
        "FROM best_backtest WHERE strategy=?", (strategy,)).fetchone()
    conn.close()
    if not row:
        return None
    def _loads(s):
        try:
            return _json.loads(s) if s else {}
        except Exception:
            return {}
    return {"metric_name": row[0] or "total_return", "metric_value": float(row[1] or 0),
            "params": row[2] or "{}", "settings": _loads(row[3]),
            "fingerprint": row[4] or "", "payload": _loads(row[5]),
            "created_at": row[6] or ""}


def log_param_restore(strategy: str, metric_name: str, best_metric: float,
                      new_metric: float, matched: bool, detail: dict,
                      params: dict | None = None, settings: dict | None = None):
    """写入一条「最优参数恢复」确认记录"""
    import json as _json
    conn = get_conn()
    conn.execute(
        "INSERT INTO param_restore_log (strategy, restored_at, metric_name, "
        "best_metric, new_metric, matched, detail, params, settings) "
        "VALUES (?,?,?,?,?,?,?,?,?)",
        (strategy, datetime.now().isoformat(timespec="seconds"), metric_name,
         float(best_metric), float(new_metric), 1 if matched else 0,
         _json.dumps(detail, ensure_ascii=False, default=str),
         _json.dumps(params or {}, ensure_ascii=False, default=str),
         _json.dumps(settings or {}, ensure_ascii=False, default=str)))
    conn.commit()
    conn.close()


def get_param_restore_log(strategy: str, limit: int = 3) -> list[dict]:
    """最近若干条参数恢复确认记录"""
    import json as _json
    conn = get_conn()
    rows = conn.execute(
        "SELECT restored_at, metric_name, best_metric, new_metric, matched, detail "
        "FROM param_restore_log WHERE strategy=? ORDER BY id DESC LIMIT ?",
        (strategy, int(limit))).fetchall()
    conn.close()
    out = []
    for r in rows:
        try:
            detail = _json.loads(r[5]) if r[5] else {}
        except Exception:
            detail = {}
        out.append({"restored_at": r[0], "metric_name": r[1],
                    "best_metric": r[2], "new_metric": r[3],
                    "matched": bool(r[4]), "detail": detail})
    return out

# ==================== 策略运行记录 ====================

import json

def save_run(kind: str, strategy: str, params: dict, metrics: dict) -> int:
    conn = get_conn()
    cur = conn.execute(
        "INSERT INTO strategy_run (run_time, kind, strategy, params, metrics) VALUES (?,?,?,?,?)",
        (datetime.now().isoformat(timespec="seconds"), kind, strategy,
         json.dumps(params, ensure_ascii=False, default=str),
         json.dumps(metrics, ensure_ascii=False, default=str)))
    conn.commit()
    run_id = cur.lastrowid
    conn.close()
    return run_id


def save_picks(run_id: int, picks: pd.DataFrame):
    if picks is None or picks.empty:
        return
    conn = get_conn()
    rows = [(run_id, r["sina_code"], r["date"], r["close"],
             r.get("ret_20"), r.get("cap_yi"), r.get("turnover_pct"))
            for _, r in picks.iterrows()]
    conn.executemany(
        "INSERT INTO pick_record (run_id,symbol,pick_date,close,ret_20,cap_yi,turnover_pct) "
        "VALUES (?,?,?,?,?,?,?)", rows)
    conn.commit()
    conn.close()


def get_recent_picks(limit: int = 50) -> pd.DataFrame:
    """最近选股记录 (供投资组合页展示模拟持仓与历史)"""
    conn = get_conn()
    rows = conn.execute(
        "SELECT pr.symbol, pr.pick_date, pr.close, pr.ret_20, pr.cap_yi, "
        "pr.turnover_pct, sr.strategy, sr.run_time "
        "FROM pick_record pr JOIN strategy_run sr ON sr.id = pr.run_id "
        "ORDER BY pr.pick_date DESC, sr.run_time DESC LIMIT ?",
        (limit,)).fetchall()
    conn.close()
    if not rows:
        return pd.DataFrame()
    return pd.DataFrame(rows, columns=[
        "symbol", "pick_date", "close", "ret_20", "cap_yi",
        "turnover_pct", "strategy", "run_time"])


# ==================== 今日选股快照缓存 (issue #39) ====================

def save_pick_cache(strategy: str, pick_date: str, params_key: str,
                    rows: list, fingerprint: str = None) -> str:
    """写入/覆盖一次选股快照, 返回生成时间 (页面显示「快照生成于…」)"""
    now = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    conn = get_conn()
    conn.execute(
        "INSERT OR REPLACE INTO pick_cache "
        "(strategy,pick_date,params_key,fingerprint,rows,created_at) VALUES (?,?,?,?,?,?)",
        (strategy, pick_date, params_key, fingerprint,
         json.dumps(rows, ensure_ascii=False), now))
    conn.commit()
    conn.close()
    return now


def get_pick_cache(strategy: str, params_key: str, pick_date: str = None) -> dict | None:
    """读选股快照: 指定 pick_date 精确取, 否则取该参数下最近一天

    参数 (params_key) 变化即换键, 不会拿旧参数的结果冒充新参数。
    """
    conn = get_conn()
    try:
        if pick_date:
            r = conn.execute(
                "SELECT pick_date,fingerprint,rows,created_at FROM pick_cache "
                "WHERE strategy=? AND params_key=? AND pick_date=?",
                (strategy, params_key, pick_date)).fetchone()
        else:
            r = conn.execute(
                "SELECT pick_date,fingerprint,rows,created_at FROM pick_cache "
                "WHERE strategy=? AND params_key=? ORDER BY pick_date DESC LIMIT 1",
                (strategy, params_key)).fetchone()
    finally:
        conn.close()
    if not r:
        return None
    try:
        rows = json.loads(r[2] or "[]")
    except Exception:
        return None
    return {"pick_date": r[0], "fingerprint": r[1], "rows": rows, "created_at": r[3]}


def save_news(items: list[dict]):
    """items: [{date, source, symbol, title, content, sentiment, source_time}]
    多源去重: 按 title_hash, 保留 source_time 最早的来源 (避免垃圾转载)
    """
    if not items:
        return
    import hashlib
    conn = get_conn()

    # 第一步: 所有条目算 hash, 找出重复 hash 里 source_time 最早的那条
    best = {}   # hash -> item
    for it in items:
        title = (it.get("title") or "").strip()
        if not title:
            continue
        h = hashlib.md5(title.encode("utf-8")).hexdigest()
        it["title_hash"] = h
        st = it.get("source_time") or it.get("date") or "9999-99-99"
        it["source_time"] = st
        prev = best.get(h)
        if prev is None or st < prev.get("source_time", "9999-99-99"):
            best[h] = it

    # 第二步: 跟库内已有数据比较, 仍保留最早来源
    for h, it in best.items():
        row = conn.execute(
            "SELECT id, source_time FROM news WHERE title_hash=?", (h,)).fetchone()
        if row:
            if it["source_time"] < (row[1] or "9999-99-99"):
                conn.execute(
                    "UPDATE news SET source=?, symbol=?, title=?, content=?, date=?, source_time=?, link=? WHERE id=?",
                    (it["source"], it.get("symbol"), it.get("title"),
                     it.get("content"), it.get("date"), it["source_time"],
                     it.get("link"), row[0]))
        else:
            conn.execute(
                "INSERT INTO news (date,source,symbol,title,content,sentiment,title_hash,source_time,link) "
                "VALUES (?,?,?,?,?,?,?,?,?)",
                (it.get("date"), it["source"], it.get("symbol"),
                 it.get("title"), it.get("content"), it.get("sentiment"),
                 h, it["source_time"], it.get("link")))
    conn.commit()
    conn.close()


def get_news_detail(news_id: int) -> dict | None:
    """读取单条新闻详情"""
    conn = get_conn()
    row = conn.execute(
        "SELECT id, date, source, symbol, title, content, source_time, link FROM news WHERE id=?",
        (news_id,)).fetchone()
    conn.close()
    if not row:
        return None
    cols = ["id", "date", "source", "symbol", "title", "content", "source_time", "link"]
    return dict(zip(cols, row))

# ==================== 数据覆盖索引 (增量补全的核心) ====================

def coverage_get(dataset: str, symbol: str) -> tuple[str, str] | None:
    """返回 (start_date, end_date) 已覆盖区间, 无记录返回 None"""
    conn = get_conn()
    row = conn.execute(
        "SELECT start_date, end_date FROM data_coverage WHERE dataset=? AND symbol=?",
        (dataset, symbol)).fetchone()
    conn.close()
    return (row[0], row[1]) if row else None


def coverage_set(dataset: str, symbol: str, start: str, end: str, rows: int = 0):
    conn = get_conn()
    now = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    cur = conn.execute(
        "SELECT start_date, end_date, rows FROM data_coverage WHERE dataset=? AND symbol=?",
        (dataset, symbol)).fetchone()
    if cur:
        s = min(filter(None, [cur[0], start])) if start else cur[0]
        e = max(filter(None, [cur[1], end])) if end else cur[1]
        conn.execute(
            "UPDATE data_coverage SET start_date=?, end_date=?, rows=rows+?, updated_at=? "
            "WHERE dataset=? AND symbol=?",
            (s, e, rows, now, dataset, symbol))
    else:
        conn.execute(
            "INSERT INTO data_coverage (dataset,symbol,start_date,end_date,rows,updated_at) "
            "VALUES (?,?,?,?,?,?)", (dataset, symbol, start, end, rows, now))
    conn.commit()
    conn.close()


def coverage_set_batch(dataset: str, updates: dict) -> int:
    """多标的单事务批量合并覆盖索引, 返回处理标的数

    逐只 coverage_set 每只一次 connect+commit, 实测 2212 只要 291s —— 是
    TickPlus 全市场快补的真正瓶颈; 本函数一次事务「读现有区间→合并→写回」,
    秒级完成。updates: {symbol: (start, end, rows)}
    """
    if not updates:
        return 0
    now = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    items = list(updates.items())
    out = []
    conn = get_conn()
    try:
        for i in range(0, len(items), 500):   # 分批查, 避开 SQLite 变量数上限
            chunk = items[i:i + 500]
            marks = ",".join("?" * len(chunk))
            have = {r[0]: r[1:] for r in conn.execute(
                f"SELECT symbol, start_date, end_date, rows FROM data_coverage "
                f"WHERE dataset=? AND symbol IN ({marks})",
                [dataset] + [s for s, _ in chunk]).fetchall()}
            for sym, (start, end, n) in chunk:
                cur = have.get(sym)
                if cur:
                    s = min(filter(None, [cur[0], start])) if start else cur[0]
                    e = max(filter(None, [cur[1], end])) if end else cur[1]
                    out.append((dataset, sym, s, e, (cur[2] or 0) + n, now))
                else:
                    out.append((dataset, sym, start, end, n, now))
        conn.executemany(
            "INSERT OR REPLACE INTO data_coverage "
            "(dataset,symbol,start_date,end_date,rows,updated_at) VALUES (?,?,?,?,?,?)",
            out)
        conn.commit()
    finally:
        conn.close()
    return len(out)


def coverage_stats(dataset: str = "daily_bar") -> dict:
    conn = get_conn()
    row = conn.execute(
        "SELECT COUNT(*), MIN(start_date), MAX(end_date), SUM(rows) "
        "FROM data_coverage WHERE dataset=?", (dataset,)).fetchone()
    conn.close()
    return {"symbols": row[0] or 0, "start": row[1], "end": row[2], "rows": row[3] or 0}


def get_bar_range(symbol: str) -> tuple[str, str] | None:
    """该标的日线在库内的实际区间"""
    conn = get_conn()
    row = conn.execute(
        "SELECT MIN(date), MAX(date) FROM daily_bar WHERE symbol=?", (symbol,)).fetchone()
    conn.close()
    return (row[0], row[1]) if row and row[0] else None


def get_latest_closes(symbols: list[str]) -> dict[str, tuple[str, float]]:
    """批量取多只股票最新收盘价: {symbol: (date, close)}"""
    if not symbols:
        return {}
    conn = get_conn()
    placeholders = ",".join("?" * len(symbols))
    rows = conn.execute(
        f"SELECT b.symbol, b.date, b.close FROM daily_bar b "
        f"INNER JOIN (SELECT symbol, MAX(date) md FROM daily_bar "
        f"WHERE symbol IN ({placeholders}) GROUP BY symbol) m "
        f"ON b.symbol = m.symbol AND b.date = m.md",
        symbols).fetchall()
    conn.close()
    return {r[0]: (r[1], r[2]) for r in rows}


def get_all_bar_ranges() -> dict:
    """{symbol: (min_date, max_date, rows)} 一次查询全部, 避免 N 次往返

    rows 用于判断「首根K线能否当上市日」: 只有 1~2 根的标的往往只是某天的
    全市场快照, 不能当作上市起点 (否则 plan_bars 会把历史缺口永久跳过)。
    """
    conn = get_conn()
    rows = conn.execute(
        "SELECT symbol, MIN(date), MAX(date), COUNT(*) FROM daily_bar GROUP BY symbol").fetchall()
    conn.close()
    return {r[0]: (r[1], r[2], r[3]) for r in rows}


def get_all_coverage(dataset: str = "daily_bar") -> dict:
    """{symbol: (start_date, end_date)} 覆盖索引, 用于规划缺口 (不重复下载)"""
    conn = get_conn()
    rows = conn.execute(
        "SELECT symbol, start_date, end_date FROM data_coverage WHERE dataset=?",
        (dataset,)).fetchall()
    conn.close()
    return {r[0]: (r[1], r[2]) for r in rows if r[1] and r[2]}


def latest_bar_map() -> dict:
    """{symbol: (最新收盘价, 股本)} 一次查询, 用于本地估算估值"""
    conn = get_conn()
    rows = conn.execute(
        "SELECT b.symbol, b.close, b.outstanding_share FROM daily_bar b "
        "JOIN (SELECT symbol, MAX(date) d FROM daily_bar GROUP BY symbol) t "
        "ON b.symbol=t.symbol AND b.date=t.d").fetchall()
    conn.close()
    return {r[0]: (r[1], r[2]) for r in rows}

# ==================== 财务数据 ====================

# 财报字段 (upsert 时逐列 COALESCE: 本次没取到就保留旧值, 不清空)
_FUND_COLS = (
    "ann_date", "eps", "bps", "revenue", "net_profit", "revenue_yoy", "profit_yoy",
    "roe", "gross_margin", "debt_ratio", "goodwill", "goodwill_ratio", "pe_ttm", "pb",
    "total_mv", "industry", "ocf_per_share", "operating_profit", "is_st",
    "ocf_to_revenue", "ebt", "fin_exp", "current_ratio", "quick_ratio", "fcff", "roic",
)

# issue #39: 原实现用 INSERT OR REPLACE 整行重写 —— 财报回填 (backfill_fundamentals)
# 不带估值字段, 一次回填就把 pe_ttm/pb/total_mv 全清成 NULL (全库 5238 只 PE 全空)。
# 改为 ON CONFLICT DO UPDATE: 逐列 COALESCE(excluded, 旧值), 只补不清。
_FUND_UPSERT_SQL = (
    "INSERT INTO fundamental (symbol,report_date," + ",".join(_FUND_COLS) + ",updated_at) "
    "VALUES (" + ",".join(["?"] * (len(_FUND_COLS) + 3)) + ") "
    "ON CONFLICT(symbol,report_date) DO UPDATE SET "
    + ",".join(f"{c}=COALESCE(excluded.{c},fundamental.{c})" for c in _FUND_COLS)
    + ",updated_at=excluded.updated_at"
)


def upsert_fundamentals(items: list[dict]) -> int:
    """批量写入财务指标, items 需含 symbol + report_date

    只补不清: 本次抓取为空的字段保留库内旧值 (估值快照 pe_ttm/pb/total_mv 不会被
    下一次财报回填清掉, issue #39)。
    """
    if not items:
        return 0
    now = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    conn = get_conn()
    n = 0
    for it in items:
        if not it.get("symbol") or not it.get("report_date"):
            continue
        conn.execute(_FUND_UPSERT_SQL,
                     (it["symbol"], it["report_date"])
                     + tuple(it.get(c) for c in _FUND_COLS) + (now,))
        n += 1
    conn.commit()
    conn.close()
    return n


def load_fundamentals(asof: str = None) -> dict:
    """读取每只股票最新一期财务数据 {symbol: {...}}
    asof: 截止公告日 (回测时避免用未来数据)
    """
    conn = get_conn()
    if asof:
        rows = conn.execute(
            "SELECT f.* FROM fundamental f "
            "JOIN (SELECT symbol, MAX(report_date) rd FROM fundamental "
            "      WHERE ann_date IS NULL OR ann_date <= ? GROUP BY symbol) t "
            "ON f.symbol=t.symbol AND f.report_date=t.rd", (asof,)).fetchall()
    else:
        rows = conn.execute(
            "SELECT f.* FROM fundamental f "
            "JOIN (SELECT symbol, MAX(report_date) rd FROM fundamental GROUP BY symbol) t "
            "ON f.symbol=t.symbol AND f.report_date=t.rd").fetchall()
    cols = [d[0] for d in conn.execute("SELECT * FROM fundamental LIMIT 0").description]
    conn.close()
    return {r[0]: dict(zip(cols, r)) for r in rows}


def fundamental_stats() -> dict:
    conn = get_conn()
    row = conn.execute(
        "SELECT COUNT(DISTINCT symbol), COUNT(*), MAX(report_date) FROM fundamental").fetchone()
    conn.close()
    return {"symbols": row[0] or 0, "rows": row[1] or 0, "latest_report": row[2]}


def cleanup_fundamentals() -> int:
    """删除非沪深A股的脏记录 (北交所/新三板/B股等)"""
    conn = get_conn()
    cur = conn.execute(
        "DELETE FROM fundamental WHERE symbol NOT LIKE 'sh6%' "
        "AND symbol NOT LIKE 'sz0%' AND symbol NOT LIKE 'sz3%'")
    n = cur.rowcount
    conn.commit()
    conn.close()
    return n


def update_valuation(items: list[dict]) -> int:
    """把 PE/PB/总市值 快照更新到每只股票最新一期财报行上"""
    if not items:
        return 0
    conn = get_conn()
    n = 0
    for it in items:
        cur = conn.execute(
            "UPDATE fundamental SET pe_ttm=?, pb=?, total_mv=? "
            "WHERE symbol=? AND report_date=(SELECT MAX(report_date) FROM fundamental WHERE symbol=?)",
            (it.get("pe_ttm"), it.get("pb"), it.get("total_mv"), it["symbol"], it["symbol"]))
        n += cur.rowcount
    conn.commit()
    conn.close()
    return n


def upsert_dividends(items: list[dict]) -> int:
    """批量写入分红送配记录, items 需含 symbol + report_date (仅现金分红>0)"""
    if not items:
        return 0
    now = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    conn = get_conn()
    n = 0
    for it in items:
        if not it.get("symbol") or not it.get("report_date"):
            continue
        # 已有记录取更早公告日 (预案公告 -> 实施), 分红额取较大值
        old = conn.execute(
            "SELECT cash_div_ps, ann_date FROM dividend WHERE symbol=? AND report_date=?",
            (it["symbol"], it["report_date"])).fetchone()
        div = it.get("cash_div_ps")
        if old and old[0] is not None and div is not None:
            div = max(old[0], div)
        ann = it.get("ann_date")
        if old and old[1] and ann:
            ann = min(old[1], ann)
        elif old and old[1]:
            ann = old[1]
        conn.execute(
            "INSERT OR REPLACE INTO dividend (symbol,report_date,cash_div_ps,ann_date,updated_at) "
            "VALUES (?,?,?,?,?)",
            (it["symbol"], it["report_date"], div, ann, now))
        n += 1
    conn.commit()
    conn.close()
    return n


def load_dividend_years(asof: str = None) -> dict:
    """读取 {symbol: set(财年 int)} — asof 公告日之前已公告过现金分红的记录

    回测防未来函数: ann_date > asof 的分红记录不计入
    """
    conn = get_conn()
    if asof:
        rows = conn.execute(
            "SELECT symbol, report_date FROM dividend "
            "WHERE ann_date IS NULL OR ann_date <= ?", (asof,)).fetchall()
    else:
        rows = conn.execute("SELECT symbol, report_date FROM dividend").fetchall()
    conn.close()
    out: dict = {}
    for sym, rd in rows:
        try:
            out.setdefault(sym, set()).add(int(str(rd)[:4]))
        except (ValueError, TypeError):
            continue
    return out

# ==================== 实时行情 ====================

def save_realtime(items: list[dict]) -> int:
    if not items:
        return 0
    conn = get_conn()
    conn.executemany(
        "INSERT OR REPLACE INTO realtime_quote "
        "(symbol,ts,price,pct,open,high,low,pre_close,volume,amount,turnover) "
        "VALUES (?,?,?,?,?,?,?,?,?,?,?)",
        [(it["symbol"], it["ts"], it.get("price"), it.get("pct"), it.get("open"),
          it.get("high"), it.get("low"), it.get("pre_close"), it.get("volume"),
          it.get("amount"), it.get("turnover")) for it in items if it.get("symbol") and it.get("ts")])
    conn.commit()
    conn.close()
    return len(items)


def cleanup_realtime(keep_days: int = 2) -> int:
    """清理过期的实时快照 (只保留最近 keep_days 天)

    快照表按 ts 累积, 快频采集下每天可增百万行; 只保留近两日即可满足
    "估值用当日快照" 的需求, 过期数据没有留存价值。
    """
    conn = get_conn()
    cutoff = (datetime.now() - timedelta(days=keep_days)).strftime("%Y-%m-%d %H:%M:%S")
    cur = conn.execute("DELETE FROM realtime_quote WHERE ts < ?", (cutoff,))
    n = cur.rowcount
    conn.commit()
    conn.close()
    return n


def load_realtime_latest(symbols: list[str] = None) -> dict:
    """每只标的的最新一条快照"""
    conn = get_conn()
    q = ("SELECT r.* FROM realtime_quote r JOIN "
         "(SELECT symbol, MAX(ts) ts FROM realtime_quote GROUP BY symbol) t "
         "ON r.symbol=t.symbol AND r.ts=t.ts")
    rows = conn.execute(q).fetchall()
    cols = [d[0] for d in conn.execute("SELECT * FROM realtime_quote LIMIT 0").description]
    conn.close()
    out = {r[0]: dict(zip(cols, r)) for r in rows}
    if symbols:
        out = {k: v for k, v in out.items() if k in set(symbols)}
    return out

# ==================== 任务队列 ====================

def task_create(dataset: str, params: dict, message: str = "") -> int:
    import json
    conn = get_conn()
    cur = conn.execute(
        "INSERT INTO data_task (dataset,params,status,progress,message,created_at) "
        "VALUES (?,?,?,?,?,?)",
        (dataset, json.dumps(params, ensure_ascii=False), "pending", "0%", message,
         datetime.now().strftime("%Y-%m-%d %H:%M:%S")))
    tid = cur.lastrowid
    conn.commit()
    conn.close()
    return tid


def task_update(tid: int, status: str, progress: str = "", message: str = ""):
    conn = get_conn()
    fin = datetime.now().strftime("%Y-%m-%d %H:%M:%S") if status in ("done", "failed") else None
    conn.execute(
        "UPDATE data_task SET status=?, progress=?, message=?, finished_at=COALESCE(?, finished_at) "
        "WHERE id=?", (status, progress, message, fin, tid))
    conn.commit()
    conn.close()


def task_list(limit: int = 20, status: str = None) -> list[dict]:
    conn = get_conn()
    if status:
        rows = conn.execute(
            "SELECT * FROM data_task WHERE status=? ORDER BY id DESC LIMIT ?",
            (status, limit)).fetchall()
    else:
        rows = conn.execute(
            "SELECT * FROM data_task ORDER BY id DESC LIMIT ?", (limit,)).fetchall()
    cols = [d[0] for d in conn.execute("SELECT * FROM data_task LIMIT 0").description]
    conn.close()
    return [dict(zip(cols, r)) for r in rows]


def task_recover_stale(message: str = "服务重启，任务中断（未自动续跑）") -> int:
    """把遗留的 running 任务标记为 failed。

    Worker 是单进程串行消费: 进程被容器重建/崩溃杀掉后, 该行会永远停在
    running 0%, 而 task_next_pending() 只取 pending, 因此永远不会续跑。
    启动时先清理, 避免页面上出现「卡住的下载任务」。
    """
    conn = get_conn()
    cur = conn.execute(
        "UPDATE data_task SET status='failed', message=?, finished_at=? "
        "WHERE status='running'",
        (message, datetime.now().strftime("%Y-%m-%d %H:%M:%S")))
    n = cur.rowcount
    conn.commit()
    conn.close()
    return n


def task_next_pending() -> dict | None:
    conn = get_conn()
    row = conn.execute(
        "SELECT * FROM data_task WHERE status='pending' ORDER BY id LIMIT 1").fetchone()
    if not row:
        conn.close()
        return None
    cols = [d[0] for d in conn.execute("SELECT * FROM data_task LIMIT 0").description]
    conn.close()
    return dict(zip(cols, row))
