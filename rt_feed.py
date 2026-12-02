"""免费实时行情多源接入 (腾讯为主源 + 新浪为备源)

背景
----
免费通道没有可用的 WebSocket 推送 (雪球/东财/网易/腾讯 WS 端点均已实测不可用),
因此"推送型数据源"的免费可行形态是 **多源批量拉取 + 进程内缓存**, 语义上等价于推送:
上游快照本身带时间戳, 拉取间隔压缩到秒级后, 撮合侧读到的价格延迟与推送方案一致。

设计要点
--------
1. **主源腾讯**: ``https://qt.gtimg.cn/q=sh600000,sz000001,...``
   - GBK 编码, 无需 Referer, 单次可带 100+ 代码, 实测 8 只 160ms / 60 只 560ms;
   - 字段布局 (实测 88 段, ``~`` 分隔):
     idx1=名称 idx3=现价 idx4=昨收 idx5=今开 idx6=成交量(手)
     idx30=快照时间 idx31=涨跌额 idx32=涨跌幅% idx33=最高 idx34=最低
     idx35="价/量/额" (第三段为成交额, 单位元) idx37=成交额(万元) idx38=换手率%
2. **备源新浪**: ``https://hq.sinajs.cn/list=sh600000,...``
   - GBK 编码, 需 Referer, 成交量单位为股, 成交额单位为元。
3. **熔断降级**: 主源连续失败达到阈值后进入冷却期, 冷却期内直接走备源;
   冷却结束回到主源并做一次试探。
4. **单位归一**: 所有源统一输出 ``volume`` = 股, ``amount`` = 元, 与新浪口径一致,
   下游 (data_store.save_realtime / 界面展示) 无需再区分单位。
5. **时间戳以本地到达时间为准**: 上游时间语义不一致 (腾讯是快照时间,
   新浪是最后成交时间, 午休停更), 因此新鲜度一律用本地落库时间判定。

对外只暴露 :func:`fetch`, 返回可直接落库的 dict 列表。
"""
from __future__ import annotations

import logging
import threading
import time
import urllib.request

logger = logging.getLogger("rt_feed")

# 腾讯单批代码数 (实测 60 只 560ms / 200 只仅 152 条有效, 保守切分)
TENCENT_BATCH = 100
# 新浪单批代码数 (现有实现已按 200 切分)
SINA_BATCH = 200
# 单次请求超时(秒)
HTTP_TIMEOUT = 8
# 主源连续失败多少次后熔断
FAIL_THRESHOLD = 3
# 熔断冷却时长(秒)
COOLDOWN_SEC = 60.0

_UA = "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/124.0 Safari/537.36"

_lock = threading.Lock()
_state = {
    "tencent_fail": 0,      # 主源连续失败次数
    "tencent_open_until": 0.0,  # 主源熔断截止时间戳
}


# ==================== 工具 ====================

def _to_float(v) -> float | None:
    """容错转 float (空串/'-'/None/带逗号)"""
    if v is None:
        return None
    s = str(v).strip().replace(",", "")
    if not s or s in ("-", "--"):
        return None
    try:
        f = float(s)
    except (TypeError, ValueError):
        return None
    return f


def _split_batches(symbols: list[str], size: int):
    """按固定大小切批"""
    return [symbols[i:i + size] for i in range(0, len(symbols), size)]


def _tencent_available(now: float) -> bool:
    """主源当前是否可用 (未熔断)"""
    with _lock:
        return now >= _state["tencent_open_until"]


def _tencent_record(ok: bool, now: float) -> None:
    """记录主源成败, 连续失败达阈值则熔断"""
    with _lock:
        if ok:
            _state["tencent_fail"] = 0
            _state["tencent_open_until"] = 0.0
            return
        _state["tencent_fail"] += 1
        if _state["tencent_fail"] >= FAIL_THRESHOLD:
            if _state["tencent_open_until"] <= now:
                _state["tencent_open_until"] = now + COOLDOWN_SEC
                logger.warning("腾讯行情源连续失败 %d 次, 熔断 %.0fs 改走新浪",
                               _state["tencent_fail"], COOLDOWN_SEC)


def source_state() -> dict:
    """当前源状态 (供诊断/界面展示)"""
    now = time.time()
    with _lock:
        return {
            "tencent_fail": _state["tencent_fail"],
            "tencent_cooling": now < _state["tencent_open_until"],
            "tencent_open_until": _state["tencent_open_until"],
        }


# ==================== 腾讯 ====================

def _parse_tencent(raw: str) -> list[dict]:
    """解析腾讯行情文本 -> 统一字段 dict 列表"""
    out: list[dict] = []
    for line in raw.strip().split("\n"):
        if '="' not in line:
            continue
        head, body = line.split('="', 1)
        # 腾讯行首为 "v_sh600000" (无下划线前缀), 去掉前导 "v_"
        sym = head.strip()
        if sym.startswith("v_"):
            sym = sym[2:]
        f = body.rstrip('";').split("~")
        if len(f) < 39:
            continue
        price = _to_float(f[3])
        if not price or price <= 0:
            continue
        pre_close = _to_float(f[4])
        # 成交量: idx6 单位为手, 统一换算为股
        volume = _to_float(f[6])
        volume = volume * 100 if volume is not None else None
        # 成交额: idx35 第三段为元(精度更高), 退化时用 idx37(万元)
        amount = None
        if len(f) > 35 and "/" in f[35]:
            amount = _to_float(f[35].split("/")[2])
        if not amount:
            amount = _to_float(f[37])
            amount = amount * 10000 if amount is not None else None
        pct = _to_float(f[32])
        if pct is None and pre_close:
            pct = (price / pre_close - 1) * 100
        out.append({
            "symbol": sym,
            "price": price,
            "pct": pct,
            "open": _to_float(f[5]),
            "high": _to_float(f[33]),
            "low": _to_float(f[34]),
            "pre_close": pre_close,
            "volume": volume,
            "amount": amount,
            "turnover": _to_float(f[38]),
        })
    return out


def _fetch_tencent(symbols: list[str]) -> list[dict]:
    """腾讯批量报价 (主源)"""
    out: list[dict] = []
    for chunk in _split_batches(symbols, TENCENT_BATCH):
        url = "https://qt.gtimg.cn/q=" + ",".join(chunk)
        req = urllib.request.Request(url, headers={"User-Agent": _UA})
        try:
            raw = urllib.request.urlopen(req, timeout=HTTP_TIMEOUT).read().decode(
                "gbk", errors="replace")
        except Exception as e:
            logger.warning("腾讯行情请求失败: %s", e)
            raise
        out.extend(_parse_tencent(raw))
    return out


# ==================== 新浪 ====================

def _parse_sina(raw: str) -> list[dict]:
    """解析新浪行情文本 -> 统一字段 dict 列表"""
    out: list[dict] = []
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
            "symbol": sym,
            "price": price,
            "pct": pct,
            "open": _to_float(f[1]),
            "high": _to_float(f[4]),
            "low": _to_float(f[5]),
            "pre_close": pre_close,
            "volume": _to_float(f[8]),      # 股
            "amount": _to_float(f[9]),      # 元
            "turnover": None,
        })
    return out


def _fetch_sina(symbols: list[str]) -> list[dict]:
    """新浪批量报价 (备源)"""
    out: list[dict] = []
    for chunk in _split_batches(symbols, SINA_BATCH):
        url = "https://hq.sinajs.cn/list=" + ",".join(chunk)
        req = urllib.request.Request(url, headers={
            "Referer": "https://finance.sina.com.cn",
            "User-Agent": _UA,
        })
        try:
            raw = urllib.request.urlopen(req, timeout=HTTP_TIMEOUT).read().decode(
                "gbk", errors="replace")
        except Exception as e:
            logger.warning("新浪行情请求失败: %s", e)
            raise
        out.extend(_parse_sina(raw))
    return out


# ==================== 对外接口 ====================

def fetch(symbols: list[str]) -> list[dict]:
    """取一批标的的实时行情 (主源腾讯, 失败自动降级新浪)

    symbols: ["sh600000", "sz000001", ...]
    返回: 统一字段的 dict 列表 (volume=股, amount=元); 全源失败返回空列表。
    """
    syms = [s for s in dict.fromkeys(symbols) if s]
    if not syms:
        return []
    now = time.time()
    if _tencent_available(now):
        try:
            rows = _fetch_tencent(syms)
            _tencent_record(True, now)
            if rows:
                return rows
            # 主源返回空: 视为一次失败, 走备源
            _tencent_record(False, now)
        except Exception:
            _tencent_record(False, now)
    try:
        return _fetch_sina(syms)
    except Exception:
        logger.error("新浪行情源也失败, 本轮无实时数据")
        return []
