# -*- coding: utf-8 -*-
"""从 backtest_engine.py 自动拆出的模块 (重构 v1.0.0)"""
import pandas as pd
import numpy as np
import os

from datetime import datetime, timedelta
from concurrent.futures import ThreadPoolExecutor, as_completed
import price_limits

from .strategies import select_smallcap_rotation, select_momentum
from .barindex import CrossSection
from .factors import _etf_name_map, is_overseas_etf
from .ma30 import (ma30_slope_up, ma30_rising_weeks, ma30_price_above,
                   _filter_bad_fundamentals, dividend_years_asof)
from .strategy_base import _entry_confirm_ok

"""股票池 / ETF 池过滤 + 高级选股 (select_market_cap / select_etf)"""


_STATIC_META_CACHE = {}

def _be():
    """兼容层: 测试 mock.patch.object(backtest_engine, ...) 打桩 ma30 辅助函数时,
    调用必须经 backtest_engine 命名空间解析 (拆分前单模块即如此解析)."""
    import backtest_engine
    return backtest_engine



def static_meta(feat: dict) -> dict:
    """每只标的的静态属性: (六位代码, 上市首日)

    逐日全市场过滤时, 原实现每次都执行 feat[code]["date"].iloc[0] 取上市日,
    单次约 40 µs, 5000 只 × 900 天约占过滤耗时的 44%。这里按 feat 缓存一次。
    """
    if not feat:
        return {}
    key = id(feat)
    hit = _STATIC_META_CACHE.get(key)
    if hit is not None and hit[0] is feat:
        return hit[1]
    meta = {}
    for code, df in feat.items():
        pure = code[2:] if code.startswith(("sh", "sz")) else code
        try:
            first = df["date"].iloc[0]
        except Exception:
            continue
        meta[code] = (pure, first)
    _STATIC_META_CACHE.clear()          # 只留最新一份, 避免内存堆积
    _STATIC_META_CACHE[key] = (feat, meta)
    return meta


def _filter_market_cap_universe(snap, feat: dict = None, date=None,
                                cap_min: float = 15.0, cap_max: float = 200.0,
                                min_listed_years: float = 3.0,
                                exclude_st: bool = True,
                                exclude_ocf_diverge: bool = True,
                                exclude_nonop_profit: bool = True,
                                exclude_no_dividend: bool = True,
                                dividend_years: int = 3,
                                f_map: dict = None, div_map: dict = None,
                                ma30_up_only: bool = True,
                                ma30_lookback: int = 5,
                                ma30_entry_weeks: int = 0,
                                ma30_cache: dict = None,
                                pool_type: str = "stock",
                                etf_mom_days: int = 60,
                                etf_min_amount: float = 0.5,
                                etf_min_history: int = 120,
                                premium_map: dict = None,
                                flow_map: dict = None,
                                premium_cap: float = 0.0,
                                flow_min: float | None = None,
                                market_ok: bool | None = None,
                                max_dd_threshold: float = 0.30,
                                require_ma60_up: bool = True,
                                ret20_min: float = 0.0,
                                ret60_min: float = 0.0,
                                overseas_only: bool = False,
                                reentry_codes=None,
                                reentry_price_mode: bool = False) -> list:
    """
    标的池过滤 (股票池 / ETF 池共用入口, pool_type 分流):
    - stock: 市值区间 + 上市年限 + 财务/分红剔除 + 周K MA30 上升, 按市值升序
      (显式排除 ETF/LOF: 场内基金 outstanding_share 缺失, cap_yi=0 会混进小市值池)
    - etf: 无财务/分红/市值过滤, 按「近 N 日涨幅」降序排名,
      并叠加 20 日均成交额流动性门槛 + 最少K线长度 + 周K MA30 趋势确认
      + 2026-11-20 新增: 最大回撤 < 30% / MA60 上行 / 多周期动量非负

    CrossSection 输入走向量化快路径 (numpy 掩码); 普通 dict 输入走回退路径。
    """
    if pool_type == "etf":
        return _filter_etf_universe(
            snap, feat=feat, date=date, mom_days=etf_mom_days,
            min_amount=etf_min_amount, min_history=etf_min_history,
            ma30_up_only=ma30_up_only, ma30_lookback=ma30_lookback,
            ma30_entry_weeks=ma30_entry_weeks, ma30_cache=ma30_cache,
            premium_map=premium_map, flow_map=flow_map,
            premium_cap=premium_cap, flow_min=flow_min, market_ok=market_ok,
            max_dd_threshold=max_dd_threshold, require_ma60_up=require_ma60_up,
            ret20_min=ret20_min, ret60_min=ret60_min,
            overseas_only=overseas_only, reentry_codes=reentry_codes,
            reentry_price_mode=reentry_price_mode)

    # --- CrossSection 向量化快路径 ---
    if isinstance(snap, CrossSection):
        return _filter_crosssection_vec(
            snap, feat, date, cap_min, cap_max, min_listed_years,
            exclude_st, exclude_ocf_diverge, exclude_nonop_profit,
            exclude_no_dividend, dividend_years, f_map, div_map,
            ma30_up_only, ma30_lookback, ma30_entry_weeks, ma30_cache)

    # --- dict 输入: 原逐标的逻辑 (回退) ---
    any_fund_filter = exclude_st or exclude_ocf_diverge or exclude_nonop_profit
    if exclude_no_dividend and div_map is None:
        div_map = dividend_years_asof(str(date)[:10] if date is not None else None)
    if exclude_no_dividend and not div_map:
        exclude_no_dividend = False
    sel_year = pd.Timestamp(date).year if date is not None else None

    meta = static_meta(feat)
    date_ts = pd.Timestamp(date) if date is not None else None

    candidates = []
    for code, row in snap.items():
        pure, first_date = meta.get(code, (None, None))
        if pure is None:
            pure = code[2:] if code.startswith(("sh", "sz")) else code
        if pure.startswith(("30", "688")):
            continue
        # 股票池显式排除场内基金 (ETF/LOF 无市值数据, 不能进小市值排序)
        if price_limits.is_etf(code):
            continue
        mc = row.get("cap_yi", np.nan)
        if np.isnan(mc) or mc <= 0 or mc < cap_min or mc > cap_max:
            continue
        if first_date is not None and date_ts is not None:
            if (date_ts - first_date).days / 365.25 < min_listed_years:
                continue
        elif feat and code in feat:
            if len(feat[code]) < int(min_listed_years * 250):
                continue
        if any_fund_filter:
            f = (f_map or {}).get(code) or row.get("_f")
            reason = _filter_bad_fundamentals(
                f, exclude_st=exclude_st, exclude_ocf_diverge=exclude_ocf_diverge,
                exclude_nonop_profit=exclude_nonop_profit)
            if reason:
                continue
        if exclude_no_dividend:
            ys = div_map.get(code, ())
            y = sel_year or datetime.now().year
            if not any((y - k) in range(0, int(dividend_years) + 1) for k in ys):
                continue
        if ma30_up_only and ma30_cache is not None and date is not None:
            if _be().ma30_slope_up(ma30_cache, code, date) is False:
                continue
            if ma30_entry_weeks and _be().ma30_rising_weeks(
                    ma30_cache, code, date, ma30_entry_weeks) is False:
                continue
        elif ma30_up_only and feat and code in feat:
            df = feat[code]
            close_col = "close" if "close" in df.columns else "adj_close"
            sub = df[["date", close_col]].dropna().copy()
            sub["date"] = pd.to_datetime(sub["date"])
            if date is not None:
                sub = sub[sub["date"] <= pd.Timestamp(date)]
            if len(sub) >= 5:
                wk = sub.sort_values("date").set_index("date")[close_col] \
                         .resample("W-FRI").last().dropna().values
                if len(wk) >= 30 + ma30_lookback:
                    ma30_now = wk[-30:].mean()
                    ma30_past = wk[-30 - ma30_lookback:-ma30_lookback].mean()
                    if ma30_now <= ma30_past:
                        continue
                if ma30_entry_weeks and len(wk) >= 30 + ma30_entry_weeks:
                    # 连续 N 周周K MA30 逐周上升 (建仓趋势确认)
                    seq = [wk[len(wk) - 30 - k:len(wk) - k].mean()
                           for k in range(0, ma30_entry_weeks + 1)]
                    if any(seq[k] <= seq[k + 1] for k in range(ma30_entry_weeks)):
                        continue
        candidates.append((code, mc))
    candidates.sort(key=lambda x: x[1])
    return [c[0] for c in candidates]


def _filter_crosssection_vec(cs: "CrossSection", feat, date,
                              cap_min, cap_max, min_listed_years,
                              exclude_st, exclude_ocf_diverge, exclude_nonop_profit,
                              exclude_no_dividend, dividend_years, f_map, div_map,
                              ma30_up_only, ma30_lookback, ma30_entry_weeks,
                              ma30_cache) -> list:
    """CrossSection 输入的向量化过滤版本 (直接 numpy 掩码, 零 dict 构造)

    预构建静态过滤器 (gem, first_dates) + MA30 日频布尔矩阵, 逐日过滤退化为
    一行掩码运算 (numpy 一次), 5000 × 900 天从 90ms/day 降到 1ms/day。
    """
    codes = cs._codes[cs._jmask]  # np.array[str]
    N = len(codes)
    if N == 0:
        return []

    # --- 市值范围 (numpy 掩码, 零 Python 循环) ---
    cap = cs.col("cap_yi")
    mask = np.isfinite(cap) & (cap > 0) & (cap >= cap_min) & (cap <= cap_max)

    # --- 创业板/科创板 (BarIndex 预构建) ---
    gem = cs.static_filter("gem")
    if gem is not None:
        mask &= ~gem

    # --- 场内基金 (ETF/LOF) 不进股票池 ---
    etf = cs.static_filter("etf")
    if etf is not None:
        mask &= ~etf

    # --- 上市年限 (BarIndex 预构建 first_dates, 直接 numpy 比较) ---
    if mask.any():
        first_dates = cs.static_filter("first_date")
        date_ts = pd.Timestamp(date) if date is not None else None
        if first_dates is not None and date_ts is not None:
            dt = np.datetime64(date_ts.to_datetime64())
            age_days = (dt - first_dates).astype("timedelta64[D]").astype(float)
            mask &= ~((age_days < min_listed_years * 365.25) & np.isfinite(age_days))

    # --- MA30 上升 (预构建日频矩阵, 取一行掩码) ---
    if ma30_up_only and ma30_cache is not None and date is not None and mask.any():
        ma30_mat = _get_ma30_up_matrix(cs._bar_index, ma30_cache, ma30_lookback,
                                       ma30_entry_weeks)
        if ma30_mat is not None:
            row_idx = cs._i
            if 0 <= row_idx < ma30_mat.shape[0]:
                mask &= ma30_mat[row_idx, cs._jmask]

    # --- 按市值从小到大排序 ---
    if not mask.any():
        return []
    sort_cap = np.where(mask, cap, np.inf)
    order = np.argsort(sort_cap, kind="stable")
    picked = order[mask[order]]
    return [codes[j] for j in picked]


def _filter_etf_universe(snap, feat: dict = None, date=None,
                         mom_days: int = 60, min_amount: float = 0.5,
                         min_history: int = 120,
                         ma30_up_only: bool = True, ma30_lookback: int = 5,
                         ma30_entry_weeks: int = 0, ma30_cache: dict = None,
                         premium_map: dict = None, flow_map: dict = None,
                         premium_cap: float = 0.0,
                         flow_min: float | None = None,
                         market_ok: bool | None = None,
                         max_dd_threshold: float = 0.30,
                         require_ma60_up: bool = True,
                         ret20_min: float = 0.0,
                         ret60_min: float = 0.0,
                         overseas_only: bool = False,
                         reentry_codes=None,
                         reentry_price_mode: bool = False) -> list:
    """ETF 池筛选: 中长期向上趋势 + 低回撤 + 多周期动量排名

    排名权重: 短期(20/60日) 20% + 120日 30% + 250日 50%, 缺失因子按可得权重归一化。
    reentry_codes 为此前止损的标的: 周K MA30 重新向上即可回补, 跳过新建仓四重门槛。

    新增 (2026-11-20) 优质标的过滤:
      9.  历史最大回撤: 近 250 日最大回撤 < max_dd_threshold (默认 30%)
      10. 中长期趋势: 收盘价站上 MA60 且 MA60 斜率 > 0 (持续上行)
      11. 多周期动量: ret_20 >= ret20_min 且 ret_60 >= ret60_min (默认都 >= 0)
      叠加在原有的流动性/数据长度/MA30/溢价/资金流过滤之上。

    与股票池的差异 (ETF 没有财务/分红/市值/换手/ST 概念):
      1. 只保留场内基金 (price_limits.is_etf)
      2. 流动性: 近 20 日日均成交额 >= min_amount 亿元 (ETF 无市值, 用成交额代替)
      3. 数据长度: 上市/有行情 >= min_history 根K线 (新 ETF 数据不足不参与排序)
      4. 趋势: 周K MA30 向上 (+ 可选连续 N 周上升的建仓确认), 复用股票池的预计算矩阵
      5. 按短期20% + 120日30% + 250日50% 的多周期动量加权分排序
      6. 溢价过滤: 当日溢价率 > premium_cap(%) 剔除 (QDII 溢价回落是主要亏损源)
      7. 资金流: 近 5 日净申购/规模 < flow_min(%) 剔除
      8. 市场级风控: market_ok=False (全市场 ETF 资金持续净流出) 时返回空池 → 触发清仓

    说明: 溢价/资金流数据缺失 (未同步或历史不可得) 时视为「无信号」, 不剔除标的,
    避免接入初期把整个池子误删; market_ok=None 同样视为不拦截。
    """
    if market_ok is False:
        return []
    reentry_codes = set(reentry_codes or ())
    mom_col = f"ret_{int(mom_days)}"
    mom_weights = {int(mom_days): 0.20, 120: 0.30, 250: 0.50}
    if isinstance(snap, CrossSection):
        codes = snap._codes[snap._jmask]
        if len(codes) == 0:
            return []
        etf = snap.static_filter("etf")
        if etf is None:
            return []
        mask = etf.copy()

        # 选品范围: 只做跨境(外盘)ETF, 并剔除港股系 (恒生/港股通/H股/中概等)
        if overseas_only:
            ovs = snap.static_filter("etf_overseas")
            if ovs is not None and ovs.any():
                mask &= ovs

        amt = snap.col("amount_ma20")
        mask &= np.isfinite(amt) & (amt >= float(min_amount) * 1e8)

        weighted = np.zeros(len(codes), dtype=float)
        weight_sum = np.zeros(len(codes), dtype=float)
        for days, weight in mom_weights.items():
            value = snap.col(f"ret_{days}")
            valid = np.isfinite(value)
            weighted += np.where(valid, value * weight, 0.0)
            weight_sum += np.where(valid, weight, 0.0)
        ret = np.where(weight_sum > 0, weighted / np.maximum(weight_sum, 1e-12), np.nan)
        fallback = snap.col(mom_col)       # 兼容旧因子缓存
        use_fallback = ~np.isfinite(ret) & np.isfinite(fallback)
        ret[use_fallback] = fallback[use_fallback]
        mask &= np.isfinite(ret)

        # 溢价 / 资金流 (仅在有数据的标的上生效)
        if premium_cap and premium_cap > 0 and premium_map:
            pv = np.array([premium_map.get(c, np.nan) for c in codes], dtype=float)
            mask &= ~(np.isfinite(pv) & (pv > float(premium_cap)))
        if flow_min is not None and flow_map:
            fv = np.array([flow_map.get(c, np.nan) for c in codes], dtype=float)
            mask &= ~(np.isfinite(fv) & (fv < float(flow_min)))

        date_ts = pd.Timestamp(date) if date is not None else None
        first_dates = snap.static_filter("first_date")
        if first_dates is not None and date_ts is not None:
            dt = np.datetime64(date_ts.to_datetime64())
            age_days = (dt - first_dates).astype("timedelta64[D]").astype(float)
            # 交易日数量约等于日历天数 × 250/365
            approx_bars = age_days * 250.0 / 365.0
            mask &= ~((approx_bars < int(min_history)) & np.isfinite(approx_bars))

        if ma30_up_only and ma30_cache is not None and date is not None and mask.any():
            # 新标的沿用当前周严格门槛; 止损回补与止损退出统一只用完整周K
            strict_mat = _get_ma30_up_matrix(snap._bar_index, ma30_cache,
                                             ma30_lookback, ma30_entry_weeks,
                                             allow_insufficient=True)
            if strict_mat is not None and 0 <= snap._i < strict_mat.shape[0]:
                ma30_ok = strict_mat[snap._i, snap._jmask]
                if reentry_codes:
                    if reentry_price_mode:
                        # 价格口径: 收盘重新站上周 MA30 即视为趋势修复
                        reentry_mat = _get_ma30_price_matrix(
                            snap._bar_index, ma30_cache, completed_only=True)
                    else:
                        reentry_mat = _get_ma30_up_matrix(
                            snap._bar_index, ma30_cache, ma30_lookback, 0,
                            completed_only=True)
                    if reentry_mat is not None:
                        is_reentry = np.array([c in reentry_codes for c in codes], dtype=bool)
                        ma30_ok = np.where(is_reentry, reentry_mat[snap._i, snap._jmask], ma30_ok)
                mask &= ma30_ok

        # 止损再入场只要求周K MA30 斜率修复; 以下新建仓趋势过滤不得再次拦截
        is_reentry = np.array([c in reentry_codes for c in codes], dtype=bool)

        # 中长期趋势: 站上 MA60 且 MA60 斜率 > 0 (因子缺失时不拦截, 避免次新ETF误杀)
        if require_ma60_up:
            above60 = snap.col("above_ma60")
            slope = snap.col("ma60_slope")
            above_ok = (above60 == 1) | ~np.isfinite(above60)
            slope_ok = (np.isfinite(slope) & (slope > 0)) | ~np.isfinite(slope)
            mask &= is_reentry | (above_ok & slope_ok)

        # 近 250 日最大回撤 < 阈值 (max_dd_250 为负值, 如 -0.25; 缺失不拦截)
        if max_dd_threshold is not None:
            mdd = snap.col("max_dd_250")
            mask &= is_reentry | (np.isfinite(mdd) & (mdd > -float(max_dd_threshold))) | ~np.isfinite(mdd)

        # 多周期动量: ret_20 / ret_60 不低于各自阈值 (缺失不拦截)
        r20 = snap.col("ret_20")
        r60 = snap.col("ret_60")
        mask &= is_reentry | (np.isfinite(r20) & (r20 >= float(ret20_min))) | ~np.isfinite(r20)
        mask &= is_reentry | (np.isfinite(r60) & (r60 >= float(ret60_min))) | ~np.isfinite(r60)

        if not mask.any():
            return []
        sort_ret = np.where(mask, ret, -np.inf)
        order = np.argsort(-sort_ret, kind="stable")
        picked = [codes[j] for j in order[mask[order]]]
        # 建仓确认 (连续阳线 + 长趋势 + 不追高): 止损再入场豁免, 不影响存量调仓
        if ma30_cache is not None and date is not None:
            picked = [c for c in picked
                      if c in reentry_codes or _be()._entry_confirm_ok(ma30_cache, c, date)]
        return picked

    # --- dict 回退路径 ---
    date_ts = pd.Timestamp(date) if date is not None else None
    names = _etf_name_map() if overseas_only else {}
    out = []
    for code, row in snap.items():
        if not price_limits.is_etf(code):
            continue
        if overseas_only and names and not is_overseas_etf(names.get(code, "")):
            continue
        amt = row.get("amount_ma20", np.nan)
        if not np.isfinite(amt) or amt < float(min_amount) * 1e8:
            continue
        weighted = 0.0
        weight_sum = 0.0
        for days, weight in mom_weights.items():
            value = row.get(f"ret_{days}", np.nan)
            if np.isfinite(value):
                weighted += float(value) * weight
                weight_sum += weight
        r = weighted / weight_sum if weight_sum > 0 else row.get(mom_col, np.nan)
        if not np.isfinite(r):
            continue
        if premium_cap and premium_cap > 0 and premium_map:
            pv = premium_map.get(code)
            if pv is not None and float(pv) > float(premium_cap):
                continue
        if flow_min is not None and flow_map:
            fv = flow_map.get(code)
            if fv is not None and float(fv) < float(flow_min):
                continue
        if feat and code in feat and date_ts is not None:
            df = feat[code]
            if int((df["date"] <= date_ts).sum()) < int(min_history):
                continue
        is_reentry = code in reentry_codes
        if ma30_up_only and ma30_cache is not None and date is not None:
            if is_reentry and reentry_price_mode:
                if _be().ma30_price_above(ma30_cache, code, date,
                                    completed_only=True) is False:
                    continue
            elif _be().ma30_slope_up(ma30_cache, code, date,
                               completed_only=is_reentry) is False:
                continue
            if not is_reentry and ma30_entry_weeks and _be().ma30_rising_weeks(
                    ma30_cache, code, date, ma30_entry_weeks) is False:
                continue
            # 新建仓确认: 连续阳线 + 长趋势 + 不追高; 止损再入场豁免
            if not is_reentry and not _be()._entry_confirm_ok(ma30_cache, code, date):
                continue
        # 止损再入场只要求周K MA30 斜率修复; 以下过滤器仅用于新建仓
        if not is_reentry:
            # 中长期趋势: 站上 MA60 且 MA60 斜率 > 0 (因子缺失时不拦截)
            if require_ma60_up:
                above = row.get("above_ma60")
                if above is not None and above != 1:
                    continue
                slope = row.get("ma60_slope", np.nan)
                if np.isfinite(slope) and slope <= 0:
                    continue
            # 近 250 日最大回撤 < 阈值 (缺失不拦截)
            if max_dd_threshold is not None:
                mdd = row.get("max_dd_250", np.nan)
                if np.isfinite(mdd) and mdd <= -float(max_dd_threshold):
                    continue
            # 多周期动量 (缺失不拦截)
            r20 = row.get("ret_20", np.nan)
            r60 = row.get("ret_60", np.nan)
            if np.isfinite(r20) and r20 < float(ret20_min):
                continue
            if np.isfinite(r60) and r60 < float(ret60_min):
                continue
        out.append((code, float(r)))
    out.sort(key=lambda x: x[1], reverse=True)
    return [c for c, _ in out]


def _get_ma30_up_matrix(bar_index, ma30_cache, lookback,
                        weeks: int = 0, completed_only: bool = False,
                        allow_insufficient: bool = False) -> np.ndarray | None:
    """预构建 [D, N] 布尔矩阵, 记录每日每只标的 MA30 是否向上

    严格对齐 ma30_slope_up 的逐日口径 (含未走完一周用当日收盘补齐、beyond 边界等),
    构建一次 ~1s (5000×900), 之后逐日过滤只是取一行布尔数组, 无 Python 循环。
    weeks>0 时额外要求 MA30 连续 weeks 周逐周上升 (建仓趋势确认)。
    缓存挂在 bar_index 实例上, 生命周期与 bar_index 一致。
    """
    if bar_index is None:
        return None
    weeks = int(weeks or 0)
    cache_attr = (f"_ma30_up_mat_{lookback}_{weeks}_"
                  f"{int(completed_only)}_{int(allow_insufficient)}")
    mat = getattr(bar_index, cache_attr, None)
    if mat is not None:
        return mat

    dates_arr = bar_index.all_dates.to_numpy(dtype="datetime64[ns]")
    D = len(dates_arr)
    codes = bar_index._codes
    N = len(codes)
    mat = np.full((D, N), allow_insufficient, dtype=bool)

    for j, code in enumerate(codes):
        item = ma30_cache.get(code) if ma30_cache else None
        if item is None:
            continue
        lb = int(item["lb"] if lookback is None else lookback)
        prefix = item["prefix"]
        wk_idx = item["wk_idx"]
        closes = item["closes"]
        dates_ns = item["dates"]
        nwk = len(wk_idx)
        ma30 = item["ma30"]

        if completed_only:
            # 周一至周四沿用上周五; 周五收盘后才确认当周, 与单标的 ma30_slope_up 一致
            wi = np.searchsorted(wk_idx, dates_arr, side="right") - 1
            valid = wi >= (29 + max(lb, weeks))
            cur = np.full(D, np.nan)
            past = np.full(D, np.nan)
            cur[valid] = ma30[wi[valid]]
            past_idx = wi - lb
            past[valid] = ma30[past_idx[valid]]
            known = valid & np.isfinite(cur) & np.isfinite(past)
            mask_j = known & (cur > past)
            for k in range(weeks):
                ok = valid & (wi - k - 1 >= 0)
                rising = np.zeros(D, dtype=bool)
                rising[ok] = ma30[wi[ok] - k] > ma30[wi[ok] - k - 1]
                mask_j &= rising
            mat[:, j] = mask_j | ~known if allow_insufficient else mask_j
            continue

        # --- 逐日查找 ---
        wi = np.searchsorted(wk_idx, dates_arr, side="left")  # 第一个 wk_idx >= date
        beyond = wi >= nwk
        wi_eff = np.where(beyond, nwk - 1, wi)

        # 有效日期: 有足够的历史 (i >= 29 + max(lookback, 连续上升周数))
        valid = wi_eff >= (29 + max(lb, weeks))

        if not valid.any():
            continue

        # cur_sum = prefix[i] - prefix[i-29]  (周 i-29..i-1 总和, 29 个完整周)
        wi_29 = np.maximum(wi_eff - 29, 0)
        cur_sum = prefix[wi_eff] - prefix[wi_29]
        # 当 wi_eff - 29 < 0 时 prefix[0] 是 0, prefix[wi_eff] - 0 不对 —— 但这种情况 valid=False 已排除

        # 当前周收盘: beyond 时用完整周收盘, 否则用当日收盘补齐
        di = np.searchsorted(dates_ns, dates_arr, side="right") - 1
        di = np.clip(di, 0, len(closes) - 1)
        close_now = closes[di].astype(np.float64)

        # beyond=True: wk_idx[wi+1] 是下一周的周五, prefix[wi+1] - prefix[wi] 是当前完整周收盘
        wi_next = np.minimum(wi_eff + 1, len(prefix) - 1)
        cur = np.where(
            beyond,
            (cur_sum + (prefix[wi_next] - prefix[wi_eff])) / 30.0,
            (cur_sum + close_now) / 30.0,
        )

        # past: ma30[i - lb], 需要 valid 范围内
        past_idx = wi_eff - lb
        past = np.full(D, np.nan)
        in_range = past_idx >= 0
        past[in_range] = ma30[past_idx[in_range]]

        known = valid & np.isfinite(cur) & np.isfinite(past)
        mask_j = known & (cur > past)

        # --- 连续 weeks 周逐周上升: MA30(t) > MA30(t-1) > ... > MA30(t-weeks) ---
        if weeks > 0:
            def _lookup(offset):
                idx = wi_eff - offset
                arr = np.full(D, np.nan)
                ok = idx >= 0
                arr[ok] = ma30[idx[ok]]
                return arr

            prev = _lookup(1)
            mask_j &= np.isfinite(prev) & (cur > prev)
            for k in range(1, weeks):
                a, b = _lookup(k), _lookup(k + 1)
                mask_j &= np.isfinite(a) & np.isfinite(b) & (a > b)

        mat[:, j] = mask_j | ~known if allow_insufficient else mask_j

    setattr(bar_index, cache_attr, mat)
    return mat


def _get_ma30_price_matrix(bar_index, ma30_cache,
                           completed_only: bool = True) -> np.ndarray | None:
    """预构建 [D, N] 布尔矩阵: 当日(或已走完的最近一周)周收盘是否站上周 MA30

    与 ma30_price_above 同口径, 供 ETF 池向量化路径判断「止损后再入场」。
    """
    if bar_index is None:
        return None
    cache_attr = f"_ma30_price_mat_{int(completed_only)}"
    mat = getattr(bar_index, cache_attr, None)
    if mat is not None:
        return mat
    dates_arr = bar_index.all_dates.to_numpy(dtype="datetime64[ns]")
    codes = bar_index._codes
    mat = np.zeros((len(dates_arr), len(codes)), dtype=bool)
    for j, code in enumerate(codes):
        item = ma30_cache.get(code) if ma30_cache else None
        if item is None:
            continue
        wk_idx, ma30, w_close = item["wk_idx"], item["ma30"], item.get("w_close")
        if w_close is None:
            continue
        if completed_only:
            wi = np.searchsorted(wk_idx, dates_arr, side="right") - 1
        else:
            wi = np.searchsorted(wk_idx, dates_arr, side="left")
            wi = np.minimum(np.where(wi >= len(wk_idx), len(wk_idx) - 1, wi),
                            len(wk_idx) - 1)
        valid = wi >= 29
        idx = np.clip(wi, 0, len(wk_idx) - 1)
        px = w_close[idx].astype(np.float64)
        ma = ma30[idx].astype(np.float64)
        mat[:, j] = valid & np.isfinite(px) & np.isfinite(ma) & (px > ma)
    setattr(bar_index, cache_attr, mat)
    return mat


def select_market_cap(snap: dict, top_n: int = 3,
                      cap_min: float = 15.0, cap_max: float = 200.0,
                      min_listed_years: float = 3.0,
                      exclude_st: bool = True,
                      exclude_ocf_diverge: bool = True,
                      exclude_nonop_profit: bool = True,
                      exclude_no_dividend: bool = True,
                      dividend_years: int = 3) -> list:
    """函数式市值选股 (给今日选股/快速回测用)
    财务上下文: 读行内 _f (由 get_today_picks 注入); 分红上下文按截面日期加载
    """
    # 截面日期: 函数式路径读行内 _sel_date (FunctionStrategyAdapter 注入),
    # 今日选股路径读真实 date 列; 都没有 → 最新数据兜底
    snap_date = None
    for row in snap.values():
        d = row.get("_sel_date") or row.get("date")
        if d is not None:
            snap_date = pd.Timestamp(d)
            break
    pool = _filter_market_cap_universe(
        snap, cap_min=cap_min, cap_max=cap_max,
        min_listed_years=min_listed_years,
        exclude_st=exclude_st, exclude_ocf_diverge=exclude_ocf_diverge,
        exclude_nonop_profit=exclude_nonop_profit,
        exclude_no_dividend=exclude_no_dividend,
        dividend_years=dividend_years,
        div_map=dividend_years_asof(str(snap_date)[:10] if snap_date is not None else None),
        f_map=None, date=snap_date)
    return pool[:top_n]


def select_etf(snap: dict, top_n: int = 5,
               mom_days: int = 60, min_amount: float = 0.5,
               min_history: int = 120,
               max_dd_threshold: float = 0.30,
               require_ma60_up: bool = True,
               ret20_min: float = 0.0, ret60_min: float = 0.0,
               overseas_only: bool = True) -> list:
    """函数式 ETF 选股 (给今日选股用)

    复用 _filter_etf_universe 的全部过滤: 流动性 / 数据长度 / 周K MA30 /
    溢价 / 资金流 / 最大回撤 / MA60上行 / 多周期动量, 再按近 mom_days 日涨幅降序。
    注意: 今日选股路径 ma30_cache 为 None, 周K MA30 过滤自动跳过 (不拦截)。
    """
    snap_date = None
    for row in snap.values():
        d = row.get("_sel_date") or row.get("date")
        if d is not None:
            snap_date = pd.Timestamp(d)
            break
    pool = _filter_etf_universe(
        snap, date=snap_date, mom_days=mom_days,
        min_amount=min_amount, min_history=min_history,
        max_dd_threshold=max_dd_threshold,
        require_ma60_up=require_ma60_up,
        ret20_min=ret20_min, ret60_min=ret60_min,
        overseas_only=overseas_only)
    return pool[:top_n]


STRATEGIES = {
    "小市值轮动·戴维斯双击": select_smallcap_rotation,
    "动量+均线+小市值": select_momentum,
    "市值策略": select_market_cap,   # 函数式 (给今日选股/快速回测)
    "ETF策略": select_etf,           # 函数式 (给今日选股)
}


# ==================== 事件驱动回测引擎 ====================

