# -*- coding: utf-8 -*-
"""同花顺官方数据补充源 provider (ths_finance, issue #20)

定位
----
涨停事件研究的**可选补充数据源** (不设为默认): 涨停/跌停/炸板池、连板天梯、
涨停强度统计、长历史K线。架构纪律: 策略只提数据需求, 数据模块负责选源与降级,
策略层不感知来源。

与 `ths_source.py` 的分工
-------------------------
- `ths_source.py`: 同花顺 fuyao 基础接入层 (行情/财务/估值, Key=THS_API_KEY);
- 本模块: 涨停事件语义字段 provider (Key=HITHINK_FINANCE_API_KEY, 缺失回退
  THS_API_KEY——同一 fuyao 服务同一鉴权), 复用 ths_source 的请求基建
  (统一信封/限速/4001 指数退避/错误映射), 不重复造轮子。

降级契约 (验收标准 1)
---------------------
Key 缺失、接口报错、非交易日一律**返回空结果并记日志, 不抛异常、不阻断调用方**;
`available()` 显式表达可用性。所有取数结果注明数据时间 (data_ts)、
复权口径 (bars 的 adjust) 与交易日 (trade_date), 沿用 PIT 纪律。

安全约定 (验收标准 5)
---------------------
Key 只从环境变量读取 (HITHINK_FINANCE_API_KEY → THS_API_KEY → .env),
不得写入仓库任何文件、测试 fixture 或日志; 日志仅用 ths_source.mask_key() 脱敏。
"""
from __future__ import annotations

import logging
import os
import sys

import ths_source as _ths

logger = logging.getLogger("ths_finance")

PROVIDER_NAME = "ths_finance"
KEY_ENV = "HITHINK_FINANCE_API_KEY"          # issue #20 指定主环境变量
KEY_ENV_FALLBACK = _ths.API_KEY_ENV          # THS_API_KEY: 同一服务的既有配置

POOL_SIZE = 200                              # 池类接口单页上限 (文档: 1..200)

# 特色数据接口路径 (2026-12-18 按官方 docs/api/a-share 核对)
PATH_LIMIT_UP_POOL = "/api/a-share/special-data/limit-up-pool"
PATH_LIMIT_DOWN_POOL = "/api/a-share/special-data/limit-down-pool"
PATH_LIMIT_BREAK_POOL = "/api/a-share/special-data/limit-break-pool"
PATH_LIMIT_UP_LADDER = "/api/a-share/special-data/limit-up-ladder"
PATH_LIMIT_UP_STATS = "/api/a-share/special-data/limit-up-statistics"

_LADDER_BOARDS = ("two_board", "three_board", "four_board",
                  "five_board", "six_board", "seven_over")


def resolve_api_key() -> str:
    """读取 Key: HITHINK_FINANCE_API_KEY 优先, 回退 THS_API_KEY; 无则返回 ''。

    与 ths_source 不同, 缺失时不抛异常 (provider 标记不可用, 由调用方降级)。
    """
    _ths._load_env_file()
    for env in (KEY_ENV, KEY_ENV_FALLBACK):
        key = (os.environ.get(env) or "").strip()
        if key:
            return key
    return ""


def available() -> bool:
    """provider 是否可用 (Key 已配置)。"""
    return bool(resolve_api_key())


def _norm_day(d) -> str:
    """任意日期写法 -> 'YYYY-MM-DD'。"""
    return _ths._norm_day(d)


class ThsFinanceProvider:
    """同花顺涨停事件补充源。实例化不要求 Key; 取数方法在无 Key 时返回空 (降级)。"""

    name = PROVIDER_NAME

    def __init__(self, api_key: str | None = None, is_trading_day=None):
        self._api_key = api_key
        # 交易日历注入点: callable(date_str)->bool; None 时走 _default_is_trading_day
        self._is_trading_day = is_trading_day

    # ---------- 基础设施 ----------

    def get_api_key(self) -> str:
        return self._api_key or resolve_api_key()

    def available(self) -> bool:
        return bool(self.get_api_key())

    def _get(self, path: str, params: dict | None = None):
        """GET 返回 data 字典; 不可用/失败返回 None (降级, 不抛)。"""
        key = self.get_api_key()
        if not key:
            logger.info("[ths_finance] 未配置 %s/%s, provider 降级为空结果",
                        KEY_ENV, KEY_ENV_FALLBACK)
            return None
        try:
            payload = _ths._http_get_json(path, params, api_key=key)
        except _ths.ThsError as ex:
            # 非交易日/超范围 (1002) 与限流耗尽等: 记日志降级, 不阻断
            print(f"[ths_finance] {path} 降级: {ex}", file=sys.stderr)
            return None
        data = payload.get("data")
        return data if isinstance(data, dict) else None

    def _trade_day_ms(self, date: str) -> int | None:
        """交易日校验 + 转上海零点毫秒戳; 非交易日/日历不可用时返回 None。"""
        d = _norm_day(date)
        chk = self._is_trading_day or _default_is_trading_day
        try:
            ok = chk(d)
        except Exception as ex:                       # 日历异常: 保守放行交给 API 判定
            print(f"[ths_finance] 交易日历不可用, 放行 {d}: {ex}", file=sys.stderr)
            ok = True
        if not ok:
            return None
        return _ths._to_ms(d)

    # ---------- 涨停/跌停/炸板池 (按交易日, 自动翻页) ----------

    def _pool(self, path: str, date: str, sort_field: str | None = None) -> list[dict]:
        ms = self._trade_day_ms(date)
        if ms is None:
            return []                                  # 非交易日: date_ms 被过滤, 不请求
        d = _norm_day(date)
        out: list[dict] = []
        page = 1
        while True:
            params = {"date_ms": ms, "page": page, "size": POOL_SIZE}
            if sort_field:
                params["sort_field"] = sort_field
            data = self._get(path, params)
            if data is None:
                return out
            items = data.get("item") or []
            out += [_norm_pool_row(r, d, data.get("timestamp")) for r in items]
            pg = data.get("pagination") or {}
            pages = int(pg.get("pages") or 1)
            if page >= pages or not items:
                break
            page += 1
        return out

    def limit_up_pool(self, date: str) -> list[dict]:
        """涨停池: 涨停时间/涨停原因/连板数/封单额/峰值封单额/ST/新股标记。"""
        return self._pool(PATH_LIMIT_UP_POOL, date)

    def limit_down_pool(self, date: str) -> list[dict]:
        """跌停池: 首次/最后跌停时间、换手。"""
        return self._pool(PATH_LIMIT_DOWN_POOL, date)

    def limit_break_pool(self, date: str) -> list[dict]:
        """炸板池: 开板次数、成交额 (炸板标记的数据来源)。"""
        return self._pool(PATH_LIMIT_BREAK_POOL, date)

    # ---------- 连板天梯 (近30交易日矩阵, 拍平为行) ----------

    def limit_up_ladder(self) -> list[dict]:
        """连板天梯: 按日拍平 {trade_date, board_num, symbol, seal_nextday, ...}。

        seal_nextday=次一交易日是否续封 (最近交易日为 null)。无入参, 固定近 30 日。
        """
        data = self._get(PATH_LIMIT_UP_LADDER)
        if data is None:
            return []
        ts_ms = data.get("timestamp")
        rows: list[dict] = []
        for day_block in data.get("item") or []:
            d = str(day_block.get("date") or "")
            if len(d) == 8:
                d = f"{d[:4]}-{d[4:6]}-{d[6:]}"
            for board_key in _LADDER_BOARDS:
                for it in (day_block.get("boards") or {}).get(board_key) or []:
                    ths = it.get("thscode") or ""
                    rows.append({
                        "source": PROVIDER_NAME,
                        "trade_date": d,
                        "symbol": _safe_symbol(ths),
                        "thscode": ths,
                        "name": it.get("name"),
                        "board_num": it.get("board_num"),
                        "seal_nextday": it.get("seal_nextday"),
                        "sign_level": it.get("sign_level"),
                        "data_ts": _ts_iso(ts_ms),
                    })
        return rows

    # ---------- 涨停强度统计 (封板率/晋级率, 范围约一年) ----------

    def limit_up_statistics(self, date: str) -> dict | None:
        """涨停强度: seal_rate/open_stock_count/page_boards/exact_boards。

        该接口用 `date` (YYYY-MM-DD) 而非 date_ms; 非交易日同样先过滤不请求。
        """
        if self._trade_day_ms(date) is None:
            return None
        data = self._get(PATH_LIMIT_UP_STATS, {"date": _norm_day(date)})
        if data is None:
            return None
        return {
            "source": PROVIDER_NAME,
            "trade_date": data.get("trade_date") or _norm_day(date),
            "seal_rate": data.get("seal_rate"),
            "open_stock_count": data.get("open_stock_count"),
            "limit_up_stock_count": data.get("limit_up_stock_count"),
            "touched_limit_up_stock_count": data.get("touched_limit_up_stock_count"),
            "page_boards": data.get("page_boards") or [],
            "exact_boards": data.get("exact_boards") or [],
            "data_ts": _ts_iso(data.get("timestamp")),
        }

    # ---------- 历史K线 (长历史, 复用 ths_source, 不受涨停池一年限制) ----------

    def daily_bars(self, symbols, start: str, end: str, adjust: str = "forward"):
        """{symbol: DataFrame}, 口径/限制见 ths_source.fetch_daily_bars。

        返回空 dict 降级; 复权口径由 adjust 参数注明 (forward=前复权)。
        """
        key = self.get_api_key()
        if not key:
            logger.info("[ths_finance] 无 Key, daily_bars 降级为空")
            return {}
        try:
            return _ths.fetch_daily_bars(symbols, start, end, adjust=adjust,
                                         strict=False, api_key=key)
        except _ths.ThsError as ex:
            print(f"[ths_finance] daily_bars 降级: {ex}", file=sys.stderr)
            return {}

    def health_check(self) -> dict:
        out = {"provider": PROVIDER_NAME, "ok": False, "api_key": _ths.mask_key(
            self.get_api_key() or None)}
        if not self.available():
            out["error"] = f"未配置 {KEY_ENV}/{KEY_ENV_FALLBACK}, 已降级"
            return out
        try:
            days = _ths.fetch_trading_days(api_key=self.get_api_key())
            out.update(ok=True, trading_days=len(days),
                       last_trading_day=days[-1] if days else None)
        except _ths.ThsError as ex:
            out["error"] = str(ex)
        return out


# ==================== 归一化 ====================

def _ts_iso(ms) -> str | None:
    """毫秒戳 -> 'YYYY-MM-DD HH:MM:SS' (Asia/Shanghai); 无效返回 None。"""
    if not ms:
        return None
    try:
        import pandas as pd
        return (pd.to_datetime(int(ms), unit="ms", utc=True)
                .tz_convert("Asia/Shanghai").strftime("%Y-%m-%d %H:%M:%S"))
    except (TypeError, ValueError):
        return None


def _safe_symbol(thscode: str) -> str | None:
    try:
        return _ths.from_thscode(thscode)
    except _ths.ThsParamError:
        return None


def _norm_pool_row(it: dict, trade_date: str, ts_ms) -> dict:
    """池类 item -> 统一行 (字段名对齐官方文档, 语义键做项目内别名)。"""
    ths = it.get("thscode") or ""
    return {
        "source": PROVIDER_NAME,
        "trade_date": trade_date,
        "symbol": _safe_symbol(ths),
        "thscode": ths,
        "name": it.get("name"),
        "is_st": it.get("is_st"),
        "is_new": it.get("is_new"),
        "last_price": it.get("last_price"),
        "pct": it.get("price_change_ratio_pct"),
        "limit_up_time": it.get("limit_up_time"),          # HH:MM
        "limit_up_reason": it.get("limit_up_reason"),
        "board_cnt": it.get("continue_day_cnt"),           # 连板天数
        "board_text": it.get("continue_day_text"),
        "seal_money": it.get("seal_money"),                # 当前封单额(元)
        "max_seal_money": it.get("max_seal_money"),        # 峰值封单额(元)
        "first_limit_time": it.get("first_limit_time"),
        "last_limit_time": it.get("last_limit_time"),
        "open_times": it.get("open_times"),                # 炸板池: 开板次数
        "turnover_ratio_pct": it.get("turnover_ratio_pct"),
        "turnover": it.get("turnover"),
        "data_ts": _ts_iso(ts_ms),
    }


# ==================== 交易日历默认实现 ====================

def _default_is_trading_day(date: str) -> bool:
    """默认日历: 优先 data_manager 缓存日历, 空则回退 ths_source 官方近一年日历。"""
    try:
        import data_manager
        days = data_manager.trading_days()
        if days:
            return date in set(days)
    except Exception:
        pass
    key = resolve_api_key()
    if key:
        try:
            return date in set(_ths.fetch_trading_days(api_key=key))
        except _ths.ThsError:
            pass
    raise RuntimeError("交易日历不可用")


# ==================== 自检 ====================

if __name__ == "__main__":       # py -3.13 ths_finance.py --check
    import json
    if "--check" in sys.argv:
        print(json.dumps(ThsFinanceProvider().health_check(), ensure_ascii=False, indent=2))
    else:
        print("用法: py -3.13 ths_finance.py --check")
