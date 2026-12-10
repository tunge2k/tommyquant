# -*- coding: utf-8 -*-
"""掘金量化 gRPC 数据源客户端

职责（只取数，不写库、不含策略逻辑）：
  - 直连掘金云端 history/fundamental 服务（不依赖 Windows 终端）
  - 鉴权头 `authorization: bearer <token>`（服务端严格要求小写 header + 小写前缀）
  - symbol 映射：项目 sh600519 <-> 掘金 SHSE.600519
  - 复权口径：个股 adjust=1（前复权），ETF adjust=0（不复权）
  - 时间戳：epoch + 8h → 北京时间日期
  - 统一错误语义 SourceError，供上层自动降级

凭据：GM_TOKEN 环境变量（.env 兜底加载），不进版本库。
"""
from __future__ import annotations

import os
import re
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime, timezone

import grpc

import gm_proto

from engine.constants import GM_DEFAULT_HOSTS

# ==================== 配置（全部外置, 便于换环境/降级） ====================

DEFAULT_HOSTS = GM_DEFAULT_HOSTS   # 模块级别名: tests 引用 gs.DEFAULT_HOSTS
_MAX_MSG = 64 * 1024 * 1024          # GetSymbols 响应 4.2MB, 超过默认 4MB 上限
_RETRY_STATUS = {
    grpc.StatusCode.DEADLINE_EXCEEDED,
    grpc.StatusCode.RESOURCE_EXHAUSTED,
}
# host 不可达: 该 host 已挂, 同 host 重试无意义 → 立即切下一个 host
_SWITCH_STATUS = {grpc.StatusCode.UNAVAILABLE}
_BACKOFF = (0.5, 1.0, 2.0)           # 指数退避
_MAX_ATTEMPT = 3

# 服务方法路径（无 *_pb2_grpc, 走通用 unary_unary 调用）
_M_HISTORY_BARS = "/history.api.HistoryService/GetHistoryBars"
_M_DIVIDENDS = "/fundamental.api.FundamentalService/GetDividends"
_M_DIVIDENDS_SNAPSHOT = "/fundamental.api.FundamentalService/GetDividendsSnapshot"
_M_INSTRUMENTS = "/fundamental.api.FundamentalService/GetInstruments"
_M_TRADING_DATES = "/fundamental.api.FundamentalService/GetTradingDates"

_EXCHANGES = ("SHSE", "SZSE", "BJSE")
_SEC_TYPE_STOCK = 1
_SEC_TYPE_ETF = 2

# 分红查询默认区间 (服务端不带区间时返回空)
_DIV_START = "1990-01-01"
_DIV_END = "2099-12-31"


class SourceError(RuntimeError):
    """掘金数据源异常（上层据此降级）"""


def _mask(text: str) -> str:
    """日志脱敏: 服务端鉴权失败会回显 token, 必须过滤"""
    if not text:
        return ""
    text = re.sub(r"(?i)(token[:= ]+)([0-9a-f]{8,})", r"\1***", text)
    text = re.sub(r"\b[0-9a-f]{40}\b", "***", text)
    return text


def _load_dotenv_token() -> str:
    """从项目根 .env 兜底加载 GM_TOKEN（容器内由 compose 注入, 本地走 .env）"""
    try:
        from dotenv import load_dotenv
        load_dotenv(os.path.join(os.path.dirname(os.path.abspath(__file__)), ".env"))
    except Exception:
        pass
    return os.environ.get("GM_TOKEN", "").strip()


def _token() -> str:
    tok = os.environ.get("GM_TOKEN", "").strip()
    if tok:
        return tok
    return _load_dotenv_token()


def _hosts() -> list[str]:
    raw = os.environ.get("GM_HOSTS", "").strip()
    if raw:
        return [h.strip() for h in raw.split(",") if h.strip()]
    return list(DEFAULT_HOSTS)


def _timeout() -> float:
    try:
        return float(os.environ.get("GM_TIMEOUT", "30"))
    except ValueError:
        return 30.0


def _concurrency() -> int:
    try:
        return max(1, int(os.environ.get("GM_CONCURRENCY", "16")))
    except ValueError:
        return 16


def _enabled() -> bool:
    return os.environ.get("GM_ENABLED", "1").strip() not in ("0", "false", "False", "")


# ==================== 通道管理 ====================

_channels: dict[str, grpc.Channel] = {}


def _channel(host: str) -> grpc.Channel:
    ch = _channels.get(host)
    if ch is None:
        ch = grpc.insecure_channel(
            host,
            options=[
                ("grpc.max_send_message_length", _MAX_MSG),
                ("grpc.max_receive_message_length", _MAX_MSG),
                ("grpc.enable_retries", 0),
            ],
        )
        _channels[host] = ch
    return ch


def _metadata() -> list[tuple[str, str]]:
    """鉴权 metadata: header 名与 bearer 前缀都必须小写, 否则服务端报鉴权失败"""
    tok = _token()
    if not tok:
        raise SourceError("未配置 GM_TOKEN, 掘金数据源不可用")
    return [("authorization", "bearer " + tok)]


def _status_text(exc: grpc.RpcError) -> str:
    code = exc.code() if hasattr(exc, "code") else None
    detail = exc.details() if hasattr(exc, "details") else str(exc)
    return "%s %s" % (code, _mask(detail or ""))


def _call(host: str, method: str, req, rsp_cls, timeout: float | None = None):
    """单次 RPC 调用（不重试）。失败抛 SourceError。"""
    t = timeout if timeout is not None else _timeout()
    try:
        stub = _channel(host).unary_unary(
            method,
            # 必须用包装函数: protobuf 3.20.3 的 SerializeToString 是绑定方法,
            # 直接传给 grpc 会被当作 unbound 再塞一个 message 参数 → 参数数量错误
            request_serializer=lambda m: m.SerializeToString(),
            response_deserializer=rsp_cls.FromString,
        )
        return stub(req, metadata=_metadata(), timeout=t)
    except grpc.RpcError as e:
        raise SourceError("[%s] %s 调用失败: %s" % (host, method, _status_text(e)))


def _call_with_retry(method: str, req, rsp_cls, timeout: float | None = None):
    """跨 host 重试: 主 host 失败切备。

    - UNAVAILABLE (host 不可达) → 立即切下一个 host, 同 host 不重试
    - DEADLINE_EXCEEDED / RESOURCE_EXHAUSTED (服务端瞬时) → 同 host 退避重试
    - 鉴权失败/参数非法 → 不重试也不切 host（重试无意义, 直接失败降级）
    """
    hosts = _hosts()
    last = None
    for host in hosts:
        for attempt in range(_MAX_ATTEMPT):
            try:
                return _call(host, method, req, rsp_cls, timeout)
            except SourceError as e:
                last = e
                msg = str(e)
                if any(c.name in msg for c in _SWITCH_STATUS):
                    break                       # host 挂了, 换下一个
                retryable = any(c.name in msg for c in _RETRY_STATUS)
                if not retryable or attempt == _MAX_ATTEMPT - 1:
                    break
                time.sleep(_BACKOFF[min(attempt, len(_BACKOFF) - 1)])
        # 该 host 彻底失败 → 换下一个 host
    raise SourceError("掘金全部地址均失败: %s" % _mask(str(last)))


# ==================== 协议适配 ====================

def to_gm_symbol(symbol: str) -> str:
    """项目符号 -> 掘金符号: sh600519 -> SHSE.600519"""
    s = str(symbol).strip().lower()
    if "." in s:
        return s.upper()
    if len(s) < 3:
        raise SourceError("非法标的代码: %s" % symbol)
    prefix, code = s[:2], s[2:]
    if prefix == "sh":
        return "SHSE." + code
    if prefix == "sz":
        return "SZSE." + code
    if prefix == "bj":
        return "BJSE." + code
    raise SourceError("无法识别的交易所前缀: %s" % symbol)


_GM_EX_TO_PREFIX = {"SHSE": "sh", "SZSE": "sz", "BJSE": "bj",
                    "SH": "sh", "SZ": "sz", "BJ": "bj"}


def to_project_symbol(gm_symbol: str) -> str:
    """掘金符号 -> 项目符号: SHSE.600519 -> sh600519"""
    s = str(gm_symbol).strip()
    if "." not in s:
        return s.lower()
    ex, code = s.split(".", 1)
    prefix = _GM_EX_TO_PREFIX.get(ex.upper())
    if prefix is None:
        raise SourceError("无法识别的掘金交易所前缀: %s" % gm_symbol)
    return "%s%s" % (prefix, code)


def _adjust_for(kind: str) -> int:
    """复权口径: 个股前复权(1); ETF 不复权(0), 对 ETF 用前复权会破坏历史口径"""
    return 1 if str(kind).lower() == "stock" else 0


def _epoch_to_date(epoch) -> str:
    """epoch 秒 -> YYYY-MM-DD（掘金 epoch 对应北京时间 00:00, 需 +8h）"""
    if epoch is None:
        return ""
    try:
        ts = float(epoch)
    except (TypeError, ValueError):
        return ""
    if ts <= 0:
        return ""
    return datetime.fromtimestamp(ts + 8 * 3600, tz=timezone.utc).strftime("%Y-%m-%d")


def _ts_to_date(ts) -> str:
    """google.protobuf.Timestamp -> YYYY-MM-DD"""
    if ts is None:
        return ""
    try:
        return _epoch_to_date(ts.seconds + ts.nanos / 1e9)
    except Exception:
        return ""


def _f(v) -> float | None:
    """float 归一: 0 值有效, None/NaN 转 None"""
    if v is None:
        return None
    try:
        f = float(v)
    except (TypeError, ValueError):
        return None
    if f != f:      # NaN
        return None
    return f


def _px(v) -> float | None:
    """价格归一: 掘金用 float32 存储 (1446.43994140625), 取 3 位小数消除噪声

    取整后与库内 (akshare/新浪: 股票 2 位、ETF 3 位小数) 逐位一致。
    """
    f = _f(v)
    return None if f is None else round(f, 3)


def _vol(v) -> float | None:
    """成交量归一: 已是「股/份」, 取整消除 float32 噪声"""
    f = _f(v)
    return None if f is None else float(round(f))


def _amt(v) -> float | None:
    """成交额归一: 已是「元」, 取 2 位小数"""
    f = _f(v)
    return None if f is None else round(f, 2)


# ==================== 对外接口 ====================

def available() -> bool:
    """凭据与开关是否就绪"""
    if not _enabled():
        return False
    return bool(_token())


def fetch_daily_bars(symbol: str, kind: str, start: str, end: str) -> list[dict]:
    """取单标的日线。

    返回 [{symbol, date, open, high, low, close, volume, amount}, ...]
    无数据返回空列表（调用方需视为失败）。
    """
    req = gm_proto.GetHistoryBarsReq()
    req.symbols = to_gm_symbol(symbol)
    req.frequency = "1d"
    req.start_time = start
    req.end_time = end
    req.adjust = _adjust_for(kind)
    rsp = _call_with_retry(_M_HISTORY_BARS, req, gm_proto.Bars)
    out = []
    for bar in rsp.data:
        date = _ts_to_date(bar.bob)
        if not date:
            continue
        out.append({
            "symbol": to_project_symbol(bar.symbol) if bar.symbol else symbol,
            "date": date,
            "open": _px(bar.open),
            "high": _px(bar.high),
            "low": _px(bar.low),
            "close": _px(bar.close),
            "volume": _vol(bar.volume),
            "amount": _amt(bar.amount),
        })
    out.sort(key=lambda x: x["date"])
    return out


def fetch_daily_bars_bulk(symbols: list[str], kind: str, start: str, end: str,
                          workers: int | None = None) -> list[dict]:
    """并发取多标的日线（单标的逐个请求, 服务端对批量 symbols 会丢标的）。

    单标的失败跳过, 不抛异常; 调用方按缺失判断是否降级。
    """
    syms = [s for s in symbols if s]
    if not syms:
        return []
    n = workers if workers else _concurrency()
    rows: list[dict] = []
    with ThreadPoolExecutor(max_workers=max(1, n)) as pool:
        futs = {pool.submit(fetch_daily_bars, s, kind, start, end): s for s in syms}
        for fut in as_completed(futs):
            try:
                rows.extend(fut.result())
            except SourceError:
                continue
    rows.sort(key=lambda x: (x["symbol"], x["date"]))
    return rows


def fetch_dividends(symbol: str, start: str = "", end: str = "") -> list[dict]:
    """取单标的分红（除息日口径）

    返回 [{date, cash_div}, ...], 按日期升序; 无分红返回 []
    注: 服务端在不带 start_date/end_date 时返回空, 必须给区间。
    """
    req = gm_proto.GetDividendsReq()
    req.symbol = to_gm_symbol(symbol)
    req.start_date = start or _DIV_START
    req.end_date = end or _DIV_END
    rsp = _call_with_retry(_M_DIVIDENDS, req, gm_proto.Dividends)
    out = []
    for d in rsp.data:
        date = _ts_to_date(d.created_at)
        if not date:
            continue
        out.append({"date": date, "cash_div": _f(d.cash_div)})
    out.sort(key=lambda x: x["date"])
    return out


def fetch_dividends_snapshot(symbols: list[str], start: str = "", end: str = "") -> list[dict]:
    """批量取分红 + 份额折算事件 (GetDividendsSnapshot)

    服务端一次可接受上千个 symbols, 实测 2231 只 ETF 单请求 0.33s (逐只 GetDividends
    需 60s+), 故分红同步走本接口。

    返回 [{symbol, date, cash_div, share_div_ratio}, ...], 按日期升序。
    - cash_div: 单次每股现金分红 (元/份)
    - share_div_ratio: 份额折算比例 (0 表示无折算); 价格跳变 ≈ 1/share_div_ratio
    注: 服务端在不带 date/end_date 时返回空, 必须给区间。
    """
    syms = [s for s in dict.fromkeys(symbols) if s]
    if not syms:
        return []
    req = gm_proto.GetDividendsSnapshotReq()
    req.symbols.extend([to_gm_symbol(s) for s in syms])
    req.date = start or _DIV_START
    req.end_date = end or _DIV_END
    rsp = _call_with_retry(_M_DIVIDENDS_SNAPSHOT, req, gm_proto.Dividends)
    out = []
    for d in rsp.data:
        date = _ts_to_date(d.created_at)
        if not date:
            continue
        sym = to_project_symbol(d.symbol) if d.symbol else ""
        if not sym:
            continue
        out.append({
            "symbol": sym,
            "date": date,
            "cash_div": _f(d.cash_div) or 0.0,
            "share_div_ratio": _f(d.share_div_ratio) or 0.0,
        })
    out.sort(key=lambda x: (x["symbol"], x["date"]))
    return out


def fetch_adj_factors(exchanges: list[str] | None = None) -> dict[str, float]:
    """取全市场复权因子 adj_factor（标的级快照）

    返回 {项目符号: adj_factor}
    """
    exs = exchanges or list(_EXCHANGES)
    req = gm_proto.GetInstrumentsReq()
    req.exchanges = ",".join(exs)
    rsp = _call_with_retry(_M_INSTRUMENTS, req, gm_proto.Instruments)
    out: dict[str, float] = {}
    for ins in rsp.data:
        sym = to_project_symbol(ins.symbol)
        v = _f(ins.adj_factor)
        # 复权因子 0 无意义 (部分标的如可转债/未上市品种返回 0), 过滤
        if sym and v:
            out[sym] = v
    return out


def fetch_instruments(exchanges: list[str] | None = None) -> list[dict]:
    """取全市场标的快照（含 sec_type / adj_factor）

    返回 [{symbol, sec_type, adj_factor}, ...]
    """
    exs = exchanges or list(_EXCHANGES)
    req = gm_proto.GetInstrumentsReq()
    req.exchanges = ",".join(exs)
    rsp = _call_with_retry(_M_INSTRUMENTS, req, gm_proto.Instruments)
    out = []
    for ins in rsp.data:
        sym = to_project_symbol(ins.symbol)
        if not sym:
            continue
        sec_type = None
        info = getattr(ins, "info", None)
        if info is not None:
            sec_type = getattr(info, "sec_type", None)
        out.append({
            "symbol": sym,
            "sec_type": sec_type,
            "adj_factor": _f(ins.adj_factor),
        })
    return out


def fetch_trading_dates(exchange: str = "SHSE", start: str = "", end: str = "") -> list[str]:
    """取交易日历, 返回 ['2026-12-01', ...]"""
    req = gm_proto.GetTradingDatesReq()
    req.exchange = exchange
    if start:
        req.start_date = start
    if end:
        req.end_date = end
    rsp = _call_with_retry(_M_TRADING_DATES, req, gm_proto.GetTradingDatesRsp)
    out = []
    for ts in rsp.dates:
        d = _ts_to_date(ts)
        if d:
            out.append(d)
    out.sort()
    return out
