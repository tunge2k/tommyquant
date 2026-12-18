"""数据下载器 (data_store 拆分: downloaders 模块) —— 从 data_store.py 迁出, 行为不变

四种下载器: akshare 个股 (download_one) / akshare ETF (download_etf_one) /
TickPlus 按日全市场 / 通达信官网盘后包 / 掘金 gRPC 区间补洞,
以及并发批量下载 (download_batch) 与全量加载 (load_all_bars)。
写库函数 (upsert_bars*) 与覆盖索引 (coverage_set_batch) 在函数内 lazy import data_store。
"""
import os
import sys
import time
import random
import sqlite3
import pandas as pd
from datetime import datetime
from concurrent.futures import ThreadPoolExecutor, as_completed

from db import get_conn, init_db, CSV_DIR


def _ds():
    """data_store 核心函数 (日线写库/覆盖索引) —— lazy import 避免循环依赖"""
    import data_store
    return data_store

def get_main_board_codes(limit: int = None) -> list[tuple[str, str]]:
    """股票列表。limit=None 时返回沪深全部A股 (主板+创业板+科创板), 排除ST"""
    import akshare as ak
    all_stocks = ak.stock_info_a_code_name()
    mb = all_stocks[
        all_stocks["code"].str.startswith(("60", "00", "30", "688")) &
        ~all_stocks["name"].str.contains("ST|退", na=False)
    ].reset_index(drop=True)
    if limit:
        random.seed(42)
        mb = mb.sample(min(limit, len(mb)))
    return list(zip(mb["code"], mb["name"]))

def _norm_day(d) -> str:
    """任意日期写法 -> YYYY-MM-DD; 非法输入抛 ValueError (防流入上游参数)

    None/空串原样返回 (调用方以 falsy 判空); 非空但非 8 位数字 → ValueError。
    """
    if d is None or (isinstance(d, str) and not d.strip()):
        return str(d)
    s = str(d).strip().replace("-", "").replace("/", "")[:8]
    if len(s) == 8 and s.isdigit():
        return f"{s[:4]}-{s[4:6]}-{s[6:]}"
    raise ValueError(f"非法日期 {d!r} (需 YYYYMMDD / YYYY-MM-DD / YYYY/MM/DD)")

def download_etf_one(symbol: str, start: str, end: str) -> tuple[str, int]:
    """下载单只 ETF 日线并入库, 返回 (symbol, rows)
    注意: fund_etf_hist_sina 只接受 symbol, 返回全部历史, 需本地按区间裁剪
    """
    import akshare as ak
    try:
        df = ak.fund_etf_hist_sina(symbol=symbol)
        if df is None or df.empty:
            return symbol, 0
        df = df.copy()
        df["date"] = pd.to_datetime(df["date"])
        # 新浪 ETF 日线只有 volume (股), 没有成交额: 用 收盘价 × 成交量 折算,
        # 否则 ETF 策略的「近20日日均成交额」流动性门槛会因 amount 全空而全部被剔除
        if "amount" not in df.columns:
            df["amount"] = df["close"] * df["volume"]
        s = pd.Timestamp(_norm_day(start))
        e = pd.Timestamp(_norm_day(end))
        df = df[(df["date"] >= s) & (df["date"] <= e)]
        if df.empty:
            return symbol, 0
        n = _ds().upsert_bars(symbol, df, asset_type="etf")
        return symbol, n
    except Exception:
        return symbol, 0

def _ak_stock_daily(symbol: str, start: str, end: str, adjust: str = "qfq"):
    """个股日线 (兼容 akshare 改名)

    akshare 1.20.46 起 stock_zh_a_daily 更名为 stock_zh_a_daily_sina,
    旧名直接抛 AttributeError; 曾被 except 吞掉, 表现为"下载 5029 只 / 0 行"。
    """
    import akshare as ak
    fn = getattr(ak, "stock_zh_a_daily_sina", None) or getattr(ak, "stock_zh_a_daily", None)
    return fn(symbol=symbol, start_date=start, end_date=end, adjust=adjust)

_DL_ERR = {"n": 0}


def _note_dl_error(symbol: str, exc: Exception) -> None:
    """下载异常不能静默: 只记前 3 条, 避免全市场失败时刷屏"""
    import logging
    _DL_ERR["n"] += 1
    if _DL_ERR["n"] <= 3:
        logging.getLogger(__name__).warning("日线下载失败 %s: %s", symbol, exc)


def download_one(code: str, start: str, end: str) -> tuple[str, int]:
    """下载单只股票日线并入库, 返回 (symbol, rows)"""
    import re as _re
    code = str(code or "").strip()
    if not _re.fullmatch(r"[0-9]{6}", code):
        return code or "", 0      # 非法代码: 跳过, 不进上游接口
    sina = f"sh{code}" if code.startswith("6") else f"sz{code}"
    s = _norm_day(start).replace("-", "")
    e = _norm_day(end).replace("-", "")
    try:
        df = _ak_stock_daily(sina, s, e)
        if df is None or df.empty:
            return sina, 0
        n = _ds().upsert_bars(sina, df)
        return sina, n
    except Exception as exc:
        _note_dl_error(sina, exc)
        return sina, 0

def _tickplus_token() -> str:
    """TickPlus token: 容器由 compose 注入, 本地从 .env 补加载"""
    tok = os.environ.get("TICKPLUS_TOKEN", "").strip()
    if not tok:
        try:
            from dotenv import load_dotenv
            load_dotenv(os.path.join(os.path.dirname(os.path.abspath(__file__)), ".env"))
            tok = os.environ.get("TICKPLUS_TOKEN", "").strip()
        except Exception:
            pass
    return tok


def _tp_err_reason(resp) -> str:
    """TickPlus 非列表响应的可读原因 (issue #23 P2.4: 不掩盖异常, 且脱敏 token)"""
    import re as _re
    if isinstance(resp, dict):
        txt = f"code={resp.get('code')} " \
              f"{resp.get('message') or resp.get('msg') or ''}".strip()
    else:
        txt = f"返回类型 {type(resp).__name__}"
    return _re.sub(r"token\s*[=：:]\s*[0-9A-Za-z_\-]+", "token=***", txt, flags=_re.I)[:200]


def tickplus_update_daily(trade_date: str, kind: str = "etf",
                          only: set | None = None) -> int:
    """TickPlus 按日全市场日线一次拉取 (盘后增量接口), 返回写入行数

    与库内口径一致: 前复权 (dividend=1, 与本地对账 0.0000%)、volume 手→股(×100)、
    amount 为真实成交额 (元)。无 token / 接口失败 / 无匹配标的返回 0,
    由调用方回退原有逐只路径。
    """
    tok = _tickplus_token()
    if not tok:
        return 0
    try:
        from tickplus.scripts.api import BasicApi
        rows = BasicApi.getUpdateDayKline(symbol=kind, dividend="1",
                                          tradeDate=trade_date, token=tok)
    except Exception as e:
        _note_dl_error(f"tickplus-{kind}", e)
        return 0
    if not rows:
        return 0
    # 接口被拒时 SDK 不抛异常, 而是原样返回 {'code': -1, 'message': ..., 'data': None};
    # 直接迭代会取到 dict 的键 (str) → 'str' object has no attribute 'get'
    if not isinstance(rows, list):
        _note_dl_error(f"tickplus-{kind}", RuntimeError(_tp_err_reason(rows)))
        return 0
    buckets: dict[str, list] = {}
    for r in rows:
        code = str(r.get("code") or "")
        if not (code.isdigit() and len(code) == 6):
            continue
        # 沪深代码前缀过滤: ETF 5(sh)/1(sz); 股票 6(sh)/0,3(sz); 其余(北交所/可转债)跳过
        if kind == "etf":
            if code[0] not in ("5", "1"):
                continue
        elif code[0] not in ("6", "0", "3"):
            continue
        sym = ("sh" if code[0] in ("5", "6") else "sz") + code
        if only is not None and sym not in only:
            continue
        try:
            close, o = float(r["c"]), float(r["o"])
            h, l = float(r["h"]), float(r["l"])
            vol = float(r["v"]) * 100.0          # 接口单位是手, 库内是股/份
            amt = float(r.get("a") or 0) or None
        except (KeyError, TypeError, ValueError):
            continue
        if close <= 0:
            continue
        buckets.setdefault(sym, []).append(
            {"date": trade_date, "open": o, "high": h, "low": l, "close": close,
             "volume": vol, "amount": amt})
    n = _ds().upsert_bars_batch(buckets, asset_type=kind)   # 单事务批量写, 秒级
    _ds().coverage_set_batch("daily_bar",
                       {sym: (trade_date, trade_date, len(recs))
                        for sym, recs in buckets.items()})
    return n

# ==================== 掘金量化数据源 (直连云端 gRPC) ====================

def _gm_source():
    """延迟导入 gm_source (避免无 grpcio 环境导入即失败)"""
    try:
        import gm_source
        return gm_source
    except Exception:
        return None


def gm_update_bars(symbols: list[str], kind: str, start: str, end: str) -> dict[str, int]:
    """掘金按**精确区间**补全日线, 返回 {symbol: 写入行数}

    掘金 GetHistoryBars 支持 start_time/end_time, 无需拉全历史再裁剪 —— 这是
    相对 akshare 逐只路径的核心优势。

    口径: 个股前复权 (adjust=1, 与库内 akshare qfq 一致); ETF 不复权
    (adjust=0, 与库内新浪原值一致)。不可用/失败返回空字典, 由调用方降级。
    """
    from db import mark_gm_source
    gm = _gm_source()
    if gm is None or not gm.available():
        mark_gm_source(False)
        return {}
    syms = [s for s in dict.fromkeys(symbols) if s]
    if not syms:
        return {}
    start, end = _norm_day(start), _norm_day(end)
    try:
        rows = gm.fetch_daily_bars_bulk(syms, kind, start, end)
    except Exception:
        mark_gm_source(False)
        return {}
    if not rows:
        mark_gm_source(False)
        return {}
    from db import mark_gm_source as _mark_ok
    _mark_ok(True)          # 拉取成功即视为源健康 (后续过滤为空只是无缺口)
    buckets: dict[str, list] = {}
    for r in rows:
        if not r.get("date") or not r.get("close"):
            continue
        buckets.setdefault(r["symbol"], []).append(r)
    if not buckets:
        return {}
    # 只写库内缺失的交易日: 已有历史行不动 (D2 决策「历史不动」)
    # → 既有回测结论逐日不变; gm 只负责补缺口与日常增量
    buckets = _filter_missing_bars(buckets)
    if not buckets:
        return {}
    _ds().upsert_bars_batch(buckets, asset_type=kind)
    _ds().coverage_set_batch("daily_bar",
                       {sym: (min(x["date"] for x in recs),
                              max(x["date"] for x in recs), len(recs))
                        for sym, recs in buckets.items()})
    return {sym: len(recs) for sym, recs in buckets.items()}


def _filter_missing_bars(buckets: dict) -> dict:
    """剔除库内已存在的 (symbol, date), 只保留缺口行

    existing 必须按 (标的, 日期) 组合隔离: 只按日期去重会让「批次里任一标的已有
    某天」把其它标的同一天的行一起丢掉, 批量补数会成批漏写。
    """
    syms = list(buckets.keys())
    if not syms:
        return {}
    conn = get_conn()
    try:
        existing = set()
        for sym, recs in buckets.items():
            dates = [r["date"] for r in recs]
            if not dates:
                continue
            dmarks = ",".join("?" * len(dates))
            rows = conn.execute(
                f"SELECT date FROM daily_bar WHERE symbol=? AND date IN ({dmarks})",
                [sym] + dates).fetchall()
            existing.update((sym, r[0]) for r in rows)
    finally:
        conn.close()
    out = {}
    for sym, recs in buckets.items():
        left = [r for r in recs if (sym, r["date"]) not in existing]
        if left:
            out[sym] = left
    return out


def gm_update_daily(date: str, kind: str = "etf",
                    only: set | None = None) -> int:
    """掘金补某一日的日线, 返回写入行数

    与 tickplus_update_daily 同签名语义 (kind/only 过滤)。盘后当日增量用。
    """
    date = _norm_day(date)
    symbols = _gm_target_symbols(kind, only)
    if not symbols:
        return 0
    return sum(gm_update_bars(symbols, kind, date, date).values())


def _gm_target_symbols(kind: str, only: set | None) -> list[str]:
    """掘金补数目标标的清单

    only 非空时只取交集; 否则取库内该 kind 的全部标的。
    """
    conn = get_conn()
    try:
        if only:
            syms = [s for s in only if s]
            if not syms:
                return []
            marks = ",".join("?" * len(syms))
            rows = conn.execute(
                f"SELECT DISTINCT symbol FROM daily_bar WHERE symbol IN ({marks})",
                syms).fetchall()
        else:
            rows = conn.execute(
                "SELECT DISTINCT symbol FROM daily_bar WHERE asset_type=?",
                (kind,)).fetchall()
    finally:
        conn.close()
    return sorted(r[0] for r in rows if r and r[0])

# ==================== 通达信官网盘后包 (TickPlus 备胎) ====================


def find_bar_holes(kind: str, trading_days: list[str]) -> dict[str, list[str]]:
    """检测库内日线的「中间空洞」→ {symbol: [缺失交易日, ...]}

    覆盖率索引 (data_coverage) 只记录首尾区间, 无法表达「中间缺某几天」。
    实际库内存在大量这种洞 (新浪 ETF 当天未出等), 会让均线/动量算错。

    只统计**已有历史的标的**: 上市前/退市后的空白不算空洞。
    """
    if not trading_days:
        return {}
    conn = get_conn()
    try:
        spans = {r[0]: (r[1], r[2]) for r in conn.execute(
            "SELECT symbol, MIN(date), MAX(date) FROM daily_bar "
            "WHERE asset_type=? GROUP BY symbol", (kind,)).fetchall()}
        if not spans:
            return {}
        d0, d1 = trading_days[0], trading_days[-1]
        have: dict[str, set] = {}
        for r in conn.execute(
                "SELECT symbol, date FROM daily_bar WHERE asset_type=? AND date>=? AND date<=?",
                (kind, d0, d1)):
            have.setdefault(r[0], set()).add(r[1])
    finally:
        conn.close()
    holes = {}
    for s, (first, last) in spans.items():
        d = have.get(s)
        if d is None:
            continue
        # 只认「中间洞」: 上市前 (早于首根) 与退市后 (晚于末根) 不算
        miss = [x for x in trading_days if x not in d and first < x < last]
        if miss:
            holes[s] = miss
    return holes


TDX_PACKAGE_URL = "https://www.tdx.com.cn/products/data/data/g4day/{ymd}.zip"
_TDX_UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
           "(KHTML, like Gecko) Chrome/124.0 Safari/537.36")
# 逐市场有价记录下限 (上游 11 个真实包 2021-08~2026-09 实测的最小值再取低)
_TDX_MIN_PRICED = {"sh": 10000, "sz": 3000}
# 除权校验容差: 包内昨收与库内前收差超过 0.5% 视为期间除权 (不复权≠前复权)
_TDX_ADJ_TOL = 0.005


def _tdx_fetch(date: str) -> bytes | None:
    """下载某交易日通达信盘后包 (zip 约 2.7MB); 404/网络失败返回 None

    404 = 非交易日 / 当日包未发布 (收盘后数小时) / 超出官网保留期。
    备胎路径静默降级, 由调用方回退逐只下载。
    """
    import requests
    ymd = _norm_day(date).replace("-", "")
    try:
        r = requests.get(TDX_PACKAGE_URL.format(ymd=ymd),
                         headers={"User-Agent": _TDX_UA}, timeout=(10, 60))
    except requests.RequestException:
        return None
    if r.status_code == 404 or not r.ok:
        return None
    if not r.content.startswith(b"PK"):
        return None
    return r.content


def _tdx_parse_package(content: bytes, ymd: str) -> list[dict]:
    """解析盘后包: 每市场一对 .cod (代码表 150 字节/条) + .md1 (行情块 512 字节/块)

    二进制布局参考 jing2uo/tdx2db (MIT), 上游已与腾讯收盘价对拍。
    volume 单位=股、amount 单位=元 (与库内一致), 价格为**不复权**。
    只解析沪深 (北交所不在标的池); 格式异常抛 RuntimeError, 不把残包当全市场。
    """
    import io, math, re, struct, zipfile, zlib
    try:
        archive = zipfile.ZipFile(io.BytesIO(content))
        names = set(archive.namelist())
        rows = []
        for market in ("sh", "sz"):
            cod_name, md1_name = f"{market}{ymd[2:]}.cod", f"{market}{ymd[2:]}.md1"
            if cod_name not in names or md1_name not in names:
                raise RuntimeError(f"盘后包缺少 {cod_name}/{md1_name}, 格式可能已变")
            cod, md1 = archive.read(cod_name), archive.read(md1_name)
            if len(cod) % 150 or len(md1) % 512:
                raise RuntimeError(f"{market} 代码表/行情块长度不是整块, 文件可能被截断")
            if len(cod) // 150 != len(md1) // 512:
                raise RuntimeError(f"{market} 代码表 {len(cod)//150} 条与行情块 "
                                   f"{len(md1)//512} 块对不上")
            before, codes, seqs = len(rows), set(), set()
            for offset in range(0, len(cod), 150):
                record = cod[offset:offset + 150]
                code = record[0:6].rstrip(b"\x00 ").decode("ascii", "replace")
                seq = struct.unpack("<H", record[32:34])[0]
                if not re.fullmatch(r"[0-9]{6}", code):
                    raise RuntimeError(f"{market} 代码表出现非 6 位代码 {code!r}")
                if code in codes or seq in seqs:
                    raise RuntimeError(f"{market} 代码表有重复代码/序号 {code!r}")
                codes.add(code)
                seqs.add(seq)
                block = md1[seq * 512:(seq + 1) * 512]
                if len(block) != 512:
                    raise RuntimeError(f"{market}{code} 行情块越界 (seq={seq})")
                prev_close = struct.unpack("<d", block[4:12])[0]
                open_, high, low, close = struct.unpack("<4d", block[12:44])
                amount = struct.unpack("<d", block[72:80])[0]
                if not all(math.isfinite(v) for v in
                           (prev_close, open_, high, low, close, amount)):
                    raise RuntimeError(f"{market}{code} 行情块有非有限数值, 文件可能损坏")
                if close <= 0:
                    continue    # 通达信自编板块指数 (880/881) 整块为 0, 非证券
                volume = struct.unpack("<Q", block[56:64])[0]
                name = record[40:72].split(b"\x00")[0].decode("gbk").strip()
                if not name:
                    raise RuntimeError(f"{market}{code} 有价格却没有名称, 文件可能损坏")
                rows.append({"date": f"{ymd[:4]}-{ymd[4:6]}-{ymd[6:]}",
                             "market": market, "code": code,
                             "prev_close": round(prev_close, 4),
                             "open": round(open_, 4), "high": round(high, 4),
                             "low": round(low, 4), "close": round(close, 4),
                             "volume": volume, "amount": round(amount, 2)})
            if len(rows) - before < _TDX_MIN_PRICED[market]:
                raise RuntimeError(f"{market} 市场只有 {len(rows)-before} 条有价记录"
                                   f" (下限 {_TDX_MIN_PRICED[market]}), 文件可能残缺")
        return rows
    except (zipfile.BadZipFile, zlib.error, EOFError) as exc:
        raise RuntimeError(f"盘后包无法解压: {type(exc).__name__}: {exc}") from exc


def _tdx_prev_closes(symbols: set, before_date: str) -> dict[str, float]:
    """批量取每个标的库内 (<before_date) 最近一根 close (除权校验用)"""
    if not symbols:
        return {}
    out: dict[str, float] = {}
    conn = get_conn()
    try:
        syms = list(symbols)
        for i in range(0, len(syms), 500):
            chunk = syms[i:i + 500]
            marks = ",".join("?" * len(chunk))
            pairs = conn.execute(
                f"SELECT symbol, MAX(date) FROM daily_bar "
                f"WHERE date < ? AND symbol IN ({marks}) GROUP BY symbol",
                [before_date] + chunk).fetchall()
            for sym, d in pairs:
                row = conn.execute(
                    "SELECT close FROM daily_bar WHERE symbol=? AND date=?",
                    (sym, d)).fetchone()
                if row and row[0]:
                    out[sym] = float(row[0])
    finally:
        conn.close()
    return out


def tdx_update_daily(trade_date: str, kind: str = "etf",
                     only: set | None = None) -> int:
    """通达信官网盘后包补当日 (TickPlus 备胎), 返回写入行数

    与 tickplus_update_daily 同签名语义 (kind/only 过滤、批量写库一致)。
    包内价格为不复权: 写入前用包内昨收与库内前收比对, 差 >0.5% 视为期间
    除权 → 该标的跳过、交逐只前复权路径, 避免口径污染; 库内无前收的新标的
    无从校验, 直接写 (此后进入同一校验链)。包未发布/网络失败/解析失败返回 0。
    """
    trade_date = _norm_day(trade_date)
    ymd = trade_date.replace("-", "")
    content = _tdx_fetch(trade_date)
    if not content:
        return 0
    try:
        rows = _tdx_parse_package(content, ymd)
    except Exception as e:
        _note_dl_error(f"tdx-{trade_date}", e)
        return 0
    # 市场与首字符联合判定 (防 sh000xxx 指数被误映射成 sz000xxx 股票),
    # 池口径与 ensure_bars 一致: ETF=sh51/56/58+sz15, 股票=sh6+sz0/3
    buckets: dict[str, list] = {}
    for r in rows:
        market, code = r["market"], r["code"]
        if kind == "etf":
            if not ((market == "sh" and code[:2] in ("51", "56", "58"))
                    or (market == "sz" and code[:2] == "15")):
                continue
        else:
            if not ((market == "sh" and code[0] == "6")
                    or (market == "sz" and code[0] in ("0", "3"))):
                continue
        sym = market + code
        if only is not None and sym not in only:
            continue
        try:
            close, o = float(r["close"]), float(r["open"])
            h, l = float(r["high"]), float(r["low"])
            vol, amt = float(r["volume"]), float(r["amount"]) or None
        except (KeyError, TypeError, ValueError):
            continue
        if close <= 0:
            continue
        buckets.setdefault(sym, []).append(
            {"date": trade_date, "open": o, "high": h, "low": l, "close": close,
             "volume": vol, "amount": amt, "prev_close": r["prev_close"]})
    if not buckets:
        return 0
    prev = _tdx_prev_closes(set(buckets), trade_date)
    good: dict[str, list] = {}
    for sym, recs in buckets.items():
        pc, ref = recs[0].get("prev_close"), prev.get(sym)
        if ref and pc and abs(pc / ref - 1.0) > _TDX_ADJ_TOL:
            continue                    # 期间除权: 不复权与库内前复权不可比
        recs[0].pop("prev_close", None)
        good[sym] = recs
    if not good:
        return 0
    n = _ds().upsert_bars_batch(good, asset_type=kind)
    _ds().coverage_set_batch("daily_bar",
                       {sym: (trade_date, trade_date, len(recs))
                        for sym, recs in good.items()})
    return n

def download_batch(codes: list[str], start: str, end: str,
                   workers: int = 8, progress_cb=None, fetch_fn=None) -> dict:
    """并发下载多只, progress_cb(done, total, symbol)。fetch_fn 默认股票接口, ETF 传 download_etf_one"""
    total = len(codes)
    done, ok_rows = 0, 0
    if fetch_fn is None:
        fetch_fn = lambda c: download_one(c[2:] if c.startswith(("sh", "sz")) else c, start, end)
    def _run(c):
        try:
            return fetch_fn(c)
        except Exception:
            return c, 0
    with ThreadPoolExecutor(max_workers=workers) as ex:
        futs = {ex.submit(_run, c): c for c in codes}
        for fut in as_completed(futs):
            symbol, n = fut.result()
            done += 1
            ok_rows += n
            if progress_cb:
                progress_cb(done, total, symbol, n)
    return {"done": done, "ok_rows": ok_rows}

# ==================== CSV 导入 (本地缓存迁移) ====================

def import_csv_cache() -> int:
    """把本地 cache/*.csv 导入 SQLite, 返回导入股票数"""
    if not os.path.isdir(CSV_DIR):
        return 0
    count = 0
    for fname in os.listdir(CSV_DIR):
        if not fname.endswith(".csv"):
            continue
        symbol = fname.replace(".csv", "")
        try:
            df = pd.read_csv(os.path.join(CSV_DIR, fname))
            df["date"] = pd.to_datetime(df["date"])
            _ds().upsert_bars(symbol, df)
            count += 1
        except Exception:
            pass
    return count


def update_all_bars(start: str, end: str, workers: int = 8, progress_cb=None) -> dict:
    """增量更新库内所有股票的K线 (从 last_date+1 到 end)"""
    symbols = _ds().list_symbols()
    if not symbols:
        return {"done": 0, "rows": 0}

    def _update_one(symbol):
        # 找该股票最后日期和资产类型, 从次日开始下载
        conn = get_conn()
        row = conn.execute(
            "SELECT MAX(date), MAX(asset_type) FROM daily_bar WHERE symbol=?", (symbol,)).fetchone()
        conn.close()
        last = row[0] if row and row[0] else start
        atype = row[1] if row and row[1] else "stock"
        import datetime as _dt
        s = (pd.Timestamp(last) + pd.Timedelta(days=1)).strftime("%Y%m%d")
        if pd.Timestamp(s) > pd.Timestamp(end):
            return symbol, 0
        try:
            if atype == "etf":
                # fund_etf_hist_sina 不支持 start_date/end_date, 统一走 download_etf_one
                # (内部拉全历史后本地裁剪, 金额由 收盘×成交量 补算)
                _, n = download_etf_one(symbol, s, end)
                return symbol, n
            df = _ak_stock_daily(symbol, s, end)
            if df is None or df.empty:
                return symbol, 0
            n = _ds().upsert_bars(symbol, df, asset_type=atype)
            return symbol, n
        except Exception as exc:
            _note_dl_error(symbol, exc)
            return symbol, 0

    done, total_rows = 0, 0
    with ThreadPoolExecutor(max_workers=workers) as ex:
        futs = {ex.submit(_update_one, sym): sym for sym in symbols}
        for fut in as_completed(futs):
            sym, n = fut.result()
            done += 1
            total_rows += n
            if progress_cb:
                progress_cb(done, len(symbols), sym, n)
    return {"done": done, "rows": total_rows}


def load_all_bars() -> dict[str, pd.DataFrame]:
    """统一入口: SQLite 优先, 空则回退 CSV (并顺手导入)

    一次全表查询 + groupby 拆分, 避免对 5000 只标的发 5000 条 SQL。
    """
    init_db()
    conn = get_conn()
    df = pd.read_sql(
        "SELECT symbol,date,open,high,low,close,volume,amount,outstanding_share,turnover,asset_type "
        "FROM daily_bar ORDER BY symbol,date", conn)
    conn.close()

    if df.empty and os.path.isdir(CSV_DIR):
        import_csv_cache()
        conn = get_conn()
        df = pd.read_sql(
            "SELECT symbol,date,open,high,low,close,volume,amount,outstanding_share,turnover,asset_type "
            "FROM daily_bar ORDER BY symbol,date", conn)
        conn.close()

    if df.empty:
        return {}

    df["date"] = pd.to_datetime(df["date"])
    # 老数据兼容: 早期 ETF 由新浪源写入, amount 为空 (新浪只有 volume)。
    # 用 收盘×成交量 回填, 否则 ETF 流动性门槛会把全部老 ETF 剔除。
    etf_mask = df["asset_type"].fillna("") == "etf"
    miss = etf_mask & df["amount"].isna()
    if miss.any():
        df.loc[miss, "amount"] = df.loc[miss, "close"] * df.loc[miss, "volume"]
    df = df.drop(columns=["asset_type"])
    out = {}
    for sym, g in df.groupby("symbol", sort=False):
        out[sym] = g.drop(columns=["symbol"]).reset_index(drop=True)
    return out
