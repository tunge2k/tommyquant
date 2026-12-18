"""模拟交易账户引擎

产品口径（2026-11-29）:
  1. 每个账户独立记录资金 / 持仓 / 成交流水, 初始资金由用户创建时指定;
  2. 费率在建仓时从「参数设置 · 交易成本」快照继承 (fee_json), 之后不再随设置变化;
  3. 交易规则跟随所选策略, 四类策略都只在连续竞价时段用实时价成交:
     - ETF网格策略 / ETF调仓策略: 纯价格触发, 逐笔判断;
     - ETF策略 / 市值策略: 选品信号取最近一个已完成日线 (盘中即昨日收盘),
       成交用当前实时价, 决策不含当日未完成 K 线, 无事后偏差;
  4. 每笔成交写入 paper_trade, 卖出同时记录已实现盈亏 (扣费后)。

不追求与回测逐笔一致: 回测用 T+1 开盘撮合, 模拟交易用「当时可见价格」直接撮合,
用于验证策略方向与费率影响, 不做成交概率/排队建模。
"""
from __future__ import annotations

import json
import math
import sys
import threading
import time
from datetime import datetime

import data_store
import price_limits
from backtest_engine import (
    CostModel, MarketCapStrategy, _filter_market_cap_universe,
    _etf_name_map, is_overseas_etf, market_cap_from_params,
    SignalEvent, MarketBarEvent, BaseStrategy,
)

STRATEGY_ETF = "ETF策略"
STRATEGY_REBALANCE = "ETF调仓策略"
STRATEGY_GRID = "ETF网格策略"
STRATEGY_MCAP = "市值策略"
ALL_STRATEGIES = (STRATEGY_ETF, STRATEGY_REBALANCE, STRATEGY_GRID, STRATEGY_MCAP)
# 盘中实时价触发的策略; 其余为收盘后按日线信号推进
INTRADAY_STRATEGIES = (STRATEGY_GRID, STRATEGY_REBALANCE)

LOT = 100
MIN_TRADE_AMOUNT = 3000.0        # 碎单下限: 不足 max(3000, 持仓0.5%) 不交易
PRICE_REBAL_THRESHOLD = 0.04     # 价格相对上次成交价 ±4% 触发调仓

_LOCK = threading.RLock()
_RT_LOCK = threading.Lock()
_RT_TS = 0.0
_RT_CODES: dict[str, float] = {}      # 标的 → 最近一次刷新成功时间
_RT_THREAD: threading.Thread | None = None
_BARS_CACHE = {"ts": 0.0, "data": {}}


# ==================== 基础工具 ====================

def _now() -> str:
    return datetime.now().strftime("%Y-%m-%d %H:%M:%S")


def _today() -> str:
    return datetime.now().strftime("%Y-%m-%d")


def _in_trading_hours(now: datetime | None = None) -> bool:
    """连续竞价时段 9:30-11:30 / 13:00-14:57

    排除开盘集合竞价 (9:15-9:25) 与收盘集合竞价 (14:57-15:00):
    这段时间行情价只是参考/虚拟成交价, 不能当成可成交价。
    """
    now = now or datetime.now()
    if now.weekday() >= 5:
        return False
    hm = now.hour * 60 + now.minute
    return (9 * 60 + 30 <= hm <= 11 * 60 + 30) or (13 * 60 <= hm <= 14 * 60 + 57)


def _longest_run(directions: list[str], target: str) -> int:
    longest = current = 0
    for d in directions:
        current = current + 1 if d == target else 0
        longest = max(longest, current)
    return longest


def _name_of(code: str, names: dict | None = None) -> str:
    names = names if names is not None else _etf_name_map()
    return str(names.get(code) or code)


# ==================== 账户 CRUD ====================

def create_account(name: str, strategy: str, initial_capital: float,
                   params: dict | None = None, fee: dict | None = None) -> int:
    """新建模拟交易账户; 费率缺省时从当前「参数设置」快照继承。"""
    # custom:<name> 自定义策略: 校验存在于 custom_strategy 表即放行
    if strategy.startswith("custom:"):
        import custom_strategy
        if not custom_strategy.get_strategy(strategy.split("custom:", 1)[1]):
            raise ValueError(f"未知自定义策略: {strategy}")
    elif strategy not in ALL_STRATEGIES:
        raise ValueError(f"未知策略: {strategy}")
    capital = float(initial_capital)
    if capital <= 0:
        raise ValueError("初始资金必须大于 0")
    fee = dict(fee or get_current_fee())
    conn = data_store.get_conn()
    cur = conn.execute(
        "INSERT INTO paper_account (name,strategy,params,fee,initial_capital,cash,"
        "created_at,start_date,status) VALUES (?,?,?,?,?,?,?,?,?)",
        (name or strategy, strategy,
         json.dumps(params or {}, ensure_ascii=False),
         json.dumps(fee, ensure_ascii=False),
         capital, capital, _now(), _today(), "active"))
    aid = int(cur.lastrowid)
    conn.commit()
    conn.close()
    return aid


def get_current_fee() -> dict:
    """当前「参数设置 · 交易成本」快照 (与回测共用同一套键)"""
    get = data_store.get_setting
    return {
        # issue #23 P2.1: 兜底默认对齐 app_settings 真实值(万9), 不再用旧万1.154
        "commission_rate": float(get("cost_commission_rate", 0.0009)),
        "commission_min": float(get("cost_commission_min", 1.0)),
        "etf_commission_rate": float(get("cost_etf_commission_rate", 0.0001)),
        "etf_commission_min": float(get("cost_etf_commission_min", 0.2)),
        "stamp_tax_rate": float(get("cost_stamp_tax_rate", 0.0005)),
        "transfer_fee_rate": float(get("cost_transfer_fee_rate", 0.00001)),
        "slippage_rate": float(get("cost_slippage_rate", 0.001)),
    }


def _row_to_account(row, cols) -> dict:
    acc = dict(zip(cols, row))
    for k in ("params", "fee"):
        try:
            acc[k] = json.loads(acc.get(k) or "{}")
        except Exception:
            acc[k] = {}
    return acc


_ACC_COLS = ("id", "name", "strategy", "params", "fee", "initial_capital",
             "cash", "created_at", "start_date", "status", "last_tick",
             "last_daily_date", "last_tick_msg")


def list_accounts(status: str | None = None) -> list[dict]:
    conn = data_store.get_conn()
    q = f"SELECT {','.join(_ACC_COLS)} FROM paper_account"
    args: tuple = ()
    if status:
        q += " WHERE status=?"
        args = (status,)
    rows = conn.execute(q + " ORDER BY id", args).fetchall()
    conn.close()
    return [_row_to_account(r, _ACC_COLS) for r in rows]


def get_account(aid: int) -> dict | None:
    conn = data_store.get_conn()
    row = conn.execute(
        f"SELECT {','.join(_ACC_COLS)} FROM paper_account WHERE id=?", (aid,)).fetchone()
    conn.close()
    return _row_to_account(row, _ACC_COLS) if row else None


def delete_account(aid: int) -> None:
    conn = data_store.get_conn()
    for q in ("DELETE FROM paper_account WHERE id=?",
              "DELETE FROM paper_position WHERE account_id=?",
              "DELETE FROM paper_trade WHERE account_id=?"):
        conn.execute(q, (aid,))
    conn.commit()
    conn.close()


def set_status(aid: int, status: str) -> None:
    conn = data_store.get_conn()
    conn.execute("UPDATE paper_account SET status=? WHERE id=?", (status, aid))
    conn.commit()
    conn.close()


def get_positions(aid: int, conn=None) -> list[dict]:
    """当前持仓 (可按传入连接读取未提交数据, 供 tick 内部使用)"""
    own = conn is None
    if own:
        conn = data_store.get_conn()
    try:
        rows = conn.execute(
            "SELECT code,name,qty,cost,entry_date,ref_price,mb,ms,last_dir,"
            "sig_dir,sig_cnt "
            "FROM paper_position WHERE account_id=? ORDER BY code", (aid,)).fetchall()
    finally:
        if own:
            conn.close()
    cols = ("code", "name", "qty", "cost", "entry_date", "ref_price",
            "mb", "ms", "last_dir", "sig_dir", "sig_cnt")
    return [dict(zip(cols, r)) for r in rows if r[2]]


def get_trades(aid: int, limit: int = 200, conn=None) -> list[dict]:
    """成交流水 (倒序); 可按传入连接读取未提交数据"""
    own = conn is None
    if own:
        conn = data_store.get_conn()
    try:
        rows = conn.execute(
            "SELECT id,ts,trade_date,code,name,side,price,qty,amount,fee,pnl,reason "
            "FROM paper_trade WHERE account_id=? ORDER BY id DESC LIMIT ?",
            (aid, int(limit))).fetchall()
    finally:
        if own:
            conn.close()
    cols = ("id", "ts", "trade_date", "code", "name", "side", "price", "qty",
            "amount", "fee", "pnl", "reason")
    return [dict(zip(cols, r)) for r in rows]


# ==================== 行情 ====================

# 盘中快照最大可接受年龄(秒): 超过则视为过期, 不参与撮合判定
# worker 每 10s 落一批, 取 90s 留足余量(接口偶发慢/网络抖动)
MAX_SNAPSHOT_AGE_SEC = 90.0


def _snapshot_age_sec(ts_str: str) -> float | None:
    """快照 ts 距今多少秒; 无法解析返回 None"""
    try:
        ts = datetime.strptime(str(ts_str)[:19], "%Y-%m-%d %H:%M:%S")
    except (ValueError, TypeError):
        return None
    return (datetime.now() - ts).total_seconds()


# 撮合过程中记录行情可用性诊断 (供界面显示"未成交原因"); 线程本地, 避免多线程串味
_PRICE_STATE = threading.local()


def _price_note() -> str:
    """最近一次 _price_map 记录的行情可用性诊断"""
    return getattr(_PRICE_STATE, "note", "") or ""


def _price_map(codes: list[str], intraday: bool = False,
               max_age_sec: float | None = None) -> dict[str, float]:
    """取价格: 优先库内当日实时快照, 缺失退回最新收盘价

    快照只接受**当天**的: 盘中主动刷新拉取; 盘后不拉外网, 但仍用当天最后一条
    快照估值 (约等于收盘价)。否则日线未补到当天时, 非交易时段会退回上周五的
    收盘价, 与界面浏览器直连的实时行情对不上 (表现为上下盈亏数字矛盾)。

    max_age_sec > 0 (盘中撮合场景): 快照年龄超限的标的**既不返回价格也不退回
    日线收盘价** —— 用几十秒前的旧价 (或昨日收盘价) 判定网格/调仓阈值, 正是
    "该成交却没成交" 的根因; 本轮宁可不下单, 等新快照落地。
    max_age_sec 为 None (估值展示场景): 不限年龄, 保持原有口径 (含退回日线收盘价)。
    """
    codes = [c for c in dict.fromkeys(codes) if c]
    out: dict[str, float] = {}
    _PRICE_STATE.note = ""
    if not codes:
        return out
    if intraday:
        _refresh_realtime(codes)
    try:
        rt = data_store.load_realtime_latest(codes)
    except Exception:
        rt = {}
    today = _today()
    limit = 0 if max_age_sec is None else max_age_sec
    for code, row in rt.items():
        if str(row.get("ts") or "")[:10] != today:
            continue                      # 隔日旧快照不用于估值
        px = row.get("price")
        if not px:
            continue
        if limit > 0:
            age = _snapshot_age_sec(row.get("ts"))
            if age is not None and age > limit:
                continue                  # 快照过期: 本轮不用它判定
        out[code] = float(px)
    missing = [c for c in codes if c not in out]
    skipped: list[str] = []
    if limit > 0:
        # 盘中严格模式: 缺失/过期的标的直接不参与撮合, 不退回日线收盘价
        skipped = missing
        missing = []
    if missing:
        try:
            closes = data_store.get_latest_closes(missing)
        except Exception:
            closes = {}
        for code, (_d, px) in closes.items():
            if px:
                out[code] = float(px)
    if skipped:
        _PRICE_STATE.note = (f"行情快照不可用 ({len(skipped)}/{len(codes)} 只: "
                              f"过期或缺失, 等待新快照)")
    return out


def _refresh_realtime(codes: list[str], min_interval: float = 5.0,
                      wait: float = 20.0) -> bool:
    """拉一次实时快照 (全进程节流, 避免多账户重复请求)

    返回 True 表示本次确实拿到了**新鲜**快照 (已写库), False 表示被节流或超时。

    行情接口偶发长时间无响应, 直接调用会把推进线程永久卡死 (表现为模拟盘不动)。
    这里放到子线程并限时等待; 超时则本轮**不撮合** (宁可跳过, 也不用旧价成交),
    否则会用几十秒前的价格判定网格/调仓阈值, 造成"该成交却没成交"。

    节流按**标的**记录刷新时间: 同一标的在 min_interval 内刷新过就不重复请求;
    不同账户持仓不同, 各自的标的都能及时拿到新快照。
    """
    global _RT_TS, _RT_THREAD, _RT_CODES
    if not _RT_LOCK.acquire(timeout=wait):
        return False          # 别的线程正在刷新, 等不到就让本轮跳过
    try:
        now = time.time()
        # 节流: 本批标的若都已在本窗口内刷新过, 直接沿用库内快照
        if codes and all(now - _RT_CODES.get(c, 0.0) < min_interval for c in codes):
            return False
        if _RT_THREAD is not None and _RT_THREAD.is_alive():
            return False          # 上一次请求还没返回, 不叠加挂起线程
        _RT_TS = now
        import data_manager

        ok = {"v": False}

        def _work():
            try:
                data_manager.ensure_realtime_fast(list(codes))
                ok["v"] = True
            except Exception as exc:
                print(f"[paper] 实时行情刷新失败: {exc}", file=sys.stderr)

        _RT_THREAD = threading.Thread(target=_work, name="paper-rt", daemon=True)
        _RT_THREAD.start()
        _RT_THREAD.join(wait)
        if _RT_THREAD.is_alive():
            return False          # 超时: 快照未落地, 本轮跳过撮合
        if ok["v"]:
            for c in codes:
                _RT_CODES[c] = now
        return bool(ok["v"])
    except Exception:
        return False
    finally:
        _RT_LOCK.release()


def _latest_bar_date() -> str | None:
    conn = data_store.get_conn()
    row = conn.execute("SELECT MAX(date) FROM daily_bar").fetchone()
    conn.close()
    return row[0] if row and row[0] else None


def _etf_bars(days: int = 420, ttl: float = 300.0) -> dict:
    """近 N 个自然日的场内基金日线 {code: DataFrame}, 进程内缓存 5 分钟"""
    if _BARS_CACHE["data"] and time.time() - _BARS_CACHE["ts"] < ttl:
        return _BARS_CACHE["data"]
    import pandas as pd
    from datetime import timedelta
    end = _latest_bar_date()
    if not end:
        return {}
    start = (datetime.strptime(end, "%Y-%m-%d") - timedelta(days=days)).strftime("%Y-%m-%d")
    # 用主键 (symbol,date) 的范围扫描代替 LIKE 前缀: 容器内实测 LIKE 一次约 60 秒
    prefixes = ("sh50", "sh51", "sh52", "sh56", "sh58", "sz15", "sz16")
    span = " OR ".join(f"(symbol >= '{p}' AND symbol < '{p[:-1]}{chr(ord(p[-1]) + 1)}')"
                       for p in prefixes)
    conn = data_store.get_conn()
    rows = conn.execute(
        f"SELECT symbol,date,close,amount FROM daily_bar "
        f"WHERE date>=? AND ({span}) ORDER BY symbol,date", (start,)).fetchall()
    conn.close()
    out: dict = {}
    for sym, d, close, amount in rows:
        out.setdefault(sym, []).append((d, close, amount))
    data = {}
    for sym, items in out.items():
        df = pd.DataFrame(items, columns=["date", "close", "amount"])
        df["date"] = pd.to_datetime(df["date"])
        data[sym] = df
    _BARS_CACHE.update(ts=time.time(), data=data)
    return data


def _etf_rank(kind: str, days: int = 60, min_history: int = 120,
              min_amount: float = 0.01, overseas_only: bool = True) -> list[str]:
    """场内基金排序: kind=amount 按近20日日均成交额 / kind=momentum 按多周期动量加权"""
    bars = _etf_bars()
    names = _etf_name_map()
    floor = float(min_amount) * 1e8
    out = []
    for code, df in bars.items():
        if len(df) < int(min_history):
            continue
        if overseas_only:
            nm = str(names.get(code) or "")
            if nm and not is_overseas_etf(nm):
                continue
        close = df["close"].astype(float)
        last = float(close.iloc[-1])
        if last <= 0:
            continue
        if kind == "amount":
            amt = float(df["amount"].tail(20).mean())
            if amt >= floor:
                out.append((amt, code))
            continue
        score = 0.0
        weights = ((20, 0.2), (120, 0.3), (250, 0.5))
        ok = True
        for win, w in weights:
            if len(close) <= win:
                ok = False
                break
            prev = float(close.iloc[-1 - win])
            if prev <= 0:
                ok = False
                break
            score += (last / prev - 1.0) * w
        # 历史不足时退化到可用的最短窗口
        if not ok:
            if len(close) <= days:
                continue
            prev = float(close.iloc[-1 - days])
            if prev <= 0:
                continue
            score = last / prev - 1.0
        amt = float(df["amount"].tail(20).mean())
        if amt < floor:
            continue
        out.append((score, code))
    out.sort(key=lambda x: (-x[0], x[1]))
    return [c for _, c in out]


# ==================== 成交执行 ====================

def _log_trade(conn, aid, code, name, side, price, qty, amount, fee, pnl,
               reason, ts=None) -> None:
    ts = ts or _now()
    conn.execute(
        "INSERT INTO paper_trade (account_id,ts,trade_date,code,name,side,price,"
        "qty,amount,fee,pnl,reason) VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
        (aid, ts, ts[:10], code, name, side, round(price, 4), int(qty),
         round(amount, 2), round(fee, 2), round(pnl, 2), reason))


def _effective_fill(cm: CostModel, code: str, side: str, qty: int,
                    ref_price: float) -> tuple[float, float, float]:
    """返回 (成交价, 成交额, 费用合计)"""
    fp, comm, stamp, trans, slip, impact = cm.calc_fill(code, side, qty, ref_price, 0.0)
    amount = fp * qty
    fee = comm + stamp + trans + slip + impact
    return fp, amount, fee


def _prev_closes(conn, codes: list[str], trade_date: str) -> dict[str, float]:
    """trade_date 之前最近一根日线的收盘价 {code: close} (涨跌停基准 = 昨收)

    只认 trade_date 之前的 K 线: 盘中即使日线已补到当日, 也不用当日收盘价
    当昨收, 否则涨跌停价会被算错。
    """
    codes = [c for c in dict.fromkeys(codes) if c]
    if not codes:
        return {}
    ph = ",".join("?" * len(codes))
    rows = conn.execute(
        f"SELECT b.symbol, b.close FROM daily_bar b "
        f"INNER JOIN (SELECT symbol, MAX(date) md FROM daily_bar "
        f"WHERE symbol IN ({ph}) AND date < ? GROUP BY symbol) m "
        f"ON b.symbol=m.symbol AND b.date=m.md",
        (*codes, trade_date)).fetchall()
    return {r[0]: float(r[1]) for r in rows if r[1]}


def _is_st_code(code: str, trade_date: str) -> bool:
    """按公告日取当日可见的 ST 标记 (与回测 engine.limit_rules 同源);
    取不到按非 ST 处理, 即按默认板块涨跌幅, 不因缺字段跳过涨跌停判定。"""
    try:
        from engine.limit_rules import _is_st_symbol
        return bool(_is_st_symbol(code, trade_date))
    except Exception:
        return False


def _pre_close_of(conn, code: str, trade_date: str) -> float | None:
    """涨跌停基准价: 优先当日实时快照的 pre_close, 缺失退回 trade_date 前最近日线收盘"""
    day = str(trade_date)[:10]
    try:
        row = conn.execute(
            "SELECT ts,pre_close FROM realtime_quote WHERE symbol=? AND ts>=? "
            "ORDER BY ts DESC LIMIT 1", (code, day + " 00:00:00")).fetchone()
        if row and str(row[0])[:10] == day and row[1] and float(row[1]) > 0:
            return float(row[1])
    except Exception:
        pass
    return _prev_closes(conn, [code], trade_date).get(code)


def _can_fill(side: str, code: str, px: float, pre_close: float | None,
              is_st: bool, trade_date: str) -> tuple[bool, str]:
    """现价能否在该方向成交 (第一段: 涨跌停价格拦截)

    - 买入现价 ≥ 涨停价 / 卖出现价 ≤ 跌停价 → 不可成交, 附拒绝原因。
    - 差值 > PRICE_TOL (半分钱) 必须放行, 涨停下方 1 分照常成交。
    - 板块口径与回测一致 (主板10%/创业科创20%/北交所30%, ETF 10%);
      is_st 取不到时按板块默认涨跌幅, 不因缺字段放行。
    - issue #17 第二段盘口钩子: 封单金额/五档深度/部分成交接入后在此扩展
      depth 参数与判定, 不改撮合链路, 不引入新依赖/新表。

    返回 (是否可成交, 拒绝原因); 可成交时原因为空串。
    """
    if not px or float(px) <= 0 or not pre_close or float(pre_close) <= 0:
        return True, ""
    pct = price_limits.price_limit_pct(code, trade_date, is_st)
    up, down = price_limits.limit_prices(pre_close, pct)
    if side == "buy" and (price_limits.at_price(px, up) or float(px) > up):
        return False, f"涨停拦截 ({code} 现价 {px:.2f} 达涨停价 {up:.2f}, 拒绝买入)"
    if side == "sell" and (price_limits.at_price(px, down) or float(px) < down):
        return False, f"跌停拦截 ({code} 现价 {px:.2f} 达跌停价 {down:.2f}, 拒绝卖出)"
    return True, ""


def _limit_block_reason(conn, code, price, side: str, trade_date: str) -> str | None:
    """盘中实时价撮合的涨跌停拦截 (由 _buy/_sell 入口统一调用)

    基准价优先取当日快照 pre_close, 缺失退回昨收日线; 取不到时不拦截
    (无法判定, 宁可放行也不误伤)。返回拦截原因字符串, 可成交返回 None。
    """
    try:
        if not price or float(price) <= 0:
            return None
        prev = _pre_close_of(conn, code, trade_date)
        if not prev or prev <= 0:
            return None
        ok, note = _can_fill(side, code, price, prev,
                             _is_st_code(code, trade_date), trade_date)
        return None if ok else note
    except Exception:
        return None      # 拦截判定自身异常不阻断正常交易


def _buy(conn, aid, code, name, qty, ref_price, reason, cm: CostModel,
         ts: str | None = None) -> float | None:
    """按 100 股整手下单; 含费超现金时逐手递减, 返回实际成交价"""
    note = _limit_block_reason(conn, code, ref_price, "buy", (ts or _now())[:10])
    if note:
        _PRICE_STATE.note = note
        return None
    qty = int(qty // LOT) * LOT
    cash = float(conn.execute(
        "SELECT cash FROM paper_account WHERE id=?", (aid,)).fetchone()[0])
    fp = amount = fee = 0.0
    while qty >= LOT:
        fp, amount, fee = _effective_fill(cm, code, "buy", qty, ref_price)
        if amount + fee <= cash + 1e-9:
            break
        qty -= LOT
    if qty < LOT:
        return None
    conn.execute("UPDATE paper_account SET cash=? WHERE id=?",
                 (round(cash - amount - fee, 4), aid))
    pos = conn.execute(
        "SELECT qty,cost FROM paper_position WHERE account_id=? AND code=?",
        (aid, code)).fetchone()
    if pos:
        new_qty = int(pos[0]) + qty
        new_cost = (float(pos[1]) * int(pos[0]) + fp * qty) / new_qty
        conn.execute(
            "UPDATE paper_position SET qty=?,cost=?,ref_price=?,mb=mb+1,ms=0,"
            "last_dir='buy' WHERE account_id=? AND code=?",
            (new_qty, round(new_cost, 4), round(fp, 4), aid, code))
    else:
        conn.execute(
            "INSERT INTO paper_position (account_id,code,name,qty,cost,entry_date,"
            "ref_price,mb,ms,last_dir) VALUES (?,?,?,?,?,?,?,?,?,?)",
            (aid, code, name, qty, round(fp, 4), _today(), round(fp, 4), 1, 0, "buy"))
    _log_trade(conn, aid, code, name, "buy", fp, qty, amount, fee, 0.0, reason, ts)
    return fp


def _sell(conn, aid, code, name, qty, ref_price, reason, cm: CostModel,
          ts: str | None = None) -> float | None:
    """卖出不超过持仓数量; 非清仓时按 100 股整手, 返回实际成交价"""
    note = _limit_block_reason(conn, code, ref_price, "sell", (ts or _now())[:10])
    if note:
        _PRICE_STATE.note = note
        return None
    pos = conn.execute(
        "SELECT qty,cost,last_dir FROM paper_position WHERE account_id=? AND code=?",
        (aid, code)).fetchone()
    if not pos or int(pos[0]) <= 0:
        return None
    held = int(pos[0])
    qty = min(int(qty), held)
    if qty < held:
        qty = qty // LOT * LOT
    if qty <= 0:
        return None
    fp, amount, fee = _effective_fill(cm, code, "sell", qty, ref_price)
    cash = float(conn.execute(
        "SELECT cash FROM paper_account WHERE id=?", (aid,)).fetchone()[0])
    conn.execute("UPDATE paper_account SET cash=? WHERE id=?",
                 (round(cash + amount - fee, 4), aid))
    pnl = (fp - float(pos[1])) * qty - fee
    left = held - qty
    if left <= 0:
        conn.execute("DELETE FROM paper_position WHERE account_id=? AND code=?",
                     (aid, code))
    else:
        conn.execute(
            "UPDATE paper_position SET qty=?,ref_price=?,ms=ms+1,mb=0,last_dir='sell' "
            "WHERE account_id=? AND code=?",
            (left, round(fp, 4), aid, code))
    _log_trade(conn, aid, code, name, "sell", fp, qty, amount, fee, pnl, reason, ts)
    return fp


def _account_equity(conn, aid, prices: dict) -> float:
    """账户总资产 = 现金 + 持仓市值

    prices 缺失的标的 (盘中快照过期被剔除) 退回最新收盘价估值, 避免总资产失真
    进而算错目标市值; 估值用收盘价无妨, 但**下单**仍只认新鲜实时价。
    """
    cash = float(conn.execute(
        "SELECT cash FROM paper_account WHERE id=?", (aid,)).fetchone()[0])
    rows = conn.execute(
        "SELECT code,qty,cost FROM paper_position WHERE account_id=?", (aid,)).fetchall()
    total = cash
    missing = [r[0] for r in rows if r[0] not in prices]
    closes: dict = {}
    if missing:
        try:
            closes = data_store.get_latest_closes(missing)
        except Exception:
            closes = {}
    for code, qty, cost in rows:
        px = prices.get(code)
        if px is None:
            _d, close_px = closes.get(code, (None, None))
            px = float(close_px or cost or 0)
        total += px * int(qty)
    return float(total)


# ==================== 策略推进 ====================

# 触发去抖: 连续同向越阈达到该轮数才成交
# 盘中报价瞬时穿刺阈值会造成假信号 (追高杀跌), 连续两轮同向才认定趋势成立;
# 取 2 轮 —— 配合 15s 推进间隔, 最多延迟一个推进周期即可确认。
SIGNAL_CONFIRM_ROUNDS = 2


def _sig_state(conn, aid, code, direction: str) -> int:
    """更新该标的的连续同向越阈次数, 返回更新后的次数

    direction: 本轮越阈方向 (up/down/over/under); 空串表示未越阈, 计数清零。
    连续同向才累加; 方向变化则重新从 1 开始。
    """
    row = conn.execute(
        "SELECT sig_dir,sig_cnt FROM paper_position WHERE account_id=? AND code=?",
        (aid, code)).fetchone()
    cur_dir = str(row[0] or "") if row else ""
    cnt = int(row[1] or 0) if row else 0
    if not direction:
        cur_dir, cnt = "", 0
    elif direction == cur_dir:
        cnt += 1
    else:
        cur_dir, cnt = direction, 1
    if row:
        conn.execute(
            "UPDATE paper_position SET sig_dir=?, sig_cnt=? "
            "WHERE account_id=? AND code=?",
            (cur_dir, cnt, aid, code))
    return cnt

def _tick_grid(conn, acc, ts, intraday=None) -> None:
    """ETF 网格: 相对上次成交价涨/跌达 g 即买卖, 分母随连续同向段衰减"""
    aid = acc["id"]
    p = acc["params"]
    cm = CostModel(**acc["fee"])
    g = float(p.get("grid_size", 0.04))
    k = float(p.get("safety_k", 2.0))
    n0 = int(p.get("n0", 3))
    top_n = max(int(p.get("top_n", 2)), 1)
    base_weight = float(p.get("base_weight", 0.50))
    names = _etf_name_map()
    if intraday is None:
        intraday = _in_trading_hours()

    held = {r["code"]: r for r in get_positions(aid, conn)}
    rank = _etf_rank("amount", min_history=int(p.get("min_history", 250)),
                     min_amount=float(p.get("min_amount", 0.01)))
    prices = _price_map(list(held) + rank[:top_n], intraday=intraday,
                        max_age_sec=MAX_SNAPSHOT_AGE_SEC if intraday else 0)
    total = _account_equity(conn, aid, prices)

    # 空仓: 按成交额排名建立底仓
    if not held:
        per = total * base_weight / top_n
        for code in rank[:top_n]:
            px = prices.get(code)
            if not px:
                continue
            _buy(conn, aid, code, _name_of(code, names),
                 int(per / px // LOT) * LOT, px, "底仓建仓", cm, ts)
        held = {r["code"]: r for r in get_positions(aid, conn)}
        if not held:
            return

    # 持仓数不足: 按成交额排名补位
    if len(held) < top_n:
        per = _account_equity(conn, aid, prices) * base_weight / top_n
        for code in rank:
            if len(held) >= top_n:
                break
            if code in held:
                continue
            px = prices.get(code)
            if not px:
                continue
            if _buy(conn, aid, code, _name_of(code, names),
                    int(per / px // LOT) * LOT, px, "底仓建仓", cm, ts):
                held[code] = {"code": code, "qty": 0}

    for code, pos in list(held.items()):
        px = prices.get(code)
        ref = float(pos.get("ref_price") or 0)
        if not px or ref <= 0:
            continue
        change = px / ref - 1.0
        # 去抖: 连续 SIGNAL_CONFIRM_ROUNDS 轮同向越阈才成交, 抑制瞬时穿刺假信号
        if change >= g - 1e-12:
            direction = "up"
        elif change <= -g + 1e-12:
            direction = "down"
        else:
            direction = ""
        if _sig_state(conn, aid, code, direction) < SIGNAL_CONFIRM_ROUNDS:
            continue
        if change >= g - 1e-12:
            diag = [r[0] for r in conn.execute(
                "SELECT side FROM paper_trade WHERE account_id=? AND code=? ORDER BY id",
                (aid, code)).fetchall()]
            ns = max(n0, _longest_run(diag, "sell"))
            ms = int(pos.get("ms") or 0) + 1 if pos.get("last_dir") == "sell" else 1
            denom = ns * k - (ms - 1)
            if denom <= 0:
                continue
            qty = math.ceil(int(pos["qty"]) / denom)
            _sell(conn, aid, code, _name_of(code, names), qty, px, "网格卖出", cm, ts)
        elif change <= -g + 1e-12:
            diag = [r[0] for r in conn.execute(
                "SELECT side FROM paper_trade WHERE account_id=? AND code=? ORDER BY id",
                (aid, code)).fetchall()]
            mb = int(pos.get("mb") or 0) + 1 if pos.get("last_dir") == "buy" else 1
            nb = max(n0, _longest_run(diag, "buy"))
            denom = nb * k - (mb - 1)
            if denom <= 0:
                continue
            cash = float(conn.execute(
                "SELECT cash FROM paper_account WHERE id=?", (aid,)).fetchone()[0])
            amount = cash / denom
            qty = math.ceil(amount / px / LOT) * LOT
            if qty < LOT:
                continue
            _buy(conn, aid, code, _name_of(code, names), qty, px, "网格买入", cm, ts)


def _rebalance_to_target(conn, aid, code, name, target_mv, px, total,
                         cm, reason_buy, reason_sell) -> None:
    """把单只持仓调到目标市值; 碎单 (不足 100 股且低于 dust_min 元/0.5%) 不交易
    dust_min 可由账户参数覆盖 (默认 3000 元)"""
    pos = conn.execute(
        "SELECT qty,cost FROM paper_position WHERE account_id=? AND code=?",
        (aid, code)).fetchone()
    cur_qty = int(pos[0]) if pos else 0
    cur_mv = cur_qty * px
    diff = target_mv - cur_mv
    try:
        dust_min = float(get_account(aid)["params"].get("dust_min", MIN_TRADE_AMOUNT))
    except Exception:
        dust_min = MIN_TRADE_AMOUNT
    min_mv = max(dust_min, cur_mv * 0.005)
    if abs(diff) < px * LOT or abs(diff) < min_mv:
        return
    if diff > 0:
        _buy(conn, aid, code, name, int(diff / px // LOT) * LOT, px, reason_buy, cm)
    else:
        qty = int(abs(diff) / px // LOT) * LOT
        _sell(conn, aid, code, name, qty, px, reason_sell, cm)


def _tick_rebalance(conn, acc, ts, intraday=None) -> None:
    """ETF 调仓: 按排序选满 top_n, 单只偏离目标市值达阈值即调回 (配置口径)"""
    aid = acc["id"]
    p = acc["params"]
    cm = CostModel(**acc["fee"])
    top_n = max(int(p.get("top_n", 2)), 1)
    weight = float(p.get("weight_fraction", 0.90))
    names = _etf_name_map()
    held = {r["code"]: r for r in get_positions(aid, conn)}

    rank = _etf_rank("momentum", days=60,
                     min_history=int(p.get("min_history", 250)),
                     min_amount=float(p.get("min_amount", 0.01)))
    if not rank:
        _mark_tick(aid, "未成交：ETF 排名数据未就绪（因子缓存重建中）")
        return
    if intraday is None:
        intraday = _in_trading_hours()
    prices = _price_map(list(held) + rank[:top_n], intraday=intraday,
                        max_age_sec=MAX_SNAPSHOT_AGE_SEC if intraday else 0)
    targets = list(rank[:top_n])
    for code in list(held):
        if code not in targets:
            targets.append(code)          # 老标的继续持有, 不算换股

    total = _account_equity(conn, aid, prices)
    if total <= 0:
        return
    target_mv = total * weight / top_n

    # 空槽补位: 按排名买入未持有的前 top_n
    missing = max(0, top_n - len(held))
    for code in rank:
        if missing <= 0:
            break
        if code in held or code not in targets:
            continue
        px = prices.get(code)
        if not px:
            continue
        if _buy(conn, aid, code, _name_of(code, names),
                int(target_mv / px // LOT) * LOT, px, "底仓建仓", cm, ts):
            missing -= 1

    # 调仓触发（低买高卖）: 价格触发是主触发, 权重偏离是补充触发
    #   价格: 较上次成交价 涨≥px_thr 卖超配 / 跌≥px_thr 补仓
    #   权重: 单只市值相对目标偏离 ≥ w_thr → 卖高买低回到目标
    # 去抖: 连续 SIGNAL_CONFIRM_ROUNDS 轮同向越阈才成交, 抑制瞬时波动误触发
    px_thr = float(p.get("price_trigger_pct", p.get("deviation_threshold", 0.04)))
    w_thr = float(p.get("weight_threshold", 0.05))
    for pos in get_positions(aid, conn):
        code = pos["code"]
        px = prices.get(code)
        if not px:
            continue
        cur_mv = int(pos["qty"]) * px
        dev = (cur_mv - target_mv) / total
        direction, via_price = None, False
        ref = float(pos.get("ref_price") or 0)
        if ref > 0:
            chg = px / ref - 1
            if chg >= px_thr and dev > 0:
                direction, via_price = "over", True     # 涨超阈值且超配 → 兑现
            elif chg <= -px_thr and dev < 0:
                direction, via_price = "under", True    # 跌超阈值且低配 → 补仓
        if direction is None and abs(dev) >= w_thr:
            direction = "over" if dev > 0 else "under"
        if direction is None:
            _sig_state(conn, aid, code, "")
            continue
        if _sig_state(conn, aid, code, direction) < SIGNAL_CONFIRM_ROUNDS:
            continue
        if via_price:
            rs, rb = ("价格触发卖出", "价格触发买入")
        else:
            rs, rb = ("偏离调仓卖出", "偏离调仓买入")
        _rebalance_to_target(conn, aid, code, _name_of(code, names), target_mv, px,
                             total, cm, rb, rs)


def _apply_signal(conn, aid, acc, names, cm, sig, prices, ts, reason) -> None:
    """把策略产出的 SignalEvent (buys/sells/sell_reasons) 映射到平台既有撮合函数。
    与回测引擎口径一致: sells 整仓清出, buys 等权建仓到 weight_fraction。
    策略只出信号; 已实现的撮合把关 (在 _buy/_sell/_rebalance_to_target 内):
      成本/费率、碎单门槛、涨跌停价格拦截 (_can_fill, 现价触板即拒)、低买高卖调仓。
    待盘口数据实现 (issue #17 第二段): 封单金额、五档深度、部分成交; 接入后只需
      在 _can_fill 内扩展 depth 参数, 不改撮合链路。"""
    if sig is None:
        return
    p = acc["params"] or {}
    total = _account_equity(conn, aid, prices)
    if total <= 0:
        return
    held = {r["code"]: r for r in get_positions(aid, conn)}
    buys = list(sig.buys or [])
    sell_set = set(sig.sells or [])
    # 持仓中不在新买入池的 → 换股清出 (与引擎 is_custom 每日重选一致)
    for code in held:
        if code not in buys:
            sell_set.add(code)

    for code in sell_set:
        pos = held.get(code)
        if not pos:
            continue
        px = prices.get(code)
        if not px:
            continue
        rs = (sig.sell_reasons or {}).get(code, reason)
        _sell(conn, aid, code, _name_of(code, names), int(pos["qty"]), px, rs, cm, ts)

    if buys:
        wf = float(p.get("weight_fraction", 0.75))
        target_mv = total * wf / max(len(buys), 1)
        for code in buys:
            px = prices.get(code)
            if not px:
                continue
            _rebalance_to_target(conn, aid, code, _name_of(code, names),
                                 target_mv, px, total, cm,
                                 reason + "买入", reason + "卖出")


def _tick_custom(conn, acc, latest_date, ts) -> bool:
    """自定义策略推进: 类式 on_bar 每日一次 + on_tick 盘中节拍; 函数式 select 每日一次。
    信号统一经 _apply_signal 落到既有撮合。返回是否已推进 (数据未就绪 False)。"""
    import custom_strategy
    aid = acc["id"]
    name = acc["strategy"].split("custom:", 1)[1]
    try:
        inst, fn, meta = custom_strategy.build_instance(name, acc["params"] or {})
    except Exception as exc:      # noqa: BLE001
        raise RuntimeError(f"自定义策略加载失败: {exc}") from exc

    feat = data_store.load_feat_cached(allow_stale=True)
    if not feat:
        return False
    latest = max((df["date"].iloc[-1] for df in feat.values() if len(df)), default=None)
    if latest is None or str(latest)[:10] != str(latest_date)[:10]:
        return False    # 因子缓存与日线库不同步, 等后台重算后再推进
    snap = {code: df.iloc[-1].to_dict() for code, df in feat.items()
            if len(df) and df["date"].iloc[-1] == latest}
    if not snap:
        return False

    names = _etf_name_map()
    cm = CostModel(**acc["fee"])
    pos_rows = get_positions(aid, conn)
    pos_objs = [custom_strategy._Pos(r["code"], r["name"], r["qty"], r["cost"])
                for r in pos_rows]
    codes = [r["code"] for r in pos_rows] + list(snap.keys())
    prices = _price_map(codes, intraday=True)

    # 注入与回测同构的上下文 (feat / portfolio.positions)
    if inst is not None:
        inst.feat = feat
        inst.portfolio = custom_strategy._PortfolioView(pos_objs)

    # ---- 日线 on_bar / 函数式 select: 每个日线日期只跑一次 ----
    if acc.get("last_daily_date") != str(latest)[:10]:
        if inst is not None:
            ev = MarketBarEvent(date=latest, snapshot=snap, bars=None)
            sig = custom_strategy._call_with_timeout(
                inst.on_bar, (ev,), timeout=custom_strategy.TICK_TIMEOUT)
            _apply_signal(conn, aid, acc, names, cm, sig, prices, ts, "策略信号")
        else:
            picks = custom_strategy._call_with_timeout(
                fn, (snap,), kwargs=dict(acc["params"] or {}),
                timeout=custom_strategy.TICK_TIMEOUT) or []
            picks = [c for c in picks if c in snap]
            sig = SignalEvent(date=latest, buys=picks, sells=[],
                              rebalance_orders={})
            _apply_signal(conn, aid, acc, names, cm, sig, prices, ts, "策略信号")

    # ---- 盘中 on_tick: 仅类式且自定义了 on_tick 时, 交易时段每轮调用 ----
    if inst is not None and _in_trading_hours():
        has_tick = type(inst).on_tick is not BaseStrategy.on_tick
        if has_tick:
            tev = custom_strategy.TickEvent(date=_today(), snapshot=snap,
                                            prices=prices, positions=pos_objs)
            sig = custom_strategy._call_with_timeout(
                inst.on_tick, (tev,), timeout=custom_strategy.TICK_TIMEOUT)
            _apply_signal(conn, aid, acc, names, cm, sig, prices, ts, "盘中信号")
    return True


def _tick_factor(conn, acc, latest_date, ts) -> bool:
    """ETF策略 / 市值策略: 用最近一个已完成日线的选股结果, 按当前实时价调仓

    盘中成交, 信号只用已收盘的 K 线 (盘中即昨日), 不会出现「用当日收盘价
    决策又在当日收盘价成交」的事后交易; 趋势止损沿用策略自身的周线 MA30 口径。
    返回是否已推进 (因子/日线未就绪返回 False, 由调度器稍后重试)。
    """
    aid = acc["id"]
    p = acc["params"]
    cm = CostModel(**acc["fee"])
    feat = data_store.load_feat_cached(allow_stale=True)
    if not feat:
        return False
    latest = max((df["date"].iloc[-1] for df in feat.values() if len(df)),
                 default=None)
    if latest is None or str(latest)[:10] != str(latest_date)[:10]:
        return False    # 因子缓存与日线库不同步, 等后台重算后再推进
    snap = {code: df.iloc[-1].to_dict() for code, df in feat.items()
            if len(df) and df["date"].iloc[-1] == latest}
    if not snap:
        return False
    try:
        mc: MarketCapStrategy = market_cap_from_params(p)
        mc.feat = feat
        ranked = _filter_market_cap_universe(snap, feat=feat, **mc._selection_kwargs(latest))
    except Exception:
        return False
    if not ranked:
        return False

    names = _etf_name_map()
    top_n = max(int(p.get("top_n", 1)), 1)
    weight = float(p.get("weight_fraction", 0.75))
    # 日线信号策略: 触发依据是日线信号而非盘中阈值, 价格用最新可得值即可,
    # 不做快照过期过滤 (否则 MA30 止损这类清仓会被过期快照卡住)
    prices = _price_map([r["code"] for r in get_positions(aid, conn)] + ranked[:top_n],
                        intraday=True)

    # 趋势止损: 周K MA30 走弱 (ETF策略) → 整仓退出
    if p.get("ma30_exit") and p.get("pool_type") == "etf":
        for pos in get_positions(aid, conn):
            code = pos["code"]
            px = prices.get(code)
            if not px:
                continue
            try:
                weak = mc._ma30_is_decreasing(code, latest)
            except Exception:
                weak = False
            if weak:
                _sell(conn, aid, code, _name_of(code, names), int(pos["qty"]), px,
                      "MA30走弱清仓", cm, ts)

    # 不在目标池的持仓: 清仓
    pool = ranked[:top_n]
    for pos in get_positions(aid, conn):
        code = pos["code"]
        if code in pool:
            continue
        px = prices.get(code)
        if px:
            _sell(conn, aid, code, _name_of(code, names), int(pos["qty"]), px,
                  "排名跌出换股", cm, ts)

    total = _account_equity(conn, aid, prices)
    if total <= 0:
        return False
    target_mv = total * weight / top_n

    # 目标池: 补足到等权目标市值
    for code in pool:
        px = prices.get(code)
        if not px:
            continue
        _rebalance_to_target(conn, aid, code, _name_of(code, names), target_mv, px,
                             total, cm, "策略建仓", "策略调仓")
    return True


def _is_holiday() -> bool:
    """工作日但非交易日 (节假日)。日历未覆盖到当天时不做判断, 避免误杀"""
    today = _today()
    try:
        import data_manager
        cal = data_manager.trading_days()
    except Exception:
        return False
    if not cal or max(cal) < today:
        return False
    return today not in cal


def session_gate(strategy: str) -> str:
    """返回当前不允许成交的原因; 空串表示可以推进

    四类策略统一在连续竞价时段用实时价成交: 选股类策略的选品信号取
    「最近一个已完成日线」(盘中即昨日收盘), 成交价取当前实时价, 决策与成交
    都只用当时已可见的信息, 不会用当日尚未产生的收盘价做事后成交。
    """
    if _is_holiday():
        return "非交易日（节假日休市）"
    if not _latest_bar_date():
        return "无日线数据"
    if not _in_trading_hours():
        return "非交易时段（连续竞价 9:30-11:30 / 13:00-14:57，集合竞价不成交）"
    return ""


def _mark_tick(aid: int, msg: str) -> None:
    """记录最近一次推进时间与结果 (界面展示未成交原因)"""
    conn = data_store.get_conn()
    try:
        conn.execute(
            "UPDATE paper_account SET last_tick=?, last_tick_msg=? WHERE id=?",
            (_now(), msg, aid))
        conn.commit()
    finally:
        conn.close()


def _claim_tick(aid: int, lease: float = 15.0) -> bool:
    """跨进程推进租约

    网页「立即推进」与常驻 update_worker 都可能推进同一账户, 单进程的 _LOCK
    拦不住另一个进程, 用 DB 时间戳做互斥, 避免同一次信号被下两次单。
    租约到期自动可被接管, 进程崩溃不会永久锁住账户。
    """
    now = time.time()
    conn = data_store.get_conn()
    try:
        cur = conn.execute(
            "UPDATE paper_account SET tick_lock=? "
            "WHERE id=? AND (tick_lock IS NULL OR tick_lock<?)",
            (now, aid, now - lease))
        conn.commit()
        return cur.rowcount > 0
    finally:
        conn.close()


def tick_account(aid: int) -> dict:
    """推进单个账户一次, 返回 {"trades": 新增成交数, "reason": 未成交原因}"""
    with _LOCK:
        acc = get_account(aid)
        if not acc or acc.get("status") != "active":
            return {"trades": 0, "reason": "账户未运行"}
        if not _claim_tick(aid):
            return {"trades": 0, "reason": "其他进程正在推进，稍后自动重试"}
        try:
            return _tick_locked(aid, acc)
        finally:
            _release_tick(aid)


def _release_tick(aid: int) -> None:
    """归还推进租约 (只在推进执行期间持锁, 完成后立即可被下一次推进接管)"""
    conn = data_store.get_conn()
    try:
        conn.execute("UPDATE paper_account SET tick_lock=0 WHERE id=?", (aid,))
        conn.commit()
    finally:
        conn.close()


def _tick_locked(aid: int, acc: dict) -> dict:
    strategy = acc["strategy"]
    block = session_gate(strategy)
    if block:
        _mark_tick(aid, f"未成交：{block}")
        return {"trades": 0, "reason": block}
    latest_date = _latest_bar_date()
    # 选股类策略每日最多推进一次, 避免盘中反复调仓
    if strategy not in INTRADAY_STRATEGIES and acc.get("last_daily_date") == _today():
        _mark_tick(aid, "今日已推进")
        return {"trades": 0, "reason": "今日已推进"}

    before = conn_count(aid)
    conn = data_store.get_conn()
    ok, n = True, 0
    try:
        if strategy == STRATEGY_GRID:
            _tick_grid(conn, acc, _now(), intraday=True)
        elif strategy == STRATEGY_REBALANCE:
            _tick_rebalance(conn, acc, _now(), intraday=True)
        elif strategy.startswith("custom:"):
            ok = bool(_tick_custom(conn, acc, latest_date, _now()))
            if ok:
                conn.execute(
                    "UPDATE paper_account SET last_daily_date=? WHERE id=?",
                    (_today(), aid))
        else:
            ok = bool(_tick_factor(conn, acc, latest_date, _now()))
            if ok:
                conn.execute(
                    "UPDATE paper_account SET last_daily_date=? WHERE id=?",
                    (_today(), aid))
        if ok:
            n = conn_count(aid, conn) - before
            if n:
                msg = f"已成交 {n} 笔"
            elif _price_note():
                msg = f"未成交：{_price_note()}"
            else:
                msg = "无触发（价格/偏离未达阈值）"
            conn.execute(
                "UPDATE paper_account SET last_tick=?, last_tick_msg=? WHERE id=?",
                (_now(), msg, aid))
            conn.commit()
        else:
            conn.rollback()
    except Exception as exc:
        conn.rollback()
        _mark_tick(aid, f"推进异常：{exc}")
        raise
    finally:
        conn.close()
    if not ok:
        msg = "因子/日线未就绪，稍后自动重试"
        _mark_tick(aid, msg)
        return {"trades": 0, "reason": msg}
    return {"trades": n, "reason": ""}


def conn_count(aid: int, conn=None) -> int:
    """账户成交总条数 (用于统计一次 tick 新增了几笔)"""
    own = conn is None
    if own:
        conn = data_store.get_conn()
    try:
        return int(conn.execute(
            "SELECT COUNT(*) FROM paper_trade WHERE account_id=?", (aid,)).fetchone()[0])
    finally:
        if own:
            conn.close()


def tick_all() -> dict:
    """推进全部 active 账户 (后台线程每 60 秒调用一次, 时段由 session_gate 把关)"""
    total = 0
    for acc in list_accounts(status="active"):
        try:
            total += tick_account(acc["id"])["trades"]
        except Exception as exc:      # 单账户失败不影响其他账户, 但必须留下痕迹
            print(f"[paper] 账户 {acc['id']} 推进异常: {exc}", file=sys.stderr)
            continue
    return {"trades": total}


def account_summary(aid: int, intraday: bool | None = None) -> dict:
    """账户概览: 现金 / 持仓市值 / 总资产 / 收益率 (成交明细之外给界面用)"""
    acc = get_account(aid)
    if not acc:
        return {}
    if intraday is None:
        intraday = _in_trading_hours()
    positions = get_positions(aid)
    prices = _price_map([p["code"] for p in positions], intraday=intraday)
    market_value = sum(prices.get(p["code"], p["cost"]) * p["qty"] for p in positions)
    cash = float(acc["cash"] or 0)
    total = cash + market_value
    init = float(acc["initial_capital"] or 0)
    return {
        "cash": cash,
        "market_value": float(market_value),
        "total": float(total),
        "pnl": float(total - init),
        "return_pct": ((total / init - 1) * 100) if init > 0 else 0.0,
        "positions": positions,
        "prices": prices,
    }
