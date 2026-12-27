# -*- coding: utf-8 -*-
"""涨停前择时 ML · 数据集构建 (从 zt_ml_tb.py 拆分, 行为不变)

build(): 读研究库行情 → 域过滤 → 标签 (三重障碍/连续) → 特征 → 落 parquet。
训练辅助 (_purge_days/_train_cutoff/_lgb_train_valid) 与状态写入 (_status) 同居。
"""
from __future__ import annotations

import json
import os
import sqlite3
import time

import numpy as np
import pandas as pd

from .config import (DB, OUT_DIR, DATA_PARQ, STATUS, FEATURES, WINDOW,
                     LABEL_MODE, UP_PCT, DN_PCT, TAG, _SFX, MIN_AMOUNT,
                     START_DATE, TRAIN_RATIO, FIRST_TEST_YEAR,
                     FEAT_PARQ, LBL_PARQ)
from . import config
from .config import (CV_PURGE, FEATSET, LABEL_LOGIC_VER, TARGET_POS,
                     VOL_SPIKE_ALL, _V2_SETS, FEATURES_V1, FEATURES_V5,
                     FEATURES_V6_EXTRA, FEATURES_V7_EXTRA, FEATURES_V8_EXTRA,
                     FEATURES_V9_EXTRA,
                     FIN_RISK, TARGET_MODE, NEUTRAL, LABEL_VARIANT)
from .features import (_add_v2_features, _add_v3_features,
                        _add_v4_features, _add_v5_features, _add_v7_features,
                        _add_v8_features, _add_v9_ta_features, _board_limit,
                        _is_main)

def _purge_days() -> int:
    """purge 交易日数：必须 >= 标签 horizon（issue #19: ver=4 起为 config.WINDOW+1,
    标签窗口 T 行伸到 T+W+1），否则训练集末尾标签会伸进测试段"""
    return max(CV_PURGE, config.WINDOW + 1)


def _train_cutoff(dates, ty):
    """逐年 walk-forward 的训练截止日: 取 ty-01-01 之前的交易日, 倒数第
    config.WINDOW + 1 + config.EMBARGO_DAYS 个作为 cutoff —— cutoff 行的标签
    (issue #19: 覆盖其后 config.WINDOW+1 个交易日, T+1~T+W+1)恰好在 ty 年
    开始前结束, 且距年度 OOS 段开始还留有 config.EMBARGO_DAYS 个交易日的
    隔离带（issue #18 3.2: 原版只有 WINDOW 隔离, 标签结束日可贴着测试段开始;
    embargo 外扩后, 训练标签与年度 OOS 段之间保持 embargo 缓冲）。
    config.WINDOW+1+EMBARGO 大于可用历史时 max(0,...) 保护(早年样本不足由调用方跳过)。
    返回 (cutoff 日期, 隔离交易日数)"""
    prior = dates[dates < f"{ty}-01-01"]
    if not len(prior):
        return None, 0
    idx = max(0, len(prior) - config.WINDOW - 1 - config.EMBARGO_DAYS)
    return prior[idx], len(prior) - idx - 1


def _label_weights(tr):
    """issue #18 3.2: 标签重叠加权。

    样本 T 的标签窗口覆盖 [T+1, T+W] 的行情; 同一标的连续 W 个样本的窗口
    互相重叠, 密集区样本的实际信息量被重复计入。按「信号日被多少个标签窗口
    覆盖(含自身)」的倒数赋权: 覆盖数 = 同标的最近 W 行(含当前行) → 权重
    1/min(行序+1, W) ∈ [1/W, 1], 边缘样本覆盖少、权重高, 密集区 1/W。
    注: 数据集行序为交易日序(过滤后的行), 与标签构造的行空间一致。
    """
    if not config.LABEL_WEIGHT:
        return None
    g = tr.groupby("symbol", sort=False)
    cov = (g.cumcount() + 1).clip(upper=config.WINDOW)
    return (1.0 / cov).astype("float32")


def _lgb_train_valid(params, tr):
    """统一早停训练: 训练集内部最后 8% 的交易日做验证集, 1200 轮 + early_stopping(80)。

    取舍说明: 早停验证集从训练集尾部切出, 验证行自身的标签会伸进训练期内部
    (验证行截至训练期末尾之后)——但真正要紧的是 train_end 与 test_start 的距离,
    这一点由 purge(_purge_days) 保证; 验证集只用于选 best_iteration, 不参与评估,
    因此内部少量标签重叠不影响样本外结论的干净程度。
    issue #18: 目标含 NaN 的行(cs_rank/cs_sign/industry_rank 在样本不足的
    交易日不计算截面目标)从训练/验证中剔除; LABEL_WEIGHT=1 时传入样本权重。
    """
    import lightgbm as lgb
    tdates = np.sort(tr["date"].unique())
    vcut = tdates[int(len(tdates) * 0.92)]
    fit, val = tr[tr["date"] < vcut], tr[tr["date"] >= vcut]
    w = _label_weights(tr)          # 与 tr 同长、同索引的权重 Series
    if config.TARGET_MODE != "demean" or config.LABEL_VARIANT != "none" \
            or config.LABEL_MODE == "compound":
        fit = fit[fit["target"].notna()]
        val = val[val["target"].notna()]
    dtr = lgb.Dataset(fit[FEATURES], label=fit["target"],
                      weight=None if w is None else w.loc[fit.index].to_numpy())
    dva = lgb.Dataset(val[FEATURES], label=val["target"], reference=dtr)
    return lgb.train(params, dtr, num_boost_round=1200, valid_sets=[dva],
                    callbacks=[lgb.early_stopping(80, verbose=False),
                               lgb.log_evaluation(0)])



def conn():
    c = sqlite3.connect(DB, timeout=300)
    c.execute("PRAGMA journal_mode=WAL")
    c.execute("PRAGMA cache_size=-2000000")
    return c

def _status(**kw):
    """写入训练状态, 供容器界面实时观察 (stage/progress/message/result)"""
    try:
        cur = {}
        if os.path.exists(STATUS):
            with open(STATUS, encoding="utf-8") as f:
                cur = json.load(f)
        cur.update(kw)
        cur["updated_at"] = time.strftime("%Y-%m-%d %H:%M:%S")
        with open(STATUS, "w", encoding="utf-8") as f:
            json.dump(cur, f, ensure_ascii=False, indent=1)
    except Exception:
        pass




def _label_prices(E, UP, DN, UPO, OP, CL, up_pct, dn_pct):
    """三重障碍结算价（LABEL_LOGIC_VER=3）: 返回 (ret_tb, exit_price)。

    - 止盈先触: 成交价 = max(止盈触发日开盘价, 障碍价)。跳空高开直接越过障碍价时
      按开盘价成交（高于障碍价）；旧版一律记障碍价, 会使该日成交价低于当日最低价,
      违反「成交价 ∈ [最低价, 最高价]」的可验证约束。
    - 止损先触: 成交价 = min(止损触发日开盘价, 止损价)。跳空低开穿越时按开盘价成交。
    - 都没触: 窗口末收盘价。
    - UP==DN 且都触发: 归入止损（保守）。

    E=入场开盘价; UP/DN=窗口内首次触发止盈/止损的序号(9=未触发);
    UPO/OP=对应触发日开盘价; CL=窗口末收盘价。
    """
    up_mask = (UP < DN)
    dn_mask = ((DN < UP) | ((UP == DN) & (UP < 9)))
    stop_px = np.minimum(OP, E * (1 - dn_pct))
    tp_px = np.where(np.isnan(UPO), E * (1 + up_pct),
                      np.maximum(UPO, E * (1 + up_pct)))
    exit_price = np.where(up_mask, tp_px, np.where(dn_mask, stop_px, CL))
    # 止损日开盘价缺失(停牌等): 用止损价保守成交, 与 ret_tb 口径保持一致
    exit_price = np.where(dn_mask & np.isnan(stop_px), E * (1 - dn_pct), exit_price)
    ret_tb = np.where(up_mask, tp_px / E - 1,
              np.where(dn_mask, -dn_pct, CL / E - 1))
    ret_tb = np.where(dn_mask & ~np.isnan(stop_px), stop_px / E - 1, ret_tb)
    return ret_tb, exit_price


def _compute_labels(df):
    """LABEL_LOGIC_VER=4 标签计算（issue #19 T+1 可实现口径修复）。

    时间轴: T 日特征 / T+1 开盘买入(entry) / 标签窗口 T+1~T+W+1 (HORIZON=W+1) /
    可卖日 T+2~T+W+1（恰 W 个）/ 到期价 CL = close.shift(-(W+1))。
    - 买入日(k=1)不可卖: 当日触碰止盈/止损一律不结算, 只记顺延标志并入 k=2
      首触, 按 T+2 开盘价走 _label_prices 的跳空口径结算（方向不利按开盘成交）。
    - hi_max(max_ret 连续标签)只累计 k>=2 的最高价, 剔除买入日冲高。
    - days_held 语义 = 可卖日天数: 触碰序号-1 ∈ [1,W], 到期 = W。
    - fut_limit/bad_adj 观察窗口同步扩到 k=1..HORIZON。
    - 阶段三标签变体列（issue #19）: t1_limit_up = T+2 是否涨停;
      cl_ret = CL/entry-1（到期收盘原始收益, ret5_net_close 变体在 train 侧减成本二值化）。
    返回 (列 dict, stats dict 含顺延样本数/占比)。
    """
    W = config.WINDOW
    H = W + 1
    g = df.groupby("symbol", sort=False)
    entry = g["open"].shift(-1)
    E = entry.to_numpy(dtype="float64")
    # issue #29: compound 无止盈障碍（up_px=+inf 永不触发）, 止损阈值用 COMPOUND_DD;
    # 其余模式保持 UP_PCT/DN_PCT 障碍不变。
    no_tp = (config.LABEL_MODE == "compound")
    dd_pct = config.COMPOUND_DD if no_tp else DN_PCT
    ev = entry.to_numpy(dtype="float64")
    up_px = (np.full(ev.shape, np.inf, dtype="float64") if no_tp
             else ev * (1 + UP_PCT))
    dn_px = ev * (1 - dd_pct)
    n = len(df)
    UP = np.full(n, 9, dtype="int8")
    DN = np.full(n, 9, dtype="int8")
    OP = np.full(n, np.nan, dtype="float32")
    UPO = np.full(n, np.nan, dtype="float32")   # 止盈触发日开盘价（跳空高开穿越用）
    LIMF = np.zeros(n, dtype="int8")
    BAD = (np.abs(df["pct"].to_numpy(dtype="float64")) > 11.5)
    hi_max = np.full(n, np.nan, dtype="float64")   # 连续标签: 可卖日窗口内最高价
    pend_up = np.zeros(n, dtype=bool)
    pend_dn = np.zeros(n, dtype=bool)
    defer_n, valid_n = 0, int((~np.isnan(E)).sum())
    for k in range(1, H + 1):
        hi = g["high"].shift(-k).to_numpy(dtype="float64")
        lo = g["low"].shift(-k).to_numpy(dtype="float64")
        op = g["open"].shift(-k).to_numpy(dtype="float64")
        up_hit = (hi >= up_px) & ~np.isnan(E)
        dn_hit = (lo <= dn_px) & ~np.isnan(E)
        if k == 1:
            # 买入日不可卖: 只记顺延, 不写 UP/DN/OP/UPO/hi_max
            pend_up = up_hit
            pend_dn = dn_hit
            defer_n = int((up_hit | dn_hit).sum())
        else:
            up_hit = up_hit | pend_up
            dn_hit = dn_hit | pend_dn
            pend_up = np.zeros(n, dtype=bool)
            pend_dn = np.zeros(n, dtype=bool)
            # 首触才写入（LABEL_LOGIC_VER=2 修复）: 旧版按最后触碰记录会使
            # UP<DN 竞赛与 exit_date 错位, ret_tb 系统性乐观。
            up_first = up_hit & (UP == 9)
            dn_first = dn_hit & (DN == 9)
            UP[up_first] = k
            DN[dn_first] = k
            OP[dn_first] = op[dn_first]
            UPO[up_first] = op[up_first]
            hi_max = np.where(np.isnan(hi_max), hi, np.maximum(hi_max, hi))
        LIMF |= g["limit_up"].shift(-k).fillna(0).to_numpy(dtype="int8")
        # 主板单日涨跌不可能超过 11.5%, 超出即为拆股/复权异常, 丢弃该样本
        BAD |= (np.abs(g["pct"].shift(-k).to_numpy(dtype="float64")) > 11.5)
    CL = g["close"].shift(-H).to_numpy(dtype="float64")   # 到期收盘（T+W+1）

    # issue #29: compound 复合二分类标签与抽检列（只在 compound 模式产出）
    #   min_lo_dd = min(low_{k=2..H})/E - 1  可卖日窗口相对 E 的最大浮亏（一票否决项）
    #   y_comp    = 1{ CL/E-1 >= COMPOUND_RET 且 min_lo_dd > -COMPOUND_DD }
    #   未来数据不足（E/mlo/CL 任一缺失）→ NaN, 训练侧剔除; 抽检用 min_lo_dd+cl_ret。
    if no_tp:
        mlo = np.full(n, np.nan, dtype="float64")
        for k in range(2, H + 1):
            lo_k = g["low"].shift(-k).to_numpy(dtype="float64")
            mlo = np.where(np.isnan(mlo), lo_k, np.minimum(mlo, lo_k))
        mlo_dd = mlo / E - 1
        y_ok = ((CL / E - 1 >= config.COMPOUND_RET)
                & (mlo_dd > -config.COMPOUND_DD))
        y_comp = np.where(np.isnan(E) | np.isnan(mlo) | np.isnan(CL),
                          np.nan, y_ok.astype("float64"))
        min_lo_dd = mlo_dd.astype("float32")
    else:
        y_comp = min_lo_dd = None

    # 三重障碍结算（止盈跳空高开按开盘价 / 止损跳空低开按开盘价）
    ret_tb, exit_price = _label_prices(E, UP, DN, UPO, OP, CL, UP_PCT, DN_PCT)
    max_ret = hi_max / E - 1
    min_ud = np.minimum(UP, DN)
    exit_date = g["date"].shift(-H).copy()
    for k in range(2, H + 1):
        m = min_ud == k
        exit_date[m] = g["date"].shift(-k)[m]
    lab = dict(
        bad_adj=BAD.astype("int8"),
        entry_open=E,
        ret_tb=ret_tb,                # 可交易结果（模拟出场用）
        max_ret=max_ret,              # 连续标签（训练排序用, ver=4 已剔买入日冲高）
        label_ret=(max_ret if LABEL_MODE == "cont" else ret_tb),
        days_held=np.where(min_ud < 9, min_ud - 1, W),   # 可卖日天数
        fut_limit=LIMF,
        exit_price=exit_price,
        entry_date=g["date"].shift(-1),
        exit_date=exit_date,
        t1_one_price=g["is_one_price"].shift(-1).fillna(0),
        t1_gap=entry / df["close"] - 1,   # T+1 开盘相对 T 日收盘涨幅（可执行性过滤）
        t1_limit_up=g["limit_up"].shift(-2),   # 阶段三变体: T+2（首个可卖日）是否涨停
        cl_ret=CL / E - 1,                     # 阶段三变体: 到期收盘原始收益
    )
    if no_tp:                                  # issue #29: compound 附加列
        lab["min_lo_dd"] = min_lo_dd
        lab["y_comp"] = y_comp
    stats = dict(deferred=defer_n,
                 deferred_ratio=(defer_n / valid_n if valid_n else 0.0))
    return lab, stats


def _norm8(s):
    """Tushare YYYYMMDD → YYYY-MM-DD; 兼容历史入库的 '20261204.0' 浮点字符串"""
    s = str(s)
    if len(s) == 10 and s.endswith(".0") and s[:8].isdigit():
        s = s[:8]
    if len(s) == 8 and s.isdigit():
        return f"{s[:4]}-{s[4:6]}-{s[6:]}"
    return s


def _ts_to_symbol(s: pd.Series) -> pd.Series:
    """ts_code (000001.SZ) → symbol (sz000001), 与 zt_backfill.ts_to_symbol 同口径"""
    p = s.astype(str).str.split(".", n=1, expand=True)
    if p.shape[1] < 2:            # 全部无后缀/空帧 → 全部无效
        return pd.Series(np.nan, index=s.index, dtype="object")
    return p[1].str.lower() + p[0]


def _empty_event(cols):
    return pd.DataFrame({c: pd.Series(dtype="object") for c in cols})


def _read_event_tables(c):
    """读四张事件表并做 PIT 前置规范化（issue #12）:
    日期统一 YYYY-MM-DD、ts_code → symbol、数值转 numeric、衍生列预计算。
    表不存在时返回空帧（数据链路未跑过不报错, 覆盖率统计会如实显示 0）。"""
    spec = {
        "fc": ("zt_forecast", "ann_date",
               ["ts_code", "ann_date", "type", "p_change_min", "p_change_max"]),
        "ex": ("zt_express", "ann_date",
               ["ts_code", "ann_date", "n_income_yoy", "revenue_yoy"]),
        "tl": ("zt_toplist", "trade_date",
               ["ts_code", "trade_date", "net_amount", "float_values"]),
        "su": ("zt_suspend", "trade_date", ["ts_code", "trade_date"]),
    }
    out = {}
    for key, (table, day_col, cols) in spec.items():
        if c.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name=?",
                     (table,)).fetchone() is None:
            out[key] = _empty_event(cols)
            continue
        t = pd.read_sql(f"SELECT {','.join(cols)} FROM {table}", c)
        n_raw = len(t)
        t = t.dropna(subset=["ts_code"])
        t = t[t["ts_code"].astype(str).str.contains(".", regex=False)].copy()
        print(f"  事件表 {table}: 总行 {n_raw} → 有效(ts_code 含.) {len(t)}",
              flush=True)
        t["symbol"] = _ts_to_symbol(t["ts_code"])
        t["_day"] = t[day_col].map(_norm8)
        out[key] = t
    fc, ex, tl = out["fc"], out["ex"], out["tl"]
    # 预告衍生: 预增幅度中值 + 是否预增（type 含「预增」）
    fc["p_change_mid"] = ((pd.to_numeric(fc["p_change_min"], errors="coerce")
                           + pd.to_numeric(fc["p_change_max"], errors="coerce")) / 2)
    fc["pre_inc"] = fc["type"].astype(str).str.contains(
        "预增", na=False).astype("float32")
    for col in ("n_income_yoy", "revenue_yoy"):
        ex[col] = pd.to_numeric(ex[col], errors="coerce")
    for col in ("net_amount", "float_values"):
        tl[col] = pd.to_numeric(tl[col], errors="coerce")
    return fc, ex, tl, out["su"]


def _ffill_spread(df, ev, cols):
    """(symbol, ann_date) 粒度 → 全日历前向填充: T 日取最近 ann_date <= T 的值。

    业绩预告/快报按公告日生效（不是 end_date 报告期）——公告日是公众首次可见日,
    用 end_date 会让 T 日提前看到未来报告期的业绩, 构成前视。
    cols: {事件表列(含 _evday): 数据集列名}; 事件表空 → 目标列全 NaN。
    """
    if ev is None or ev.empty:
        for dst in cols.values():
            df[dst] = np.nan
        return df
    # 目标列统一 object dtype: fc_ann/ex_ann 要存日期字符串, 若某组先写入全 NaN,
    # pandas 2.x 会把列推断成 float64, 后续赋日期串直接 TypeError (2026-12-14 冒烟实查)
    for dst in cols.values():
        df[dst] = pd.Series(np.nan, index=df.index, dtype="object")
    dates = np.sort(df["date"].unique())
    groups = dict(list(ev.groupby("symbol", sort=False)))
    for sym, sub in df.groupby("symbol", sort=False):
        e = groups.get(sym)
        if e is None or e.empty:
            for dst in cols.values():
                df.loc[sub.index, dst] = np.nan
            continue
        e = e.groupby("_day", as_index=False).last()
        e["_evday"] = e["_day"]
        e = e.set_index("_day").sort_index()
        cal = (e.reindex(pd.Index(dates).union(e.index))
               .sort_index().ffill().reindex(dates))
        picked = cal.reindex(sub["date"].to_numpy())
        for src, dst in cols.items():
            df.loc[sub.index, dst] = picked[src].to_numpy()
    return df


def _merge_events_v5(df, fc, ex, tl, su):
    """issue #12: 事件表合并到行情主表, 严格 PIT 对齐:
    - 预告/快报: ann_date <= T 生效（ffill_spread）
    - 龙虎榜/停复牌: trade_date 盘后才生效 → 顺延到下一交易日才可见
    - 「无事件 ≠ 0」: 数值列保留 NaN 由标志位区分, 计数类默认 0
    """
    df = _ffill_spread(df, fc, {"_evday": "fc_ann", "p_change_mid": "fc_pc_mid",
                                "pre_inc": "fc_pre_inc"})
    df = _ffill_spread(df, ex, {"_evday": "ex_ann", "n_income_yoy": "ex_income_yoy",
                                "revenue_yoy": "ex_rev_yoy"})
    dts = pd.to_datetime(df["date"], errors="coerce")
    df["fc_days"] = (dts - pd.to_datetime(df["fc_ann"], errors="coerce")).dt.days
    df["ex_days"] = (dts - pd.to_datetime(df["ex_ann"], errors="coerce")).dt.days

    dates = np.sort(df["date"].unique())
    dpos = {d: i for i, d in enumerate(dates)}

    def _eff(ev):
        """稀疏事件顺延: trade_date 当日盘后才可得 → 生效日 = 下一交易日"""
        ev = ev.copy()
        ev["_pos"] = ev["_day"].map(dpos)
        ev = ev.dropna(subset=["_pos"])
        ev["_pos"] = ev["_pos"].astype("int64") + 1
        ev = ev[ev["_pos"] < len(dates)]
        ev["_effdate"] = [dates[i] for i in ev["_pos"]]
        return ev

    if tl is None or tl.empty:
        df["lhb_evt_cnt"] = 0.0
        df["lhb_net_ratio_evt"] = np.nan
    else:
        t = _eff(tl)
        agg = t.groupby(["symbol", "_effdate"]).agg(
            lhb_evt_cnt=("net_amount", "size"),
            _net=("net_amount", "sum"), _flt=("float_values", "sum")).reset_index()
        agg["lhb_net_ratio_evt"] = agg["_net"] / agg["_flt"].replace(0, np.nan)
        df = df.merge(agg[["symbol", "_effdate", "lhb_evt_cnt", "lhb_net_ratio_evt"]],
                      left_on=["symbol", "date"], right_on=["symbol", "_effdate"],
                      how="left")
        df["lhb_evt_cnt"] = df["lhb_evt_cnt"].fillna(0.0)
        df = df.drop(columns=["_effdate"])
    if su is None or su.empty:
        df["susp_evt"] = 0.0
    else:
        s = _eff(su)
        agg = s.groupby(["symbol", "_effdate"]).size().rename("susp_evt").reset_index()
        df = df.merge(agg, left_on=["symbol", "date"],
                      right_on=["symbol", "_effdate"], how="left")
        df["susp_evt"] = df["susp_evt"].fillna(0.0)
        df = df.drop(columns=["_effdate"])
    return df


_FUND_COLS = ["symbol", "report_date", "ann_date", "roe", "gross_margin",
              "debt_ratio", "revenue_yoy", "profit_yoy", "ocf_to_revenue",
              "fcff", "revenue", "current_ratio", "quick_ratio", "roic"]
# 身份字段（issue #18）: industry 不做数值化, 仅用于行业分层/行业 rank 与
# 中性化; 表里没有该列时自动降级为 NaN（老库兼容）。字段身份保持原样,
# 不做动态化, 不改 #16 已有字段的口径与 PIT 语义。
_FUND_ID_COLS = ["industry"]
# 报告期变化量: (源列, 变化量列名) —— 当前报告期值 − 上一报告期值
_FUND_CHG_COLS = [("roe", "roe_chg"), ("debt_ratio", "debt_chg"),
                  ("fun_fcff_rev", "fcff_rev_chg"), ("gross_margin", "gm_chg")]


def _load_fundamentals():
    """读生产 stock.db 的 fundamental 表 (只读), 规范化 + 派生 fcff/revenue。

    路径随 ZT_SYS_DB 或「研究库上级目录下的 stock.db」推断 (与 config._system_fees
    同一套推断)。无库/无表返回空帧 (覆盖率如实为 0, 不报错)。
    ann_date 为空的行丢弃: 无公告日无法 PIT 定位, 宁缺毋滥。
    issue #18: 另派生报告期变化量 (roe_chg/debt_chg/fcff_rev_chg/gm_chg) ——
    各报告期取【首次公告】的值 (ann_date 最早一条), 变化量 = 本期首次公告值 −
    上一期首次公告值, 挂在本期首次公告日, 经 _ffill_spread 按 ann_date 生效;
    更正公告不重算变化量 (用更正后的上期值会构成前视); 无上期值留 NaN。
    """
    sys_db = os.environ.get("ZT_SYS_DB") or os.path.join(
        os.path.dirname(os.path.dirname(DB)), "stock.db")
    _empty = pd.DataFrame({c: pd.Series(dtype="object")
                           for c in _FUND_COLS + _FUND_ID_COLS})
    if not os.path.exists(sys_db):
        print(f"  财务库不存在: {sys_db} → 财报特征全 NaN", flush=True)
        return _empty
    fconn = sqlite3.connect(f"file:{sys_db}?mode=ro", uri=True, timeout=60)
    try:
        names = {r[1] for r in
                 fconn.execute("PRAGMA table_info(fundamental)").fetchall()}
        sel = [c for c in _FUND_COLS + _FUND_ID_COLS if c in names]
        t = pd.read_sql(
            f"SELECT {','.join(sel)} FROM fundamental WHERE ann_date IS NOT NULL",
            fconn)
    finally:
        fconn.close()
    t = t.dropna(subset=["symbol"]).drop_duplicates(["symbol", "report_date"])
    # 同一 (symbol, ann_date) 可能有多期 (如年报更正公告与新一期财报同日公告):
    # _ffill_spread 按该键合并, 重复键谁赢取决于行序 (rowid) → 不确定。
    # 固定取 report_date 最新一期, 保证平局语义确定且可复核。
    t = t.sort_values(["symbol", "ann_date", "report_date"]).drop_duplicates(
        ["symbol", "ann_date"], keep="last")
    for col in [c for c in _FUND_COLS[3:] if c in t.columns]:
        t[col] = pd.to_numeric(t[col], errors="coerce")
    t["fun_fcff_rev"] = (t["fcff"] / t["revenue"].replace(0, np.nan) * 100).astype("float32")
    # 报告期变化量（首次公告口径, 严格 PIT; 见 docstring）
    per = (t.sort_values(["symbol", "report_date", "ann_date"])
             .drop_duplicates(["symbol", "report_date"], keep="first")
             .sort_values(["symbol", "report_date"]))
    pg = per.groupby("symbol", sort=False)
    for src, dst in _FUND_CHG_COLS:
        per[dst] = per[src] - pg[src].shift(1)
    t = t.merge(per[["symbol", "report_date"] + [d for _, d in _FUND_CHG_COLS]],
                on=["symbol", "report_date"], how="left")
    t["symbol"] = t["symbol"].astype(str)
    t["_day"] = t["ann_date"].astype(str).map(_norm8)
    t = t.drop(columns=["report_date", "ann_date", "fcff", "revenue"])
    print(f"  fundamental: {len(t)} 行 / {t['symbol'].nunique()} 标的", flush=True)
    return t


def _merge_fundamentals(df, fund):
    """issue #16: 财报合并到行情主表, 严格 PIT 对齐。

    (symbol, ann_date) 粒度 → 全日历前向填充: T 日取最近 ann_date <= T 的财报。
    无财报 → NaN, 由 fun_has 标志位区分「无数据」; ann_date 取整行各公告日的
    最大值 (数据模块侧), 保证行内任何字段在 ann_date 之前都不可见。
    issue #18: 追加行业身份列 (fun_industry) 与报告期变化量 (fun_roe_chg 等),
    源列不存在于传入帧时跳过（空帧/旧测试帧兼容, 不改变 #16 已有映射）。
    """
    m = {"_evday": "fun_ann", "roe": "fun_roe", "gross_margin": "fun_gross_margin",
         "debt_ratio": "fun_debt_ratio", "revenue_yoy": "fun_revenue_yoy",
         "profit_yoy": "fun_profit_yoy", "ocf_to_revenue": "fun_ocf_rev",
         "fun_fcff_rev": "fun_fcff_rev", "current_ratio": "fun_current_ratio",
         "quick_ratio": "fun_quick_ratio", "roic": "fun_roic"}
    for src, dst in (("industry", "fun_industry"),
                     ("roe_chg", "fun_roe_chg"), ("debt_chg", "fun_debt_chg"),
                     ("fcff_rev_chg", "fun_fcff_rev_chg"), ("gm_chg", "fun_gm_chg")):
        if src in fund.columns:
            m[src] = dst
    df = _ffill_spread(df, fund, m)
    df["fun_has"] = df["fun_roe"].notna().astype("float32")
    return df


# issue #42 Step 2: fundamental_ext 候选字段（WorkBuddy 只读筛选收缩后的 5 个;
# 其余 27 列留痕不进 A/B）。g2 与 g1 的组划分见 config.FEATURES_FUND_EXT。
_FUND_EXT_COLS = ["q_dtprofit", "profit_dedt", "extra_item",
                  "q_roe", "q_sales_qoq"]


def _load_fund_ext():
    """issue #42 Step 2: 读研究库 fundamental_ext（只取 5 个候选字段）。

    PIT 口径与生产 _load_fundamentals 一致: ann_date 为空的行丢弃; 同一
    (symbol, ann_date) 取 report_date 最新一期（更正公告以更晚 ann_date 的新行
    生效, _ffill_spread 前向填充后 T 日取「T 日可见的最新修正版」）。
    表不存在/源列缺失 → 优雅跳过返回空帧（覆盖率如实为 0, 不报错）。"""
    cols = ["symbol", "report_date", "ann_date", "update_flag"] + _FUND_EXT_COLS
    empty = pd.DataFrame({c: pd.Series(dtype="object") for c in cols})
    try:
        c = conn()
        try:
            names = {r[1] for r in
                     c.execute("PRAGMA table_info(fundamental_ext)").fetchall()}
            if not names:
                print("  fundamental_ext 表不存在 → 扩展财务特征全 NaN", flush=True)
                return empty
            sel = [x for x in cols if x in names]
            t = pd.read_sql(
                f"SELECT {','.join(sel)} FROM fundamental_ext "
                f"WHERE ann_date IS NOT NULL", c)
        finally:
            c.close()
    except Exception as e:
        print(f"  fundamental_ext 读取失败 → 扩展财务特征全 NaN: {e}", flush=True)
        return empty
    t = t.dropna(subset=["symbol"])
    for col in _FUND_EXT_COLS:
        if col in t.columns:
            t[col] = pd.to_numeric(t[col], errors="coerce")
    _sort_keys = [k for k in ("symbol", "ann_date", "report_date", "update_flag")
                  if k in t.columns]
    t = t.sort_values(_sort_keys,
                      kind="stable").drop_duplicates(["symbol", "ann_date"],
                                                     keep="last")
    t["symbol"] = t["symbol"].astype(str)
    t["_day"] = t["ann_date"].astype(str).map(_norm8)
    t = t.drop(columns=[c for c in ("report_date", "ann_date", "update_flag")
                        if c in t.columns])
    n_num = len([x for x in _FUND_EXT_COLS if x in names])
    print(f"  fundamental_ext: {len(t)} 行 / {t['symbol'].nunique()} 标的 "
          f"({n_num}/{len(_FUND_EXT_COLS)} 个候选数值源列)", flush=True)
    return t


def _merge_fund_ext(df, ext):
    """issue #42 Step 2: fundamental_ext 合并到行情主表 + T 日横截面秩标准化。

    - PIT 对齐与 _merge_fundamentals 同一口径: (symbol, ann_date) 粒度
      _ffill_spread 前向填充, ann_date <= T 才可见;
    - 横截面秩标准化: 全部新字段统一 rank(pct=True) − 0.5。原始金额
      （q_dtprofit/profit_dedt/extra_item）跨年尺度混杂会造成 Simpson 悖论
      （WorkBuddy 只读筛选实证: 年度 RankIC 为正但全样本五分位均值单调下降）,
      禁止跨期直接入模; 秩变换对覆盖率差异天然稳健, NaN 原样保留由
      LightGBM 原生处理;
    - 源列缺失（空帧/表缺列）→ 目标列全 NaN, 优雅跳过。
    """
    m = {src: "fun_" + src for src in _FUND_EXT_COLS if src in ext.columns}
    missing = ["fun_" + s for s in _FUND_EXT_COLS if s not in m]
    if missing:
        for dst in missing:
            df[dst] = np.nan
    if not m:
        print("  fundamental_ext 无可用源列 → 扩展财务特征全 NaN", flush=True)
        return df
    df = _ffill_spread(df, ext, m)
    for dst in m.values():
        df[dst] = (df[dst].groupby(df["date"]).rank(pct=True)
                   .astype("float32") - 0.5)
    return df


def _fin_risk_flags(df):
    """issue #18 改动二: 财务排雷标记（只标记, 不删行; 判据阈值见 config）。

    输出列:
    - fin_risk_flag (int8): 硬风险=1 —— 亏损(roe<0 或 利润同比大降且营收收缩)、
      高杠杆(非金融 >70%, 银行/地产等放宽行业 >90%)、现金流恶化
      (current_ratio<1 且 quick_ratio<0.8 / ocf<0 / fcff<−10%营收)。
    - fin_risk_reason (str): 触发原因分号拼接, 含两类「只标记不剔除」的弱信号:
      背离(利润高增但 OCF<0 / Δ毛利率>20pp)与审计待查(fun_has=0 或行业缺失)。
    所有判据只用 T 日已可见(ann_date<=T)的财报值, 与 #16 同一 PIT 口径。
    """
    from . import config as _cfg
    fin = df["fun_roe"]
    ind = df.get("fun_industry")
    debt_max = pd.Series(_cfg.FIN_DEBT_MAX, index=df.index)
    if ind is not None:
        relax = ind.astype(str).isin(_cfg.FIN_DEBT_RELAX_INDUSTRIES)
        debt_max = debt_max.where(~relax, _cfg.FIN_DEBT_IND_MAX)
    reasons = pd.Series("", index=df.index, dtype="object")
    flag = pd.Series(0, index=df.index, dtype="int8")

    def _hit(m, why):
        reasons.loc[m] = (reasons.loc[m] + np.where(reasons.loc[m] == "", "", ";") + why)
        flag.loc[m] = 1

    # 1) 亏损: roe<0; 或 利润同比 < −50% 且 营收同比 < 0
    m = fin.notna() & (fin < 0)
    _hit(m, "roe_neg")
    m = (df["fun_profit_yoy"].notna() & df["fun_revenue_yoy"].notna()
         & (df["fun_profit_yoy"] < _cfg.FIN_PROFIT_YOY_MIN)
         & (df["fun_revenue_yoy"] < 0))
    _hit(m, "profit_rev_down")
    # 2) 高杠杆: 非金融 >70% / 放宽行业 >90%
    m = (df["fun_debt_ratio"].notna()
         & (df["fun_debt_ratio"] > debt_max))
    _hit(m, "debt_high")
    # 3) 流动性/现金流
    m = (df["fun_current_ratio"].notna() & df["fun_quick_ratio"].notna()
         & (df["fun_current_ratio"] < _cfg.FIN_CR_MIN)
         & (df["fun_quick_ratio"] < _cfg.FIN_QR_MIN))
    _hit(m, "liquidity_weak")
    m = df["fun_ocf_rev"].notna() & (df["fun_ocf_rev"] < _cfg.FIN_OCF_MIN)
    _hit(m, "ocf_neg")
    m = (df["fun_fcff_rev"].notna()
         & (df["fun_fcff_rev"] < _cfg.FIN_FCFF_MIN))
    _hit(m, "fcff_bleed")
    # 4) 背离(只标记降权, 不计入 flag): 利润高增但经营现金流为负
    m = (df["fun_profit_yoy"].notna() & df["fun_ocf_rev"].notna()
         & (df["fun_profit_yoy"] > _cfg.FIN_PROFIT_YOY_HIGH)
         & (df["fun_ocf_rev"] < 0))
    reasons.loc[m] = (reasons.loc[m] + np.where(reasons.loc[m] == "", "", ";")
                      + "profit_ocf_diverge")
    # Δ毛利率突变 >20pp (当前报告期 − 上一报告期)
    if "fun_gm_chg" in df.columns:
        m = (df["fun_gm_chg"].notna()
             & (df["fun_gm_chg"].abs() > _cfg.FIN_GM_CHG_MAX))
        reasons.loc[m] = (reasons.loc[m] + np.where(reasons.loc[m] == "", "", ";")
                          + "gm_jump")
    # 5) 审计异常弱代理: 无可见财报(fun_has=0) → 标记待查, 不剔除
    m = df["fun_has"] == 0
    reasons.loc[m] = (reasons.loc[m] + np.where(reasons.loc[m] == "", "", ";")
                      + "fun_missing")
    df["fin_risk_flag"] = flag
    df["fin_risk_reason"] = reasons
    n_flag = int(flag.sum())
    print(f"  fin_risk: 硬风险 {n_flag} 行 ({n_flag / max(len(df), 1):.2%}), "
          f"覆盖 fun_has {float(df['fun_has'].mean()):.2%}", flush=True)
    return df


# ---- issue #22 T0: 同 tag 数据集构建文件锁（R5 风险: 两进程同时判定缺失→重复 build）----
BUILD_LOCK_WAIT_S = 1800.0      # 锁被占时最长等待（秒）, 超时视为对方进程异常
BUILD_LOCK_STALE_S = 1800.0     # 锁文件 mtime 超过此值视为残留锁, 清理后重试
BUILD_LOCK_POLL_S = 5.0         # 等待轮询间隔


def _acquire_build_lock(lock_path: str, wait_s: float = None,
                        stale_s: float = None, poll_s: float = None):
    """O_CREAT|O_EXCL 独占创建锁文件, 跨平台（Windows/Linux 同语义, 无需 fcntl）。
    返回 (acquired, contended_at): contended_at 为首次发现锁被占的时刻（epoch 秒）,
    从未被占时为 None——调用方据此判断"等待期间别人是否已建好数据集"。
    锁被占: 轮询等待, 超过 stale_s 的残留锁（持有进程崩溃未清理）删除后重试;
    等待超过 wait_s 返回 (False, contended_at)。本函数不抛异常。"""
    wait_s = BUILD_LOCK_WAIT_S if wait_s is None else wait_s
    stale_s = BUILD_LOCK_STALE_S if stale_s is None else stale_s
    poll_s = BUILD_LOCK_POLL_S if poll_s is None else poll_s
    contended_at = None
    deadline = time.time() + wait_s
    while True:
        try:
            fd = os.open(lock_path, os.O_CREAT | os.O_EXCL | os.O_WRONLY)
            try:
                os.write(fd, f"pid={os.getpid()} at={time.time():.0f}".encode())
            finally:
                os.close(fd)
            return True, contended_at
        except FileExistsError:
            if contended_at is None:
                contended_at = time.time()
            try:
                if time.time() - os.path.getmtime(lock_path) > stale_s:
                    os.remove(lock_path)          # 残留锁清理后重试
                    print(f"[lock] {os.path.basename(lock_path)} 超过 "
                          f"{stale_s:.0f}s 未更新, 视为残留锁已清理", flush=True)
                    continue
            except OSError:
                return True, contended_at         # 锁刚好被释放/读不到状态: 放行
            if time.time() >= deadline:
                return False, contended_at
            time.sleep(poll_s)
        except OSError:
            return True, contended_at             # 文件系统异常不阻塞研究链路


def _release_build_lock(lock_path: str):
    """释放锁文件（只删自己创建的路径, 异常吞掉不影响主流程）"""
    try:
        os.remove(lock_path)
    except OSError:
        pass


# ---- issue #30: 特征底座与标签窄表拆层 ----
# 特征只随 featset/源库变化, 标签随 window/up/dn/label 变化; 拆层后
# N 个标签配置共享 1 份底座 + 各自 1 份窄标签, 不再按 _data_tag 复制全量宽表。

# 窄标签必带列（label 阶段输出; sim 侧审计列 t1_one_price/bad_adj 一并保留,
# load_out 拼接后按 _wide_keep 裁回旧宽表列序, 口径零漂移）
_CORE_LABEL_COLS = ["symbol", "date", "entry_date", "exit_date", "entry_open",
                    "exit_price", "days_held", "ret_tb", "max_ret", "label_ret",
                    "fut_limit", "t1_gap", "t1_one_price", "bad_adj"]
# 底座必带列: 标签计算(shift 链)与 mask 过滤所需的最小行情/衍生列
_CORE_BASE_COLS = ["symbol", "date", "open", "high", "low", "close", "pct",
                   "limit_up", "is_one_price", "is_st", "is_main", "listed_n",
                   "amount_ma20", "env_up_ma5", "env_up_ratio"]


# 参与特征/标签计算的源表 → 指纹锚点 (表名, 业务日期列)。
# issue #30 验收发现: 原指纹含整库 db_bytes, 但容器启动时 zt_backfill.py limits
# 会持续写 zt_stk_limit / zt_namechange(两张表都不参与特征/标签计算), 使 db_bytes
# 抖动 → 底座被误判失效 → 每批都重建, 正好抵消拆层省算力的收益。改为只锚定特征
# 实际读取的表: 源数据新增交易日/新行 → 指纹变 → 重建; 无关表回填 → 指纹不变 →
# 底座复用。纯历史值改写(行数与最大日期都不变)不会被捕获, 但研究库为追加式更新,
# 且此类改写同样会让既有全量宽表口径失真, 需人工 --rebuild, 属可接受边界。
_FP_TABLES = (
    ("zt_daily_bar", "date"),
    ("zt_limit_up_events", "date"),
    ("zt_daily_basic", "date"),
    ("zt_market_daily", "date"),
    ("zt_forecast", "ann_date"),
    ("zt_express", "ann_date"),
    ("zt_toplist", "trade_date"),
    ("zt_suspend", "trade_date"),
)


def _db_fingerprint() -> dict:
    """源库指纹(issue #30): 特征依赖各源表的 (行数, 最大业务日期)。
    任一变化 → 底座失效并重建; 探测失败返回空 dict(视为失效, 宁重建不误用)。"""
    try:
        c = conn()
        try:
            fp = {}
            # issue #42: FUND_EXT 开启时底座依赖 fundamental_ext, 一并锚定
            tables = _FP_TABLES
            if config.FUND_EXT:
                tables += (("fundamental_ext", "ann_date"),)
            for t, dc in tables:
                if c.execute("SELECT 1 FROM sqlite_master WHERE type='table' "
                             "AND name=?", (t,)).fetchone() is None:
                    continue
                n, mx = c.execute(
                    f"SELECT COUNT(*), MAX({dc}) FROM {t}").fetchone()
                fp[t] = [int(n or 0), str(mx)]
        finally:
            c.close()
        return fp
    except Exception:
        return {}


def _base_cols(df):
    """特征底座列清单: 核心行情/衍生列 + FEATURES + 按需附加列(与旧宽表 keep
    的底座侧部分一致)。fun_industry/fin_risk 列仅在链路开启且已计算时保留。"""
    cols = list(_CORE_BASE_COLS) + list(FEATURES)
    if FEATSET == "v4":
        cols += [f for f in VOL_SPIKE_ALL if f not in FEATURES]
    extra = []
    if (TARGET_MODE == "industry_rank"
            or NEUTRAL in ("industry", "both")) and "fun_industry" in df.columns:
        extra.append("fun_industry")
    if FIN_RISK and "fin_risk_flag" in df.columns:
        extra += ["fin_risk_flag", "fin_risk_reason"]
    return list(dict.fromkeys(cols + extra))


def _label_cols():
    """窄标签列清单: 核心标签列 + 按需变体/复合列(与旧宽表 extra_keep 同条件)"""
    cols = list(_CORE_LABEL_COLS)
    if LABEL_VARIANT == "t1_limit_up":
        cols.append("t1_limit_up")
    elif LABEL_VARIANT == "ret5_net_close":
        cols.append("cl_ret")
    if config.LABEL_MODE == "compound":        # issue #29: 复合二分类标签列
        cols += ["y_comp", "min_lo_dd"]
    return list(dict.fromkeys(cols))


def _wide_keep():
    """旧宽表(拼接目标)列序: 与原 _build_impl keep 完全一致, load_out 裁剪用"""
    keep = ["symbol", "date", "entry_date", "exit_date", "entry_open", "exit_price",
            "days_held", "ret_tb", "max_ret", "label_ret", "fut_limit", "close",
            "amount_ma20", "limit_up", "env_up_ma5", "env_up_ratio", "t1_gap"]
    keep += list(FEATURES)
    if FEATSET == "v4":
        keep += [f for f in VOL_SPIKE_ALL if f not in FEATURES]
    extra = []
    if TARGET_MODE == "industry_rank" or NEUTRAL in ("industry", "both"):
        extra.append("fun_industry")
    if FIN_RISK:
        extra += ["fin_risk_flag", "fin_risk_reason"]
    if LABEL_VARIANT == "t1_limit_up":
        extra.append("t1_limit_up")
    elif LABEL_VARIANT == "ret5_net_close":
        extra.append("cl_ret")
    if config.LABEL_MODE == "compound":
        extra += ["y_comp", "min_lo_dd"]
    return list(dict.fromkeys(keep + extra))


def _write_base(df):
    """feat 阶段落盘: 底座 parquet + meta(含源库指纹/特征列清单), (symbol,date) 序"""
    cols = _base_cols(df)
    base = df[cols].copy()
    for col in FEATURES:
        base[col] = base[col].astype("float32")
    for col in ("amount_ma20", "env_up_ma5", "env_up_ratio"):
        base[col] = base[col].astype("float32")
    base = base.sort_values(["symbol", "date"], kind="stable").reset_index(drop=True)
    # 原子落盘: 底座跨 tag 共享, 并发 stage=all 或崩溃重启时读者只会看到
    # 完整旧版或完整新版, 不会读到半截 parquet(issue #30)
    tmp = FEAT_PARQ + ".tmp"
    base.to_parquet(tmp, index=False)
    os.replace(tmp, FEAT_PARQ)
    meta = dict(kind="feat", featset=FEATSET, feature_cols=list(FEATURES),
                fingerprint=_db_fingerprint(), rows=int(len(base)),
                start=str(base["date"].min()), end=str(base["date"].max()),
                symbols=int(base["symbol"].nunique()), start_date=START_DATE)
    meta_p = FEAT_PARQ.replace(".parquet", ".meta.json")
    with open(meta_p + ".tmp", "w", encoding="utf-8") as f:
        json.dump(meta, f, ensure_ascii=False, indent=1)
    os.replace(meta_p + ".tmp", meta_p)
    print(f"ml_tb_feat_{FEATSET}.parquet（底座）: {len(base)} 行 x {base.shape[1]} 列",
          flush=True)


def _read_base_verified():
    """label 阶段读底座: 指纹/特征列/featset 任一不一致即报错退出, 禁止静默续跑"""
    if not os.path.exists(FEAT_PARQ):
        raise RuntimeError("特征底座不存在, 请先执行 build --stage=feat")
    with open(FEAT_PARQ.replace(".parquet", ".meta.json"), encoding="utf-8") as f:
        bm = json.load(f)
    if str(bm.get("featset")) != FEATSET:
        raise RuntimeError(f"底座 featset={bm.get('featset')} ≠ 当前 {FEATSET}, "
                           f"请重跑 build --stage=feat")
    if list(bm.get("feature_cols") or []) != list(FEATURES) \
            and not set(FEATURES) <= set(bm.get("feature_cols") or []):
        # issue #42: 允许「当前 FEATURES ⊆ 底座 feature_cols」——多臂共享同一
        # 底座时按 FEATURE_SUBSET 裁剪训练特征; 要求的列底座必须全有。
        raise RuntimeError("特征列清单与底座 meta 不一致(须为底座特征子集), "
                           "请重跑 build --stage=feat")
    if bm.get("fingerprint") != _db_fingerprint():
        raise RuntimeError("源库指纹变化, 底座失效, 请重跑 build --stage=feat")
    print("读特征底座（不触源库, issue #30 拆层）...", flush=True)
    df = pd.read_parquet(FEAT_PARQ)
    return df.sort_values(["symbol", "date"], kind="stable").reset_index(drop=True)


def load_out(columns=None):
    """issue #30 Stage2 双路径数据读取(train/sim 统一入口):
    窄标签存在 → 底座+窄标签拼接(强制校验)返回, 列名/列序/排序/dtype 与旧宽表
    完全一致; 否则回退读旧宽表 DATA_PARQ(过渡兼容)。拼接结果不落盘。
    路径经 config 模块属性动态取, 保证测试 patch config.DATA_PARQ 生效。
    issue #43: columns 传列白名单时按 parquet schema 交集只读所需列
    (sim 路径列裁剪, 97 列全量 → 数列; train 调用方不传 → 行为与旧版一致)。"""
    if os.path.exists(config.LBL_PARQ):
        if columns:
            avail = set(_parquet_schema(config.FEAT_PARQ))
            base = pd.read_parquet(config.FEAT_PARQ,
                                   columns=[c for c in columns if c in avail])
        else:
            base = pd.read_parquet(config.FEAT_PARQ)
        lbl = pd.read_parquet(config.LBL_PARQ)
        return _join_base_label(base, lbl, columns=columns)
    if columns:
        avail = set(_parquet_schema(config.DATA_PARQ))
        return pd.read_parquet(config.DATA_PARQ,
                               columns=[c for c in columns if c in avail])
    return pd.read_parquet(config.DATA_PARQ)


def _parquet_schema(path) -> list:
    """读 parquet schema 列名(只触 footer 元数据, 不读数据块)——列裁剪交集用"""
    import pyarrow.parquet as _pq
    return list(_pq.read_schema(path).names)


def _join_base_label(base, lbl, columns=None):
    """底座×窄标签拼接 + 强制校验: 键唯一/行数一致/entry_open=open.shift(-1)
    抽样一致; 任一失败直接报错退出, 禁止静默继续。
    issue #43: columns 传白名单时只保留这些列(sim 路径), 跳过 _wide_keep 全列
    要求; 三项强校验与全列路径完全一致。"""
    if not len(lbl):
        raise RuntimeError("窄标签为空, 拒绝拼接")
    # issue #43 二轮: 键校验/排序全程整数化向量化(容器实测 1294 万行底座)。
    # factorize(sort=True) 把 symbol/date 各映成「字典序秩」, 合成整数 comp =
    # sc*(dc.max()+1)+dc —— comp 是 (symbol,date) 字典序的双射编码:
    #   comp 单调不减 ⇔ 已按 (symbol,date) 有序(可跳过 sort_values, 实测省 3.2s);
    #   排序后相邻 comp 相等 ⇔ 键重复(等价 duplicated, 实测 8.1s→~2.5s)。
    # 未有序时 base 用 argsort(comp, kind="stable") 重排(与
    # sort_values(kind="stable") 等价); lbl 无需重排——np.sort(comp_l) 后
    # 相邻等值即可判重(合成编码是双射, 等值 ⇔ 键相同)。
    def _key_comp(d):
        sc = pd.factorize(d["symbol"], sort=True)[0].astype(np.int64)
        dc = pd.factorize(d["date"], sort=True)[0].astype(np.int64)
        return sc * (int(dc.max()) + 1 if len(dc) else 1) + dc

    comp_b = _key_comp(base)
    mono = bool((comp_b[1:] >= comp_b[:-1]).all()) if len(comp_b) > 1 else True
    if not mono:
        order = np.argsort(comp_b, kind="stable")
        base = base.iloc[order]
        comp_b = comp_b[order]
    if len(comp_b) > 1 and bool((comp_b[1:] == comp_b[:-1]).any()):
        raise RuntimeError("底座 (symbol,date) 键不唯一, 拒绝拼接")
    comp_l = np.sort(_key_comp(lbl))
    if len(comp_l) > 1 and bool((comp_l[1:] == comp_l[:-1]).any()):
        raise RuntimeError("窄标签 (symbol,date) 键不唯一, 拒绝拼接")
    if columns is not None:
        # 列裁剪路径: 拼接前先把窄标签缩到白名单(键列必留), merge 右侧列数
        # 减半(14→7, 实测 merge 是拼接剩余大头); 最终列序由下方白名单选择统一。
        lbl = lbl[["symbol", "date"] + [c for c in columns
                                        if c in lbl.columns
                                        and c not in ("symbol", "date")]]
    # 与「完整底座」合并(保留全部特征/sim 列), 而非只取校验用的 3 列切片;
    # 窄标签只含标签列, 与底座除键外无重名, dup 兜底防呆。
    # issue #43 二轮: 去掉 validate="one_to_one"(实测 +5.3s)——键唯一已由
    # 上方 comp 相邻等值检查对两表分别保证, 缺失键由下方行数守恒承担,
    # 校验强度不降。
    b = base
    dup = [c for c in lbl.columns if c in b.columns and c not in ("symbol", "date")]
    if "open" in b.columns and "entry_open" in lbl.columns:
        b = b.assign(_entry_chk=b.groupby("symbol", sort=False)["open"].shift(-1))
    merged = lbl.drop(columns=dup).merge(
        b, on=["symbol", "date"], how="inner")
    if len(merged) != len(lbl):
        miss = len(lbl) - len(merged)
        raise RuntimeError(f"窄标签含底座缺失键 {miss} 条, 拒绝拼接")
    if "_entry_chk" in merged.columns:
        ok = merged["_entry_chk"].notna()
        if int(ok.sum()):
            sub = merged[ok].sample(n=min(1000, int(ok.sum())), random_state=0)
            bad = (sub["entry_open"].astype("float32")
                   != sub["_entry_chk"].astype("float32"))
            if bool(bad.any()):
                raise RuntimeError(f"entry_open 与底座 open.shift(-1) 抽样不一致 "
                                   f"{int(bad.sum())} 条, 拒绝拼接")
        merged = merged.drop(columns=["_entry_chk"])
    if columns is not None:
        out = merged[[c for c in columns if c in merged.columns]].copy()
    else:
        keep = _wide_keep()
        req = [c for c in keep if c not in ("fun_industry", "fin_risk_flag",
                                            "fin_risk_reason")]
        miss = [c for c in req if c not in merged.columns]
        if miss:
            raise RuntimeError(f"拼接缺少必需列 {miss[:8]}, 拒绝拼接")
        out = merged[[c for c in keep if c in merged.columns]].copy()
    for col in FEATURES:
        if col in out.columns:
            out[col] = out[col].astype("float32")
    for col in ("entry_open", "exit_price", "ret_tb", "max_ret", "label_ret",
                "close", "amount_ma20", "env_up_ma5", "env_up_ratio", "t1_gap"):
        if col in out.columns:
            out[col] = out[col].astype("float32")
    return out.sort_values(["date", "symbol"], kind="stable").reset_index(drop=True)


def build(stage="all"):
    """数据集构建入口（issue #22 T0）: 按 DATA_PARQ 加文件锁, 同一数据集串行构建。
    锁被占且等待超时 → 跳过重建并记日志（对方正在写同一份 parquet）;
    等待期间锁被释放且数据集已生成 → 同样跳过, 避免重复构建。
    issue #30: stage ∈ feat|label|all —— feat 只建底座, label 只建窄标签(读底座),
    all = feat+label 一气呵成(内存直续, 不落临时宽表)。"""
    # issue #30: 底座 FEAT_PARQ 按 featset 跨 tag 共享——自动循环同 featset 的
    # 多个配置会并行 build --stage=feat, 必须按底座文件加锁(而非按 tag 的
    # DATA_PARQ 锁), 否则并发写同一份 parquet 互相踩坏; label 阶段只写本 tag
    # 窄标签, 沿用 DATA_PARQ(tag) 锁, 底座读取一致性由 _write_base 原子落盘保证。
    lock = (FEAT_PARQ if stage == "feat" else DATA_PARQ) + ".lock"
    acquired, contended_at = _acquire_build_lock(lock)
    if not acquired:
        print(f"[build] {os.path.basename(DATA_PARQ)} 构建锁被占用超过 "
              f"{BUILD_LOCK_WAIT_S:.0f}s, 跳过重建（同 tag 并发构建去重, issue #22）",
              flush=True)
        return
    try:
        done = FEAT_PARQ if stage == "feat" else LBL_PARQ
        checks = (done,) if stage == "feat" else (DATA_PARQ, done)
        if contended_at is not None and any(
                os.path.exists(p) and os.path.getmtime(p) >= contended_at
                for p in checks):
            print(f"[build] 在等锁期间已由并发进程构建完成, 跳过重建",
                  flush=True)
            return
        _build_impl(stage)
    finally:
        _release_build_lock(lock)


def _compute_features():
    """feat 阶段: 读研究库 → 域合并 → 全部特征计算（不含标签/掩码, issue #30 拆层）。
    特征值与拆层前逐位一致: 计算顺序与原 _build_impl 完全相同, 仅把
    fin_risk/amount_ma20 两段（只依赖特征、不依赖标签）上移到标签计算之前。"""
    _status(running=True, stage="build", progress=5, message="读取研究库行情")
    c = conn()
    print("读取日线...", flush=True)
    bars = pd.read_sql(
        "SELECT symbol,date,open,high,low,close,preclose,volume,amount,turn,is_st "
        "FROM zt_daily_bar WHERE date >= ? ORDER BY symbol,date",
        c, params=(START_DATE,))
    bars["date"] = bars["date"].astype(str)
    print(f"  {len(bars)} 行 / {bars.symbol.nunique()} 标的", flush=True)

    lim = pd.read_sql(
        "SELECT symbol,date,is_one_price,streak FROM zt_limit_up_events", c)
    lim["date"] = lim["date"].astype(str)
    lim = lim.drop_duplicates(["symbol", "date"])
    basic = pd.read_sql(
        "SELECT symbol,date,circ_mv,turnover_rate,pe_ttm,pb FROM zt_daily_basic", c)
    basic["date"] = basic["date"].astype(str)
    basic = basic.drop_duplicates(["symbol", "date"])
    env = pd.read_sql(
        "SELECT date,up_count,max_streak,star_count,st_count FROM zt_market_daily", c)
    env["date"] = env["date"].astype(str)
    ev = None
    if FEATSET == "v5":
        print("读取事件表（龙虎榜/预告/快报/停复牌）...", flush=True)
        ev = _read_event_tables(c)
    c.close()
    fund = None
    # issue #18: 财报链路按需加载 —— v6/v7_dyn/v8_rel 特征、财务排雷(FIN_RISK)、
    # 行业 rank 目标(industry_rank)、行业中性化(NEUTRAL=industry/both)都需要
    if (FEATSET in ("v6", "v7_dyn", "v8_rel") or FEATSET == "v6i42" or FIN_RISK
            or TARGET_MODE == "industry_rank"
            or NEUTRAL in ("industry", "both")):
        print("读取财报数据（生产 fundamental, ann_date PIT）...", flush=True)
        fund = _load_fundamentals()

    # ---- 市场情绪（T-1 口径）----
    env = env.sort_values("date")
    env["env_up_ma5"] = env["up_count"].rolling(5, min_periods=2).mean()
    env["env_up_ma20"] = env["up_count"].rolling(20, min_periods=5).mean()
    env["env_up_ratio"] = env["up_count"] / env["env_up_ma20"].replace(0, np.nan)
    env["env_up_z20"] = ((env["up_count"] - env["env_up_ma20"])
                         / env["up_count"].rolling(20, min_periods=5).std()
                         .replace(0, np.nan))
    env["env_star_ratio"] = env["star_count"] / env["up_count"].replace(0, np.nan)
    env = env.rename(columns={"up_count": "env_up", "max_streak": "env_max_streak"})
    env = env[["date", "env_up", "env_max_streak", "env_up_ma5", "env_up_ratio",
               "env_up_z20", "env_star_ratio"]]
    env = env.shift(1).assign(date=env["date"])

    print("合并事件/市值/情绪...", flush=True)
    df = bars.merge(lim, on=["symbol", "date"], how="left")
    df = df.merge(basic, on=["symbol", "date"], how="left")
    df = df.merge(env, on="date", how="left")
    del bars, lim, basic, env
    if ev is not None:
        print("合并事件数据（PIT 对齐, issue #12）...", flush=True)
        df = _merge_events_v5(df, *ev)
        del ev
    if fund is not None:
        print("合并财报数据（ann_date PIT 对齐, issue #16）...", flush=True)
        df = _merge_fundamentals(df, fund)
        del fund
    if config.FUND_EXT:
        print("合并 fundamental_ext（研究库, ann_date PIT + 横截面秩标准化, "
              "issue #42）...", flush=True)
        df = _merge_fund_ext(df, _load_fund_ext())


    df["is_one_price"] = pd.to_numeric(df["is_one_price"], errors="coerce").fillna(0)
    # issue #40 P0-2: 原 fillna(0) 把「is_st 未回填」静默当非 ST, 使 ST 过滤形同虚设
    # (zt_daily_bar.is_st 曾 99.99% NULL)。改为缺失率 >1% 直接抛错, 要求先跑
    # `python zt_backfill.py is_st` 回填; 少量残留 NaN 才降级为 0。
    _st = pd.to_numeric(df["is_st"], errors="coerce")
    _st_null = float(_st.isna().mean()) if len(df) else 0.0
    if _st_null > 0.01:
        raise RuntimeError(
            f"zt_daily_bar.is_st 缺失率 {_st_null:.2%} > 1%, ST 过滤不可信 "
            "(先跑 zt_backfill.py is_st 回填, 或重建底座 parquet)")
    df["is_st"] = _st.fillna(0).astype("int8")
    for col in ("open", "high", "low", "close", "preclose", "volume", "amount", "turn"):
        df[col] = pd.to_numeric(df[col], errors="coerce")

    print("计算特征（引擎口径）...", flush=True)
    df = df.sort_values(["symbol", "date"], kind="stable").reset_index(drop=True)
    g = df.groupby("symbol", sort=False)
    close = df["close"]

    df["pct"] = g["close"].pct_change() * 100
    df["pct_lag"] = g["pct"].shift(1)
    for w in (5, 10, 20, 60, 120, 250):
        df[f"ret_{w}"] = g["close"].pct_change(w) * 100
    df["amp"] = (df["high"] - df["low"]) / df["preclose"].replace(0, np.nan)
    df["amp5"] = g["amp"].transform(lambda s: s.rolling(5, min_periods=2).mean())
    df["amp20"] = g["amp"].transform(lambda s: s.rolling(20, min_periods=5).mean())
    df["amp_ratio"] = df["amp5"] / df["amp20"].replace(0, np.nan)

    for w in (5, 10, 20, 60, 120):
        df[f"_ma{w}"] = g["close"].transform(
            lambda s, w=w: s.rolling(w, min_periods=max(2, w // 2)).mean())
        df[f"ma{w}_dev"] = close / df[f"_ma{w}"] - 1
    df["ma20_slope5"] = df["_ma20"] / g["_ma20"].shift(5) - 1
    df["ma60_slope"] = df["_ma60"] / g["_ma60"].shift(20) - 1

    roll_max250 = g["close"].transform(lambda s: s.rolling(250, min_periods=60).max())
    df["max_dd_250"] = close / roll_max250 - 1

    df["vol5"] = g["pct"].transform(lambda s: s.rolling(5, min_periods=2).std())
    df["vol20"] = g["pct"].transform(lambda s: s.rolling(20, min_periods=10).std())
    df["vol60"] = g["pct"].transform(lambda s: s.rolling(60, min_periods=20).std())
    df["vol_ratio_5_20"] = df["vol5"] / df["vol20"].replace(0, np.nan)
    df["vol_ratio_20_60"] = df["vol20"] / df["vol60"].replace(0, np.nan)

    df["turn5"] = g["turn"].transform(lambda s: s.rolling(5, min_periods=2).mean())
    df["turn20"] = g["turn"].transform(lambda s: s.rolling(20, min_periods=5).mean())
    df["turn_ratio"] = df["turn"] / df["turn20"].replace(0, np.nan)
    df["turn5_ratio"] = df["turn5"] / df["turn20"].replace(0, np.nan)

    vma20 = g["volume"].transform(lambda s: s.rolling(20, min_periods=5).mean())
    vma5 = g["volume"].transform(lambda s: s.rolling(5, min_periods=2).mean())
    df["volume_ratio"] = df["volume"] / vma20.replace(0, np.nan)
    df["vol_ma5_ratio"] = vma5 / vma20.replace(0, np.nan)

    high60 = g["high"].transform(lambda s: s.rolling(60, min_periods=20).max())
    low60 = g["low"].transform(lambda s: s.rolling(60, min_periods=20).min())
    df["high60_dist"] = close / high60 - 1
    df["low60_dist"] = close / low60 - 1
    df["pos60"] = (close - low60) / (high60 - low60).replace(0, np.nan)
    rmax20 = g["high"].transform(lambda s: s.rolling(20, min_periods=5).max())
    rmin20 = g["low"].transform(lambda s: s.rolling(20, min_periods=5).min())
    df["range20"] = (rmax20 - rmin20) / close.replace(0, np.nan)

    df["up_days20"] = g["pct"].transform(
        lambda s: (s > 0).rolling(20, min_periods=5).sum())
    df["limit_up"] = (df["pct"] >= _board_limit(df["symbol"]) - 0.5).astype("int8")
    df["limit20"] = g["limit_up"].transform(
        lambda s: s.rolling(20, min_periods=5).sum())
    df["limit60"] = g["limit_up"].transform(
        lambda s: s.rolling(60, min_periods=10).sum())

    df["log_cap"] = np.log((df["circ_mv"] / 1e4).clip(lower=1.0)).astype("float32")
    df["is_main"] = _is_main(df["symbol"]).astype("int8")
    df["listed_n"] = g.cumcount()

    print("计算新增量价/形态因子...", flush=True)
    rng = (df["high"] - df["low"]).replace(0, np.nan)
    df["close_pos"] = (close - df["low"]) / rng
    df["upper_shadow"] = (df["high"] - np.maximum(df["open"], close)) / df["preclose"].replace(0, np.nan)
    df["lower_shadow"] = (np.minimum(df["open"], close) - df["low"]) / df["preclose"].replace(0, np.nan)
    df["gap"] = df["open"] / df["preclose"].replace(0, np.nan) - 1
    vwap = df["amount"] / (df["volume"].replace(0, np.nan) * 100)
    df["vwap_dev"] = close / vwap.replace(0, np.nan) - 1
    amt_ma5 = g["amount"].transform(lambda s: s.rolling(5, min_periods=2).mean())
    amt_ma20 = g["amount"].transform(lambda s: s.rolling(20, min_periods=5).mean())
    df["amount_ratio5"] = amt_ma5 / amt_ma20.replace(0, np.nan)
    df["log_amount20"] = np.log(amt_ma20.clip(lower=1.0))
    df["turn_cv20"] = (g["turn"].transform(lambda s: s.rolling(20, min_periods=5).std())
                       / g["turn"].transform(lambda s: s.rolling(20, min_periods=5).mean())
                       .replace(0, np.nan))
    df["big_up20"] = g["pct"].transform(
        lambda s: (s > 5).rolling(20, min_periods=5).sum())
    lim_px = df["preclose"] * (1 + _board_limit(df["symbol"]) / 100 - 0.005)
    df["limit_fail"] = ((df["high"] >= lim_px) & (df["limit_up"] == 0)).astype("int8")
    df["limit_fail20"] = g["limit_fail"].transform(
        lambda s: s.rolling(20, min_periods=5).sum())
    df["down_vol20"] = g["pct"].transform(
        lambda s: s.where(s < 0, 0).rolling(20, min_periods=5).std())
    df["ret_skew20"] = g["pct"].transform(lambda s: s.rolling(20, min_periods=10).skew())
    df["ma5_ma20_spread"] = df["_ma5"] / df["_ma20"].replace(0, np.nan) - 1
    df["new_high20_dist"] = close / rmax20.replace(0, np.nan) - 1

    # ---- 低位启动特征（§6.5）----
    high120 = g["high"].transform(lambda s: s.rolling(120, min_periods=40).max())
    low120 = g["low"].transform(lambda s: s.rolling(120, min_periods=40).min())
    df["pos120"] = (close - low120) / (high120 - low120).replace(0, np.nan)
    _ma = df[["_ma5", "_ma10", "_ma20", "_ma60"]]
    df["ma_spread"] = _ma.std(axis=1) / df["_ma20"].replace(0, np.nan)
    low20 = g["low"].transform(lambda s: s.rolling(20, min_periods=5).min())
    low20_prev = g["low"].transform(
        lambda s: s.shift(20).rolling(20, min_periods=5).min())
    df["higher_low20"] = low20 / low20_prev.replace(0, np.nan) - 1

    # ---- 量比 × 换手率 × 位置（把用户经验规则可计算化）----
    df["vr5"] = df["volume"] / vma5.replace(0, np.nan)            # 量比代理(日频)
    df["low_pos"] = 1.0 - df["pos120"]                            # 越大=位置越低(仅用于 vp_state)
    _turn = df["turn"].to_numpy(dtype="float64")
    _vr = df["vr5"].to_numpy(dtype="float64")
    _lp = df["low_pos"].to_numpy(dtype="float64")
    vp = np.zeros(len(df), dtype="float32")
    vp[(_turn > 5) & (_vr >= 2) & (_vr < 3)] = 1.0                    # 规则1 启动
    vp[(_turn >= 5) & (_turn <= 10) & (_vr >= 3) & (_vr <= 5)] = 2.0  # 规则2 蓄势
    vp[(_turn > 10) & (_vr > 5) & (_lp >= 0.5)] = 2.0                 # 规则3a 低位吸筹
    vp[(_turn > 10) & (_vr > 5) & (_lp < 0.5)] = -2.0                 # 规则3b 高位出货
    vp[(_turn > 5) & (_vr < 2)] = -2.0                               # 规则4 陷阱
    df["vp_state"] = vp

    if FEATSET in _V2_SETS:
        print("计算扩展特征（涨停事件/估值分位/市场情绪）...", flush=True)
        df = _add_v2_features(df)
        g = df.groupby("symbol", sort=False)
    if FEATSET == "v3":
        print("计算 v3 扩展特征（首板回调/Alpha158/炸板率）...", flush=True)
        df = _add_v3_features(df)
        g = df.groupby("symbol", sort=False)
    if FEATSET == "v4":
        print("计算 v4 放巨量事件因子（issue #6）...", flush=True)
        df = _add_v4_features(df)
        g = df.groupby("symbol", sort=False)
    if FEATSET == "v5":
        print("计算 v5 事件特征（issue #12）...", flush=True)
        df = _add_v5_features(df)
        g = df.groupby("symbol", sort=False)
    if FEATSET == "v7_dyn":
        print("计算 v7_dyn 动态因子（issue #18 改动一, 严格 PIT 滚动）...", flush=True)
        df = _add_v7_features(df)
        g = df.groupby("symbol", sort=False)
    if FEATSET == "v8_rel":
        print("计算 v8_rel 行业相对强弱（issue #24 Step 1, PIT ann_date）...", flush=True)
        df = _add_v8_features(df)
        g = df.groupby("symbol", sort=False)
    if FEATSET == "v9_ta":
        print("计算 v9_ta TA 指标（issue #37, 纯 pandas/numpy 逐股 PIT）...",
              flush=True)
        df = _add_v9_ta_features(df)
        g = df.groupby("symbol", sort=False)

    if FIN_RISK:
        print("计算财务排雷标记（issue #18 改动二, 只标记不删行, 剔除在 sim 侧）...",
              flush=True)
        df = _fin_risk_flags(df)
    df["amount_ma20"] = df.groupby("symbol", sort=False)["amount"].transform(
        lambda s: s.rolling(20, min_periods=5).mean())
    return df


def _build_impl(stage="all"):
    """issue #30 拆层构建体: feat=只落底座; label=读底座只算标签/掩码落窄表;
    all=feat 后内存直续算标签, 全程不落临时宽表。meta 契约字段
    (label_variant=LABEL_VARIANT / label_deferred=lab_stats) 保持不变。"""
    t0 = time.time()
    if stage == "label":
        df = _read_base_verified()
    else:
        df = _compute_features()
        _write_base(df)
        if stage == "feat":
            print(f"完成(feat 阶段, issue #30 拆层), 用时 {time.time()-t0:.0f}s",
                  flush=True)
            _status(running=False, stage="build_done", progress=100,
                    message=f"特征底座 {len(df)} 行 / featset={FEATSET}",
                    mode=dict(tag=TAG, window=config.WINDOW, label=LABEL_MODE,
                              up=UP_PCT, dn=DN_PCT, target_pos=TARGET_POS),
                    dataset=dict(rows=int(len(df)), start=str(df["date"].min()),
                                 end=str(df["date"].max()),
                                 symbols=int(df["symbol"].nunique())))
            return
    print("计算标签（三重障碍 + 连续 max_ret, ver=4 T+1 口径）...", flush=True)
    lab, lab_stats = _compute_labels(df)
    for col, v in lab.items():
        df[col] = v
    print(f"  买入日触碰顺延样本 {lab_stats['deferred']} 行 "
          f"({lab_stats['deferred_ratio']:.2%})", flush=True)
    print("过滤训练/交易域...", flush=True)
    mask = (
        (df["is_main"] == 1)
        & (df["is_st"] == 0)
        & (df["limit_up"] == 0)
        & (df["listed_n"] >= 250)
        & (df["amount_ma20"] >= MIN_AMOUNT)
        & (df["close"] >= 2.0)
        & (df["entry_open"] > 0)
        & (df["t1_one_price"] != 1)
        & (df["t1_gap"] < 0.09)          # T+1 高开≥9% 买不进/追高, 剔除假正例
        & (df["bad_adj"] == 0)
        & np.isfinite(df["ret_tb"])
        & np.isfinite(df["max_ret"])
        & df["ma60_dev"].notna()
        & df["ret_60"].notna()
    )
    # issue #30 拆层: 只落窄标签（列清单与旧宽表 extra_keep 同条件）,
    # 特征留在底座, train/sim 经 load_out() 拼接读取, 不再新建全量宽表
    out = df.loc[mask, _label_cols()].copy()
    for col in ("entry_open", "exit_price", "ret_tb", "max_ret", "label_ret", "t1_gap"):
        out[col] = out[col].astype("float32")
    if FEATSET == "v5":
        # 验收 3: 事件特征非空率必须显式输出, 禁止静默全空
        # (诊断列在底座侧, 在过滤后行上输出, 与拆层前同口径)
        ev_cols = [f for f in FEATURES_V5 if f not in FEATURES_V1]
        print("事件特征覆盖率（非空率, 全空即事件链路未通）:", flush=True)
        for col in ev_cols:
            print(f"  {col}: {float(df.loc[mask, col].notna().mean()):.2%}", flush=True)
    if FEATSET in ("v6", "v6i42"):
        # issue #16: 财报特征非空率必须显式输出, 禁止静默全空
        print("财报特征覆盖率（非空率, 全空即财报链路未通）:", flush=True)
        for col in FEATURES_V6_EXTRA:
            print(f"  {col}: {float(df.loc[mask, col].notna().mean()):.2%}", flush=True)
    if config.FUND_EXT:
        # issue #42: 扩展财务特征覆盖率显式输出（秩标准化后 NaN 即无数据）
        print("fund_ext 特征覆盖率（非空率, 全空即 fundamental_ext 链路未通）:",
              flush=True)
        for col in config.FEATURES_FUND_EXT.get("g2", []) \
                + config.FEATURES_FUND_EXT.get("g1", []):
            if col in df.columns:
                print(f"  {col}: {float(df.loc[mask, col].notna().mean()):.2%}",
                      flush=True)
    if FEATSET == "v7_dyn":
        # issue #18: 动态因子非空率显式输出, 禁止静默全空
        print("v7 动态因子覆盖率（非空率, 全空即链路未通）:", flush=True)
        for col in FEATURES_V7_EXTRA:
            print(f"  {col}: {float(df.loc[mask, col].notna().mean()):.2%}", flush=True)
    if FEATSET == "v8_rel":
        # issue #24 Step 1: 行业相对强弱非空率显式输出, 禁止静默全空
        print("v8_rel 行业相对强弱覆盖率（非空率, 全空即链路未通）:", flush=True)
        for col in FEATURES_V8_EXTRA:
            print(f"  {col}: {float(df.loc[mask, col].notna().mean()):.2%}", flush=True)
    if FEATSET == "v9_ta":
        # issue #37 验收1: 6 个 ta_* 覆盖率必须 >=99% 且无 inf, 显式输出不静默
        print("v9_ta TA 指标覆盖率（非空率 / inf 数）:", flush=True)
        for col in FEATURES_V9_EXTRA:
            s = df.loc[mask, col]
            n_inf = int(np.isinf(s.to_numpy(dtype="float64")).sum())
            print(f"  {col}: {float(s.notna().mean()):.2%}  inf={n_inf}", flush=True)
    if FIN_RISK and "fin_risk_flag" in df.columns:
        print(f"fin_risk 标记行占比: "
              f"{float((df.loc[mask, 'fin_risk_flag'] == 1).mean()):.2%}",
              flush=True)
    out = out.sort_values(["date", "symbol"], kind="stable").reset_index(drop=True)
    out.to_parquet(LBL_PARQ, index=False)
    with open(LBL_PARQ.replace(".parquet", ".meta.json"), "w", encoding="utf-8") as f:
        json.dump(dict(kind="label", tag=TAG, base=os.path.basename(FEAT_PARQ),
                       feature_cols=list(FEATURES),
                       window=config.WINDOW, label=LABEL_MODE, featset=FEATSET,
                       up=UP_PCT, dn=DN_PCT, purge=_purge_days(),
                       embargo=config.EMBARGO_DAYS, target_mode=TARGET_MODE,
                       compound_ret=(config.COMPOUND_RET if config.LABEL_MODE == "compound"
                                     else None),
                       compound_dd=(config.COMPOUND_DD if config.LABEL_MODE == "compound"
                                    else None),
                       fin_risk=bool(FIN_RISK), logic_ver=LABEL_LOGIC_VER,
                       label_variant=LABEL_VARIANT,
                       label_deferred=lab_stats["deferred"],
                       label_deferred_ratio=round(lab_stats["deferred_ratio"], 4),
                       rows=int(len(out)),
                       start=str(out["date"].min()), end=str(out["date"].max())),
                  f, ensure_ascii=False, indent=1)

    print(f"{os.path.basename(LBL_PARQ)}（窄标签, issue #30 拆层）: "
          f"{len(out)} 行 x {out.shape[1]} 列", flush=True)
    print(f"  底座 {os.path.basename(FEAT_PARQ)} + 指纹 {json.dumps(_db_fingerprint())}",
          flush=True)
    print(f"  日期 {out['date'].min()} ~ {out['date'].max()}, "
          f"标的 {out['symbol'].nunique()}", flush=True)
    print(f"  正收益 {float((out['ret_tb'] > 0).mean()):.2%}, "
          f"止盈 {float((out['ret_tb'] >= UP_PCT - 0.001).mean()):.2%}, "
          f"止损 {float((out['ret_tb'] <= -DN_PCT + 0.001).mean()):.2%}", flush=True)
    print(f"  连续标签 max_ret 均值 {float(out['max_ret'].mean()):+.2%}, "
          f"≥10% 占比 {float((out['max_ret'] >= 0.10).mean()):.2%}", flush=True)
    print(f"  未来{config.WINDOW + 1}日出现涨停 {float(out['fut_limit'].mean()):.2%}", flush=True)
    print(f"完成, 用时 {time.time()-t0:.0f}s", flush=True)
    _status(running=False, stage="build_done", progress=100,
            message=f"窄标签 {len(out)} 行 / 底座 featset={FEATSET}",
            mode=dict(tag=TAG, window=config.WINDOW, label=LABEL_MODE,
                      up=UP_PCT, dn=DN_PCT, target_pos=TARGET_POS),
            dataset=dict(rows=int(len(out)), start=str(out["date"].min()),
                         end=str(out["date"].max()),
                         symbols=int(out["symbol"].nunique())))


