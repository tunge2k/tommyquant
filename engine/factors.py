# -*- coding: utf-8 -*-
"""从 backtest_engine.py 自动拆出的模块 (重构 v1.0.0)"""
import pandas as pd
import numpy as np
import os

from concurrent.futures import ThreadPoolExecutor, as_completed
import price_limits

from .constants import (FUND_SPLIT_UP_RATIO, FUND_SPLIT_DOWN_RATIO,
                        CAP_YI_DIVISOR, LIMIT_UP_THRESHOLD_FALLBACK,
                        VOL_EXPAND_RATIO)

"""因子计算与复权 (ETF 折算/分红后复权 + 技术面因子)"""


def _adjust_fund_splits(df: pd.DataFrame) -> pd.DataFrame:
    """ETF/LOF 份额折算复权 (新浪源为不复权价)

    ETF 大比例分红或 1拆N / N合1 时价格会出现 -60%~-80% 的跳变,
    不复权直接回测会把这些折算当成真实暴跌 (例如 561980 2026-06-26 4.147→0.842)。
    A股/ETF 单日涨跌幅上限最多 20%, 因此把单日 |涨跌幅| > 25% 视为份额折算,
    用当日比例因子回溯调整之前的价格 (价格×因子, 成交量÷因子, 成交额不变)。
    """
    if df is None or len(df) < 2 or "close" not in df.columns:
        return df
    close = pd.to_numeric(df["close"], errors="coerce").to_numpy(dtype=float)
    ratio = close[1:] / close[:-1]
    bad = ~np.isfinite(ratio) | (ratio <= 0)
    flag = (~bad) & ((ratio > FUND_SPLIT_UP_RATIO) | (ratio < FUND_SPLIT_DOWN_RATIO))
    if not flag.any():
        return df
    fac = np.ones(len(close), dtype=float)
    for i in np.where(flag)[0]:
        fac[:i + 1] *= ratio[i]
    df = df.copy()
    for c in ("open", "high", "low", "close"):
        if c in df.columns:
            df[c] = pd.to_numeric(df[c], errors="coerce") * fac
    if "volume" in df.columns:
        df["volume"] = pd.to_numeric(df["volume"], errors="coerce") / fac
    return df


def _adjust_fund_dividends(df: pd.DataFrame, events) -> pd.DataFrame:
    """ETF 分红后复权 (除息日价差抹平)

    必须在原始(不复权)价上调用, 且先于 _adjust_fund_splits (见 add_factors)。
    新浪 ETF 日线是不复权价, 除息日会凭空掉一个「分红额」的缺口, 回测会把它当成
    真实下跌 (误触发补仓/止损)。这里按后复权口径构造乘法因子 (交易所除权因子):
        f(t) = Π_{除息日 ≤ t} 前收 / (前收 - 每份分红)
        P_hfq(t) = P_raw(t) × f(t)
    后复权只放大除息日之后的价格, 历史K线不随新分红变化 → 增量下载不会产生跳空。

    events: [(date_str, 累计分红), ...] (升序, 来自 data_store.etf_dividend_map)
    """
    if df is None or len(df) < 2 or not events or "close" not in df.columns:
        return df
    df = df.copy()
    close = pd.to_numeric(df["close"], errors="coerce").to_numpy(dtype=float)
    dates = pd.to_datetime(df["date"]).to_numpy()
    evs = []
    prev_cum = 0.0
    for ds, cum in events:
        try:
            evs.append((np.datetime64(pd.Timestamp(ds)), float(cum) - prev_cum))
            prev_cum = float(cum)
        except Exception:
            continue
    if not evs:
        return df
    fac = np.ones(len(df), dtype=float)
    cur, j = 1.0, 0
    for i in range(len(df)):
        while j < len(evs) and evs[j][0] <= dates[i]:
            pay = evs[j][1]
            j += 1
            if pay > 1e-9 and i > 0 and np.isfinite(close[i - 1]) and close[i - 1] > pay:
                cur *= close[i - 1] / (close[i - 1] - pay)
        fac[i] = cur
    for c in ("open", "high", "low", "close"):
        if c in df.columns:
            df[c] = pd.to_numeric(df[c], errors="coerce") * fac
    return df


def add_factors(df: pd.DataFrame, code: str = None, div_events=None) -> pd.DataFrame | None:
    """为单只股票计算技术面因子

    code 提供时按板块口径标记涨停 (主板 10% / 创业板·科创板 20% / 北交所 30%),
    不再对所有标的写死 9.5%。ETF 额外做「份额折算 + 分红」后复权 (div_events)。
    """
    if df is None or len(df) < 120:
        return None
    # 场内基金复权顺序很重要: 必须先按原始价抹平现金分红缺口, 再用残差跳变
    # 识别份额折算。反过来会把「跌超 20% 的大额现金分红」先当成份额折算,
    # 分红因子再在已折算的价格上叠加 → 同一次分红被算两遍, 除息日出现假涨
    # (实测 sh512690 2021-12-31 原始 -27% 被复权成 +57%)。
    if code and price_limits.is_etf(code):
        if div_events:
            df = _adjust_fund_dividends(df, div_events)
        df = _adjust_fund_splits(df)
    df = df.copy()
    for c in ["open", "close", "high", "low", "volume", "turnover", "outstanding_share"]:
        if c in df.columns:
            df[c] = pd.to_numeric(df[c], errors="coerce")

    df["pct"] = df["close"].pct_change() * 100
    df["ma5"] = df["close"].rolling(5).mean()
    df["ma10"] = df["close"].rolling(10).mean()
    df["ma20"] = df["close"].rolling(20).mean()
    df["ma60"] = df["close"].rolling(60).mean()
    df["ret_5"] = df["close"].pct_change(5) * 100
    df["ret_20"] = df["close"].pct_change(20) * 100
    df["ret_60"] = df["close"].pct_change(60) * 100
    df["ret_120"] = df["close"].pct_change(120) * 100
    df["ret_250"] = df["close"].pct_change(250) * 100
    df["turnover_pct"] = df["turnover"] * 100
    df["cap_yi"] = df["close"] * df["outstanding_share"] / CAP_YI_DIVISOR
    df["above_ma20"] = (df["close"] > df["ma20"]).astype(int)
    df["above_ma60"] = (df["close"] > df["ma60"]).astype(int)
    # MA60 20 日斜率 (中长期趋势强度): >0 表示 MA60 持续上行
    df["ma60_slope"] = (df["ma60"] - df["ma60"].shift(20)) / df["ma60"].shift(20)
    # 近 250 日高点回撤 (负值, 如 -0.25 表示当前价较近250日高点回撤 25%)
    # 用单层 rolling(250) 而非双层, 使因子在 250 个交易日后即生效
    # (原双层 rolling 需 500 天, 导致次新 ETF 的回撤过滤长期空转)
    _roll_max = df["close"].rolling(250).max()
    df["max_dd_250"] = (df["close"] - _roll_max) / _roll_max
    lu_threshold = price_limits.board_limit_pct(code) * 100 - 0.5 if code else LIMIT_UP_THRESHOLD_FALLBACK
    df["limit_up"] = (df["pct"] >= lu_threshold).astype(int)
    df["vol_ma5"] = df["volume"].rolling(5).mean()
    df["vol_expand"] = (df["volume"] > df["vol_ma5"] * VOL_EXPAND_RATIO).astype(int)
    # 成交额均值: ETF 策略的流动性门槛 (ETF 无市值/换手数据, 用日均成交额代替)
    if "amount" in df.columns:
        df["amount"] = pd.to_numeric(df["amount"], errors="coerce")
        df["amount_ma20"] = df["amount"].rolling(20).mean()
    else:
        df["amount_ma20"] = np.nan

    return df


def compute_factors(raw: dict, div_map: dict = None) -> dict:
    """批量计算因子

    div_map: {symbol: [(除息日, 累计分红), ...]} — ETF 后复权用; 不传时尝试从库读取
    (无库/无记录则退化为只做份额折算复权)。
    """
    if div_map is None:
        try:
            import data_store
            div_map = data_store.etf_dividend_map()
        except Exception:
            div_map = {}
    feat = {}
    for code, df in raw.items():
        f = add_factors(df, code=code, div_events=div_map.get(code))
        if f is not None:
            feat[code] = f
    return feat



# ==================== ETF 选品区域分类 (跨境 / 港股 / 内地) ====================
# ETF 没有行业/成分股元数据, 只能按名称识别投资区域。港股系优先判定 (中概互联
# 同时含港股与美股, 统一归入港股系剔除), 其余含海外指数关键词的才算跨境。
ETF_HK_KEYWORDS = ("恒生", "港股", "香港", "H股", "国企", "中概", "港科",
                   "港中小", "中华港股", "港股通")
ETF_OVERSEAS_KEYWORDS = ("纳指", "纳斯达克", "标普", "道琼斯", "道指", "美国",
                         "美股", "日经", "东证", "日本", "德国", "法国", "英国",
                         "欧洲", "东南亚", "越南", "印度", "沙特", "巴西",
                         "亚太", "新兴市场", "全球", "海外")

_ETF_NAME_CACHE: dict = {"ts": 0.0, "map": {}}


def classify_etf_region(name: str) -> str:
    """按名称判断 ETF 投资区域: hk / overseas / domestic / unknown"""
    s = str(name or "")
    if not s:
        return "unknown"
    if any(k in s for k in ETF_HK_KEYWORDS):
        return "hk"
    # 「标普A股红利」「MSCI中国A股」这类是境内指数, 名称里带海外指数商的字眼
    if "A股" in s or "中国" in s:
        return "domestic"
    if any(k in s for k in ETF_OVERSEAS_KEYWORDS):
        return "overseas"
    return "domestic"


def is_overseas_etf(name: str) -> bool:
    """跨境(外盘)ETF 且非港股系"""
    return classify_etf_region(name) == "overseas"


def _etf_name_map(ttl: float = 600.0) -> dict:
    """ETF 名称映射 (库内 etf_name), 10 分钟进程内缓存; 无库时返回空字典"""
    import time
    now = time.time()
    if _ETF_NAME_CACHE["map"] and now - _ETF_NAME_CACHE["ts"] < ttl:
        return _ETF_NAME_CACHE["map"]
    try:
        import data_store
        m = data_store.etf_name_map()
    except Exception:
        m = {}
    if m:
        _ETF_NAME_CACHE["map"] = m
        _ETF_NAME_CACHE["ts"] = now
    return m


