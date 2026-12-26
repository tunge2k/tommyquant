"""
策略驱动的数据管理器 (Data Manager)
=====================================
参考 wondertrader 的数据分层思路:
  1. 存储层与读取层分离  —— SQLite 落盘, 上层只关心 DataFrame
  2. 覆盖索引 (coverage)  —— 记录每个标的已同步区间, 只补缺口, 不重复下载
  3. 交易日历驱动调度     —— 只在交易日/交易时段做对应的事
  4. 盘后增量回补         —— 收盘后只补当日一根K线
  5. 实时订阅落库         —— 交易时段轮询快照, 支撑模拟交易
  6. 策略声明数据需求     —— 策略需要什么数据, 由策略自己声明, 系统按需补全
"""
import bisect
import json
import logging
import os
import subprocess
import sys
import sqlite3
import threading
import time
from datetime import date, datetime, timedelta

import pandas as pd

import data_store

logger = logging.getLogger("data_manager")
if not logger.handlers:
    logging.basicConfig(level=logging.INFO,
                        format="%(asctime)s [%(name)s] %(levelname)s %(message)s")

_CAL = None   # 交易日历缓存
_CAL_TIMEOUT = 30   # 日历接口限时(秒)
_CAL_SUB_TIMEOUT = 15   # 日历子进程限时(秒): 子进程要重新 import akshare, 须小于外层线程预算


# ==================== 交易日历 ====================

def _timed_call(fn, timeout: float, tag: str):
    """在限时线程里执行 fn; 超时/异常返回 None (带日志)

    日历类外网接口不能让调用方 (worker 主循环 / 页面) 永久卡住。
    """
    box: dict = {}

    def _work():
        try:
            box["v"] = fn()
        except Exception as e:
            box["e"] = e

    t = threading.Thread(target=_work, name="trade-cal", daemon=True)
    t.start()
    t.join(timeout)
    if t.is_alive():
        print(f"[data_manager] {tag} 超过 {int(timeout)}s 未返回", file=sys.stderr)
        return None
    if "e" in box:
        print(f"[data_manager] {tag} 失败: {type(box['e']).__name__}: {box['e']}",
              file=sys.stderr)
        return None
    return box.get("v") or None


_CAL_SUB_CODE = (
    "import json,sys\n"
    "import akshare as ak\n"
    "import pandas as pd\n"
    "fn=getattr(ak,'calendar_trade_date_hist_sina',None) or "
    "getattr(ak,'tool_trade_date_hist_sina',None)\n"
    "if fn is None:\n"
    "    sys.exit(3)\n"
    "df=fn()\n"
    "days=pd.to_datetime(df['trade_date']).dt.strftime('%Y-%m-%d').tolist()\n"
    "sys.stdout.write('@@CAL@@'+json.dumps(days))\n"
)


def _ak_calendar() -> list[str]:
    """主源: 新浪全历史交易日历 (akshare), 在独立子进程里跑

    akshare 该接口用 py_mini_racer 执行 JS 解密新浪加密日历; py_mini_racer
    在同进程内重复/跨线程创建 MiniRacer 实例会触发 V8 断言 abort
    (FATAL:partition_address_space.cc), 直接打死整个 worker 进程。
    放进子进程后, V8 崩溃只影响子进程, 主进程照常存活 (子进程返回非 0 码
    即视为该源失败, 由调用方走兜底)。

    接口在 akshare 1.20.45 更名: tool_trade_date_hist_sina -> calendar_trade_date_hist_sina。
    容器锁 1.20.63 (新名), 本地开发环境可能是旧版 (旧名), 故按新旧顺序探测。
    """
    p = subprocess.run([sys.executable, "-c", _CAL_SUB_CODE],
                       capture_output=True, text=True, errors="replace",
                       timeout=_CAL_SUB_TIMEOUT)
    if p.returncode != 0:
        raise RuntimeError(f"交易日历子进程退出码 {p.returncode}: "
                           f"{(p.stderr or '')[-200:]}")
    i = p.stdout.rfind("@@CAL@@")
    if i < 0:
        raise RuntimeError("交易日历子进程未返回数据")
    return json.loads(p.stdout[i + len("@@CAL@@"):])


def _zz_calendar() -> list[str]:
    """兜底源: zzshare 交易日历 (需 ZZSHARE_TOKEN, 匿名限频过低不可用)

    只取 [今天-730, 今天+370] 区间: 调用方只用于「今天/近期回看 10 天/
    未来是否覆盖」判断, 不需要全历史。
    """
    tok = os.environ.get("ZZSHARE_TOKEN", "").strip()
    if not tok:
        # 本地开发: 容器内由 compose 注入, 本地从 .env 补加载
        try:
            from dotenv import load_dotenv
            load_dotenv(os.path.join(os.path.dirname(os.path.abspath(__file__)), ".env"))
            tok = os.environ.get("ZZSHARE_TOKEN", "").strip()
        except Exception:
            pass
    if not tok:
        return []
    from zzshare.client import DataApi
    api = DataApi(token=tok)
    today = datetime.now()
    out = api.trade_days(
        day_start=(today - timedelta(days=730)).strftime("%Y-%m-%d"),
        day_end=(today + timedelta(days=370)).strftime("%Y-%m-%d"))
    if out is None:
        return []
    if isinstance(out, pd.DataFrame):
        return pd.to_datetime(out.iloc[:, 0]).dt.strftime("%Y-%m-%d").tolist()
    return [str(x) for x in out]


def _fetch_calendar(timeout: float = _CAL_TIMEOUT) -> list[str]:
    """限时抓取交易日历: 新浪主源, 失败时 zzshare 兜底

    两路都失败返回空列表, 由 is_trading_day 退化为"工作日"判断。
    """
    v = _timed_call(_ak_calendar, timeout * 0.6, "交易日历(新浪)")
    if v is None:
        v = _timed_call(_zz_calendar, timeout * 0.4, "交易日历(zzshare)")
    if v is None:
        print("[data_manager] 两路交易日历均失败, 退化为工作日判断", file=sys.stderr)
        return []
    return v


def trading_days() -> list[str]:
    """A股交易日历 (YYYY-MM-DD). 拉取失败/超时退化为"工作日"策略"""
    global _CAL
    if _CAL is None:
        _CAL = _fetch_calendar()
    return _CAL


def is_trading_day(date_str: str) -> bool:
    d = datetime.strptime(date_str, "%Y-%m-%d")
    if d.weekday() >= 5:
        return False
    cal = trading_days()
    return date_str in cal if cal else True


def last_trading_day(ref: datetime = None) -> str:
    """最近一个交易日 (含当天)"""
    ref = ref or datetime.now()
    for i in range(10):
        d = (ref - timedelta(days=i)).strftime("%Y-%m-%d")
        if is_trading_day(d):
            return d
    return ref.strftime("%Y-%m-%d")


def is_trading_time(now: datetime = None) -> bool:
    """是否处于可采集实时行情的时段 (9:15-15:05)"""
    now = now or datetime.now()
    if not is_trading_day(now.strftime("%Y-%m-%d")):
        return False
    hm = now.hour * 100 + now.minute
    return 915 <= hm <= 1505


def prev_trading_day(date_str: str) -> str:
    d = datetime.strptime(date_str, "%Y-%m-%d") - timedelta(days=1)
    return last_trading_day(d)


# ==================== 策略数据需求声明 ====================

STRATEGY_REQUIREMENTS = {
    "小市值轮动·戴维斯双击": {
        "datasets": ["daily_bar", "fundamental"],
        "lookback_days": 250,
        "realtime": False,
        "note": "需要日线 + 季报财务 (成长/估值/财务健康)",
    },
    "动量+均线+小市值": {"datasets": ["daily_bar"], "lookback_days": 250},
    "小市值+高换手": {"datasets": ["daily_bar"], "lookback_days": 250},
    "短周期突破+量能": {"datasets": ["daily_bar"], "lookback_days": 120},
    "随机对照": {"datasets": ["daily_bar"], "lookback_days": 120},
    "ETF策略": {"datasets": ["daily_bar"], "lookback_days": 250,
               "note": "ETF 池按动量排名, 无财务/分红依赖"},
    "ETF调仓策略": {"datasets": ["daily_bar", "etf_index_val"], "lookback_days": 250,
                 "note": "PE/PB/百分位取自蛋卷「跟踪指数」估值, 无映射的 ETF 不参与该指标排序"},
    "涨停事件研究": {"datasets": ["daily_bar", "ann", "fundamental"], "lookback_days": 250,
                 "note": "涨停前择时 ML 依赖: 事件表 (龙虎榜/业绩预告/业绩快报/停复牌) + 季报财务 "
                         "(财务健康: ROE/资产负债率/流动比率/速动比率/ROIC; "
                         "现金流: 每股经营现金流/自由现金流/经营现金流占营收; "
                         "估值: PE/PB/总市值; ST 标记)。"
                         "按 ann_date PIT 对齐, T 日盘后可得, 不得使用未公告财报。",
                 # issue #20: 可选增强数据需求 —— 只列需求, 不绑定来源, 缺源可降级
                 "optional_fields": {
                     "fields": ["涨停时间", "涨停原因", "连板天数",
                                "封单额", "峰值封单额",
                                "炸板标记", "次日续封(seal_nextday)",
                                "龙虎榜上榜记录", "机构买卖详情"],
                     "note": "来源无关、可降级: 涨停语义字段 (涨停时间/原因/连板天数/封单额/"
                             "峰值封单额→封板强度特征, 用于「山顶票」规避研究; 炸板标记; "
                             "次日续封 seal_nextday) 可由同花顺补充源 ths_finance 提供 "
                             "(涨停池仅约一年历史); 龙虎榜/机构买卖走既有 Tushare ann 链路。"
                             "provider 不可用时全部降级, 不阻断 ensure_for_strategy。"},
                 },
}


def requirements_for(strategy: str) -> dict:
    return STRATEGY_REQUIREMENTS.get(strategy, {"datasets": ["daily_bar"], "lookback_days": 250})


# ==================== 缺口计算 ====================

def _norm_day(d) -> str:
    """任意日期写法 -> YYYY-MM-DD (DB 内统一格式)"""
    s = str(d).strip().replace("-", "").replace("/", "")[:8]
    if len(s) == 8 and s.isdigit():
        return f"{s[:4]}-{s[4:6]}-{s[6:]}"
    return str(d)


def _missing_ranges(have: tuple | None, start: str, end: str) -> list[tuple[str, str]]:
    """根据已有区间算需要补的区间"""
    if have is None or not have[0]:
        return [(start, end)]
    hs, he = have
    gaps = []
    if start < hs:
        gaps.append((start, (datetime.strptime(hs, "%Y-%m-%d") - timedelta(days=1)).strftime("%Y-%m-%d")))
    if end > he:
        gaps.append(((datetime.strptime(he, "%Y-%m-%d") + timedelta(days=1)).strftime("%Y-%m-%d"), end))
    return gaps


def backfill_coverage() -> int:
    """用库内已有K线区间回填覆盖索引
    升级兼容: 老库有 daily_bar 但没有 data_coverage, 不做这步会被当成"全部缺失"而重复全量下载
    """
    ranges = data_store.get_all_bar_ranges()
    cov = data_store.get_all_coverage("daily_bar")
    n = 0
    for sym, (s, e, _n) in ranges.items():
        if not s or not e:
            continue
        cur = cov.get(sym)
        # 无覆盖索引, 或已有索引没涵盖库内真实区间 → 合并扩展
        if cur is None or cur[0] > s or cur[1] < e:
            data_store.coverage_set("daily_bar", sym, s, e, 0)
            n += 1
    return n


# 首根K线可当上市日的门槛: 少于该行数的标的视为「单日快照」, 不据此裁掉历史缺口
_MIN_BARS_FOR_LISTING = 5


def plan_bars(symbols: list[str], start: str, end: str) -> dict:
    """规划下载任务: {(start,end): [symbol,...]}, 已完整的标的自动跳过"""
    start, end = _norm_day(start), _norm_day(end)
    ranges = data_store.get_all_coverage("daily_bar")
    bars = data_store.get_all_bar_ranges()
    plan = {}
    skipped = 0
    for s in symbols:
        # 已有K线: 上市前的区间不可能有数据, 不要把 [start, 首根K线] 当成缺口反复下载。
        # 但首根K线只有可信到「确实接近上市日」时才能用: 单日全市场快照(TickPlus)会给
        # 新标的只写一根, 若把那天当上市日, 之前十几年历史就永远进不了下载计划。
        actual = bars.get(s)
        s_start = start
        if actual and actual[0] and actual[0] > start and (actual[2] or 0) >= _MIN_BARS_FOR_LISTING:
            s_start = actual[0]
        gaps = _missing_ranges(ranges.get(s), s_start, end)
        if not gaps:
            skipped += 1
            continue
        for g in gaps:
            plan.setdefault(g, []).append(s)
    return {"plan": plan, "skipped": skipped, "total": len(symbols)}


# ==================== 日线补全 ====================

_TP_MAX_DAYS = 12   # TickPlus 按日全市场快补的缺口上限 (交易日)


def _trading_days_between(gs: str, ge: str) -> list[str]:
    """[gs, ge] 内的交易日; 日历两路都失败时退化为工作日"""
    cal = trading_days()
    if cal:
        return [d for d in cal if gs <= d <= ge]
    return [d.strftime("%Y-%m-%d")
            for d in pd.date_range(_norm_day(gs), _norm_day(ge)) if d.weekday() < 5]


def _split_kind(syms: list[str]) -> tuple[list[str], list[str]]:
    """按代码前缀分流 ETF / 个股 (掘金复权口径不同: 个股前复权, ETF 不复权)"""
    etf, stock = [], []
    for s in syms:
        code = s[2:] if s.startswith(("sh", "sz", "bj")) else s
        (etf if code.startswith(("51", "56", "58", "15")) else stock).append(s)
    return etf, stock


def _gm_fill_gaps(plan: dict) -> tuple[int, dict]:
    """掘金梯队: 按精确区间补缺口, 返回 (写入行数, 仍缺失的 plan)

    掘金支持 start_time/end_time 精确区间, 无需拉全历史再裁剪, 因此不受
    「缺口 ≤12 个交易日」限制。未补上的缺口交回给后续梯队 (TickPlus → 通达信
    → 逐只 akshare), 实现自动降级。
    """
    gm = None
    try:
        import gm_source
        gm = gm_source
    except Exception:
        return 0, plan
    if not gm.available():
        return 0, plan
    rows = 0
    remain: dict = {}
    for (gs, ge), syms in plan.items():
        etf, stock = _split_kind(syms)
        done = set()
        for kind, group in (("etf", etf), ("stock", stock)):
            if not group:
                continue
            got = data_store.gm_update_bars(group, kind, gs, ge)
            rows += sum(got.values())
            done.update(got.keys())
        left = [s for s in syms if s not in done]
        if left:
            remain[(gs, ge)] = left
    return rows, remain


def _gm_fill_holes(kind: str, days: list[str]) -> int:
    """修补库内「中间空洞」→ 返回写入行数

    覆盖率索引只能表达首尾区间, 表达不了「中间缺某几天」; 库内这类洞有近
    3000 个 (新浪 ETF 当天未出等), 会让均线/动量算错。掘金按精确区间取数,
    正好能补这类洞 (gm_update_bars 内部只写库内缺失的日期, 已有行不动)。

    只修补**最近窗口**内的洞 (D2 决策「历史不动」), 避免一次性回补全历史。
    """
    if not days:
        return 0
    holes = data_store.find_bar_holes(kind, days)
    if not holes:
        return 0
    rows = 0
    # 按「缺失日期集合」分组: 同一组缺失同样的日子 → 共用一次区间请求
    groups: dict[tuple, list[str]] = {}
    for s, miss in holes.items():
        groups.setdefault(tuple(miss), []).append(s)
    for miss, syms in groups.items():
        got = data_store.gm_update_bars(syms, kind, miss[0], miss[-1])
        rows += sum(got.values())
    return rows


def _tickplus_fill_small_gaps(symbols: list[str], plan: dict) -> int:
    """缺口区间 ≤12 个交易日时, 用 TickPlus 按日全市场每日期一次调用快补

    盘后增量补全的典型形态就是「最近几个交易日」缺口: 逐只新浪要拉全历史
    (1680 只 ETF 串行必然超过 worker 的 300s 时限)。历史大缺口不走这里,
    仍由原逐只路径处理。TickPlus 整日写不进 (token 失效/接口挂) 时降级到
    通达信官网盘后包 (同为按日全市场)。返回写入行数; 两路都失败返回 0。
    """
    if not plan:
        return 0
    rows = 0
    for (gs, ge), syms in plan.items():
        days = _trading_days_between(gs, ge)
        if not days or len(days) > _TP_MAX_DAYS:
            continue
        only = set(syms)
        for d in days:
            n = (data_store.tickplus_update_daily(d, "etf", only=only)
                 + data_store.tickplus_update_daily(d, "stock", only=only))
            if n == 0:
                n = (data_store.tdx_update_daily(d, "etf", only=only)
                     + data_store.tdx_update_daily(d, "stock", only=only))
            rows += n
    return rows


def ensure_bars(symbols: list[str], start: str, end: str,
                progress_cb=None, workers: int = 8) -> dict:
    """
    只补缺失区间, 不重复下载。
    progress_cb(done, total, symbol, rows)
    """
    p = plan_bars(symbols, start, end)
    plan = p["plan"]
    # 梯队 1: 掘金 (精确区间, 主源); 梯队 2: TickPlus 按日全市场快补
    # (每日期 1 次调用); 梯队 3: 通达信; 剩余仍走原逐只路径
    bulk_rows = 0
    if plan:
        gm_rows, plan = _gm_fill_gaps(plan)
        bulk_rows += gm_rows
        if gm_rows:
            p = plan_bars(symbols, start, end)   # coverage 已前移
            plan = p["plan"]
        if plan:
            tp_rows = _tickplus_fill_small_gaps(symbols, plan)
            bulk_rows += tp_rows
            if tp_rows:
                p = plan_bars(symbols, start, end)
                plan = p["plan"]
    if not plan:
        return {"downloaded": 0, "rows": bulk_rows, "skipped": p["skipped"]}

    total = sum(len(v) for v in plan.values())
    done, rows = 0, 0
    for (gs, ge), syms in plan.items():
        codes = [s[2:] if s.startswith(("sh", "sz")) else s for s in syms]
        etf = [c for c in codes if c.startswith(("51", "56", "58", "15"))]
        stocks = [c for c in codes if c not in etf]

        def _cb(d, t, symbol, n, _ge=ge):
            nonlocal done, rows
            done += 1
            rows += n
            if n > 0:
                data_store.coverage_set("daily_bar", symbol, gs, _ge, n)
            if progress_cb:
                progress_cb(done, total, symbol, n)

        if stocks:
            data_store.download_batch(stocks, gs, ge, workers=workers, progress_cb=_cb)
        for sym in [s for s in syms if s[2:] in etf]:
            _, n = data_store.download_etf_one(sym, gs, ge)
            done += 1
            rows += n
            if n > 0:
                data_store.coverage_set("daily_bar", sym, gs, ge, n)
            if progress_cb:
                progress_cb(done, total, sym, n)
        time.sleep(0.2)

    return {"downloaded": done, "rows": rows + bulk_rows, "skipped": p["skipped"]}


def ensure_etf_universe(start: str = "20200101", end: str = None,
                        progress_cb=None) -> dict:
    """ETF 清单同步 + 自动补数

    拉取最新场内 ETF 清单 (东财→新浪→库内兜底), 对清单内全部标的一次性
    ensure_bars: 新上市的补全历史, 已有的只补最后日期之后的缺口。
    盘后每天调用一次, 保证 ETF 策略候选池始终是最新的。
    """
    etfs = data_store.get_etf_codes()
    symbols = [s for s, _ in etfs]
    if not symbols:
        return {"error": "ETF 清单获取失败", "universe": 0}
    # 名称 (跨境/港股分类) + 分红 (后复权除息事件): 供选品与因子层使用
    n_name = data_store.sync_etf_names(use_cache=False)
    div_stat = data_store.sync_etf_dividends(symbols)
    end = end or last_trading_day()
    r = ensure_bars(symbols, start, end, progress_cb=progress_cb)
    return {"universe": len(symbols), "names": n_name, "dividends": div_stat, **r}


# ==================== ETF 增强数据 (华泰柏瑞数据源) ====================

def _fnum(v):
    """字符串/数字 -> float; 空值或非法返回 None (不写 0)"""
    if v is None or v == "":
        return None
    try:
        return float(v)
    except (TypeError, ValueError):
        return None


def _etf_pool(top_n: int = 60, lookback: int = 90, min_amount_yi: float = 0.5) -> list[str]:
    """ETF 池 = 近 30 日选股记录中的 ETF ∪ 近 60 日动量前 top_n

    动量用「近 20 个交易日涨幅」, 流动性用「近 20 日日均成交额(亿)」。
    """
    end = last_trading_day()
    begin = (datetime.strptime(end, "%Y-%m-%d") - timedelta(days=lookback)).strftime("%Y-%m-%d")
    conn = data_store.get_conn()
    rows = conn.execute(
        """
        WITH t AS (
            SELECT symbol, close, amount,
                   ROW_NUMBER() OVER (PARTITION BY symbol ORDER BY date DESC) rn
            FROM daily_bar
            WHERE asset_type='etf' AND date >= ? AND close > 0
        )
        SELECT symbol,
               MAX(CASE WHEN rn = 1  THEN close END)  AS c_now,
               MAX(CASE WHEN rn = 21 THEN close END)  AS c_20,
               AVG(CASE WHEN rn <= 20 THEN amount END) AS amt_20
        FROM t GROUP BY symbol
        """, (begin,)).fetchall()
    picks = conn.execute(
        "SELECT DISTINCT symbol FROM pick_record WHERE pick_date >= ?", (begin,)).fetchall()
    conn.close()

    ranked = []
    for sym, c_now, c_20, amt in rows:
        if not c_now or not c_20 or not amt:
            continue
        if amt < min_amount_yi * 1e8:
            continue
        ranked.append((c_now / c_20 - 1.0, sym))
    ranked.sort(reverse=True)
    out = [s for _, s in ranked[:top_n]]
    for (sym,) in picks:
        if sym and sym.startswith(("sh51", "sh56", "sh58", "sz15")) and sym not in out:
            out.append(sym)
    return out


def _norm_quote_rows(recs: list[dict]) -> list[dict]:
    """fund-daily-quote → etf_quote_ext（成交额万元→元, 成交量亿股→股）"""
    out = []
    for r in recs:
        day = _norm_day(r.get("tradingday"))
        if not day:
            continue
        amt = _fnum(r.get("turnovervalue"))
        vol = _fnum(r.get("turnovervolume"))
        out.append({
            "date": day,
            "turnover_value": amt * 1e4 if amt is not None else None,
            "turnover_volume": vol * 1e8 if vol is not None else None,
            "turnover_rate": _fnum(r.get("turnoverrate")),
            "avg_price": _fnum(r.get("avgprice")),
            "change_pct": _fnum(r.get("changepct")),
            "range_pct": _fnum(r.get("rangepct")),
            "discount_ratio": _fnum(r.get("discountratio")),
            "premium_ratio": _fnum(r.get("premiumrate")),
            "is_suspend": 1 if "未停牌" not in str(r.get("ifsuspend") or "未停牌") else 0,
        })
    return out


def _norm_capital_rows(recs: list[dict]) -> list[dict]:
    """etf-capital-report(unit=3: 万元/万份) → etf_capital（统一元/份）"""
    out = []
    for r in recs:
        day = _norm_day(r.get("tradingday"))
        if not day:
            continue
        def yi(key):
            v = _fnum(r.get(key))
            return v * 1e4 if v is not None else None
        out.append({
            "date": day,
            "unit_nv": _fnum(r.get("unitnv")),
            "close_price": _fnum(r.get("closepricelist")),
            "exchange_shares": yi("exchangeshares"),
            "market_scale": yi("marketscale"),
            "net_sub_shares": yi("netsubscriptionshares"),
            "finance_net_buy": yi("financenetbuyvalue"),
            "finance_balance": yi("financebalancevalue"),
            "near3_netbuy": yi("near3daynetbuy"),
            "near5_netbuy": yi("near5daynetbuy"),
            "near20_netbuy": yi("near20daynetbuy"),
            "near60_netbuy": yi("near60daynetbuy"),
        })
    return out


def _norm_margin_rows(recs: list[dict]) -> list[dict]:
    """etf-margin(unit=3: 万元) → etf_margin（金额元, 数量原样）"""
    out = []
    for r in recs:
        day = _norm_day(r.get("tradingday"))
        if not day:
            continue
        def wan(key):
            v = _fnum(r.get(key))
            return v * 1e4 if v is not None else None
        out.append({
            "date": day,
            "finance_buy": wan("financebuyvalue"),
            "finance_refund": wan("financerefundvalue"),
            "finance_net_buy": wan("financenetbuyvalue"),
            "security_sell_vol": _fnum(r.get("securitysellvolume")),
            "security_refund_vol": _fnum(r.get("securityrefundvolume")),
            "security_net_sell_vol": _fnum(r.get("securitynetsellvolume")),
            "finance_balance": wan("financevalue"),
            "security_balance": _fnum(r.get("securityvalue")),
            "security_volume": _fnum(r.get("securityvolume")),
            "finance_pct": _fnum(r.get("negotiablemvoffinance")),
            "security_pct": _fnum(r.get("negotiablemvofsecurity")),
        })
    return out


def _norm_flow_rows(recs: list[dict]) -> list[dict]:
    """etf-capital-flow-stats(unit=1) → etf_market_flow（全市场 + 5 分类）"""
    cats = {"alletf": "all", "stocketf": "stock", "bondetf": "bond",
            "commodityetf": "commodity", "monetaryetf": "monetary", "qdiietf": "qdii"}
    out = []
    for r in recs:
        day = _norm_day(r.get("enddate"))
        if not day:
            continue
        for prefix, cat in cats.items():
            out.append({
                "date": day, "category": cat,
                "buy_value": _fnum(r.get(f"{prefix}totalbuyvalue")),
                "sell_value": _fnum(r.get(f"{prefix}totalsellvalue")),
                "net_value": _fnum(r.get(f"{prefix}netbuyvalue")),
                "etf_count": int(_fnum(r.get(f"{prefix}num")) or 0),
            })
    return out


def ensure_etf_extras(top_n: int = 60, days: int = 5, with_margin: bool = True,
                      with_valuation: bool = True, progress_cb=None,
                      dry_run: bool = False) -> dict:
    """盘后同步 ETF 增强数据（华泰柏瑞数据源）

    池子 = 近 30 日选股记录里的 ETF ∪ 近 90 日动量前 top_n。
    依次拉取: 全市场资金流(1次) → 日行情/资金报表/两融(每只3次) → 持仓估值(每月1次)。
    任何单标的失败只跳过, 不中断整批; 配额耗尽立即终止。
    """
    import htbr_source as hs

    ok, reason = hs.available()
    if not ok:
        return {"skipped": reason, "symbols": 0, "rows": 0}
    pool = _etf_pool(top_n=top_n)
    if not pool:
        return {"skipped": "ETF 池为空（缺少行情数据）", "symbols": 0, "rows": 0}

    end = last_trading_day()
    begin = (datetime.strptime(end, "%Y-%m-%d") - timedelta(days=days * 2)).strftime("%Y-%m-%d")
    compact = lambda d: d.replace("-", "")
    plan_calls = 1 + len(pool) * (2 + int(with_margin)) + len(pool) * int(with_valuation)
    stats = {"symbols": len(pool), "rows": 0, "calls_planned": plan_calls,
             "calls_used": 0, "failed": [], "day": end}
    if dry_run:
        stats["pool"] = pool
        return stats

    def _log(msg):
        if progress_cb:
            progress_cb(msg)

    # 1) 全市场 ETF 资金流（一次拿全市场）
    try:
        recs = hs.market_flow(compact(begin), compact(end))
        stats["rows"] += data_store.upsert_etf_market_flow(_norm_flow_rows(recs))
    except hs.HtbrQuotaExceeded:
        stats["aborted"] = "配额耗尽"
        return stats
    except Exception as e:
        stats["failed"].append(f"market_flow: {type(e).__name__}")

    # 2) 逐只标的
    inner_map = data_store.etf_meta_map()
    for i, sym in enumerate(pool, 1):
        secu = sym[2:] if sym.startswith(("sh", "sz")) else sym
        try:
            quotes = hs.daily_quote(secu, begin, end)
            if quotes:
                stats["rows"] += data_store.upsert_etf_quote_ext(sym, _norm_quote_rows(quotes))
                if sym not in inner_map:
                    inner_map[sym] = str(quotes[0].get("fundobject") or "") or None
                    data_store.upsert_etf_meta(sym, secu, inner_map[sym],
                                              str(quotes[0].get("fundname") or ""))

            inner = inner_map.get(sym) or hs.resolve_inner_code(secu)
            if not inner:
                stats["failed"].append(f"{sym}: 无基金内码")
                continue
            inner_map[sym] = inner

            stats["rows"] += data_store.upsert_etf_capital(
                sym, _norm_capital_rows(hs.capital_report(inner, begin, end)))

            if with_margin:
                stats["rows"] += data_store.upsert_etf_margin(
                    sym, _norm_margin_rows(hs.margin(inner, begin, end)))

            if with_valuation:
                # 估值按报告期更新, 每月取一次即可
                vkey = f"htbr_val_{sym}"
                last = data_store.get_setting(vkey, "")
                month = end[:7]
                if last != month:
                    vrecs = hs.valuation(inner, "", end)
                    if vrecs:
                        rows = []
                        for r in vrecs:
                            rd = _norm_day(r.get("reportdate"))
                            if not rd:
                                continue
                            rows.append({"report_date": rd,
                                         "total_mv": _fnum(r.get("totalmv")),
                                         "negotiable_mv": _fnum(r.get("negotiablemv")),
                                         "pe_ttm": _fnum(r.get("pettm")),
                                         "pb": _fnum(r.get("pb")),
                                         "dividend_ratio": _fnum(r.get("dividendratio"))})
                        stats["rows"] += data_store.upsert_etf_valuation(sym, rows)
                    data_store.set_setting(vkey, month)
        except hs.HtbrQuotaExceeded:
            stats["aborted"] = "配额耗尽"
            break
        except Exception as e:
            stats["failed"].append(f"{sym}: {type(e).__name__}: {str(e)[:80]}")
            continue
        finally:
            stats["calls_used"] = hs.quota_used()
        _log(f"[{i}/{len(pool)}] {sym} 累计 {stats['rows']} 行")
    return stats


# ==================== ETF 跟踪指数估值 (蛋卷 PE/PB) ====================

# ETF 名称 -> 蛋卷指数 code 的别名规则 (关键词长度降序匹配)
# 仅用于「核心段完全相等」的匹配, 例如 券商ETF -> 证券公司; 不匹配 创业板软件ETF。
_INDEX_ALIASES = [
    ("恒生中国企业", "HKHSCEI"), ("恒生国企", "HKHSCEI"), ("国企指数", "HKHSCEI"),
    ("恒生科技", "HKHSTECH"), ("恒生", "HKHSI"),
    ("纳斯达克100", "NDX"), ("纳斯达克", "NDX"), ("纳指100", "NDX"), ("纳指", "NDX"),
    ("德国DAX", "GDAXI"), ("德国", "GDAXI"),
    ("中概互联网", "CSIH30533"), ("中概互联", "CSIH30533"), ("中国互联", "CSIH11136"),
    ("证券公司", "SZ399975"), ("券商", "SZ399975"), ("证券", "SZ399975"),
    ("中证银行", "SZ399986"), ("银行", "SZ399986"),
    ("中证医疗", "SZ399989"), ("医疗", "SZ399989"),
    ("中证白酒", "SZ399997"), ("白酒", "SZ399997"),
    ("食品饮料", "SZ399396"), ("国证食品", "SZ399396"),
    ("中证传媒", "SZ399971"), ("传媒", "SZ399971"),
    ("煤炭", "SZ399998"), ("房地产", "SZ399393"), ("地产", "SZ399393"),
    ("军工", "SZ399967"), ("国防", "SZ399967"),
    ("环保", "SH000827"), ("主要消费", "SH000932"),
    ("全指信息", "SH000993"), ("信息技术", "SH000993"),
    ("全指可选", "SH000989"), ("可选消费", "SH000989"),
    ("全指医药", "SH000991"), ("医药100", "SH000978"),
    ("创业板", "SZ399006"), ("科创50", "SH000688"), ("科创板50", "SH000688"),
    ("红利低波", "CSIH30269"), ("红利", "SH000922"),
    ("中证1000", "SH000852"), ("中证500", "SH000905"),
    ("沪深300", "SH000300"), ("上证50", "SH000016"),
    ("上证180", "SH000010"), ("中证100", "SH000903"),
    ("深证100", "SZ399330"), ("深证成指", "SZ399001"),
    ("新能源车", "SZ399417"), ("5G通讯", "CSI931079"), ("5G通信", "CSI931079"),
    ("科技龙头", "CSI931087"), ("央视50", "SZ399550"),
    ("MSCI中国", "CSI716567"), ("300价值", "SH000919"),
    ("养老产业", "SZ399812"), ("国证A指", "SZ399317"),
    ("基本面50", "SH000925"), ("基本面60", "SZ399701"), ("基本面120", "SZ399702"),
]


def _etf_core_name(name: str) -> str:
    """ETF 名称截到最后一个 ETF 为止: '红利低波ETF华泰柏瑞' -> '红利低波ETF'"""
    s = str(name or "")
    i = s.rfind("ETF")
    return s[:i + 3] if i >= 0 else s


def match_track_index(name: str, index_names: dict[str, str]):
    """按 ETF 名称匹配蛋卷跟踪指数, 返回 (index_code, index_name) 或 None

    要求「核心段完全相等」(如 沪深300ETF), 避免 创业板软件ETF 被误判为 创业板。
    """
    core = _etf_core_name(name)
    if not core:
        return None
    for code, nm in index_names.items():
        if core == f"{nm}ETF":
            return code, nm
    for kw, code in _INDEX_ALIASES:
        if core == f"{kw}ETF":
            return code, index_names.get(code, kw)
    return None


def ensure_etf_index_valuation(pool: list[str] | None = None,
                               progress_cb=None, force: bool = False,
                               max_age_days: int = 6) -> dict:
    """同步 ETF 跟踪指数估值 (蛋卷 PE/PB 周频全历史)

    1. 拉蛋卷指数清单, 按 ETF 名称生成/刷新映射 (etf_index_map);
    2. 每个映射到的指数拉一次 PE 与 PB 全历史;
    3. 按 symbol 展开写入 etf_index_val。

    没有指数映射的 ETF 直接跳过 (不写假数据), 估值类排序指标里它不参与排序。
    覆盖率不足时策略会自动回退动量, 见 etf_rebalance._resolve_metric。
    """
    import danjuan_source as dj
    names = data_store.etf_name_map()
    if pool:
        symbols = [s for s in dict.fromkeys(pool) if s in names]
    else:
        symbols = sorted(names)
    if not symbols:
        return {"skipped": "无 ETF 名称数据", "symbols": 0, "mapped": 0, "rows": 0}

    iv = data_store.etf_index_val_stats()
    if not force and iv["symbols"] > 0 and iv["last_date"] != "-":
        try:
            age = (datetime.now() - datetime.strptime(iv["last_date"][:10], "%Y-%m-%d")).days
        except ValueError:
            age = max_age_days + 1
        if age < max_age_days:
            return {"skipped": f"指数估值 {age} 天前同步过", **iv}

    def _log(msg):
        if progress_cb:
            progress_cb(msg)

    try:
        idx_list = dj.fetch_index_list()
    except Exception as e:
        return {"error": f"指数清单获取失败: {type(e).__name__}: {e}"}
    index_names = {it["index_code"]: it["name"] for it in idx_list}

    existing = data_store.etf_index_map_all()
    map_rows = []
    for sym in symbols:
        hit = match_track_index(names.get(sym, ""), index_names)
        if not hit:
            continue
        code, nm = hit
        old = existing.get(sym) or {}
        if old.get("index_code") == code and not force:
            continue
        map_rows.append({"symbol": sym, "index_code": code,
                         "index_name": nm, "source": "danjuan"})
    if map_rows:
        data_store.upsert_etf_index_map(map_rows)
        _log(f"指数映射更新 {len(map_rows)} 只")

    mapping = data_store.etf_index_map_all()
    mapped = {s: mapping[s] for s in symbols if s in mapping}
    if not mapped:
        return {"symbols": len(symbols), "mapped": 0, "indices": 0, "rows": 0,
                "failed": [], "note": "没有任何 ETF 匹配到蛋卷指数"}

    codes = sorted({m["index_code"] for m in mapped.values()})
    hist, failed = {}, []
    for i, code in enumerate(codes, 1):
        try:
            pe = dj.fetch_history(code, "pe")
            pb = dj.fetch_history(code, "pb")
            hist[code] = {"pe": dict(pe), "pb": dict(pb)}
            _log(f"[{i}/{len(codes)}] 指数 {code}: PE {len(pe)} 点 / PB {len(pb)} 点")
        except Exception as e:
            failed.append(f"{code}: {type(e).__name__}")
            _log(f"[{i}/{len(codes)}] 指数 {code} 失败: {type(e).__name__}")
        time.sleep(0.15)

    rows_total, done = 0, 0
    for sym, m in mapped.items():
        code = m["index_code"]
        h = hist.get(code)
        if not h:
            continue
        dates = sorted(set(h["pe"]) | set(h["pb"]))
        rows = [{"date": d, "pe": h["pe"].get(d), "pb": h["pb"].get(d), "index_code": code}
                for d in dates]
        if rows:
            rows_total += data_store.upsert_etf_index_val(sym, rows)
        done += 1
        _log(f"[{done}/{len(mapped)}] {sym} {m.get('index_name') or code} +{len(rows)} 行")

    return {"symbols": len(symbols), "mapped": len(mapped), "indices": len(hist),
            "rows": rows_total, "failed": failed[:20]}


def backfill_etf_market_flow(start: str = "2020-01-01", end: str | None = None) -> dict:
    """回补全市场 ETF 资金流历史 (按自然年切窗, 约 1 次/年)

    该接口不依赖基金内码, 单次返回一年数据, 是成本最低的历史回补项。
    """
    import htbr_source as hs
    ok, reason = hs.available()
    if not ok:
        return {"skipped": reason, "rows": 0}
    end = end or last_trading_day()
    y0, y1 = int(start[:4]), int(end[:4])
    rows, years = 0, []
    for y in range(y0, y1 + 1):
        b = max(start, f"{y}-01-01").replace("-", "")
        e = min(end, f"{y}-12-31").replace("-", "")
        try:
            recs = hs.market_flow(b, e)
        except hs.HtbrQuotaExceeded:
            return {"rows": rows, "years": years, "aborted": "配额耗尽"}
        except Exception as ex:
            years.append(f"{y}:{type(ex).__name__}")
            continue
        rows += data_store.upsert_etf_market_flow(_norm_flow_rows(recs))
        years.append(y)
    return {"rows": rows, "years": years}


def _db_trade_dates(start: str, end: str) -> list[str]:
    """库内已有行情的交易日 (回补份额时用它当交易日历, 不依赖外部日历)"""
    conn = data_store.get_conn()
    rows = conn.execute(
        "SELECT DISTINCT date FROM daily_bar WHERE date BETWEEN ? AND ? ORDER BY date",
        (start, end)).fetchall()
    conn.close()
    return [r[0] for r in rows]


def ensure_etf_shares(day: str | None = None) -> dict:
    """盘后同步当日沪市 ETF 份额 (交易所官方, 1 次调用/日, 无配额)"""
    import exchange_source as es
    if not es.env_enabled():
        return {"skipped": "官方源已关闭"}
    day = day or last_trading_day()
    if day in data_store.etf_share_dates():
        return {"skipped": "已有数据", "date": day}
    rows = es.fetch_sse_shares(day)
    return {"date": day, "rows": data_store.upsert_etf_share_daily(rows)}


def backfill_etf_shares(start: str = "2020-01-01", end: str | None = None,
                        max_days: int = 250, progress_cb=None) -> dict:
    """回补沪市 ETF 份额历史 (上交所官方, 任意历史日可回溯)

    每个交易日 1 次调用、单次返回当日全市场, 因此 2020 年至今约 1500 次调用;
    按已覆盖日期判断缺口, 未完成部分下次运行会继续。
    """
    import exchange_source as es
    if not es.env_enabled():
        return {"skipped": "官方源已关闭"}
    end = end or last_trading_day()
    have = data_store.etf_share_dates()
    dates = [d for d in _db_trade_dates(start, end) if d not in have]
    stats = {"days": 0, "rows": 0, "failed": [], "remaining": len(dates), "aborted": None}
    for i, d in enumerate(dates[:max_days], 1):
        try:
            rows = es.fetch_sse_shares(d)
        except es.SourceError as ex:
            stats["failed"].append(f"{d}: {ex}")
            if len(stats["failed"]) >= 5:
                stats["aborted"] = "连续失败, 已停止"
                break
            continue
        stats["rows"] += data_store.upsert_etf_share_daily(rows)
        stats["days"] += 1
        stats["remaining"] = len(dates) - i
        if progress_cb:
            progress_cb(i, min(max_days, len(dates)), f"{d} {len(rows)} 只")
    return stats


def backfill_etf_nav(symbols: list[str] | None = None, start: str = "2020-01-01",
                     end: str | None = None, max_symbols: int = 60,
                     progress_cb=None) -> dict:
    """回补 ETF 单位净值历史 (东财), 供本地计算溢价率

    issue #40 P1-5: 原默认标的列表 `s.startswith("sh")` 把 sz159 系列整体排除,
    且 max_symbols=60 从未跑完 → nav 97.6% NULL。改为沪+深全量;
    max_symbols<=0 表示不限批次一次补完 (NAS 后台用)。
    issue #41: 不再只看「有没有 nav」—— 旧实现拉到 20 行/标的就跳过, 全表
    nav 覆盖 2.42%。改为对比「最早净值日 vs 最早份额日」: 净值起点晚于份额
    起点 7 天以上即视为历史欠账, 重拉全区间 (upsert COALESCE 合并不覆盖)。
    """
    import exchange_source as es
    end = end or last_trading_day()
    pool = symbols or data_store.etf_share_symbols()
    conn = data_store.get_conn()
    nav_min = {}
    for sym, nmin, smin in conn.execute(
            "SELECT symbol, MIN(CASE WHEN nav IS NOT NULL THEN date END), "
            "MIN(date) FROM etf_share_daily GROUP BY symbol"):
        nav_min[sym] = (nmin, smin)
    conn.close()
    _seven = timedelta(days=7)

    def _stale(sym: str) -> bool:
        nmin, smin = nav_min.get(sym, (None, None))
        if nmin is None:
            return True
        if smin is None:
            return False
        try:
            return date.fromisoformat(nmin) > date.fromisoformat(smin) + _seven
        except ValueError:
            return False

    todo_all = [s for s in pool if _stale(s)]
    todo = todo_all if max_symbols <= 0 else todo_all[:max_symbols]
    stats = {"symbols": 0, "rows": 0, "failed": [], "remaining": len(todo_all) - len(todo)}
    for i, sym in enumerate(todo, 1):
        try:
            rows = es.fetch_nav_history(sym[2:] if sym.startswith("sh") else sym, start, end)
        except es.SourceError as ex:
            stats["failed"].append(f"{sym}: {ex}")
            continue
        data_store.upsert_etf_share_daily(
            [{"symbol": sym, "date": r["date"], "nav": r["nav"]} for r in rows])
        stats["rows"] += len(rows)
        stats["symbols"] += 1
        if progress_cb:
            progress_cb(i, len(todo), f"{sym} {len(rows)} 天")
    return stats


def _traded_etf_symbols() -> list[str]:
    """从历史 ETF 回测结果中提取「实际交易过的 ETF」, 用于定向回补溢价率

    回补当前动量池之外的标的没有意义: 回测会买的往往是历史强势品种。
    """
    import re
    conn = data_store.get_conn()
    rows = conn.execute(
        "SELECT payload FROM backtest_result WHERE strategy LIKE '%ETF%'").fetchall()
    conn.close()
    pat = re.compile(r'"(sh5\d{5}|sh58\d{4}|sz15\d{4}|sz16\d{4})"')
    out = set()
    for (payload,) in rows:
        out.update(pat.findall(payload or ""))
    return sorted(out)


def backfill_etf_factors(start_year: int = 2022, top_n: int = 60,
                         max_calls: int = 380, with_capital: bool = True,
                         symbols: list[str] | None = None,
                         progress_cb=None) -> dict:
    """回补 ETF 的溢价率与资金流历史 (按年切窗, 供回测使用)

    symbols 为空时 = 当前动量池 ∪ 历史 ETF 回测交易过的标的 (后者才是回测真正会买的);
    每只标的每年 2 次调用 (行情 + 资金报表, with_capital=False 时只回补行情/溢价),
    受 max_calls 保护, 未完成部分下次运行会从缺口处继续 (按年判断覆盖情况)。
    """
    import htbr_source as hs
    ok, reason = hs.available()
    if not ok:
        return {"skipped": reason, "symbols": 0}
    if symbols:
        pool = list(dict.fromkeys(symbols))
    else:
        pool = _etf_pool(top_n=top_n)
        pool = list(dict.fromkeys(pool + _traded_etf_symbols()))
    end = last_trading_day()
    years = list(range(int(start_year), int(end[:4]) + 1))
    inner_map = data_store.etf_meta_map()
    stats = {"symbols": 0, "rows": 0, "calls": 0, "done": 0, "skipped": 0,
             "failed": [], "aborted": None}
    calls0 = hs.quota_used()

    for i, sym in enumerate(pool, 1):
        secu = sym[2:] if sym.startswith(("sh", "sz")) else sym
        for y in years:
            if hs.quota_used() - calls0 >= max_calls:
                stats["aborted"] = f"达到本次上限 {max_calls} 次"
                return stats
            b = f"{y}-01-01"
            e = min(end, f"{y}-12-31")
            # 已有该年数据则跳过 (按行情增强表首末日期粗判)
            have = data_store.has_etf_quote_year(sym, y)
            try:
                if not have:
                    quotes = hs.daily_quote(secu, b, e)
                    stats["rows"] += data_store.upsert_etf_quote_ext(
                        sym, _norm_quote_rows(quotes))
                    if quotes and sym not in inner_map:
                        inner_map[sym] = str(quotes[0].get("fundobject") or "") or None
                        data_store.upsert_etf_meta(sym, secu, inner_map[sym],
                                                  str(quotes[0].get("fundname") or ""))
                    stats["done"] += 1
                else:
                    stats["skipped"] += 1
                inner = inner_map.get(sym)
                if with_capital and inner and not data_store.has_etf_capital_year(sym, y):
                    stats["rows"] += data_store.upsert_etf_capital(
                        sym, _norm_capital_rows(hs.capital_report(inner, b, e)))
            except hs.HtbrQuotaExceeded:
                stats["aborted"] = "配额耗尽"
                return stats
            except Exception as ex:
                stats["failed"].append(f"{sym}/{y}: {type(ex).__name__}")
        stats["symbols"] += 1
        stats["calls"] = hs.quota_used() - calls0
        if progress_cb:
            progress_cb(f"[{i}/{len(pool)}] {sym} 累计 {stats['rows']} 行")
    stats["calls"] = hs.quota_used() - calls0
    return stats


# ==================== 财务数据 ====================

def _recent_quarters(n: int = 4) -> list[str]:
    """最近 n 个已过报告期 (YYYYMMDD), 从新到旧"""
    out = []
    y = datetime.now().year
    for year in (y, y - 1):
        for md in ("1231", "0930", "0630", "0331"):
            d = f"{year}{md}"
            if datetime.strptime(d, "%Y%m%d") <= datetime.now():
                out.append(d)
    return out[:n]


def _col(row, names, default=None):
    for n in names:
        if n in row and pd.notna(row[n]):
            return row[n]
    return default


def _norm_ann(v):
    """公告日期归一化为 YYYY-MM-DD, 便于与回测日期做字符串比较"""
    if v is None or (isinstance(v, float) and pd.isna(v)):
        return None
    s = str(v).strip()[:10]
    return _norm_day(s) if s else None


def _to_float(v):
    try:
        if v is None or (isinstance(v, float) and pd.isna(v)):
            return None
        return float(str(v).replace(",", "").replace("%", ""))
    except Exception:
        return None


def _sym_to_ts(sym: str) -> str:
    """sz000001 -> 000001.SZ (Tushare balancesheet 必传 ts_code, issue #40 评论)"""
    s = str(sym or "").lower()
    if len(s) == 8 and s[:2] in ("sh", "sz", "bj"):
        return f"{s[2:]}.{s[:2].upper()}"
    return str(sym)


def _pro_call(fn, *a, **kw):
    """Tushare 调用重试 (issue #40 评论: 异常不得静默吞掉)

    限流(『每分钟』超限)睡 65s 再试, 其它异常重试 2 次(间隔 2/5s), 仍失败抛出。
    """
    for i in range(3):
        try:
            return fn(*a, **kw)
        except Exception as e:
            msg = str(e)
            if "每分钟" in msg or "limit" in msg.lower():
                time.sleep(65)
                continue
            if i == 2:
                raise
            time.sleep(2 + 3 * i)
    return fn(*a, **kw)


def _ts_code_map(pro) -> dict:
    """symbol(sz000001) -> ts_code(000001.SZ) 映射 (issue #40 规格: 用 stock_basic 建表)

    覆盖 L/D/P 三种上市状态 (退市股也要能拉商誉); 调用失败返回 {} 由调用方
    回退 _sym_to_ts 推导。库内 symbol 是带前缀形态, 不能直接当 Tushare ts_code。
    """
    out = {}
    for st in ("L", "D", "P"):
        try:
            df = _pro_call(pro.stock_basic, list_status=st,
                           fields="ts_code,symbol")
        except Exception:
            continue
        if df is None or df.empty:
            continue
        for _, r in df.iterrows():
            code, ts = str(r.get("symbol") or ""), str(r.get("ts_code") or "")
            if len(code) == 6 and "." in ts:
                out[f"{ts.split('.')[-1].lower()}{code}"] = ts
    return out


def _goodwill_maps(pro, quarters: list[str], symbols: list[str] = None,
                   progress_cb=None, stats: dict = None) -> dict:
    """商誉全历史按标的拉取 (issue #40 规格: 必传 ts_code, 单元格粒度轮询)

    返回 {q: {code6: (goodwill, goodwill_ratio%, ann_date)}}。
    源 A: Tushare balancesheet(ts_code=...) —— 单标的一次返回全部报告期;
          ts_code 走 stock_basic 映射表 (_ts_code_map), 映射缺失才按前缀推导。
    源 B: AkShare stock_balance_sheet_by_report_em(symbol='SZ300015') —— 仅源 A
          抛错时逐标的降级; 分母只用 TOTAL_PARENT_EQUITY (规格实测
          PARENT_EQUITY_BALANCE 恒 0, 禁用)。
    口径 (规格硬约束):
      - goodwill 万元; 行存在但 NaN → 0.0 (无商誉是信息), 计数上报。
      - 分母固定**归母净资产**: 优先 total_hldr_eqy_exc_min_int, 缺失回退
        total_equity, 记录 eq_basis; 分母 ≤0/NULL → ratio NULL (禁止写 0)。
      - ratio 不 round —— 规格要求与 AkShare 交叉核验相对误差 <1e-6。
    stats: {a_ok,a_fail,b_ok,b_fail,cells,no_goodwill,no_equity,ts_map,
            failures[{source,symbol,ts_code,period,error,attempt}]}
    """
    import pandas as pd
    if stats is None:
        stats = {}
    for k in ("a_ok", "a_fail", "b_ok", "b_fail", "cells",
              "no_goodwill", "no_equity"):
        stats.setdefault(k, 0)
    stats.setdefault("failures", [])
    tsm = _ts_code_map(pro)
    stats["ts_map"] = len(tsm)
    qset = set(quarters or [])
    per: dict = {}
    syms = symbols or []
    for si, sym in enumerate(syms, 1):
        code = str(sym)[-6:]
        ts = tsm.get(str(sym)) or _sym_to_ts(sym)
        rows, got_a = None, False
        # ---- 源 A: 逐标的全历史 (分页) ----
        got: list = []
        off, page = 0, 0
        try:
            while True:
                page += 1
                df = _pro_call(
                    pro.balancesheet, ts_code=ts, offset=off, limit=5000,
                    fields="ts_code,ann_date,end_date,goodwill,"
                           "total_hldr_eqy_exc_min_int,total_equity")
                if df is None or df.empty:
                    break
                got.extend(df.to_dict("records"))
                if len(df) < 5000:
                    break
                off += 5000
            rows, got_a = got, True
            stats["a_ok"] += 1
        except Exception as e:
            stats["a_fail"] += 1
            stats["failures"].append({
                "source": "A", "symbol": sym, "ts_code": ts, "period": "ALL",
                "error": f"{type(e).__name__}: {e}"[:160], "attempt": page or 1})
        # ---- 源 B: AkShare 逐标的降级 ----
        if not got_a:
            try:
                import akshare as ak
                m = {"sh": "SH", "sz": "SZ", "bj": "BJ"}.get(str(sym)[:2], "SZ")
                df = ak.stock_balance_sheet_by_report_em(symbol=f"{m}{code}")
                rows = []
                for _, r in df.iterrows():
                    rd = str(r.get("REPORT_DATE") or "")[:10]
                    if len(rd) < 10:
                        continue
                    rows.append({
                        "end_date": rd.replace("-", ""),
                        "ann_date": str(r.get("NOTICE_DATE") or "")[:10],
                        "goodwill": r.get("GOODWILL"),
                        "total_hldr_eqy_exc_min_int": r.get("TOTAL_PARENT_EQUITY"),
                        "total_equity": None,
                    })
                stats["b_ok"] += 1
            except Exception as e:
                stats["b_fail"] += 1
                stats["failures"].append({
                    "source": "B", "symbol": sym, "ts_code": f"{m}{code}",
                    "period": "ALL", "error": f"{type(e).__name__}: {e}"[:160],
                    "attempt": 1})
                continue
        for r in rows:
            q = str(r.get("end_date") or "").replace("-", "")[:8]
            if len(q) != 8 or (qset and q not in qset):
                continue
            gw = r.get("goodwill")
            if gw is None or pd.isna(gw):
                gw, stats["no_goodwill"] = 0.0, stats["no_goodwill"] + 1
            else:
                gw = float(gw)
            eq = r.get("total_hldr_eqy_exc_min_int")
            if eq is None or pd.isna(eq):
                eq = r.get("total_equity")          # 回退: 总权益
            if eq is None or pd.isna(eq) or float(eq) <= 0:
                ratio, stats["no_equity"] = None, stats["no_equity"] + 1
            else:
                ratio = gw / float(eq) * 100        # 全精度, 不 round
            a = str(r.get("ann_date") or "").replace("-", "")
            per.setdefault(code, {})[q] = (
                gw, ratio, _norm_day(a) if len(a) == 8 else None)
            stats["cells"] += 1
        if progress_cb and si % 200 == 0:
            progress_cb(si, len(syms), f"{si} 标的 ok={stats['a_ok']} "
                                      f"fail={stats['a_fail']}")
    out = {q: {} for q in (quarters or [])}
    for code, qs in per.items():
        for q, v in qs.items():
            out.setdefault(q, {})[code] = v
    return out


def _goodwill_map(pro, q: str, symbols: list[str] = None) -> dict:
    """单报告期商誉映射 (兼容旧调用): {code6: (goodwill, ratio%, ann_date)}

    issue #40 规格: Tushare balancesheet 必传 ts_code —— 不再支持按 period
    全市场一拉, 改为按标的逐个取全历史后过滤该报告期。
    """
    maps = _goodwill_maps(pro, [q], symbols=symbols)
    return maps.get(q, {})


def _fetch_quarter_items(q: str, gw_map: dict = None) -> list[dict]:
    """拉取单个报告期的全市场财报 (业绩报表+资产负债表+利润表+现金流量表)

    派生字段:
      ocf_to_revenue = 经营性现金流净额 / 营业收入 × 100
      ebt / fin_exp  = 利润总额 / 财务费用 (ROIC 中间量, 供个股明细回填联算)
      ann_date       = 各表公告日期的最大值 —— 整行 PIT 保守: 任一来源晚公告,
                       整行延后生效, 保证行内任何字段在 ann_date 之前都不可见。
    业绩报表是主表, 失败时抛异常由调用方记录; 其余表失败按缺表降级 (字段 None)。
    gw_map: issue #40 P0-1a 商誉映射 (_goodwill_map 产出), None/缺 code → 留 None。
    """
    import akshare as ak

    yj = ak.stock_yjbb_em(date=q)
    if yj is None or yj.empty:
        raise RuntimeError(f"业绩报表 {q} 返回空")

    debt_map, ta_map, zc_ann = {}, {}, {}
    try:
        zc = ak.stock_zcfz_em(date=q)
        if zc is not None and not zc.empty:
            for _, r in zc.iterrows():
                code = str(_col(r, ["股票代码", "代码"], ""))
                debt_map[code] = _to_float(_col(r, ["资产负债率"]))
                ta_map[code] = _to_float(_col(r, ["资产-总资产", "总资产"]))
                zc_ann[code] = _norm_ann(_col(r, ["公告日期"]))
    except Exception:
        pass
    # 利润表: 营业利润 (不良识别) / 利润总额+财务费用 (ROIC)
    op_map, ebt_map, fin_map, lr_ann = {}, {}, {}, {}
    try:
        lr = ak.stock_lrb_em(date=q)
        if lr is not None and not lr.empty:
            for _, r in lr.iterrows():
                code = str(_col(r, ["股票代码", "代码"], ""))
                op_map[code] = _to_float(_col(r, ["营业利润"]))
                ebt_map[code] = _to_float(_col(r, ["利润总额"]))
                fin_map[code] = _to_float(_col(r, ["营业总支出-财务费用", "财务费用"]))
                lr_ann[code] = _norm_ann(_col(r, ["公告日期"]))
    except Exception:
        pass
    # 现金流量表: 经营性现金流净额 (经营现金流占营收)
    ocf_map, cf_ann = {}, {}
    try:
        cf = ak.stock_xjll_em(date=q)
        if cf is not None and not cf.empty:
            for _, r in cf.iterrows():
                code = str(_col(r, ["股票代码", "代码"], ""))
                ocf_map[code] = _to_float(
                    _col(r, ["经营性现金流-现金流量净额", "经营活动产生的现金流量净额"]))
                cf_ann[code] = _norm_ann(_col(r, ["公告日期"]))
    except Exception:
        pass

    items = []
    for _, r in yj.iterrows():
        code = str(_col(r, ["股票代码", "代码"], ""))
        # 只要沪深A股 (排除北交所/新三板/B股等, 避免脏 symbol)
        if not code or not code.startswith(("60", "68", "00", "30")):
            continue
        symbol = f"sh{code}" if code.startswith("6") else f"sz{code}"
        name = str(_col(r, ["股票简称", "简称"], "") or "")
        revenue = _to_float(_col(r, ["营业总收入-营业总收入", "营业收入-营业收入", "营业收入"]))
        ocf = ocf_map.get(code)
        gw, gwr, gw_ann = ((gw_map or {}).get(code) or (None, None, None))
        anns = [a for a in (_norm_ann(_col(r, ["最新公告日期", "公告日期"])),
                            zc_ann.get(code), lr_ann.get(code), cf_ann.get(code),
                            gw_ann) if a]
        items.append({
            "symbol": symbol,
            "report_date": q,
            "ann_date": max(anns) if anns else None,
            "eps": _to_float(_col(r, ["每股收益"])),
            "bps": _to_float(_col(r, ["每股净资产"])),
            "revenue": revenue,
            "net_profit": _to_float(_col(r, ["净利润-净利润", "净利润"])),
            "revenue_yoy": _to_float(_col(r, ["营业总收入-同比增长", "营业收入-同比增长"])),
            "profit_yoy": _to_float(_col(r, ["净利润-同比增长"])),
            "roe": _to_float(_col(r, ["净资产收益率"])),
            "gross_margin": _to_float(_col(r, ["销售毛利率"])),
            "debt_ratio": debt_map.get(code),
            "goodwill": gw,
            "goodwill_ratio": gwr,
            "industry": _col(r, ["所处行业", "行业"]),
            # --- 不良标的识别字段 ---
            "ocf_per_share": _to_float(_col(r, ["每股经营现金流量"])),
            "operating_profit": op_map.get(code),
            # --- 财务健康/现金流 (issue #16) ---
            "ocf_to_revenue": (round(ocf / revenue * 100, 4)
                               if ocf is not None and revenue else None),
            "ebt": ebt_map.get(code),
            "fin_exp": fin_map.get(code),
            # ST/*ST/退市整理: 以最新简称标记 (监管风险/财务造假高发池)
            "is_st": 1 if ("ST" in name.upper() or name.endswith("退")) else 0,
        })
    return items


def ensure_fundamentals(quarters: int = 4, progress_cb=None) -> dict:
    """
    批量拉取全市场季报 + 估值快照 (每季度 4 次请求)
    数据: 营收/净利及同比、ROE、毛利率、资产负债率、所处行业、PE/PB/总市值
    附加: 每股经营现金流、经营现金流占营收、营业利润、ST 标记, 分红送配记录
    """
    # 清理历史脏数据 (北交所/新三板/B股)
    try:
        data_store.cleanup_fundamentals()
    except Exception:
        pass

    total, quarters_ok = 0, 0
    # issue #40 P0-1a: 商誉走 Tushare balancesheet (无 token 时留 None, 不清旧值)
    try:
        pro = _fund_pro()
    except Exception:
        pro = None
    for qi, q in enumerate(_recent_quarters(quarters)):
        gw_map = {}
        if pro is not None:
            try:
                gw_map = _goodwill_map(pro, q)
            except Exception:
                gw_map = {}
        try:
            items = _fetch_quarter_items(q, gw_map)
        except Exception:
            continue
        n = data_store.upsert_fundamentals(items)
        total += n
        quarters_ok += 1
        data_store.coverage_set("fundamental", f"Q{q}", q, q, n)
        if progress_cb:
            progress_cb(qi + 1, quarters, q, n)

    # 估值快照 (PE/PB/总市值): 覆盖到每只股票最新一期
    df, src = _spot_df()
    updated = 0
    if df is not None:
        vals = [{"symbol": it["symbol"], "pe_ttm": it["pe_ttm"],
                 "pb": it["pb"], "total_mv": it["total_mv"]}
                for it in parse_spot(df, src) if it.get("pe_ttm") is not None]
        if vals:
            updated = data_store.update_valuation(vals)
    # 快照不可用 (如东财接口被限流) → 用本地收盘价 + 季报 EPS/BPS 估算
    if updated == 0:
        updated = local_valuation()

    # 分红送配记录 (长期不分红识别)
    try:
        div_res = ensure_dividends()
    except Exception:
        div_res = {"rows": 0}

    return {"rows": total, "quarters": quarters_ok, "valuation": updated,
            "dividends": div_res.get("rows", 0)}


def _backfill_quarters(start_q: str, end_q: str) -> list[str]:
    """[start_q, end_q] 内的报告期升序列表 (YYYYMMDD 季末)"""
    y0, y1 = int(start_q[:4]), int(end_q[:4])
    out = []
    for y in range(y0, y1 + 1):
        for md in ("0331", "0630", "0930", "1231"):
            d = f"{y}{md}"
            if start_q <= d <= end_q:
                out.append(d)
    return out


def backfill_fundamentals(start_q: str = "20120930", end_q: str = None,
                          refresh: bool = False, progress_cb=None) -> dict:
    """历史报告期批量回填 (季度批接口, 每期 4 次请求)

    覆盖 ML 训练区间 (issue #16): 默认从 2012Q3 起 (FIRST_TEST_YEAR=2014 之前留足
    PIT 可见的历史财报)。断点续跑: 库内已有该报告期行数 > 0 则跳过 (refresh 重拉)。
    某期业绩报表失败计入 failed, 不静默; 若一期都没写进去则抛 RuntimeError。
    """
    end = end_q or max(_recent_quarters(1))
    quarters = _backfill_quarters(str(start_q), str(end))
    if not quarters:
        raise ValueError(f"回填区间为空: [{start_q}, {end}]")
    conn = data_store.get_conn()
    have = dict(conn.execute(
        "SELECT report_date, COUNT(*) FROM fundamental GROUP BY report_date").fetchall())
    conn.close()
    cached, failed, total = 0, [], 0
    # issue #40 P0-1a: 同 ensure_fundamentals, 商誉按报告期从 Tushare balancesheet 补
    try:
        pro = _fund_pro()
    except Exception:
        pro = None
    for qi, q in enumerate(quarters):
        if have.get(q, 0) > 0 and not refresh:
            cached += 1
            continue
        gw_map = {}
        if pro is not None:
            try:
                gw_map = _goodwill_map(pro, q)
            except Exception:
                gw_map = {}
        try:
            items = _fetch_quarter_items(q, gw_map)
        except Exception as e:
            failed.append({"quarter": q, "error": f"{type(e).__name__}: {e}"})
            if progress_cb:
                progress_cb(qi + 1, len(quarters), q, 0, str(e))
            continue
        n = data_store.upsert_fundamentals(items)
        total += n
        data_store.coverage_set("fundamental", f"Q{q}", q, q, n)
        if progress_cb:
            progress_cb(qi + 1, len(quarters), q, n)
    if failed and total == 0 and cached == 0:
        raise RuntimeError(f"财报回填全源失败, 无任何报告期写入: {failed[:3]}")
    return {"quarters_total": len(quarters), "quarters_cached": cached,
            "quarters_failed": failed, "rows": total}


def backfill_fundamental_goodwill(start_q: str = "20120930", end_q: str = None,
                                  progress_cb=None,
                                  refresh_ratio: bool = False) -> dict:
    """issue #40 P0-1a: 补 fundamental 已有 (symbol, report_date) 行的商誉两列

    issue #40 评论修正: Tushare balancesheet 必传 ts_code, 按「标的×报告期」
    粒度取数 —— 改为按标的全历史一次拉取 (_goodwill_maps, 含 AkShare 兜底),
    然后逐 (symbol, report_date) 只补 goodwill IS NULL 的格。
    ann_date 并入商誉公告日取 max (整行 PIT 保守)。
    refresh_ratio=True: 对已有 goodwill 的行重算 goodwill_ratio —— 历史轮次按
    round(...,4) 落库, 与 AkShare 对拍的相对误差可能 >1e-6, 验收要求 <1e-6
    故需一次性全精度重算 (goodwill/ratio 参数全历史已有, 代价 = 重拉一遍源)。
    结束打印列级非空率, 低于门槛直接抛错 (禁止静默)。
    """
    end = end_q or max(_recent_quarters(1))
    quarters = _backfill_quarters(str(start_q), str(end))
    if not quarters:
        raise ValueError(f"回填区间为空: [{start_q}, {end}]")
    try:
        pro = _fund_pro()
    except Exception:
        pro = None
    if pro is None:
        raise RuntimeError("无 Tushare token, 商誉回填无法执行")
    conn = data_store.get_conn()
    if refresh_ratio:
        syms = [r[0] for r in conn.execute(
            "SELECT DISTINCT symbol FROM fundamental WHERE report_date BETWEEN ? "
            "AND ? ORDER BY symbol", (start_q, end))]
    else:
        syms = [r[0] for r in conn.execute(
            "SELECT DISTINCT symbol FROM fundamental WHERE report_date BETWEEN ? "
            "AND ? AND goodwill IS NULL ORDER BY symbol", (start_q, end))]
    conn.close()
    if not syms:
        return {"quarters": len(quarters), "rows_updated": 0,
                "null_rates": fundamental_null_rates(start_q, end)}
    stats: dict = {}
    maps = _goodwill_maps(pro, quarters, symbols=syms,
                          progress_cb=progress_cb, stats=stats)
    conn = data_store.get_conn()
    updated = 0
    for q, gw_map in maps.items():
        for code, (gw, gwr, gann) in gw_map.items():
            sym = f"sh{code}" if code.startswith("6") else f"sz{code}"
            if refresh_ratio:
                # 已有 goodwill 的行也进入: 只重算 ratio (COALESCE 保住原值)
                sql = ("UPDATE fundamental SET goodwill=COALESCE(goodwill, ?), "
                       "goodwill_ratio=COALESCE(?, goodwill_ratio), "
                       "ann_date=CASE WHEN ann_date IS NULL THEN ? "
                       "WHEN ? IS NULL THEN ann_date "
                       "WHEN ? > ann_date THEN ? ELSE ann_date END "
                       "WHERE symbol=? AND report_date=?")
            else:
                sql = ("UPDATE fundamental SET goodwill=?, goodwill_ratio=?, "
                       "ann_date=CASE WHEN ann_date IS NULL THEN ? "
                       "WHEN ? IS NULL THEN ann_date "
                       "WHEN ? > ann_date THEN ? ELSE ann_date END "
                       "WHERE symbol=? AND report_date=? AND goodwill IS NULL")
            updated += _exec_locked(conn, sql,
                                    (gw, gwr, gann, gann, gann, gann, sym, q))
        conn.commit()
    conn.close()
    rates = fundamental_null_rates(start_q, end)
    if rates["goodwill_ratio"] < 0.90:
        raise RuntimeError(f"商誉回填非空率不达标: {rates} stats={stats}")
    return {"quarters": len(quarters), "rows_updated": updated,
            "stats": _stat_brief(stats),
            "fail_n": len(stats.get("failures", [])),
            "null_rates": rates}


def backfill_fundamental_valuation(research_db: str = None,
                                   start_q: str = "20120930",
                                   end_q: str = None,
                                   progress_cb=None) -> dict:
    """issue #40 P0-1b: 估值三列按报告期 PIT 回填 (三源逐单元格轮询)

    每个 (symbol, report_date) 行取 **≤ 报告期末的最后一个交易日** 的
    pe_ttm/pb/total_mv —— 该值在报告期末当天即可见 (PIT), 与「最新一期实时
    快照」不同口径。单位对齐: 万元 → 元 (×1e4)。
    降级粒度是单个 (symbol, report_date) 单元格, 不是「整批源失败即放弃」:
      源 A  研究库 zt_daily_basic as-of (1,512 万行, 免重复付费请求)
      源 B1 Tushare daily_basic(trade_date=季末交易日) 全市场一拉
      源 B2 Tushare daily_basic(ts_code=...) 逐标的全历史, 补 B1 空返回 /
            季末停牌 (取 ≤ 期末最近有成交日)
      源 C  AkShare stock_zh_valuation_baidu 逐标的兜底 (容器 akshare 1.20.63
            已无 stock_a_lg_indicator, 该接口只在旧版存在)
    只补不清 (仅 NULL 单元格, 幂等); 每次源失败记 (source, symbol, period,
    error, attempt); database is locked 退避重试并计数上报。
    门槛: 2016 起且已上市区间 (剔除上市前无行情的报告期) pe/pb/total_mv ≥80%。
    """
    rdb = research_db or os.environ.get("ZT_DB_PATH") \
        or "/app/data/zt_research/zt_research.db"
    if not os.path.exists(rdb):
        raise RuntimeError(f"研究库不存在, 无法回填估值: {rdb}")
    end = end_q or max(_recent_quarters(1))
    stats = {"A": {"cells": 0, "fail": 0}, "B": {"cells": 0, "fail": 0},
             "C": {"cells": 0, "fail": 0}, "locked": 0, "failures": []}
    conn = data_store.get_conn()
    attached = False
    try:
        # ---- 源 A: 研究库 zt_daily_basic 按 as-of 回填 ----
        conn.execute("ATTACH DATABASE ? AS rdb", (_ro_uri(rdb),))
        attached = True
        d0 = f"{start_q[:4]}-{start_q[4:6]}-{start_q[6:]}"
        d1 = f"{end[:4]}-{end[4:6]}-{end[6:]}"
        rd = ("substr(report_date,1,4)||'-'||substr(report_date,5,2)||'-'"
              "||substr(report_date,7,2)")
        asof = (f"(SELECT MAX(b.date) FROM rdb.zt_daily_basic b "
                f"WHERE b.symbol=f.symbol AND b.date <= {rd})")
        for col in ("pe_ttm", "pb", "total_mv"):
            mul = " * 10000" if col == "total_mv" else ""
            stats["A"]["cells"] += _exec_locked(
                conn,
                f"UPDATE fundamental AS f SET {col} = "
                f"(SELECT v.{col}{mul} FROM rdb.zt_daily_basic v "
                f" WHERE v.symbol=f.symbol AND v.date={asof} "
                f"   AND v.{col} IS NOT NULL) "
                f"WHERE {col} IS NULL AND report_date BETWEEN ? AND ?",
                (start_q, end), stats=stats)
        conn.commit()
        # ---- 源 B: Tushare daily_basic (B1 全市场按季末 / B2 逐标的补) ----
        def _update_cell(col, val, sym, rq, src):
            """只补 NULL 单元格; 失败/空值不覆盖。返回是否写入。"""
            if val is None or (isinstance(val, float) and pd.isna(val)):
                return False
            n_up = _exec_locked(
                conn,
                f"UPDATE fundamental SET {col}=? WHERE symbol=? AND report_date=? "
                f"AND {col} IS NULL", (float(val), sym, rq), stats=stats)
            stats[src]["cells"] += n_up
            return n_up > 0

        def _fail(src, sym, period, err):
            stats[src]["fail"] += 1
            stats["failures"].append({"source": src, "symbol": sym,
                                      "period": period,
                                      "error": err[:160], "attempt": 1})

        # 只对「已上市」的报告期取数: 上市前没有成交价, 任何源都不可能有估值
        has_bar = conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='daily_bar'"
        ).fetchone() is not None
        post = ("EXISTS (SELECT 1 FROM daily_bar d WHERE d.symbol=f.symbol "
                "AND d.asset_type='stock' AND "
                "substr(replace(d.date,'-',''),1,8) <= f.report_date)"
                if has_bar else "1=1")
        try:
            pro = _fund_pro()
        except Exception:
            pro = None
        if pro is not None and has_bar:
            tsm = _ts_code_map(pro)
            # B1: 按季末最后交易日全市场一拉 (一次请求覆盖全市场)
            missing = [r[0] for r in conn.execute(
                "SELECT DISTINCT f.report_date FROM fundamental f "
                "WHERE f.report_date BETWEEN ? AND ? "
                "AND (f.pe_ttm IS NULL OR f.pb IS NULL OR f.total_mv IS NULL)",
                (start_q, end)).fetchall()]
            for rq in missing:
                rd_iso = f"{rq[:4]}-{rq[4:6]}-{rq[6:]}"
                qend = conn.execute(
                    "SELECT MAX(date) FROM daily_bar WHERE asset_type='stock' "
                    "AND date <= ?", (rd_iso,)).fetchone()[0]
                if not qend:
                    _fail("B", "*", rq, f"daily_bar 无 ≤{rd_iso} 交易日")
                    continue
                try:
                    df = _pro_call(pro.daily_basic,
                                   trade_date=qend.replace("-", ""),
                                   fields="ts_code,pe_ttm,pb,total_mv")
                except Exception as e:
                    _fail("B", "*", rq, f"B1 {type(e).__name__}: {e}")
                    continue
                if df is None or df.empty:
                    _fail("B", "*", rq, f"B1 空返回 trade_date={qend}")
                    continue
                for _, r in df.iterrows():
                    code = str(r.get("ts_code") or "")[:6]
                    if not code:
                        continue
                    sym = f"sh{code}" if code.startswith("6") else f"sz{code}"
                    v_mv = r.get("total_mv")
                    v_mv = None if v_mv is None or pd.isna(v_mv) \
                        else float(v_mv) * 10000
                    _update_cell("pe_ttm", r.get("pe_ttm"), sym, rq, "B")
                    _update_cell("pb", r.get("pb"), sym, rq, "B")
                    _update_cell("total_mv", v_mv, sym, rq, "B")
                conn.commit()
            # B2: 逐标的取全历史, 补季末停牌 / B1 空返回的单元格 (as-of 最近有交易日)
            cand = [r[0] for r in conn.execute(
                "SELECT DISTINCT f.symbol FROM fundamental f "
                "WHERE f.report_date BETWEEN ? AND ? "
                "AND (f.pe_ttm IS NULL OR f.pb IS NULL OR f.total_mv IS NULL) "
                f"AND {post} ORDER BY f.symbol", (start_q, end)).fetchall()]
            print(f"  [valuation-B2] 逐标的补 {len(cand)} 只", flush=True)
            for si, sym in enumerate(cand, 1):
                ts = tsm.get(sym) or _sym_to_ts(sym)
                try:
                    df = _pro_call(pro.daily_basic, ts_code=ts,
                                   start_date=start_q, end_date=end,
                                   fields="trade_date,pe_ttm,pb,total_mv")
                except Exception as e:
                    _fail("B", sym, "*", f"B2 {type(e).__name__}: {e}")
                    continue
                if df is None or df.empty:
                    _fail("B", sym, "*", "B2 空返回")
                    continue
                days, pe_map, pb_map, mv_map = [], {}, {}, {}
                for _, r in df.iterrows():
                    d = str(r.get("trade_date") or "")
                    if len(d) != 8:
                        continue
                    d = f"{d[:4]}-{d[4:6]}-{d[6:]}"
                    days.append(d)
                    pe_map[d] = r.get("pe_ttm")
                    pb_map[d] = r.get("pb")
                    v_mv = r.get("total_mv")
                    mv_map[d] = None if v_mv is None or pd.isna(v_mv) \
                        else float(v_mv) * 10000
                days.sort()
                rows = conn.execute(
                    "SELECT report_date FROM fundamental WHERE symbol=? AND "
                    "report_date BETWEEN ? AND ? AND (pe_ttm IS NULL OR pb IS NULL "
                    "OR total_mv IS NULL)", (sym, start_q, end)).fetchall()
                for (rq,) in rows:
                    rd_iso = f"{rq[:4]}-{rq[4:6]}-{rq[6:]}"
                    _update_cell("pe_ttm", _asof_pick(days, pe_map, rd_iso),
                                 sym, rq, "B")
                    _update_cell("pb", _asof_pick(days, pb_map, rd_iso),
                                 sym, rq, "B")
                    _update_cell("total_mv", _asof_pick(days, mv_map, rd_iso),
                                 sym, rq, "B")
                conn.commit()
                if progress_cb and si % 200 == 0:
                    progress_cb(si, len(cand), f"B2 cells={stats['B']['cells']}")
        # ---- 源 C: AkShare 百度估值逐标的兜底 (仅 B 之后仍缺的标的) ----
        still = [r[0] for r in conn.execute(
            "SELECT DISTINCT f.symbol FROM fundamental f "
            "WHERE f.report_date BETWEEN ? AND ? "
            "AND (f.pe_ttm IS NULL OR f.pb IS NULL OR f.total_mv IS NULL) "
            f"AND {post} ORDER BY f.symbol", (start_q, end)).fetchall()]
        if still:
            print(f"  [valuation-C] AkShare 兜底 {len(still)} 标的", flush=True)
            try:
                import akshare as ak
            except ImportError as e:
                ak = None
                _fail("C", "*", "*", f"ImportError: {e}")
            # 容器 akshare 1.20.63 已无 stock_a_lg_indicator (旧版接口),
            # 可用的 A 股估值接口是 stock_zh_valuation_baidu (逐指标时间序列)
            if ak is not None and not hasattr(ak, "stock_zh_valuation_baidu"):
                _fail("C", "*", "*", "akshare 缺 stock_zh_valuation_baidu")
                ak = None
            if ak is not None:
                for si, sym in enumerate(still, 1):
                    code = str(sym)[2:]
                    rows = conn.execute(
                        "SELECT report_date, pe_ttm IS NULL, pb IS NULL, "
                        "total_mv IS NULL FROM fundamental WHERE symbol=? AND "
                        "report_date BETWEEN ? AND ?",
                        (sym, start_q, end)).fetchall()
                    need = {"pe_ttm": [r[0] for r in rows if r[1]],
                            "pb": [r[0] for r in rows if r[2]],
                            "total_mv": [r[0] for r in rows if r[3]]}
                    for col, ind in (("pe_ttm", "市盈率(TTM)"),
                                     ("pb", "市净率"), ("total_mv", "总市值")):
                        rqs = need[col]
                        if not rqs:
                            continue
                        try:
                            df = ak.stock_zh_valuation_baidu(
                                symbol=code, indicator=ind, period="全部")
                        except Exception as e:
                            _fail("C", sym, ind, f"{type(e).__name__}: {e}")
                            continue
                        if df is None or df.empty:
                            _fail("C", sym, ind, "空返回")
                            continue
                        days, vals = [], {}
                        for _, r in df.iterrows():
                            d = str(r.get("date") or "")[:10]
                            v = r.get("value")
                            if len(d) != 10 or v is None or pd.isna(v):
                                continue
                            days.append(d)
                            # 百度「总市值」单位为亿元 → 元
                            vals[d] = float(v) * 1e8 if col == "total_mv" \
                                else float(v)
                        days.sort()
                        for rq in rqs:
                            rd_iso = f"{rq[:4]}-{rq[4:6]}-{rq[6:]}"
                            _update_cell(col, _asof_pick(days, vals, rd_iso),
                                         sym, rq, "C")
                    conn.commit()
                    if progress_cb and si % 100 == 0:
                        progress_cb(si, len(still), f"C cells={stats['C']['cells']}")
        n = conn.execute(
            "SELECT COUNT(*) FROM fundamental WHERE pe_ttm IS NOT NULL "
            "AND report_date BETWEEN ? AND ?", (start_q, end)).fetchone()[0]
    finally:
        if attached:
            conn.execute("DETACH DATABASE rdb")
        conn.close()
    rates = fundamental_null_rates(start_q, end)
    # 门槛口径 (issue #40 评论验收 2): 2016 起且已上市 —— 剔除上市前无行情的报告期
    pl = fundamental_post_listing_rates(max(start_q, "20160101"), end)
    fails = [f"{c}={pl.get(c, 0):.2%} < {gate:.0%}"
             for c, gate in (("pe_ttm", 0.80), ("pb", 0.80), ("total_mv", 0.80))
             if pl.get(c, 0) < gate]
    if fails:
        raise RuntimeError(f"估值回填非空率不达标: {fails} 全表={rates} "
                           f"已上市2016+={pl} stats={_stat_brief(stats)}")
    return {"rows_pe": n, "null_rates": rates, "post_listing_rates": pl,
            "stats": _stat_brief(stats), "fail_n": len(stats["failures"]),
            "src_b_cells": stats["B"]["cells"], "src_c_cells": stats["C"]["cells"],
            "range": [d0, d1]}


def _stat_brief(stats: dict) -> dict:
    """回填统计摘要: 各源成功/失败次数 + 锁重试次数 + 失败明细样本"""
    out = {k: v for k, v in stats.items() if k != "failures"}
    fl = stats.get("failures") or []
    out["fail_n"] = len(fl)
    out["fail_samples"] = fl[:10]        # (source, symbol, period, error) 前 10 条
    return out


def _ro_uri(path: str) -> str:
    """研究库 ATTACH 路径 (issue #40): 统一正斜杠。

    注: 不用 file:?mode=ro —— ATTACH 的 URI 解析需连接级 uri=True, Python 的
    sqlite3.connect 默认不启用, Windows 临时路径实测打不开; 只读性由「本函数
    仅对 rdb.* 发 SELECT」保证 (回填脚本自身可控)。
    """
    return str(path).replace("\\", "/")


def _exec_locked(conn, sql: str, args: tuple = (), stats: dict = None,
                 tries: int = 6, wait: float = 10.0) -> int:
    """执行一条写语句并返回 rowcount; 撞写锁退避重试, 次数计入 stats["locked"]

    issue #40 评论: 批量回填与其它写者 (update_worker / ML 循环) 并发时 SQLite
    抛 database is locked。busy_timeout 已 30s, 这里再退避重试; 最终仍失败就抛出
    (禁止静默跳过), 重试次数在回填汇总里上报。
    """
    for i in range(tries):
        try:
            return conn.execute(sql, args).rowcount
        except sqlite3.OperationalError as e:
            if "locked" not in str(e).lower() or i == tries - 1:
                raise
            if stats is not None:
                stats["locked"] = stats.get("locked", 0) + 1
            time.sleep(wait * (i + 1))


def _asof_pick(days: list, vals: dict, day: str):
    """在升序日期列表 days 里取 ≤ day 的最近采样值 (PIT as-of); 无则 None"""
    i = bisect.bisect_right(days, day) - 1
    return vals.get(days[i]) if i >= 0 else None


def backfill_daily_bar_share(research_db: str = None, start: str = "2013-01-01",
                             end: str = None) -> dict:
    """issue #40 P0-3: daily_bar(stock) 历史 outstanding_share/turnover 回填

    数据源 = 研究库 zt_daily_basic (Tushare daily_basic, 2013 起, 覆盖主板+科创板;
    创业板 30 系不在研究库 in_scope 范围, 回填后仍为 NULL, 如实报告)。
    量纲对齐 (与 #34 修复口径一致):
      outstanding_share(股) = circ_mv(万元) × 1e4 / close(元)
      turnover(小数)        = turnover_rate(%) / 100
    只补不清: 仅更新 IS NULL 行; 单位断言沿用 data_store 的 [0,1]/>0 约束。
    按年输出 stock 覆盖率供验收。
    """
    rdb = research_db or os.environ.get("ZT_DB_PATH") \
        or "/app/data/zt_research/zt_research.db"
    if not os.path.exists(rdb):
        raise RuntimeError(f"研究库不存在, 无法回填: {rdb}")
    conn = data_store.get_conn()
    attached = False
    try:
        conn.execute("ATTACH DATABASE ? AS rdb", (_ro_uri(rdb),))
        attached = True
        locked_n = [0]

        def _u_os():
            conn.execute(
                "UPDATE daily_bar AS d SET outstanding_share = "
                "  (SELECT ROUND(v.circ_mv * 10000.0 / d.close, 0) FROM rdb.zt_daily_basic v "
                "    WHERE v.symbol=d.symbol AND v.date=d.date AND d.close > 0 "
                "      AND v.circ_mv IS NOT NULL) "
                "WHERE asset_type='stock' AND date >= ? AND outstanding_share IS NULL "
                "  AND EXISTS (SELECT 1 FROM rdb.zt_daily_basic v "
                "    WHERE v.symbol=d.symbol AND v.date=d.date AND v.circ_mv IS NOT NULL "
                "      AND d.close > 0)", (start,))

        def _u_turn():
            conn.execute(
                "UPDATE daily_bar AS d SET turnover = "
                "  (SELECT v.turnover_rate / 100.0 FROM rdb.zt_daily_basic v "
                "    WHERE v.symbol=d.symbol AND v.date=d.date AND v.turnover_rate IS NOT NULL) "
                "WHERE asset_type='stock' AND date >= ? AND turnover IS NULL "
                "  AND EXISTS (SELECT 1 FROM rdb.zt_daily_basic v "
                "    WHERE v.symbol=d.symbol AND v.date=d.date AND v.turnover_rate IS NOT NULL)",
                (start,))
        # issue #40 评论: 撞锁退避重试, 计数上报 (busy_timeout 已 30s)
        for i in range(6):
            try:
                _u_os()
                break
            except Exception as e:
                if "locked" not in str(e).lower():
                    raise
                locked_n[0] += 1
                time.sleep(10 * (i + 1))
        n_os = conn.total_changes
        for i in range(6):
            try:
                _u_turn()
                break
            except Exception as e:
                if "locked" not in str(e).lower():
                    raise
                locked_n[0] += 1
                time.sleep(10 * (i + 1))
        conn.commit()
        rows = conn.execute(
            "SELECT substr(date,1,4), COUNT(*), COUNT(outstanding_share), COUNT(turnover) "
            "FROM daily_bar WHERE asset_type='stock' AND date>=? "
            "GROUP BY substr(date,1,4) ORDER BY 1", (start,)).fetchall()
    finally:
        if attached:
            conn.execute("DETACH DATABASE rdb")
        conn.close()
    cov = {r[0]: {"rows": r[1], "os": round(r[2] / r[1], 4) if r[1] else 0,
                  "turn": round(r[3] / r[1], 4) if r[1] else 0} for r in rows}
    return {"rows_os": n_os, "lock_retries": locked_n[0],
            "coverage_by_year": cov}


def fundamental_null_rates(start_q: str = None, end_q: str = None) -> dict:
    """fundamental 五列非空率 (issue #40 验收口径, 全部只读)

    返回 {列: 非空率}; 区间空 → 全表口径。
    """
    conn = data_store.get_conn()
    cond, args = "", ()
    if start_q and end_q:
        cond = " WHERE report_date BETWEEN ? AND ?"
        args = (start_q, end_q)
    n = conn.execute(f"SELECT COUNT(*) FROM fundamental{cond}", args).fetchone()[0]
    out = {}
    for c in ("goodwill", "goodwill_ratio", "pe_ttm", "pb", "total_mv"):
        k = conn.execute(
            f"SELECT COUNT({c}) FROM fundamental{cond}", args).fetchone()[0]
        out[c] = round(k / n, 4) if n else 0.0
    conn.close()
    return out


def fundamental_post_listing_rates(start_q: str = "20160101",
                                   end_q: str = None) -> dict:
    """fundamental 五列非空率 —— 只统计「有行情可得」的报告期 (issue #40 验收)

    上市前报告期 (招股书口径的早期季报) 没有成交价, pe/pb/total_mv 物理上
    不存在: 实测 sz301575 于 2025-09 上市, 其 2016H1–2025H1 共 30 期只有财务
    数据; akshare/Tushare 任何源都取不到, 计入分母会把「无行情」误判成
    「补数失败」。上市首日取 daily_bar 最早一根 (asset_type='stock')。
    返回 {列: 非空率, "rows": 有效分母行数}; daily_bar 不存在时退化为全量口径。
    """
    conn = data_store.get_conn()
    try:
        has_bar = conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='daily_bar'"
        ).fetchone()
        cols = ("COUNT(*)", "COUNT(goodwill)", "COUNT(goodwill_ratio)",
                "COUNT(pe_ttm)", "COUNT(pb)", "COUNT(total_mv)")
        if has_bar:
            row = conn.execute(
                f"WITH fst AS (SELECT symbol, MIN(substr(replace(date,'-',''),1,8)) fd "
                f"FROM daily_bar WHERE asset_type='stock' GROUP BY symbol) "
                f"SELECT {', '.join(cols)} FROM fundamental f "
                f"JOIN fst ON fst.symbol=f.symbol "
                f"WHERE f.report_date >= ? AND f.report_date >= fst.fd "
                f"AND (? IS NULL OR f.report_date <= ?)",
                (start_q, end_q, end_q)).fetchone()
        else:
            row = conn.execute(
                f"SELECT {', '.join(cols)} FROM fundamental WHERE report_date >= ? "
                f"AND (? IS NULL OR report_date <= ?)",
                (start_q, end_q, end_q)).fetchone()
    finally:
        conn.close()
    n = row[0] or 0
    out = {}
    for i, c in enumerate(("goodwill", "goodwill_ratio", "pe_ttm", "pb",
                           "total_mv")):
        out[c] = round(row[i + 1] / n, 4) if n else 0.0
    out["rows"] = n
    return out


def _fund_pro():
    """Tushare pro api (无 token / 未装 tushare 返回 None)

    .env 加载顺序同 zt_backfill.get_pro: 项目根 .env / 容器 /app/.env
    """
    import tushare as ts
    from dotenv import load_dotenv
    base = os.path.dirname(os.path.abspath(__file__))
    for p in (os.path.join(base, ".env"), "/app/.env"):
        if os.path.exists(p):
            load_dotenv(p, override=False)
            break
    tok = os.environ.get("TUSHARE_TOKEN", "").strip()
    return ts.pro_api(tok) if tok else None


def _fund_detail_tushare(pro, sym: str) -> dict:
    """Tushare fina_indicator 按股拉全部报告期 (1 次请求, 无分页)

    返回 {rd: (current_ratio, quick_ratio, roic, fcff, ocf_to_revenue, ann_date)}。
    字段为官方口径 (roic=投入资本回报率, fcff=企业自由现金流), ocf_to_or 为
    小数比例 ×100 对齐本表口径; 同一报告期多版本公告 (更正) 按 ann_date 取最新。
    """
    df = pro.fina_indicator(
        ts_code=f"{sym[2:]}.{sym[:2].upper()}",
        fields="ts_code,ann_date,end_date,current_ratio,quick_ratio,roic,fcff,ocf_to_or")
    if df is None or df.empty:
        return {}
    df = df.sort_values("ann_date").drop_duplicates("end_date", keep="last")
    out = {}
    for _, r in df.iterrows():
        rd = str(r.get("end_date") or "")
        if len(rd) != 8:
            continue
        ocf = _to_float(r.get("ocf_to_or"))
        ann = _norm_day(rd)
        a = str(r.get("ann_date") or "")
        if len(a) == 8:
            ann = _norm_day(a)
        out[rd] = (_to_float(r.get("current_ratio")), _to_float(r.get("quick_ratio")),
                   _to_float(r.get("roic")), _to_float(r.get("fcff")),
                   round(ocf * 100, 4) if ocf is not None else None, ann)
    return out


def backfill_fundamental_detail(symbols: list[str] = None, sleep_s: float = 0.3,
                                progress_cb=None) -> dict:
    """个股维度回填财务明细 → 流动比率/速动比率/FCFF/ROIC/经营现金流占营收

    主源 Tushare fina_indicator (每股 1 次请求全历史, 官方口径), 失败降级
    akshare 个股资产负债表/现金流量表 (每股 2 次分页请求, 自算派生)。
    只更新 fundamental 表已有的 (symbol, report_date) 行 (覆盖范围与季度批
    回填一致); ann_date 取与已有公告日的最大值, 整行 PIT 保守。
    akshare 兜底派生: current_ratio=流动资产/流动负债; quick_ratio=(流动资产-存货)
    /流动负债; fcff=经营现金流净额-购建固定资产等支付现金; roic=(利润总额+财务费用)
    /(总资产-流动负债)×100 (投入资本口径, 分母 <=0 不算)。
    断点续跑: 库内已有非空 current_ratio 的标的跳过。
    单股双源全失败计入 failed 继续; 一只都没成功则抛 RuntimeError (禁止静默 0 行)。
    """
    import akshare as ak
    import time as _time

    conn = data_store.get_conn()
    if not symbols:
        symbols = [r[0] for r in conn.execute(
            "SELECT DISTINCT symbol FROM fundamental").fetchall()]
    done = {r[0] for r in conn.execute(
        "SELECT DISTINCT symbol FROM fundamental "
        "WHERE current_ratio IS NOT NULL").fetchall()}
    conn.close()
    todo = [s for s in symbols if s not in set(done)]
    try:
        pro = _fund_pro()
    except Exception:
        pro = None
    ok_cnt, fail_cnt, rows_updated, src_cnt = 0, [], 0, {"tushare": 0, "akshare": 0}
    for i, sym in enumerate(todo):
        # ---- 主源: Tushare fina_indicator (每股 1 请求全历史) ----
        if pro is not None:
            try:
                detail = _fund_detail_tushare(pro, sym)
            except Exception as e:
                detail = None
                # 限频 (如"每分钟最多访问该接口X次"): 等待后重试一次, 仍失败走兜底
                if "每分钟" in str(e) or "超过" in str(e) or "限" in str(e):
                    _time.sleep(15)
                    try:
                        detail = _fund_detail_tushare(pro, sym)
                    except Exception:
                        detail = None
            if detail is not None:
                conn = data_store.get_conn()
                existing = conn.execute(
                    "SELECT report_date, ann_date FROM fundamental WHERE symbol=?",
                    (sym,)).fetchall()
                ups, ocf_ups = [], []
                for rd, ann0 in existing:
                    cur, quick, roic, fcff, ocf_rev, ann = detail.get(
                        rd, (None, None, None, None, None, None))
                    anns = [a for a in (ann0, ann) if a]
                    ups.append((cur, quick, fcff, roic,
                                max(anns) if anns else ann0, sym, rd))
                    if ocf_rev is not None:
                        ocf_ups.append((ocf_rev, sym, rd))
                if ups:
                    conn.executemany(
                        "UPDATE fundamental SET current_ratio=?, quick_ratio=?, "
                        "fcff=?, roic=?, ann_date=? WHERE symbol=? AND report_date=?",
                        ups)
                    if ocf_ups:
                        conn.executemany(
                            "UPDATE fundamental SET ocf_to_revenue=? "
                            "WHERE symbol=? AND report_date=?", ocf_ups)
                    conn.commit()
                    rows_updated += len(ups)
                conn.close()
                ok_cnt += 1
                src_cnt["tushare"] += 1
                if progress_cb:
                    progress_cb(i + 1, len(todo), sym, len(ups))
                _time.sleep(sleep_s)
                continue
        # ---- 兜底: akshare 个股资产负债表/现金流量表 (每股 2 次分页请求) ----
        code, mkt = sym[2:], ("SH" if sym.startswith("sh") else "SZ")
        try:
            bal = ak.stock_balance_sheet_by_report_em(symbol=f"{mkt}{code}")
            cf = ak.stock_cash_flow_sheet_by_report_em(symbol=f"{mkt}{code}")
        except Exception as e:
            fail_cnt.append({"symbol": sym, "error": f"{type(e).__name__}: {e}"})
            if progress_cb:
                progress_cb(i + 1, len(todo), sym, 0, str(e))
            _time.sleep(sleep_s)
            continue
        bm, cm = {}, {}
        for _, r in (bal if bal is not None else pd.DataFrame()).iterrows():
            rd = str(r.get("REPORT_DATE", ""))[:10].replace("-", "")
            if len(rd) != 8:
                continue
            bm[rd] = (_to_float(r.get("TOTAL_CURRENT_ASSETS")),
                      _to_float(r.get("TOTAL_CURRENT_LIAB")),
                      _to_float(r.get("INVENTORY")),
                      _to_float(r.get("TOTAL_ASSETS")),
                      _norm_ann(str(r.get("NOTICE_DATE") or "")[:10] or None))
        for _, r in (cf if cf is not None else pd.DataFrame()).iterrows():
            rd = str(r.get("REPORT_DATE", ""))[:10].replace("-", "")
            if len(rd) != 8:
                continue
            cm[rd] = (_to_float(r.get("NETCASH_OPERATE")),
                      _to_float(r.get("CONSTRUCT_LONG_ASSET")),
                      _norm_ann(str(r.get("NOTICE_DATE") or "")[:10] or None))
        # 与该标的已有的季度行逐期联算并写回
        conn = data_store.get_conn()
        existing = conn.execute(
            "SELECT report_date, ebt, fin_exp, ann_date FROM fundamental "
            "WHERE symbol=?", (sym,)).fetchall()
        ups = []
        for rd, ebt, fin_exp, ann0 in existing:
            tca, tcl, inv, ta, b_ann = bm.get(rd, (None, None, None, None, None))
            ocf, capex, cf_ann = cm.get(rd, (None, None, None))
            cur = (round(tca / tcl, 4) if tca is not None and tcl else None)
            quick = (round((tca - inv) / tcl, 4)
                     if tca is not None and inv is not None and tcl else None)
            fcff = (round(ocf - capex, 2)
                    if ocf is not None and capex is not None else None)
            ic = (ta - tcl) if ta is not None and tcl is not None else None
            roic = (round((ebt + fin_exp) / ic * 100, 4)
                    if ebt is not None and fin_exp is not None
                    and ic and ic > 0 else None)
            anns = [a for a in (ann0, b_ann, cf_ann) if a]
            ann = max(anns) if anns else ann0
            ups.append((cur, quick, fcff, roic, ann, sym, rd))
        if ups:
            conn.executemany(
                "UPDATE fundamental SET current_ratio=?, quick_ratio=?, fcff=?, "
                "roic=?, ann_date=? WHERE symbol=? AND report_date=?", ups)
            conn.commit()
            rows_updated += len(ups)
        conn.close()
        ok_cnt += 1
        src_cnt["akshare"] += 1
        if progress_cb:
            progress_cb(i + 1, len(todo), sym, len(ups))
        _time.sleep(sleep_s)
    if fail_cnt and ok_cnt == 0 and rows_updated == 0:
        raise RuntimeError(f"财报明细回填全源失败, 无任何标的成功: {fail_cnt[:3]}")
    return {"symbols_total": len(todo), "symbols_cached": len(done),
            "symbols_ok": ok_cnt, "symbols_failed": fail_cnt,
            "source": src_cnt, "rows_updated": rows_updated}


def _dividend_periods(years: int = 6) -> list[str]:
    """最近 years 个完整财年的年报期 + 近两年中报期 (中期分红口径)

    覆盖回测所需的分红历史; 无记录的报告期接口返回空表, 无副作用
    """
    y = datetime.now().year
    periods = [f"{yy}1231" for yy in range(y - years, y)]
    periods += [f"{y - 1}0630", f"{y}0630"]
    return sorted(set(periods))


def ensure_dividends(progress_cb=None) -> dict:
    """
    批量拉取全市场分红送配 (东财分红派息接口, 每期 1 次请求)
    仅保留现金分红 > 0 的记录, 用于「长期不分红」标的剔除
    """
    import akshare as ak

    total = 0
    periods = _dividend_periods(6)
    for pi, q in enumerate(periods):
        try:
            df = ak.stock_fhps_em(date=q)
        except Exception:
            continue
        if df is None or df.empty:
            continue
        items = []
        for _, r in df.iterrows():
            code = str(_col(r, ["代码", "股票代码"], ""))
            if not code or not code.startswith(("60", "68", "00", "30")):
                continue
            # 现金分红-现金分红比例: 每10股派X元 → 每股 X/10
            div10 = _to_float(_col(r, ["现金分红-现金分红比例"]))
            if div10 is None or div10 <= 0:
                continue  # 送转股/无现金分红方案不计入
            symbol = f"sh{code}" if code.startswith("6") else f"sz{code}"
            ann = _norm_ann(_col(r, ["预案公告日"])) or _norm_ann(_col(r, ["最新公告日期"]))
            items.append({
                "symbol": symbol,
                "report_date": q,
                "cash_div_ps": div10 / 10.0,
                "ann_date": ann,
            })
        total += data_store.upsert_dividends(items)
        if progress_cb:
            progress_cb(pi + 1, len(periods), q, total)
    return {"rows": total, "periods": periods}


def local_valuation() -> int:
    """本地估算 PE/PB/总市值: 最新收盘价 + 季报 EPS(年化)/每股净资产
    用途: 东财快照接口不可用时的兜底, 保证"低估值"因子仍可计算
    """
    bars = data_store.latest_bar_map()
    funds = data_store.load_fundamentals()
    if not bars or not funds:
        return 0
    vals = []
    for sym, f in funds.items():
        close, shares = bars.get(sym, (None, None))
        if not close or close <= 0:
            continue
        eps = f.get("eps")
        bps = f.get("bps")
        pe = None
        if eps and eps > 0:
            rd = str(f.get("report_date") or "")
            frac = {"0331": 0.25, "0630": 0.5, "0930": 0.75, "1231": 1.0}.get(rd[4:8], 1.0)
            eps_ttm = eps / frac
            if eps_ttm > 0:
                pe = round(close / eps_ttm, 2)
        pb = round(close / bps, 2) if bps and bps > 0 else None
        mv = close * shares if shares else None
        vals.append({"symbol": sym, "pe_ttm": pe, "pb": pb, "total_mv": mv})
    return data_store.update_valuation(vals)


# ==================== 实时行情 ====================

def _spot_df(retries: int = 3):
    """全市场快照 (东财优先, 失败退化为新浪), 返回 (df, source)"""
    import akshare as ak
    for i in range(retries):
        try:
            df = ak.stock_zh_a_spot_em()
            if df is not None and not df.empty:
                return df, "em"
        except Exception:
            time.sleep(2 + i * 2)
    try:
        df = ak.stock_zh_a_spot()
        if df is not None and not df.empty:
            return df, "sina"
    except Exception:
        pass
    return None, None


def parse_spot(df, src: str) -> list[dict]:
    """把不同来源的快照统一成同一结构"""
    out = []
    for _, r in df.iterrows():
        if src == "em":
            code = str(_col(r, ["代码", "股票代码"], ""))
            if not code:
                continue
            symbol = f"sh{code}" if code.startswith("6") else f"sz{code}"
            out.append({
                "symbol": symbol,
                "price": _to_float(_col(r, ["最新价"])),
                "pct": _to_float(_col(r, ["涨跌幅"])),
                "open": _to_float(_col(r, ["今开"])),
                "high": _to_float(_col(r, ["最高"])),
                "low": _to_float(_col(r, ["最低"])),
                "pre_close": _to_float(_col(r, ["昨收"])),
                "volume": _to_float(_col(r, ["成交量"])),
                "amount": _to_float(_col(r, ["成交额"])),
                "turnover": _to_float(_col(r, ["换手率"])),
                "pe_ttm": _to_float(_col(r, ["市盈率-动态", "市盈率"])),
                "pb": _to_float(_col(r, ["市净率"])),
                "total_mv": _to_float(_col(r, ["总市值"])),
            })
        else:  # sina: 代码形如 sh600000
            symbol = str(_col(r, ["代码"], ""))
            if not symbol.startswith(("sh", "sz")):
                continue
            out.append({
                "symbol": symbol,
                "price": _to_float(_col(r, ["最新价"])),
                "pct": _to_float(_col(r, ["涨跌幅"])),
                "open": _to_float(_col(r, ["今开"])),
                "high": _to_float(_col(r, ["最高"])),
                "low": _to_float(_col(r, ["最低"])),
                "pre_close": _to_float(_col(r, ["昨收"])),
                "volume": _to_float(_col(r, ["成交量"])),
                "amount": _to_float(_col(r, ["成交额"])),
                "turnover": None,
                "pe_ttm": None, "pb": None, "total_mv": None,
            })
    return out


def _sina_realtime_batch(symbols: list[str]) -> list[dict]:
    """新浪 hq.sinajs.cn 直连批量报价 (0.1~0.3 秒, 不受东财限流影响).

    symbols: ["sh600000", "sz000001", ...]
    """
    import urllib.request
    out = []
    for i in range(0, len(symbols), 200):
        chunk = symbols[i:i + 200]
        url = "https://hq.sinajs.cn/list=" + ",".join(chunk)
        req = urllib.request.Request(url, headers={
            "Referer": "https://finance.sina.com.cn",
            "User-Agent": "Mozilla/5.0"})
        try:
            raw = urllib.request.urlopen(req, timeout=10).read().decode("gbk", errors="replace")
        except Exception:
            continue
        for line in raw.strip().split("\n"):
            if '="' not in line:
                continue
            head, body = line.split('="', 1)
            sym = head.split("str_")[-1].strip()
            f = body.rstrip('";').split(",")
            if len(f) < 10:
                continue
            price = _to_float(f[3])
            pre_close = _to_float(f[2])
            if not price or price <= 0:
                continue
            pct = ((price / pre_close - 1) * 100) if pre_close else 0.0
            out.append({
                "symbol": sym, "price": price, "pct": pct,
                "open": _to_float(f[1]), "high": _to_float(f[4]),
                "low": _to_float(f[5]), "pre_close": pre_close,
                "volume": _to_float(f[8]), "amount": _to_float(f[9]),
                "turnover": None,
            })
    return out


def ensure_realtime(symbols: list[str] = None) -> int:
    """抓取实时快照并落库.

    - 指定 symbols (<=2000): 走新浪直连, 快且不触发东财限流
    - 未指定: 抓全市场快照 (东财优先, 失败退化为新浪)
    """
    ts = datetime.now().strftime("%Y-%m-%d %H:%M:%S")

    if symbols:
        rows = _sina_realtime_batch(list(symbols))
        if rows:
            items = [dict(r, ts=ts) for r in rows]
            return data_store.save_realtime(items)
        # 新浪失败再退回全市场快照

    df, src = _spot_df()
    if df is None:
        return 0
    want = set(symbols) if symbols else None
    items = []
    for it in parse_spot(df, src):
        if want and it["symbol"] not in want:
            continue
        items.append({
            "symbol": it["symbol"], "ts": ts,
            "price": it["price"], "pct": it["pct"],
            "open": it["open"], "high": it["high"], "low": it["low"],
            "pre_close": it["pre_close"], "volume": it["volume"],
            "amount": it["amount"], "turnover": it["turnover"],
        })
    return data_store.save_realtime(items)


def ensure_realtime_fast(symbols: list[str]) -> int:
    """快频实时快照落库 (rt_feed 多源: 腾讯主源 + 新浪备源).

    与 :func:`ensure_realtime` 的差别:
    - 走 rt_feed 的熔断降级链, 单源故障自动切换;
    - 时间戳用**本地到达时间** (上游时间语义不一致: 腾讯为快照时间,
      新浪为最后成交时间且午休停更), 新鲜度判定以本地时间为准;
    - 全源失败时退回 :func:`ensure_realtime` (新浪直连 → 全市场快照), 保证不断流。

    返回落库条数。
    """
    if not symbols:
        return 0
    try:
        import rt_feed
    except Exception as e:
        logger.warning(f"rt_feed 模块加载失败, 回退旧链路: {e}")
        return ensure_realtime(symbols)

    ts = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    try:
        rows = rt_feed.fetch(list(symbols))
    except Exception as e:
        logger.warning(f"rt_feed 取数异常, 回退旧链路: {e}")
        rows = []
    if rows:
        items = [dict(r, ts=ts) for r in rows]
        return data_store.save_realtime(items)

    # 多源全失败: 退回旧链路 (新浪直连 / 全市场快照)
    return ensure_realtime(symbols)


# ==================== 全球主要市场指数 (首页展示) ====================
# 目标指数清单: (名称, 匹配关键字, 国旗图标, 地区分组)
_GLOBAL_TARGETS = [
    # A股
    ("上证指数", "上证指数", "🇨🇳", "中国"),
    ("深证成指", "深证成指", "🇨🇳", "中国"),
    ("创业板指", "创业板指", "🇨🇳", "中国"),
    ("沪深300", "沪深300", "🇨🇳", "中国"),
    # 美股
    ("道琼斯", "道琼斯", "🇺🇸", "美洲"),
    ("纳斯达克", "纳斯达克", "🇺🇸", "美洲"),
    ("标普500", "标普500", "🇺🇸", "美洲"),
    # 欧洲
    ("德国DAX", "DAX", "🇩🇪", "欧洲"),
    ("英国富时100", "富时", "🇬🇧", "欧洲"),
    ("法国CAC40", "CAC", "🇫🇷", "欧洲"),
    # 亚太
    ("日经225", "日经", "🇯🇵", "亚太"),
    ("韩国KOSPI", "韩国", "🇰🇷", "亚太"),
    ("澳洲标普200", "澳大利亚", "🇦🇺", "亚太"),
    # 港股
    ("恒生指数", "恒生", "🇭🇰", "港股"),
    ("恒生科技", "恒生科技", "🇭🇰", "港股"),
    # 商品
    ("COMEX黄金", "黄金", "🥇", "商品"),
    ("WTI原油", "原油", "🛢️", "商品"),
    # 汇率
    ("美元/人民币", "美元", "💱", "汇率"),
    # 加密货币
    ("比特币", "比特币", "₿", "加密"),
    ("以太坊", "以太坊", "Ξ", "加密"),
]
_GLOBAL_CACHE = {"ts": 0.0, "data": None}


def _ak_call(fn_names, **kwargs):
    """按候选名依次尝试调用 akshare 函数, 兼容不同版本接口重命名"""
    import akshare as ak
    for name in fn_names:
        fn = getattr(ak, name, None)
        if fn is None:
            continue
        try:
            return fn(**kwargs)
        except Exception:
            continue
    return None


def _try_zh_index_em() -> dict:
    """A股指数快照: 新浪源可靠, 东财源易被限流"""
    out = {}
    # 新浪源 (容器内基本稳定)
    df = _ak_call(["stock_zh_index_spot_sina", "index_zh_spot_sina"])
    if df is not None:
        try:
            for _, r in df.iterrows():
                name = str(r.get("名称", ""))
                price = _to_float(r.get("最新价"))
                pct = _to_float(r.get("涨跌幅"))
                if price and price > 0:
                    out[name] = {"price": price, "pct": pct}
        except Exception:
            pass
    return out


def _try_global_index_em() -> dict:
    """欧/日/韩/澳主要指数: 东财全球指数快照 (一次请求覆盖全部)"""
    out = {}
    df = _ak_call(["index_global_spot_em", "index_global_spot_sina"])
    if df is None or df.empty:
        return out
    # 目标名称 -> 匹配关键字 (按顺序取第一个命中)
    want = [("德国DAX", ("DAX",)), ("英国富时100", ("富时100", "FTSE")),
            ("法国CAC40", ("CAC",)), ("日经225", ("日经",)),
            ("韩国KOSPI", ("韩国",)), ("澳洲标普200", ("澳大利亚", "澳洲")),
            ("恒生指数", ("恒生指数",))]
    try:
        for _, r in df.iterrows():
            nm = str(r.get("名称", ""))
            price = _to_float(r.get("最新价"))
            pct = _to_float(r.get("涨跌幅"))
            if not price or price <= 0:
                continue
            for cn, kws in want:
                if cn in out:
                    continue
                if any(k in nm for k in kws):
                    out[cn] = {"price": price, "pct": pct}
    except Exception:
        pass
    return out


def _try_btc() -> dict:
    """加密货币现价 (比特币/以太坊)
    源顺序按大陆可达性排: Binance 只读镜像 -> 新浪 -> OKX -> Coinbase
    (okx.com / api.binance.com 在国内多数网络被 SSL 阻断, 实测不可用)
    """
    import json
    import urllib.request
    out = {}
    ua = {"User-Agent": "Mozilla/5.0",
          "Referer": "https://finance.sina.com.cn"}
    json_sources = (
        "https://data-api.binance.vision/api/v3/ticker/24hr?symbol={sym}",
        "https://www.okx.com/api/v5/market/ticker?instId={inst}",
    )
    sina_sym = {"比特币": "btc_btcbtcusd"}
    for cn_name, inst, sym in (("比特币", "BTC-USDT", "BTCUSDT"),
                               ("以太坊", "ETH-USDT", "ETHUSDT")):
        got = False
        for url_t in json_sources:
            try:
                url = url_t.format(inst=inst, sym=sym)
                req = urllib.request.Request(url, headers=ua)
                j = json.loads(urllib.request.urlopen(req, timeout=6)
                               .read().decode("utf-8"))
                if "lastPrice" in j:                 # Binance vision
                    price, pct = float(j["lastPrice"]), float(j["priceChangePercent"])
                elif j.get("data"):                  # OKX
                    d = j["data"][0]
                    price = float(d["last"])
                    pct = (price / float(d["open24h"]) - 1) * 100
                else:
                    continue
                if price > 0:
                    out[cn_name] = {"price": price, "pct": pct}
                    got = True
                    break
            except Exception:
                continue
        if got or cn_name not in sina_sym:
            continue
        # 新浪兜底 (仅比特币): 字段 3=昨收, 8=现价
        try:
            url = "https://hq.sinajs.cn/list=" + sina_sym[cn_name]
            req = urllib.request.Request(url, headers=ua)
            raw = urllib.request.urlopen(req, timeout=6).read().decode("gbk", "replace")
            body = raw.split('="', 1)[1].rstrip('";\n')
            f = body.split(",")
            last, prev = float(f[8]), float(f[3])
            if last > 0 and prev > 0:
                out[cn_name] = {"price": last, "pct": (last / prev - 1) * 100}
        except Exception:
            pass
    return out


def _try_us_index() -> dict:
    """美股指数: 新浪日频 (取最近交易日, 稳定不触发 push2 限流)"""
    out = {}
    mapping = {"道琼斯": ".DJI", "标普500": ".INX", "纳斯达克": ".IXIC"}
    for cn_name, sym in mapping.items():
        df = _ak_call(["index_us_stock_sina", "index_us_daily_sina"], symbol=sym)
        if df is None or df.empty:
            continue
        try:
            col = "close" if "close" in df.columns else "收盘"
            close = float(df[col].iloc[-1])
            prev = float(df[col].iloc[-2]) if len(df) >= 2 else close
            if close > 0 and prev > 0:
                out[cn_name] = {"price": close,
                                "pct": (close / prev - 1) * 100}
        except Exception:
            continue
    return out


def _try_gold_oil() -> dict:
    """全球大宗商品实时行情 (新浪外盘直连, 约 0.1 秒; 失败才退化为东财)"""
    import urllib.request
    out = {}
    # 新浪外盘期货: hf_GC=纽约黄金(COMEX), hf_CL=纽约原油(WTI)
    # 字段: [0]当前价 [6]行情时间 [7]昨收 [13]名称
    mapping = {"hf_GC": "COMEX黄金", "hf_CL": "WTI原油"}
    try:
        url = "https://hq.sinajs.cn/list=" + ",".join(mapping)
        req = urllib.request.Request(url, headers={
            "Referer": "https://finance.sina.com.cn",
            "User-Agent": "Mozilla/5.0"})
        raw = urllib.request.urlopen(req, timeout=8).read().decode("gbk", errors="replace")
        for line in raw.strip().split("\n"):
            if '="' not in line:
                continue
            code = line.split("str_")[-1].split("=")[0].strip()
            cn_name = mapping.get(code)
            if not cn_name:
                continue
            f = line.split('="', 1)[1].rstrip('";').split(",")
            if len(f) < 8:
                continue
            price = _to_float(f[0])
            pre_close = _to_float(f[7])
            if price and price > 0:
                out[cn_name] = {
                    "price": price,
                    "pct": (price / pre_close - 1) * 100 if pre_close else 0.0,
                }
    except Exception:
        pass

    if out:
        return out

    # 兜底: 东财全球期货 (较慢, 620+ 品种)
    import akshare as ak
    try:
        df = ak.futures_global_realtime_em()
        if df is not None and not df.empty:
            for _, r in df.iterrows():
                nm = str(r.get("名称", ""))
                p = _to_float(r.get("最新价"))
                pct = _to_float(r.get("涨跌幅"))
                if not p:
                    continue
                if "黄金" in nm and out.get("COMEX黄金") is None:
                    out["COMEX黄金"] = {"price": p, "pct": pct}
                elif ("原油" in nm or "WTI" in nm) and out.get("WTI原油") is None:
                    out["WTI原油"] = {"price": p, "pct": pct}
    except Exception:
        pass
    return out


def _try_fx() -> dict:
    """外汇即期报价 (新浪 fx_spot_quote)"""
    import akshare as ak
    out = {}
    try:
        df = ak.fx_spot_quote()
        if df is not None and not df.empty:
            for _, r in df.iterrows():
                pair = str(r.get("货币对", ""))
                bid = _to_float(r.get("买报价"))
                ask = _to_float(r.get("卖报价"))
                price = (bid + ask) / 2 if (bid and ask) else (bid or ask)
                if not price:
                    continue
                # 匹配常见货币对
                if pair.startswith("USDCNY") or pair.startswith("USD/CNY") or "美元人民币" in pair:
                    out["美元/人民币"] = {"price": price, "pct": 0}
                elif pair.startswith("EURUSD") or pair.startswith("EUR/USD"):
                    out["欧元/美元"] = {"price": price, "pct": 0}
                elif pair.startswith("USDJPY") or pair.startswith("USD/JPY"):
                    out["美元/日元"] = {"price": price, "pct": 0}
                elif pair.startswith("GBPUSD") or pair.startswith("GBP/USD"):
                    out["英镑/美元"] = {"price": price, "pct": 0}
    except Exception:
        pass
    # akshare 外汇源在 NAS 上不稳定; push2.eastmoney.com 在部分网络被风控,
    # 改用 push2his (实测可达, f43=价*1e4, f170=涨跌幅*100), 再退新浪 fx 现价
    if "美元/人民币" not in out:
        try:
            import json as _json
            import urllib.request
            url = ("https://push2his.eastmoney.com/api/qt/stock/get?"
                   "secid=133.USDCNH&fields=f43,f58,f60,f170")
            req = urllib.request.Request(url, headers={
                "User-Agent": "Mozilla/5.0",
                "Referer": "https://quote.eastmoney.com/"})
            j = _json.loads(urllib.request.urlopen(req, timeout=6)
                            .read().decode("utf-8"))
            d = j.get("data") or {}
            price = float(d.get("f43") or 0) / 10000
            if price > 0:
                out["美元/人民币"] = {"price": price,
                                     "pct": float(d.get("f170") or 0) / 100}
        except Exception:
            pass
    if "美元/人民币" not in out:
        try:
            import urllib.request
            url = "https://hq.sinajs.cn/list=fx_susdcny"
            req = urllib.request.Request(url, headers={
                "User-Agent": "Mozilla/5.0",
                "Referer": "https://finance.sina.com.cn"})
            raw = urllib.request.urlopen(req, timeout=6).read().decode("gbk", "replace")
            f = raw.split('="', 1)[1].rstrip('";\n').split(",")
            bid, ask = float(f[1]), float(f[2])
            price = (bid + ask) / 2 if bid and ask else (bid or ask)
            if price > 0:
                out["美元/人民币"] = {"price": price, "pct": 0}
        except Exception:
            pass
    return out


def _fetch_global_markets() -> list[dict]:
    """从各数据源并发拉取全球市场数据 (串行约 10s, 并发约 2s)"""
    from concurrent.futures import ThreadPoolExecutor
    pools = {}
    fns = (_try_zh_index_em, _try_global_index_em, _try_us_index,
           _try_gold_oil, _try_fx, _try_btc)
    with ThreadPoolExecutor(max_workers=len(fns)) as ex:
        for fut in [ex.submit(f) for f in fns]:
            try:
                pools.update(fut.result(timeout=30))
            except Exception:
                continue

    out = []
    for name, kw, flag, group in _GLOBAL_TARGETS:
        hit = None
        for k, v in pools.items():
            if kw in k:
                hit = v
                break
        if hit is not None:
            pct = hit.get("pct") or 0.0
            out.append({
                "name": name, "flag": flag, "group": group,
                "price": hit.get("price"),
                "pct": pct,
                "trend": "up" if pct > 0 else ("down" if pct < 0 else "flat"),
            })
    return out


def refresh_global_markets() -> list[dict]:
    """强制刷新全球市场数据并写入内存 + SQLite 缓存 (供 Worker 定时调用)"""
    import json
    # 先取上一版数据, 用于给无涨跌幅的品种 (如汇率) 计算 tick 变动
    prev_map = {}
    try:
        import data_store
        raw = data_store.get_setting("global_markets_cache")
        if raw:
            for it in json.loads(raw).get("data", []):
                if it.get("price"):
                    prev_map[it.get("name")] = float(it["price"])
    except Exception:
        pass
    for it in _GLOBAL_CACHE["data"] or []:
        if it.get("price"):
            prev_map.setdefault(it.get("name"), float(it["price"]))

    out = _fetch_global_markets()
    for it in out:
        if not it.get("pct") and it.get("price"):
            prev = prev_map.get(it.get("name"))
            if prev and prev > 0:
                it["pct"] = (float(it["price"]) / prev - 1) * 100
                it["trend"] = ("up" if it["pct"] > 0
                               else ("down" if it["pct"] < 0 else "flat"))

    now = time.time()
    _GLOBAL_CACHE["ts"] = now
    _GLOBAL_CACHE["data"] = out
    try:
        import data_store
        payload = json.dumps({"ts": now, "data": out}, ensure_ascii=False)
        data_store.set_setting("global_markets_cache", payload)
    except Exception:
        pass
    return out


_BENCH_CACHE = {"ts": 0.0, "df": None}


def get_benchmark_curve(symbol: str = "sh000300", max_age: float = 86400.0) -> pd.DataFrame:
    """基准指数日线 (date, close). SQLite 缓存 24 小时, 过期用新浪回补.

    akshare 接口名在两个大版本间不同, 这里按候选名依次尝试:
    1.20+ 用 index_zh_daily_sina, 1.16 用 stock_zh_index_daily.
    """
    import json
    now = time.time()
    if _BENCH_CACHE["df"] is not None and now - _BENCH_CACHE["ts"] < 300:
        return _BENCH_CACHE["df"]

    key = "benchmark_" + symbol
    cached = None
    try:
        raw = data_store.get_setting(key)
        if raw:
            obj = json.loads(raw)
            if now - float(obj.get("ts", 0)) < max_age and obj.get("rows"):
                cached = pd.DataFrame(obj["rows"], columns=["date", "close"])
                cached["date"] = pd.to_datetime(cached["date"])
    except Exception:
        cached = None

    if cached is not None and len(cached):
        _BENCH_CACHE.update(ts=now, df=cached)
        return cached

    df = pd.DataFrame(columns=["date", "close"])
    try:
        import akshare as ak
        for fn in ("index_zh_daily_sina", "stock_zh_index_daily"):
            f = getattr(ak, fn, None)
            if f is None:
                continue
            try:
                raw_df = f(symbol=symbol)
            except Exception:
                continue
            if raw_df is None or len(raw_df) == 0:
                continue
            cols = {str(c).lower(): c for c in raw_df.columns}
            if "date" not in cols or "close" not in cols:
                continue
            df = pd.DataFrame({
                "date": pd.to_datetime(raw_df[cols["date"]]),
                "close": pd.to_numeric(raw_df[cols["close"]], errors="coerce"),
            }).dropna()
            if len(df):
                break
    except Exception:
        pass

    if len(df) == 0:
        return cached if cached is not None else df

    try:
        payload = json.dumps({
            "ts": now,
            "rows": [[str(r.date)[:10], float(r.close)] for r in df.itertuples()],
        }, ensure_ascii=False)
        data_store.set_setting(key, payload)
    except Exception:
        pass
    _BENCH_CACHE.update(ts=now, df=df)
    return df


def get_global_markets(ttl: float = 600) -> list[dict]:
    """全球主要市场指数 (内存 + SQLite 双层缓存, 页面调用永远秒开).

    数据由 Worker 定时调用 refresh_global_markets() 刷新 (交易时段 30 秒一次).
    缓存过期也返回最后一版数据, 由页面展示"更新于 xx"提示, 避免整块空白.
    """
    import json
    now = time.time()

    # 1. 内存缓存 (同进程, 最快)
    if _GLOBAL_CACHE["data"] is not None and now - _GLOBAL_CACHE["ts"] < ttl:
        return _GLOBAL_CACHE["data"]

    # 2. SQLite 缓存 (跨进程, Worker 写入)
    try:
        import data_store
        raw = data_store.get_setting("global_markets_cache")
        if raw:
            payload = json.loads(raw)
            data = payload.get("data", [])
            if data:
                _GLOBAL_CACHE["ts"] = payload.get("ts", 0)
                _GLOBAL_CACHE["data"] = data
                return data
    except Exception:
        pass

    # 内存里的旧数据优先于空白
    if _GLOBAL_CACHE["data"]:
        return _GLOBAL_CACHE["data"]
    return []


def global_markets_updated_at() -> float:
    """全球市场缓存最后一次刷新时间戳 (epoch 秒), 0 表示从未刷新"""
    if _GLOBAL_CACHE["ts"]:
        return _GLOBAL_CACHE["ts"]
    try:
        import json
        import data_store
        raw = data_store.get_setting("global_markets_cache")
        if raw:
            return json.loads(raw).get("ts", 0)
    except Exception:
        pass
    return 0.0


# ==================== 策略触发: 按需补全 ====================

def _ensure_ann_events() -> dict:
    """事件数据（issue #12）缺失时触发补数。

    首次全量补数很慢（龙虎榜 5000+ 交易日），只手动/首次触发；四表任一为空
    （或表不存在）才调用 backfill_ann，日常增量由 update_worker 盘后步骤负责。
    复用 zt_day_progress 断点续传，重复调用只补缺口。
    """
    try:
        import zt_backfill
    except Exception as e:
        return {"error": f"zt_backfill 不可用: {e}"}
    conn = sqlite3.connect(zt_backfill.DB_PATH, timeout=60)
    empty = []
    try:
        for t in ("zt_toplist", "zt_forecast", "zt_express", "zt_suspend"):
            try:
                if conn.execute(f"SELECT COUNT(*) FROM {t}").fetchone()[0] == 0:
                    empty.append(t)
            except sqlite3.OperationalError:
                empty.append(t)          # 表不存在 → 视为空
    finally:
        conn.close()
    if not empty:
        return {"cached": True}
    counts = zt_backfill.backfill_ann()
    return {"backfilled": True, "empty_tables": empty, "counts": counts}


def ensure_for_strategy(strategy: str, symbols: list[str],
                        start: str, end: str, progress_cb=None) -> dict:
    """策略运行前调用: 只下载该策略声明需要、且库里缺失的数据"""
    req = requirements_for(strategy)
    res = {"strategy": strategy, "datasets": {}, "ok": True}
    if "daily_bar" in req["datasets"]:
        r = ensure_bars(symbols, start, end, progress_cb=progress_cb)
        res["datasets"]["daily_bar"] = r
    if "fundamental" in req["datasets"]:
        st = data_store.fundamental_stats()
        if st["symbols"] < len(symbols) * 0.5:
            res["datasets"]["fundamental"] = ensure_fundamentals(quarters=2)
        else:
            res["datasets"]["fundamental"] = {"cached": True, **st}
    if "ann" in req["datasets"]:
        res["datasets"]["ann"] = _ensure_ann_events()
    res["ok"] = all(isinstance(v, dict) for v in res["datasets"].values())
    return res


# ==================== 盘后自动补全 ====================

def after_close_sync(progress_cb=None, fundamentals: bool = False) -> dict:
    """盘后增量补全: 从全市场覆盖日的次日起, 补到「已收盘的最后一个交易日」

    两个坑 (都曾导致漏数据):
      1. 起点不能用 MAX(date) —— 指数/个别标的会把日期抬高, 于是中间缺口永远补不到
      2. 终点不能直接用「今天」 —— 盘中/重启时当天还没收盘, 拉不到K线,
         次日又因为起点已经超过缺口而永久跳过
    """
    symbols = data_store.list_symbols()
    if not symbols:
        return {"error": "库内无标的"}
    today = last_trading_day()
    # 只有到了收盘采集时点 (默认 15:35) 当天才算有完整K线; 盘中/重启时终点退到前一交易日。
    # 必须与 worker 的触发条件 (>=) 同口径: 用 > 时 15:35:00~15:59:59 触发会误判为未收盘,
    # 当天K线永远补不到, 日线固定滞后一个交易日。
    close_hm = int(os.environ.get("CLOSE_HOUR", "15")) * 100 + int(os.environ.get("CLOSE_MINUTE", "35"))
    now_hm = datetime.now().hour * 100 + datetime.now().minute
    end = today if now_hm >= close_hm else prev_trading_day(today)
    last = data_store.db_stats().get("coverage_last_date")
    if last and last >= end:
        return {"bars": {"downloaded": 0, "skipped": len(symbols)}, "trade_date": end,
                "note": "已是最新"}
    start = today
    if last:
        start = (datetime.strptime(last, "%Y-%m-%d") + timedelta(days=1)).strftime("%Y-%m-%d")
    r = ensure_bars(symbols, start, end, progress_cb=progress_cb)
    out = {"bars": r, "trade_date": end}
    if fundamentals:
        out["fundamental"] = ensure_fundamentals(quarters=1)
    out.update(gm_extras_sync())
    out["holes"] = gm_fill_holes_recent()
    return out


def gm_fill_holes_recent(window: int = 30) -> dict:
    """修补最近窗口内的库内「中间空洞」

    覆盖率索引只表达首尾区间, 库内实际存在「中间缺某几天」的洞 (新浪 ETF
    当天未出等), 会让均线/动量算错。掘金按精确区间取数可补这类洞。

    只修最近 window 个交易日 (D2 决策「历史不动」), 不回补全历史。
    """
    out = {"etf": 0, "stock": 0}
    try:
        import gm_source
        if not gm_source.available():
            return out
    except Exception:
        return out
    cal = trading_days()
    if not cal:
        return out
    days = cal[-window:]
    for kind in ("etf", "stock"):
        try:
            out[kind] = _gm_fill_holes(kind, days)
        except Exception as e:
            print(f"[data_manager] 掘金空洞修补({kind})失败: "
                  f"{type(e).__name__}: {e}", file=sys.stderr)
    return out


def gm_extras_sync() -> dict:
    """掘金附加数据同步: ETF 分红 + 份额折算校验 + 复权因子 (失败只记日志, 不影响行情同步)

    - 分红: 批量 GetDividendsSnapshot (全库约 0.3s), 只补不覆盖合并进 etf_dividend,
      同时落 gm_dividend_event (含权威 share_ratio) 与独立新鲜度 gm_dividend_sync
    - 份额折算校验: 启发式推断 vs 权威 share_ratio → 告警落 gm_split_alert (只告警不改逻辑)
    - 复权因子: 标的级快照, 一天一次足够; 用途是为 ETF 份额折算提供权威校验
    """
    out = {"gm_dividends": 0, "gm_split_alerts": 0, "gm_adj_factors": 0}
    try:
        etfs = [s for s, _ in data_store.get_etf_codes()]
        if etfs:
            out["gm_dividends"] = data_store.gm_update_dividends(etfs)
    except Exception as e:
        print(f"[data_manager] 掘金分红同步失败: {type(e).__name__}: {e}", file=sys.stderr)
    try:
        chk = data_store.gm_split_check()
        out["gm_split_alerts"] = (chk.get("missed", 0) + chk.get("extra", 0)
                                  + chk.get("mismatch", 0))
    except Exception as e:
        print(f"[data_manager] 份额折算校验失败: {type(e).__name__}: {e}", file=sys.stderr)
    try:
        out["gm_adj_factors"] = data_store.gm_update_adj_factors()
    except Exception as e:
        print(f"[data_manager] 掘金复权因子同步失败: {type(e).__name__}: {e}", file=sys.stderr)
    return out
