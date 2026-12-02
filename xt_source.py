# -*- coding: utf-8 -*-
"""迅投 xtquant 数据接入层 (xt 账号体系, 与券商 QMT 权限独立)

职责边界
--------
只做「鉴权 + 连接 + 取数 + 字段归一化 + 落库」, 不参与策略逻辑。
落库统一走 `data_store`, 与 akshare / 同花顺 / TickPlus 等数据源共用
`daily_bar` / `realtime_quote` 表。

两种鉴权/连接形态 (按优先级自动降级)
------------------------------------
1. **独立行情服务模式 (xt 账号)** —— 本项目主用路径:
   `xtdatacenter.set_token(token)` → `xtdc.init()` → `xtdc.listen(58610)`,
   再由本进程 `xtdata.connect(58610)` 接入。Token 来自 xuntou.net 投研账号
   (手机号注册即得), **不需要券商开通任何权限**, 与 QMT 极简模式互不依赖。
2. **券商 MiniQMT / 投研端客户端模式** —— 客户端已在运行时, 直接
   `xtdata.connect()` 扫本地端口 (58610) 接入。

平台约束 (重要)
----------------
xtquant 的原生扩展只有 **win_amd64** (轮子内 22 个 .pyd, 无 Linux .so),
因此本模块**只能在 Windows 上运行**, NAS 容器 (Linux) 内 import 即失败。
容器侧通过 `is_available()` 判定为不可用并静默跳过, 不影响其他数据源。
跨机落地方式见 `tools/xt_sync.py` (Windows 侧采集 → 推送 NAS 容器库)。

行情权限矩阵 (官方 VIP 对比表, 2026-12 核对)
---------------------------------------------
| 能力            | 券商版权限 | 基础版权限(免费) | 投研版权限(VIP) |
|-----------------|-----------|------------------|------------------|
| 行情数量        | 100       | 100              | 300              |
| 盘口档位        | 最高 1 档 | 仅最新价         | 最高 5 档        |
| 品种            | 仅股票    | 仅股票           | 股票 + 期货      |
| 下载历史范围    | 5m/1m 1年 | 5m/1m 1年        | 5m/1m 3年        |
|                  | tick 1月  | tick 1月         | tick 1年         |
| 下载流速        | 限制      | 限制             | 无限制           |

=> 免费基础版权限即可补 **日线(1d)** 全历史 (本项目的核心需求: 补
2013-2020 ETF 日线缺口); 分钟线/tick 历史受权限限制, 不足部分自动降级跳过。

安全约定
--------
Token 只从环境变量 `XTQUANT_TOKEN` 或项目根目录 `.env` 读取, 不写入代码;
异常与日志一律用 `mask_token()` 脱敏, 不打印完整 token。
"""
from __future__ import annotations

import os
import threading
import time

import pandas as pd

import data_store

TOKEN_ENV = "XTQUANT_TOKEN"
DEFAULT_PORT = 58610
CONNECT_TIMEOUT = 30          # xtdc.init() 加载合约数据约需十几秒
BATCH_SIZE = 200              # 单次 download_history_data 的代码数上限


# ==================== 异常体系 ====================

class XtError(RuntimeError):
    """xtquant 接入层基类"""


class XtAuthError(XtError):
    """Token 缺失/无效, 或账号无行情权限"""


class XtConnectError(XtError):
    """无法连接 xtquant 服务 (datacenter 未起 / 客户端未开)"""


class XtPermissionError(XtError):
    """账号权限不足 (历史范围 / 品种 / 数量受限)"""


class XtNoDataError(XtError):
    """请求区间内无数据"""


# ==================== Token 与环境 ====================

_ENV_LOADED = False


def _load_env_file(path: str | None = None) -> None:
    """极简 .env 加载器: 只补充缺失的环境变量, 不覆盖已有值。

    项目未引入 python-dotenv, 这里手写解析避免新增依赖。
    """
    global _ENV_LOADED
    if _ENV_LOADED:
        return
    _ENV_LOADED = True
    path = path or os.path.join(os.path.dirname(os.path.abspath(__file__)), ".env")
    if not os.path.exists(path):
        return
    try:
        with open(path, encoding="utf-8") as f:
            for line in f:
                line = line.strip()
                if not line or line.startswith("#") or "=" not in line:
                    continue
                key, val = line.split("=", 1)
                key, val = key.strip(), val.strip().strip('"').strip("'")
                if key and not os.environ.get(key):
                    os.environ[key] = val
    except OSError:
        pass


def get_token() -> str:
    """读取 xt 账号 Token: 环境变量优先, 其次项目 .env。缺失时抛 XtAuthError。"""
    _load_env_file()
    token = (os.environ.get(TOKEN_ENV) or "").strip()
    if not token:
        raise XtAuthError(
            f"未配置 {TOKEN_ENV}, 请在 .env 或环境变量中设置。"
            f"Token 需在迅投投研平台 (xuntou.net) 用户中心生成。")
    return token


def mask_token(token: str | None = None) -> str:
    """Token 脱敏, 用于健康检查/日志。任何情况下都不返回完整 token。"""
    try:
        token = token or get_token()
    except XtError:
        return "(未配置)"
    if len(token) <= 12:
        return "***"
    return f"{token[:6]}***{token[-4:]}"


# ==================== 可用性判定 ====================

def is_available() -> bool:
    """本机是否具备运行 xtquant 的条件 (Windows + 包可导入)。

    NAS 容器 (Linux) 内 xtquant 无 .so, 此处返回 False, 调用方据此跳过。
    """
    try:
        import xtquant  # noqa: F401
    except Exception:       # noqa: BLE001 - 平台不支持属预期情况
        return False
    return True


# ==================== 连接管理 ====================

_lock = threading.Lock()
_dc_ready = False           # 独立行情服务(datacenter)是否已在本进程初始化
_port: int | None = None     # datacenter 实际监听端口


def _start_datacenter(port: int = DEFAULT_PORT) -> int:
    """以 xt 账号启动独立行情服务, 返回监听端口。

    流程 (官方文档): set_token → init() → listen()。init() 会向迅投行情服务器
    拉取合约与权限, 约需十几秒; 无效 token 会抛 ConnectionError。
    """
    global _dc_ready, _port
    if _dc_ready and _port:
        return _port
    with _lock:
        if _dc_ready and _port:
            return _port
        token = get_token()
        try:
            from xtquant import xtdatacenter as xtdc
        except Exception as ex:       # noqa: BLE001
            raise XtConnectError(f"xtquant 不可导入 (仅 Windows 可用): {ex}") from ex
        try:
            xtdc.set_token(token)
            xtdc.init()
            addr = xtdc.listen("0.0.0.0", port)
        except Exception as ex:       # noqa: BLE001
            msg = str(ex)
            if "xt user mode" in msg or "token" in msg.lower():
                raise XtAuthError(f"xt 账号鉴权失败 (检查 Token 与行情权限): {msg}") from ex
            if "market" in msg.lower() or "权限" in msg:
                raise XtPermissionError(f"账号无行情权限: {msg}") from ex
            raise XtConnectError(f"启动 xt 独立行情服务失败: {msg}") from ex
        _port = int(addr[1]) if isinstance(addr, (tuple, list)) else int(port)
        _dc_ready = True
        return _port


def connect(port: int | None = None) -> int:
    """确保可访问 xtquant 服务, 返回连接端口。

    优先连本进程已启动的独立行情服务; 连不上时退回扫描本机已有服务
    (券商 MiniQMT / 投研端客户端已在运行的情况)。
    """
    from xtquant import xtdata

    if port is None:
        try:
            port = _start_datacenter()
        except XtAuthError:
            raise
        except XtConnectError:
            port = DEFAULT_PORT      # 退回客户端模式, 由下面的连接结果判定
    try:
        xtdata.connect(port=port)
        return port
    except Exception as ex:       # noqa: BLE001
        msg = str(ex)
        if "无法连接xtquant服务" in msg:
            raise XtConnectError(
                "无法连接 xtquant 服务: 既未启动 xt 独立行情服务 (缺 Token?), "
                "也没有券商客户端以极简/投研模式运行。") from ex
        raise XtConnectError(f"连接 xtquant 服务失败: {msg}") from ex


def shutdown() -> None:
    """关闭本进程启动的独立行情服务 (供进程退出时清理)。"""
    global _dc_ready, _port
    if not _dc_ready:
        return
    try:
        from xtquant import xtdatacenter as xtdc
        xtdc.shutdown()
    except Exception:       # noqa: BLE001 - 清理失败不影响主流程
        pass
    _dc_ready = False
    _port = None


# ==================== 代码转换 ====================

def to_xtcode(symbol: str) -> str:
    """项目 symbol (sh510300/sz159915) → xtquant 代码 (510300.SH/159915.SZ)。

    已带后缀的原样返回; 无法判定交易所时按代码前缀推断。
    """
    s = str(symbol or "").strip()
    if not s:
        return ""
    if "." in s and len(s.split(".")[-1]) == 2:
        return s.upper()
    low = s.lower()
    if low.startswith(("sh", "sz", "bj")):
        code, prefix = s[2:], low[:2]
    else:
        code, prefix = s, ""
    if not prefix:
        if code.startswith(("5", "6", "9", "11", "13", "20")):
            prefix = "sh"
        elif code.startswith(("0", "1", "2", "3")):
            prefix = "sz"
        elif code.startswith(("4", "8")):
            prefix = "bj"
    exch = {"sh": "SH", "sz": "SZ", "bj": "BJ"}.get(prefix, "SH")
    return f"{code}.{exch}"


def from_xtcode(xtcode: str) -> str:
    """xtquant 代码 → 项目 symbol (小写 sh/sz 前缀)。"""
    s = str(xtcode or "").strip()
    if not s:
        return ""
    if "." not in s:
        return s.lower()
    code, _, exch = s.partition(".")
    prefix = {"SH": "sh", "SZ": "sz", "BJ": "bj"}.get(exch.upper())
    return f"{prefix}{code}" if prefix else code.lower()


def _guess_asset_type(symbol: str) -> str:
    """按代码前缀判定 etf / stock。"""
    s = str(symbol or "").lower()
    code = s[2:] if s.startswith(("sh", "sz", "bj")) else s
    if code.startswith(("51", "52", "56", "58", "15", "16")):
        return "etf"
    if code.startswith(("50", "159")):
        return "etf"
    return "stock"


# ==================== 取数 ====================

def _norm_day(d) -> str:
    """统一为 YYYY-MM-DD。"""
    if d is None:
        return ""
    if isinstance(d, str):
        return d[:10]
    ts = pd.Timestamp(d)
    return ts.strftime("%Y-%m-%d")


def _to_xt_time(day: str) -> str:
    """YYYY-MM-DD → YYYYMMDD (xtquant 入参格式)。"""
    return str(day).replace("-", "")[:8]


def download_daily(symbols: list[str], start: str, end: str,
                   adjust: str = "forward") -> dict:
    """下载日线到本地缓存 (xtquant 侧落盘, 本函数不返回数据)。

    adjust: forward=前复权 / none=不复权 / backward=后复权。
    """
    from xtquant import xtdata
    codes = [to_xtcode(s) for s in symbols if s]
    if not codes:
        return {"downloaded": 0}
    st, et = _to_xt_time(start), _to_xt_time(end)
    n = 0
    for i in range(0, len(codes), BATCH_SIZE):
        chunk = codes[i:i + BATCH_SIZE]
        try:
            # download_history_data2 无 dividend_type 参数, 复权在取数阶段指定
            xtdata.download_history_data2(chunk, period="1d", start_time=st,
                                          end_time=et)
            n += len(chunk)
        except Exception as ex:       # noqa: BLE001 - 单批失败不中断整轮
            msg = str(ex)
            if "权限" in msg or "VIP" in msg:
                raise XtPermissionError(f"下载历史日线受限: {msg}") from ex
            raise XtError(f"下载历史日线失败: {msg}") from ex
        time.sleep(0.2)
    return {"downloaded": n}


def fetch_daily_bars(symbols: list[str], start: str, end: str,
                     adjust: str = "forward") -> dict:
    """取日线, 返回 {项目symbol: DataFrame[date/open/high/low/close/volume/amount]}。

    未下载过的区间会返回空 DataFrame (xtquant 语义: 先 download 再 get)。
    """
    from xtquant import xtdata
    dt = {"forward": "front", "backward": "back", "none": "none"}.get(adjust, "front")
    codes = [to_xtcode(s) for s in symbols if s]
    if not codes:
        return {}
    raw = xtdata.get_market_data_ex(
        [], codes, period="1d",
        start_time=_to_xt_time(start), end_time=_to_xt_time(end),
        dividend_type=dt, fill_data=True)
    out = {}
    for code, df in (raw or {}).items():
        if df is None or df.empty:
            continue
        frame = df.reset_index()
        frame = frame.rename(columns={frame.columns[0]: "date"})
        cols = ["date", "open", "high", "low", "close", "volume", "amount"]
        for c in cols:
            if c not in frame.columns:
                frame[c] = pd.NA
        frame = frame[cols].copy()
        frame["date"] = frame["date"].map(_norm_day)
        frame = frame[frame["date"].str.len() == 10].reset_index(drop=True)
        if frame.empty:
            continue
        out[from_xtcode(code)] = frame
    return out


def fetch_snapshot(symbols: list[str]) -> list[dict]:
    """取全推快照, 返回统一口径的行情记录列表 (字段对齐 data_store.save_realtime)。

    基础版权限仅最新价, 盘口档位受限 (券商版 1 档 / 投研版 5 档),
    取不到时相应字段留空。
    """
    from xtquant import xtdata
    codes = [to_xtcode(s) for s in symbols if s]
    if not codes:
        return []
    ticks = xtdata.get_full_tick(codes) or {}
    now = pd.Timestamp.now().strftime("%Y-%m-%d %H:%M:%S")
    rows = []
    for code, tick in ticks.items():
        if not isinstance(tick, dict):
            continue
        last = tick.get("lastPrice")
        if last in (None, 0):
            continue
        price = float(last)
        pre_close = float(tick.get("lastClose") or 0) or None
        pct = round((price / pre_close - 1) * 100, 4) if pre_close else None
        rows.append({
            "symbol": from_xtcode(code),
            "ts": now,
            "price": price,
            "pct": pct,
            "open": float(tick.get("open") or 0) or None,
            "high": float(tick.get("high") or 0) or None,
            "low": float(tick.get("low") or 0) or None,
            "pre_close": pre_close,
            "volume": float(tick.get("volume") or 0) or None,
            "amount": float(tick.get("amount") or 0) or None,
            "turnover": None,
        })
    return rows


# ==================== 落库 ====================

def sync_daily_bars(symbols: list[str], start: str, end: str,
                    adjust: str = "forward", do_download: bool = True,
                    progress_cb=None) -> dict:
    """下载 + 取数 + 写入 daily_bar, 同步更新覆盖索引。

    单标的失败不中断整批 (记录到 errors)。
    """
    syms = [s for s in dict.fromkeys(str(x).strip() for x in symbols) if s]
    report = {"symbols": len(syms), "rows": 0, "written": 0,
              "empty": [], "errors": [], "downloaded": 0}
    if not syms:
        return report

    if do_download:
        try:
            report["downloaded"] = download_daily(syms, start, end, adjust)["downloaded"]
        except XtPermissionError as ex:
            report["errors"].append(str(ex))
            return report
        except XtError as ex:
            report["errors"].append(str(ex))
            return report

    try:
        frames = fetch_daily_bars(syms, start, end, adjust)
    except XtError as ex:
        report["errors"].append(str(ex))
        return report

    done = 0
    for sym, df in frames.items():
        done += 1
        if df is None or df.empty:
            report["empty"].append(sym)
            if progress_cb:
                progress_cb(done, len(frames), sym, 0)
            continue
        asset_type = _guess_asset_type(sym)
        try:
            n = data_store.upsert_bars(sym, df, asset_type=asset_type)
        except Exception as ex:       # noqa: BLE001 - 单标的失败不影响整批
            report["errors"].append(f"{sym}: {type(ex).__name__}: {ex}")
            continue
        data_store.coverage_set("daily_bar", sym, str(df["date"].iloc[0]),
                                str(df["date"].iloc[-1]), n)
        report["rows"] += n
        report["written"] += 1
        if progress_cb:
            progress_cb(done, len(frames), sym, n)
    return report


def sync_snapshot(symbols: list[str]) -> dict:
    """拉一次快照并写入 realtime_quote。"""
    rows = fetch_snapshot(symbols)
    if not rows:
        return {"rows": 0}
    return {"rows": data_store.save_realtime(rows)}


# ==================== 自检 ====================

def health_check() -> dict:
    """健康检查: 平台可用性 / Token / 连接状态 / 权限能力。"""
    info = {"available": is_available(), "token": mask_token(),
            "connected": False, "port": None, "errors": []}
    if not info["available"]:
        info["errors"].append("xtquant 不可导入 (仅 Windows 可用, 容器内不可用)")
        return info
    try:
        info["port"] = connect()
        info["connected"] = True
    except XtError as ex:
        info["errors"].append(str(ex))
    return info


if __name__ == "__main__":       # py xt_source.py --check
    import json
    import sys

    if "--check" in sys.argv:
        print(json.dumps(health_check(), ensure_ascii=False, indent=2))
    else:
        print("用法: py xt_source.py --check")
