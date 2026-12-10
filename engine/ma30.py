# -*- coding: utf-8 -*-
"""从 backtest_engine.py 自动拆出的模块 (重构 v1.0.0)"""
import pandas as pd
import numpy as np
import os

from concurrent.futures import ThreadPoolExecutor, as_completed
import price_limits

"""MA30 周线趋势 + 财务 As-Of + 建仓确认"""


_FUNDA_CACHE = {}


def fundamental_asof(date_str) -> dict:
    """取 date_str 当日可见的财务数据 (ann_date <= date), 按季度缓存"""
    key = str(date_str)[:7]
    if key in _FUNDA_CACHE:
        return _FUNDA_CACHE[key]
    try:
        import data_store
        m = data_store.load_fundamentals(asof=str(date_str)[:10])
    except Exception:
        m = {}
    # 行业估值/ROE 中位数
    buckets = {}
    for sym, r in m.items():
        buckets.setdefault(r.get("industry") or "其他", []).append(
            (r.get("pe_ttm"), r.get("roe")))
    med = {}
    for ind, lst in buckets.items():
        pes = [p for p, _ in lst if p and p > 0]
        roes = [x for _, x in lst if x is not None]
        med[ind] = (float(np.median(pes)) if pes else None,
                    float(np.median(roes)) if roes else None)
    out = {"map": m, "median": med}
    _FUNDA_CACHE[key] = out
    return out


_DIV_CACHE = {}


def dividend_years_asof(date_str=None) -> dict:
    """取 date_str 公告日之前已公告现金分红的 {symbol: set(财年 int)}, 按月缓存

    date_str 为空 → 全量 (今日选股等最新截面场景)
    """
    key = str(date_str)[:7] if date_str else "latest"
    if key in _DIV_CACHE:
        return _DIV_CACHE[key]
    try:
        import data_store
        m = data_store.load_dividend_years(asof=str(date_str)[:10] if date_str else None)
    except Exception:
        m = {}
    _DIV_CACHE[key] = m
    return m


def _filter_bad_fundamentals(f: dict, report_date=None, exclude_st=True,
                             exclude_ocf_diverge=True,
                             exclude_nonop_profit=True) -> str | None:
    """不良标的识别 (财务造假/虚假盈利): ST / 现金流背离 / 营业外依赖

    返回剔除原因 (None=通过)。无财务数据时放行, 与既有策略退化约定一致:
      1. ST/*ST/退市整理  — 监管风险与财务造假高发池
      2. 现金流背离 (纸面利润) — EPS>0 但累计经营现金流为负
         (Q1 单季累计现金流为负较常见, 豁免; 半年报/三季报/年报仍为负 → 利润无现金支撑)
      3. 虚假盈利 (营业外依赖) — 净利润>0 而营业利润<=0 (利润全靠变卖资产/补助),
         或营业外贡献过半利润 (>50%)
    长期不分红检查与财务行解耦, 由调用方直接用 code 查分红历史 (见 _filter_market_cap_universe)
    """
    if not f:
        return None
    if exclude_st and f.get("is_st"):
        return "ST/退市风险"
    if exclude_ocf_diverge:
        eps, ocf = f.get("eps"), f.get("ocf_per_share")
        rd = str(report_date or f.get("report_date") or "")[4:8]
        if eps and eps > 0 and ocf is not None and ocf < 0 and rd != "0331":
            return "现金流背离(利润无现金支撑)"
    if exclude_nonop_profit:
        npf, op = f.get("net_profit"), f.get("operating_profit")
        if npf and npf > 0 and op is not None:
            if op <= 0:
                return "营业外盈利(主业亏损靠变卖资产)"
            if (npf - op) / npf > 0.5:
                return "营业外盈利(过半利润非主业)"
    return None



# ==================== 市值策略 (自定义类: 支持75%资金等比例 + 动态再平衡) ====================

# MA30 缓存模块级缓存, 同一份 feat + lookback 只算一次 (避免参数寻优时每个组合都重算)
# 仿照 static_meta / build_date_index 的 id(feat) 缓存模式
_MA30_CACHE = {}



def build_ma30_cache(feat: dict, lookback: int = 5) -> dict:
    """预计算每只标的的周线收盘序列与 MA30 前缀和 (只算一次, 避免逐日 resample)

    返回 {code: {wk_idx, prefix, ma30, dates, closes}}:
      wk_idx  周五为界的周标签 (含最后一周, 可能是未走完的周)
      prefix  周收盘价前缀和, prefix[i] = sum(closes[:i])
      ma30    已走完各周的 MA30 (rolling(30).mean())
      dates / closes  原始日线日期与收盘价, 用于把「未走完的这一周」替换为当日收盘

    逐日调用 resample 在 5000 只 × 900 天规模下要跑几百万次, 是回测的主要瓶颈;
    这里把与日期无关的部分全部预计算, 单日查询降到 O(log n)。
    """
    lb = int(lookback)
    cache_key = (id(feat), lb)
    hit = _MA30_CACHE.get(cache_key)
    if hit is not None and hit[0] is feat:
        return hit[1]

    cache = {}
    if feat:
        for code, df in feat.items():
            if "date" not in df.columns:
                continue
            close_col = "close" if "close" in df.columns else "adj_close"
            if close_col not in df.columns:
                continue
            open_col = "open" if "open" in df.columns else None
            cols = ["date", close_col] + ([open_col] if open_col else [])
            sub = df[cols].dropna(subset=[close_col])
            if len(sub) < 60:
                continue
            sub = sub.sort_values("date")
            dts = pd.to_datetime(sub["date"])
            vals_arr = sub[close_col].to_numpy(dtype="float64")
            wk = pd.Series(vals_arr, index=dts).resample("W-FRI").last().dropna()
            # 周开盘价 = 该周首个交易日的开盘价, 用于判断「周阳线」(收盘 > 开盘)
            if open_col:
                wk_open = pd.Series(sub[open_col].to_numpy(dtype="float64"), index=dts) \
                    .resample("W-FRI").first()
                wk_open = wk_open.reindex(wk.index)
                open_vals = wk_open.to_numpy(dtype="float64")
            else:
                open_vals = np.full(len(wk), np.nan)
            need = 30 + lb
            if len(wk) < need:
                continue   # 周数不足 → 不参与 MA30 判断 (与原逻辑一致: 放行)
            vals = wk.to_numpy(dtype="float64")
            s = pd.Series(vals)
            cache[code] = {
                "wk_idx": wk.index.values,
                "prefix": np.concatenate(([0.0], np.cumsum(vals))),
                "ma30": s.rolling(30).mean().to_numpy(),
                "ma60": s.rolling(60).mean().to_numpy(),
                "ma120": s.rolling(120).mean().to_numpy(),
                "w_open": open_vals,
                "w_close": vals,
                "dates": dts.to_numpy(dtype="datetime64[ns]"),
                "closes": vals_arr,
                "lb": lb,
            }

    # 全局缓存只保留最新一份, 避免内存堆积
    if len(_MA30_CACHE) >= 3:
        _MA30_CACHE.clear()
    _MA30_CACHE[cache_key] = (feat, cache)
    return cache


def ma30_slope_up(cache: dict, code: str, date, lookback: int = None,
                  completed_only: bool = False) -> bool | None:
    """按日期查周线 MA30 是否向上; None = 数据不足, 不做判断

    默认用当日收盘补齐未走完的当前周; completed_only=True 时只用已完成周K,
    周五当天可确认本周, 周一至周四沿用上周五, 避免周内波动伪造趋势信号。
    """
    item = cache.get(code) if cache else None
    if item is None or date is None:
        return None
    d = pd.Timestamp(date).to_datetime64()
    lb = int(item["lb"] if lookback is None else lookback)
    if completed_only:
        i = int(np.searchsorted(item["wk_idx"], d, side="right")) - 1
        if i < 29 + lb:
            return None
        cur = item["ma30"][i]
        past = item["ma30"][i - lb]
        if not (np.isfinite(cur) and np.isfinite(past)):
            return None
        return bool(cur > past)
    prefix = item["prefix"]
    nwk = len(item["wk_idx"])
    # 周标签是「该周周五」, 当日所在周标签可能晚于当日 → 用第一个 >= 当日的标签
    i = int(np.searchsorted(item["wk_idx"], d, side="left"))
    beyond = i >= nwk
    if beyond:                       # 当日之后该股已无行情 → 用最后一个完整周
        i = nwk - 1
    if i < 29 + lb:
        return None
    cur_sum = prefix[i] - prefix[i - 29]   # 前 29 个完整周的收盘之和
    if beyond:
        cur = (cur_sum + (prefix[i + 1] - prefix[i])) / 30.0
    else:
        di = int(np.searchsorted(item["dates"], d, side="right")) - 1
        if di < 0:
            return None
        close_now = item["closes"][di]
        if not np.isfinite(close_now):
            return None
        cur = (cur_sum + close_now) / 30.0  # 未走完的一周用当日收盘
    past = item["ma30"][i - lb]
    if not np.isfinite(past):
        return None
    return bool(cur > past)


def ma30_rising_weeks(cache: dict, code: str, date, weeks: int) -> bool | None:
    """周K线 MA30 是否连续 weeks 周上升 (建仓趋势确认)

    判定 MA30(t) > MA30(t-1) > ... > MA30(t-weeks), 其中 t 为当前周
    (未走完的一周用当日收盘补齐, 与 ma30_slope_up 口径一致)。
    None = 周线数据不足, 不做判断; weeks<=0 = 不启用该条件。
    """
    weeks = int(weeks or 0)
    if weeks <= 0:
        return None
    item = cache.get(code) if cache else None
    if item is None or date is None:
        return None
    d = pd.Timestamp(date).to_datetime64()
    prefix = item["prefix"]
    nwk = len(item["wk_idx"])
    i = int(np.searchsorted(item["wk_idx"], d, side="left"))
    beyond = i >= nwk
    if beyond:
        i = nwk - 1
    # 需要 ma30[i-1] ... ma30[i-weeks] 均有效 (索引 >= 29), 且当周补齐数据可用
    if i < 29 + weeks:
        return None
    cur_sum = prefix[i] - prefix[i - 29]
    if beyond:
        cur = (cur_sum + (prefix[min(i + 1, len(prefix) - 1)] - prefix[i])) / 30.0
    else:
        di = int(np.searchsorted(item["dates"], d, side="right")) - 1
        if di < 0:
            return None
        close_now = item["closes"][di]
        if not np.isfinite(close_now):
            return None
        cur = (cur_sum + close_now) / 30.0

    ma30 = item["ma30"]
    prev = ma30[i - 1]
    if not (np.isfinite(cur) and np.isfinite(prev)):
        return None
    if cur <= prev:                      # 当周 MA30 未上升
        return False
    for k in range(1, weeks):            # 之前各周同样逐周上升
        a, b = ma30[i - k], ma30[i - k - 1]
        if not (np.isfinite(a) and np.isfinite(b)):
            return None
        if a <= b:
            return False
    return True


def ma30_price_above(cache: dict, code: str, date,
                     completed_only: bool = False) -> bool | None:
    """周K收盘价是否站上同周 MA30; None = 数据不足, 不做判断

    completed_only=True 时只用已走完的周 (与 ma30_slope_up 的 completed_only 同义)。
    用于「趋势修复」判定: 价格重新站上周 MA30 比「MA30 斜率转正」更早确认反弹。
    """
    item = cache.get(code) if cache else None
    if item is None or date is None:
        return None
    d = pd.Timestamp(date).to_datetime64()
    wk_idx = item["wk_idx"]
    ma30 = item["ma30"]
    w_close = item.get("w_close")
    if w_close is None:
        return None
    if completed_only:
        i = int(np.searchsorted(wk_idx, d, side="right")) - 1
        if i < 29:
            return None
        ma, px = ma30[i], w_close[i]
        if not (np.isfinite(ma) and np.isfinite(px)):
            return None
        return bool(px > ma)
    i = int(np.searchsorted(wk_idx, d, side="left"))
    nwk = len(wk_idx)
    if i >= nwk:                     # 当日之后无行情 → 用最后一个完整周
        i = nwk - 1
    if i < 29:
        return None
    ma = ma30[i]
    # 未走完的一周用当日收盘补齐 (与 ma30_slope_up 口径一致)
    di = int(np.searchsorted(item["dates"], d, side="right")) - 1
    if di < 0:
        return None
    px = item["closes"][di]
    if not (np.isfinite(ma) and np.isfinite(px)):
        return None
    return bool(px > ma)


def ma30_close_below(cache: dict, code: str, date,
                     completed_only: bool = False) -> bool | None:
    """周K收盘价是否跌破同周 MA30 (与 ma30_price_above 互为反向, 数据不足返回 None)"""
    r = ma30_price_above(cache, code, date, completed_only=completed_only)
    return None if r is None else (not r)


def weekly_bull_weeks(cache: dict, code: str, date, weeks: int = 2) -> bool | None:
    """最近 weeks 个「已走完的周」是否都是阳线 (周收盘 > 周开盘)

    用于建仓确认: 周 MA30 由降转升后, 还需连续阳线证明上涨趋势真实。
    None = 数据不足/缺开盘价, 不做判断 (放行); weeks<=0 = 不启用。
    """
    weeks = int(weeks or 0)
    if weeks <= 0:
        return None
    item = cache.get(code) if cache else None
    if item is None or date is None:
        return None
    w_open = item.get("w_open")
    w_close = item.get("w_close")
    if w_open is None or w_close is None:
        return None
    d = pd.Timestamp(date).to_datetime64()
    nwk = len(item["wk_idx"])
    i = int(np.searchsorted(item["wk_idx"], d, side="left"))
    if i >= nwk:
        i = nwk                      # 当日之后无行情 → 全部周都已走完
    if i < weeks:
        return None
    for k in range(1, weeks + 1):
        o, c = w_open[i - k], w_close[i - k]
        if not (np.isfinite(o) and np.isfinite(c)):
            return None
        if c <= o:
            return False
    return True


def weekly_ma30_premium(cache: dict, code: str, date) -> float | None:
    """最新价相对周线 MA30 的溢价率 (最新价/MA30 - 1); None = 数据不足

    用于「不追高」: 价格已远离 MA30 时不建仓, 避免买在阶段高点。
    """
    item = cache.get(code) if cache else None
    if item is None or date is None:
        return None
    d = pd.Timestamp(date).to_datetime64()
    prefix = item["prefix"]
    nwk = len(item["wk_idx"])
    i = int(np.searchsorted(item["wk_idx"], d, side="left"))
    beyond = i >= nwk
    if beyond:
        i = nwk - 1
    if i < 29:
        return None
    cur_sum = prefix[i] - prefix[i - 29]
    if beyond:
        cur = (cur_sum + (prefix[min(i + 1, len(prefix) - 1)] - prefix[i])) / 30.0
        di = len(item["closes"]) - 1
    else:
        di = int(np.searchsorted(item["dates"], d, side="right")) - 1
        if di < 0:
            return None
        close_now = item["closes"][di]
        if not np.isfinite(close_now):
            return None
        cur = (cur_sum + close_now) / 30.0
    last = item["closes"][di]
    if not (np.isfinite(cur) and np.isfinite(last)) or cur <= 0:
        return None
    return float(last / cur - 1.0)


def weekly_long_trend_ok(cache: dict, code: str, date) -> bool | None:
    """长期趋势确认: 价格站上最长可用周均线(优先 MA120, 不足降级 MA60),
    且周 MA30 在长期均线之上 (多头排列雏形)

    用于建仓确认: 只在「长期向上」的趋势中建仓, 过滤下跌趋势中的死猫反弹。
    返回 None = 周线不足 60 周 (连 MA60 都没有), 数据不足放行;
         True  = 价格 > 长均线 且 MA30 > 长均线;
         False = 价格在长均线下方 / MA30 在长均线下方 (长期趋势向下, 不建仓)。
    """
    item = cache.get(code) if cache else None
    if item is None or date is None:
        return None
    wk_idx = item.get("wk_idx")
    w_close = item.get("w_close")
    ma30 = item.get("ma30")
    ma60 = item.get("ma60")
    ma120 = item.get("ma120")
    if wk_idx is None or w_close is None or ma60 is None:
        return None
    d = pd.Timestamp(date).to_datetime64()
    nwk = len(wk_idx)
    i = int(np.searchsorted(wk_idx, d, side="left"))
    if i >= nwk:
        i = nwk - 1
    if i < 0:
        return None
    # 最长可用周均线: 优先 MA120, 其次 MA60
    long_ma = None
    if ma120 is not None and i < len(ma120) and np.isfinite(ma120[i]):
        long_ma = float(ma120[i])
    elif i < len(ma60) and np.isfinite(ma60[i]):
        long_ma = float(ma60[i])
    if long_ma is None or long_ma <= 0:
        return None                       # 不足 60 周, 放行
    px = float(w_close[i])
    if not np.isfinite(px):
        return None
    above_long = px > long_ma
    # 短期均线在长期均线之上 = 多头排列雏形 (趋势向上的佐证)
    ma30_ok = True
    if ma30 is not None and i < len(ma30) and np.isfinite(ma30[i]):
        ma30_ok = float(ma30[i]) > long_ma
    return bool(above_long and ma30_ok)


_STATIC_META_CACHE = {}

# 全市场过滤器预计算缓存, 键 (id(feat), ma30_lb):
#   gem_arr[N]: bool, True=创业板/科创板, 一次性构建
#   first_date_years_arr[N]: float, 每只标的上市首日距今的年数 (以某个基准日计算)
#   ma30_up_mat[D,N]: bool, 每日每只标的 MA30 是否向上 (None=缺周线不足)
# 构建一次, 逐日过滤退化为取一行掩码, 无 Python 循环
_FILTER_PRE_CACHE = {}



