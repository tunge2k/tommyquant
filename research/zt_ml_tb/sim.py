# -*- coding: utf-8 -*-
"""涨停前择时 ML · 组合模拟与批处理 (从 zt_ml_tb.py 拆分, 行为不变)

sim(): 读 OOS 打分 → 组合级模拟 (TopK/障碍离场/成本) → 追加结果 json;
sweep/roll/cv: 网格批处理 / 滚动重训 / Purged K 折 (ctx 只读一次)。
"""
from __future__ import annotations

import hashlib
import itertools
import json
import re
import os
import time

import numpy as np
import pandas as pd

from .build import conn, load_out
from .train import (_alpha_metrics, _lgb_params, _THREADS,
                     _lgb_train_valid, _purge_days, _status, _year_metrics)
from . import config
from .config import (RESULT, ROLL_RESULT, CV_RESULT, EQUITY, TRADES,
                     FEATURES, TAG, _SFX, TARGET_POS, LADDER_ARM, LADDER_SLOPE,
                     LADDER_BASE, COST_DIAG, TRAIN_RATIO, FIRST_TEST_YEAR,
                     START_DATE, CV_FOLDS, CV_PURGE, OOS_PARQ, MONO,
                     COST, COST_SENS, COST_SOURCE, MIN_AMOUNT, TARGET_DAILY)

def _max_dd(equity: np.ndarray) -> float:
    peak = np.maximum.accumulate(equity)
    return float((equity / peak - 1).min())


def _benchmark(d0: str, d1: str) -> pd.Series:
    """全市场等权基准（主板非 ST、成交额≥5000 万, 不剔除涨停日）

    不能用训练样本直接算基准: 样本已剔除 T 日涨停, 会系统性拉低均值。
    """
    c = conn()
    b = pd.read_sql(
        "SELECT symbol,date,pct_chg,amount FROM zt_daily_bar "
        "WHERE date>=? AND date<=? AND COALESCE(is_st,0)=0",
        c, params=(d0, d1))
    c.close()
    b["date"] = b["date"].astype(str)
    pure = b["symbol"].str[2:]
    b = b[~pure.str.startswith(("30", "688", "689", "8", "4", "92"))]
    b = b[pd.to_numeric(b["amount"], errors="coerce") >= MIN_AMOUNT]
    # 不复权价拆股会产生假暴跌, 单日涨跌幅裁剪到主板涨跌停附近
    b["p"] = pd.to_numeric(b["pct_chg"], errors="coerce").clip(-11, 11) / 100
    return b.groupby("date")["p"].mean()


def _benchmark_etf(start: str, end: str):
    """ETF 基准年化（项目文档 §11 口径, ETF 基准年化约 19.68%）。

    TODO: 库内尚无现成的 ETF 基准行情表/实现（需宽基 ETF 复权收盘序列,
    如 510300/510500, 按日期区间折算年化）。接入数据源前返回 None,
    不编造数值。结果 JSON 的 benchmark_annual_etf 字段保持 None。
    """
    return None


def _benchmark_pool_annual(df: pd.DataFrame, dates, n_days: int):
    """标的池等权基准年化（问题4 双基准）: 每日标的池候选 pct 的横截面均值复利。

    `_benchmark` 是全市场等权（主板非 ST 3000+ 只）, 牛市窗口年化可达 70%+,
    单边选股策略天然跑不赢——那是口径错配, 不是模型问题（2019-07~2021-08
    val 段基准年化 +72.29% 即此例）。池子基准按「不选股、等权买当日全部
    候选」计, 与策略年化对比即隔离出池子 beta 之后的选股层超额。
    数据集已剔除 |pct|>11.5 的异常行（build.py BAD 过滤）, 不再二次裁剪;
    合成测试数据无 pct 列时降级返回 None, 不影响其余指标。
    """
    if "pct" not in df.columns or not n_days:
        return None
    r = df.groupby("date")["pct"].mean() / 100.0
    r = r.reindex(dates).fillna(0.0)
    total = float((1 + r).prod() - 1)
    return float((1 + total) ** (252 / max(n_days, 1)) - 1)


_BARS_CACHE = {}


def _load_bars(dmin: str, dmax: str) -> dict:
    """trail 模式原始日线（zt_daily_bar）: 数据集没有 high/low 且过滤掉了
    limit_up==1 的行——涨停日恰是移动止损最需要看到的日子, 必须直接查库。

    模块级缓存按 (dmin, dmax) 键控, 同进程多次 sim 复用（网格扫描不重复查库）。
    返回 {symbol: (dates, open, high, low, close)}: dates 升序字符串数组,
    价格 float32; 不透视成 date×symbol 宽表, 控制内存峰值。
    查日用 np.searchsorted; 当日无行 = 停牌, 调用方跳过。"""
    key = (dmin, dmax)
    if key in _BARS_CACHE:
        return _BARS_CACHE[key]
    c = conn()
    b = pd.read_sql("SELECT symbol,date,open,high,low,close FROM zt_daily_bar "
                    "WHERE date >= ? AND date <= ?", c, params=(dmin, dmax))
    c.close()
    b["date"] = b["date"].astype(str)
    bars = {}
    for sym, g in b.groupby("symbol", sort=False):
        g = g.sort_values("date")
        bars[sym] = (g["date"].to_numpy(),
                     g["open"].to_numpy("float32"),
                     g["high"].to_numpy("float32"),
                     g["low"].to_numpy("float32"),
                     g["close"].to_numpy("float32"))
    _BARS_CACHE[key] = bars
    return bars


def _read_any(src, default_path):
    """src 可为 DataFrame(测试注入)/路径 str/None(默认源);
    default_path 可传路径 str 或可调用(issue #30: load_out 底座+窄标签拼接)"""
    if isinstance(src, pd.DataFrame):
        return src
    if src:
        return pd.read_parquet(src)
    return default_path() if callable(default_path) else pd.read_parquet(default_path)


# issue #43 Step1.1: sim 路径列裁剪白名单 —— sim 全链路(_load_ctx 派生面板 /
# _sim_ctx 逐日循环 / 组合基准)只消费这些列, 其余 80+ 列为 train 专用特征。
# open/键列必须保留: _join_base_label 的 entry_open=open.shift(-1) 抽样强校验要用;
# ret_20/pos60 为 POS_CAP 高位票过滤, fin_risk_flag 为排雷(列缺失时自动降级)。
SIM_COLS = ["symbol", "date", "open", "close", "pct", "env_up_ratio",
            "entry_date", "exit_date", "entry_open", "exit_price", "max_ret",
            "ret_20", "pos60", "fin_risk_flag"]


def _panel_cache_path(data, oos):
    """issue #43 Step1.3: sim 面板缓存路径。
    键 = (data, FEAT/LBL 源, oos) 各文件 路径+mtime_ns+size 指纹;
    指纹不匹配 → 路径不同 → 自动重建。测试注入(DataFrame)返回 None 跳过缓存。"""
    if isinstance(data, pd.DataFrame) or isinstance(oos, pd.DataFrame):
        return None
    parts = []
    if data:
        parts.append(str(data))
    else:
        parts += [str(config.FEAT_PARQ), str(config.LBL_PARQ)]
    parts.append(str(oos or OOS_PARQ))
    h = hashlib.md5()
    for p in parts:
        try:
            st = os.stat(p)
        except OSError:
            return None                      # 源文件缺失 → 不缓存
        h.update(f"{p}|{st.st_mtime_ns}|{st.st_size}".encode())
    return os.path.join(config.OUT_DIR, f"ml_tb_simpanel_{h.hexdigest()[:16]}.parquet")


def _panel_cache_keep(path: str, cap: int = 2):
    """面板缓存 LRU 上限(按 mtime, 保留最近 cap 份): 防多 tag 面板堆积撑爆磁盘。
    只删本项目 ml_tb_simpanel_*.parquet, 不碰任何 result/oos/experiments 文件。"""
    try:
        panels = [os.path.join(config.OUT_DIR, f) for f in os.listdir(config.OUT_DIR)
                  if f.startswith("ml_tb_simpanel_") and f.endswith(".parquet")]
        panels.sort(key=os.path.getmtime)
        for old in panels[:-cap] if cap > 0 else []:
            if old != path:
                os.remove(old)
    except OSError:
        pass


def _exit_breakdown(tr):
    """离场原因诊断（P13.5）: 每类原因的笔数/占比/平均单笔收益/平均持有/PnL 合计"""
    if tr is None or not len(tr):
        return {}
    out = {}
    for reason, g in tr.groupby("reason"):
        out[str(reason)] = dict(
            n=int(len(g)), pct=round(float(len(g) / len(tr)), 4),
            avg_ret=round(float(g["ret"].mean()), 5),
            avg_hold=round(float(g["hold"].mean()), 2),
            pnl_sum=round(float(g["pnl"].sum()), 2))
    return out


def _load_ctx(data=None, oos=None, bars=None):
    """一次性加载数据集 + OOS 打分并派生面板（close_wide / rank / env / pending）。

    P13: sweep 进程内只调一次, 所有配置共用同一个 ctx——2GB 数据集 parquet
    与 DB 日线（_load_bars 模块级缓存）都不重复读。data/oos 可传 DataFrame
    （测试注入）或路径 str; 缺省经 _read_any 用 load_out()（底座+窄标签拼接,
    回退旧宽表）。
    issue #43: 默认走 sim 列裁剪(SIM_COLS) + 面板缓存(指纹命中直接读面板,
    不再读 3.5GB 底座; 指纹不匹配自动重建并原子落盘; LRU 保留最近 2 份)。
    注入 DataFrame 的调用方(测试)完全不受影响。"""
    cache_p = _panel_cache_path(data, oos)
    df = None
    oosdf = None
    if cache_p and os.path.exists(cache_p):
        try:
            df = pd.read_parquet(cache_p)
            print(f"[panel-cache] 命中: {os.path.basename(cache_p)} "
                  f"({os.path.getsize(cache_p) / 1e6:.0f} MB)", flush=True)
        except Exception as e:               # 半截/损坏缓存 → 重建
            print(f"[panel-cache] 读取失败, 重建: {e}", flush=True)
            df = None
    if df is None:
        df = _read_any(data, lambda: load_out(columns=SIM_COLS))
        oosdf = _read_any(oos, OOS_PARQ)
        df = df.merge(oosdf, on=["date", "symbol"], how="inner")
        if not len(df):
            raise RuntimeError("样本外打分为空: 请先运行 holdout 生成 OOS")
        # 当日横截面排名（分数越高排名越靠前）, 用于排名轮换
        df["rank"] = df.groupby("date")["score"].rank(ascending=False, method="min")
        if cache_p:
            try:
                tmp = cache_p + ".tmp"
                df[[c for c in SIM_COLS + ["score", "rank"] if c in df.columns]] \
                    .to_parquet(tmp, index=False)
                os.replace(tmp, cache_p)     # 原子落盘, 读者只会见完整版
                _panel_cache_keep(cache_p)
                print(f"[panel-cache] 已落盘: {os.path.basename(cache_p)} "
                      f"({os.path.getsize(cache_p) / 1e6:.0f} MB)", flush=True)
            except OSError as e:
                print(f"[panel-cache] 写入失败(不影响模拟): {e}", flush=True)
    print(f"模拟样本 {len(df)} 行, {df['date'].min()} ~ {df['date'].max()}", flush=True)
    env = df.groupby("date")["env_up_ratio"].first().to_dict()
    rank_map = df.set_index(["date", "symbol"])["rank"].to_dict()

    # issue #43 二轮: set() 逐元素 Python 哈希 np.str_ 实测 9.14s,
    # pd.unique 向量化等价(concat 去重 + dropna ≈ 三个集合的并), ~1.5s。
    dates = np.array(sorted(pd.unique(pd.concat(
        [df["date"], df["entry_date"], df["exit_date"]],
        ignore_index=True).dropna())))
    # 真实交易日索引: config.MIN_HOLD / config.COOLDOWN 按交易日计数（busday_count 是工作日, 会高估约 4%）
    date_idx = {d: i for i, d in enumerate(dates)}
    close_wide = df.pivot_table(index="date", columns="symbol", values="close",
                                aggfunc="last").sort_index()
    close_wide = close_wide.reindex(dates).ffill()

    # 每日候选: 多取几名, 供补位/换手（排名缓冲需要备选）; rank 用于换入门槛 config.ENTRY_RANK。
    # pool_n 按全局参数取, 须覆盖网格内 topn+buffer+5 的最大值（sweep 网格 ≤ 5+4+5=14）
    pool_n = max(config.TOP_N + config.RANK_BUFFER + 5, 14)
    # max_ret 随候选元组传递（键是打分日, 离场日查 map 会错位一天 → 不用 map）
    cand = {}
    fin_stats = None
    # issue #19 阶段二: 高位票进场过滤（只剔除买入候选, 不碰训练/打分/离场）。
    # POS_CAP>0 开启: T 日 ret_20 > POS_CAP_RET20 或 pos60 > POS_CAP_POS60 剔除。
    pos_cap_stats = None
    pos_cap_on = (config.POS_CAP > 0
                  and {"ret_20", "pos60"} <= set(df.columns))
    if pos_cap_on:
        pos_cap_stats = dict(ret20=0, pos60=0, total=0,
                             ret20_th=config.POS_CAP_RET20,
                             pos60_th=config.POS_CAP_POS60)

        def _cap_filter(g_):
            hi20 = g_["ret_20"] > config.POS_CAP_RET20
            hp60 = g_["pos60"] > config.POS_CAP_POS60
            bad = hi20 | hp60
            pos_cap_stats["ret20"] += int(hi20.sum())
            pos_cap_stats["pos60"] += int(hp60.sum())
            pos_cap_stats["total"] += int(bad.sum())
            return g_[~bad]
    else:
        def _cap_filter(g_):
            return g_
    # issue #18 改动二: 财务排雷（只作用于买入候选, 不碰训练/标签/OOS 打分）。
    # hard: 命中硬风险的候选直接剔除; soft: 非风险候选优先, 风险候选只作
    # 补位（池内非风险候选不足 pool_n 时才按分数补入）。默认 FIN_RISK=0 不做任何事。
    if config.FIN_RISK and "fin_risk_flag" in df.columns:
        risky = df["fin_risk_flag"] == 1
        fin_stats = dict(mode=config.FIN_RISK_MODE,
                         risky_scored_rows=int(risky.sum()))
        for d, g_ in df.groupby("date", sort=False):
            g_ = _cap_filter(g_)
            safe = g_[g_["fin_risk_flag"] == 0].nlargest(pool_n, "score")
            if config.FIN_RISK_MODE == "soft":
                short = pool_n - len(safe)
                if short > 0:
                    fill = g_[g_["fin_risk_flag"] == 1].nlargest(short, "score")
                    safe = pd.concat([safe, fill])
                    fin_stats["soft_backfill_rows"] = \
                        fin_stats.get("soft_backfill_rows", 0) + len(fill)
            else:
                fin_stats["hard_excluded_rows"] = \
                    fin_stats.get("hard_excluded_rows", 0) + int((g_["fin_risk_flag"] == 1).sum())
            cand[d] = list(zip(safe["symbol"], safe["score"], safe["entry_open"],
                               safe["entry_date"], safe["exit_date"],
                               safe["exit_price"], safe["rank"], safe["max_ret"]))
    else:
        for d, g_ in df.groupby("date", sort=False):
            g_ = _cap_filter(g_)
            top = g_.nlargest(pool_n, "score")
            cand[d] = list(zip(top["symbol"], top["score"], top["entry_open"],
                               top["entry_date"], top["exit_date"], top["exit_price"],
                               top["rank"], top["max_ret"]))

    pending = {}     # entry_date -> [(score, sym, entry_px, exit_date, exit_px, rank, max_ret)]
    for d, rows in cand.items():
        for sym, sc, ep, ed, xd, xp, rk, mr in rows:
            if isinstance(ed, str) and isinstance(xd, str):
                pending.setdefault(ed, []).append(
                    (float(sc), sym, float(ep), xd, float(xp), int(rk), float(mr)))

    oos_path = ("(内存 DataFrame)" if isinstance(oos, pd.DataFrame)
                else str(oos or OOS_PARQ))
    symbols = sorted(set(df["symbol"]))
    sym_idx = {s: i for i, s in enumerate(symbols)}
    return dict(df=df, dates=dates, date_idx=date_idx, close_wide=close_wide,
                env=env, rank_map=rank_map, pending=pending, fin_risk=fin_stats,
                pos_cap=pos_cap_stats,
                symbols=symbols, sym_idx=sym_idx, bars=bars,
                oos_path=oos_path,
                # issue #43: 面板缓存命中时不加载 oosdf, oos 行数只读 1 列统计
                oos_rows=(int(len(oosdf)) if oosdf is not None
                          else int(pd.read_parquet(str(oos or OOS_PARQ),
                                                   columns=["symbol"]).shape[0])),
                oos_dmin=str(dates[0]), oos_dmax=str(dates[-1]))


def _sim_ctx(ctx, gate: bool, cost: float, params: dict = None):
    """单次组合模拟（指定单边成本）, 数据/面板来自 ctx（_load_ctx 产出, 可复用）。

    params（P13 sweep 网格）覆盖执行参数, 缺省回落到模块全局:
      topn/minhold/buffer/gate/rotate/cooldown/entry_rank/
      exit_mode/trail_trig/trail_pct/init_stop/max_hold/tp_pct/target_pos

    执行口径:
      - 目标仓位（75%）, 每个槽位 = 总权益 * target_pos / top_n
      - T 日收盘打分 → T+1 开盘买入（entry_open）
      - exit_mode=fixed: 障碍/到期按预计算 exit_date/exit_price 离场
      - exit_mode=trail: 忽略预计算离场, 用 zt_daily_bar 原始日线跑移动止损状态机
        （peak/activated 收盘后更新、次日起生效; 到期按 max_hold 收盘离场）
      - 排名轮换: 持有 ≥ minhold 且当日排名跌出 top_n + buffer → 收盘卖出
    """
    pr = params or {}
    top_n = int(pr.get("topn", config.TOP_N))
    min_hold = int(pr.get("minhold", config.MIN_HOLD))
    rank_buffer = int(pr.get("buffer", config.RANK_BUFFER))
    gate_thresh = float(pr.get("gate", config.GATE))
    rotate = bool(pr.get("rotate", config.ROTATE))
    cooldown = int(pr.get("cooldown", config.COOLDOWN))
    entry_rank = int(pr.get("entry_rank", config.ENTRY_RANK))
    exit_mode = pr.get("exit_mode", config.EXIT_MODE)
    trail_trig = float(pr.get("trail_trig", config.TRAIL_TRIG))
    trail_pct = float(pr.get("trail_pct", config.TRAIL_PCT))
    init_stop = float(pr.get("init_stop", config.INIT_STOP))
    ladder_arm = float(pr.get("ladder_arm", LADDER_ARM))
    ladder_slope = float(pr.get("ladder_slope", LADDER_SLOPE))
    ladder_base = float(pr.get("ladder_base", LADDER_BASE))
    max_hold = int(pr.get("max_hold", config.MAX_HOLD)) or config.WINDOW
    tp_pct = float(pr.get("tp_pct", config.TP_PCT))
    target_pos = float(pr.get("target_pos", TARGET_POS))
    fill_mode = pr.get("fill_mode", config.FILL_MODE)        # issue #7: barrier|close|next_open
    limit_filter = bool(pr.get("limit_filter", config.LIMIT_FILTER))  # issue #7: 封板顺延

    dates = ctx["dates"]
    date_idx = ctx["date_idx"]
    close_wide = ctx["close_wide"]
    env = ctx["env"]
    rank_map = ctx["rank_map"]
    pending = ctx["pending"]
    # trail 模式需要入场后的日内价格路径（数据集无 high/low 且剔除了涨停行）→ 查库取原始日线
    # （模块级缓存: 同一日期区间多个配置共用, 只查一次 DB）
    # issue #7: close/next_open 结算与封板判定同样需要原始日线（涨停日被数据集剔除）
    need_bars = (exit_mode in ("trail", "ladder") or fill_mode != "barrier" or limit_filter)
    bars = ctx.get("bars") or (
        _load_bars(ctx["oos_dmin"], ctx["oos_dmax"]) if need_bars else None)

    pos, cash, trades = {}, 1e6, []
    flows = []               # issue #8: 买卖双向流水（旁路记录, 不参与任何决策）
    fill_stats = dict(close_fill=0, next_open_fill=0, seal_blocked=0,
                      seal_defer_days=0,   # issue #7 诊断计数
                      t1_same_day_defer=0)  # issue #19: 旧数据集当日离场顺延计数
    equity_dates, equity = [], []
    bought_notional = 0.0

    def _close(sym, p, d, px, hold, reason):
        """按给定价格成交: 记录逐笔平仓明细 + 卖出流水（issue #8）, 回款直接入账。
        收益计算与旧版逐项一致, flows 只是旁路记录, 不参与任何决策。"""
        nonlocal cash
        buy_px = p["entry_px"] * (1 + cost)
        sell_px = px * (1 - cost)
        proceeds = float(p["shares"] * sell_px)   # 实际入账金额（唯一权威值）
        gross = float(p["shares"] * px)
        trades.append(dict(
            sym=sym, entry=p["entry_date"], exit=d,
            entry_px=round(float(p["entry_px"]), 3), exit_px=round(float(px), 3),
            shares=int(round(float(p["shares"]))),
            notional=round(float(p["shares"] * p["entry_px"]), 2),
            pnl=round(float(p["shares"] * (sell_px - buy_px)), 2),
            ret=round(float(sell_px / buy_px - 1), 6),
            hold=int(hold), reason=reason,
            score=round(float(p.get("score", 0.0)), 6)))
        cash += proceeds
        # 验收3 对账要求 flows 重放 == equity[-1]: fee 记为「gross - 实际入账」补数,
        # 与现金路径共用同一个 proceeds, 彻底消除浮点分组/精度差(记录值曾落在
        # float32 网格上, 与 float64 现金路径每笔差数百元, 累计 ~2.2 万)。
        # 展示层(ml_monitor)自行格式化。
        flows.append(dict(
            side="sell", sym=sym, date=d,
            price=round(float(px), 3),
            shares=int(round(float(p["shares"]))),
            notional=gross,
            fee=gross - proceeds,
            cash_after=float(cash),
            pnl=round(float(p["shares"] * (sell_px - buy_px)), 2),
            ret=round(float(sell_px / buy_px - 1), 6),
            hold=int(hold), reason=reason,
            score=round(float(p.get("score", 0.0)), 6)))

    def _seal_locked(sym, arr, j):
        """issue #7 验证2: 触发日是否封板。判据: 一字板(open==high==low) 或
        收盘涨幅 ≥ 板块涨停阈值×0.98（主板 9.8% / 创业·科创 19.8%, 按代码前缀）"""
        bd, bo, bh, bl, bc = arr
        if np.isfinite(bo[j]) and bo[j] == bh[j] == bl[j]:
            return True
        if j > 0 and np.isfinite(bc[j]) and np.isfinite(bc[j - 1]) and bc[j - 1] > 0:
            pure = str(sym)[2:]
            lim = 19.8 if pure.startswith(("30", "688", "689")) else 9.8
            if (float(bc[j]) / float(bc[j - 1]) - 1) * 100 >= lim:
                return True
        return False

    def _tp_fill(sym, d, xpx):
        """issue #7: 止盈触发日的保守结算（只改止盈侧, 止损/到期不动）。
        - limit_filter: 触发日封板 → 顺延至下一非封板交易日, 按当日开盘成交
        - fill_mode=close: 触发日收盘价成交; next_open: 次日开盘价成交
        无行情(停牌)/越界时回退障碍价, 与 barrier 口径一致。"""
        arr = (bars or {}).get(sym)
        if arr is None:
            return xpx
        bd, bo, bh, bl, bc = arr
        j = int(np.searchsorted(bd, d))
        if j >= len(bd) or bd[j] != d:
            return xpx
        if limit_filter and _seal_locked(sym, arr, j):
            k = j + 1
            while k < len(bd) and _seal_locked(sym, arr, k):
                k += 1
            fill_stats["seal_blocked"] += 1
            fill_stats["seal_defer_days"] += k - j
            if k < len(bd) and np.isfinite(bo[k]):
                return float(bo[k])
            return float(bc[min(k, len(bd) - 1)])
        if fill_mode == "close":
            fill_stats["close_fill"] += 1
            return float(bc[j]) if np.isfinite(bc[j]) else xpx
        if fill_mode == "next_open":
            fill_stats["next_open_fill"] += 1
            if j + 1 < len(bd) and np.isfinite(bo[j + 1]):
                return float(bo[j + 1])
            return float(bc[j]) if np.isfinite(bc[j]) else xpx
        return xpx

    last_exit_idx = -10 ** 9   # 最近一次离场的交易日索引（config.COOLDOWN 用）
    for di, d in enumerate(dates):
        n_before = len(trades)
        allow_new = True
        if gate:
            r = env.get(d, np.nan)
            allow_new = (not np.isfinite(r)) or (r >= gate_thresh)
        # 冷静期: 任何离场后 cooldown 个交易日内不新开仓（只禁买入, 已有持仓照常离场）。
        # 被跳过的候选信号直接丢弃——候选的 entry_date 固定为 T+1, 无法延后买入。
        if cooldown and di - last_exit_idx <= cooldown:
            allow_new = False
        # 1) 进场（开盘价成交）
        if allow_new:
            for sc, sym, ep, xd, xp, rk, mr in sorted(pending.get(d, []), reverse=True):
                if len(pos) >= top_n:
                    break
                if sym in pos or not np.isfinite(ep) or ep <= 0:
                    continue
                if rk > (entry_rank or top_n):   # 换入门槛: 边缘排名标的不买
                    continue
                slot = (equity[-1] if equity else cash) * target_pos / top_n
                notional = min(cash, slot)
                if notional < 1000:
                    continue
                shares = notional / (ep * (1 + cost))
                cash_out = shares * ep * (1 + cost)   # 实际扣款（唯一权威值）
                cash -= cash_out
                bought_notional += shares * ep
                # issue #19: T+1 口径——ver=4 数据集保证 exit_date > entry_date;
                # 旧数据集残留 xd<=d（买入日即离场, 当日不可卖）→ 顺延到进场后
                # 第一个交易日, 离场价沿用预计算值（防御路径, 新数据不会触发）。
                if xd <= d and d in date_idx and date_idx[d] + 1 < len(dates):
                    xd = dates[date_idx[d] + 1]
                    fill_stats["t1_same_day_defer"] += 1
                hold = (max(1, date_idx[xd] - date_idx[d])
                        if (xd in date_idx and xd > d) else 1)
                pos[sym] = dict(shares=shares, entry_px=ep, entry_date=d,
                                exit_date=xd, exit_px=xp, hold=hold, score=float(sc),
                                peak=float(ep), activated=False,   # trail 状态机初始态
                                max_ret=float(mr))                 # 打分日标签: 止盈放开判定用
                # issue #8: 买入流水（cash 已在上方扣款, cash_after 为扣款后余额）
                flows.append(dict(
                    side="buy", sym=sym, date=d,
                    price=round(float(ep), 3),
                    shares=int(round(float(shares))),
                    notional=float(shares * ep),
                    fee=float(cash_out) - float(shares * ep),   # 补数: 重放==实际扣款
                    cash_after=float(cash),
                    reason="entry", score=round(float(sc), 6)))
        if exit_mode in ("trail", "ladder"):
            # 2) 移动止损/移动止盈（盘中触发, 排在排名轮换之前——盘中在先）。完全忽略数据集的
            #    exit_date/exit_price（那是固定三重障碍的产物）。
            #    用「截至 d-1 的状态」判当日止损位: 启动阈值在收盘后的 peak 上判定,
            #    所以启动当天移动止损并不生效、次一交易日起才生效——刻意避免同一根
            #    K 线既创新高又击穿止损的顺序歧义。
            #    ladder: 峰值涨幅≥arm 后按 回落=峰值涨幅×slope−base 挂移动止盈线,
            #    未启动前按 -DN 硬止损; 到期按 max_hold 收盘平仓。
            for sym in list(pos):
                p = pos[sym]
                arr = bars.get(sym)
                if arr is None:
                    continue
                bd, bo, bh, bl, bc = arr
                j = int(np.searchsorted(bd, d))
                if j >= len(bd) or bd[j] != d:
                    continue          # 停牌(当日无行情): 跳过, 不更新 peak, 不触发止损
                E = p["entry_px"]
                if exit_mode == "ladder":
                    gp = p["peak"] / E - 1.0
                    armed = gp >= ladder_arm
                    stop = (p["peak"] * (1.0 - max(0.0, ladder_slope * gp - ladder_base))
                            if armed else E * (1.0 - config.DN_PCT))
                else:
                    armed = False
                    stop = (p["peak"] * (1 - trail_pct) if p["activated"]
                            else E * (1 - init_stop))
                hd = di - date_idx[p["entry_date"]]   # 可卖日计数: 买入日=0
                low_d, open_d = float(bl[j]), float(bo[j])
                # issue #19: T+1 不可卖——买入日(hd=0)不平仓, 止损/移动止盈
                # 顺延到次一交易日; peak 当日收盘照常更新。
                if hd >= 1 and np.isfinite(low_d) and low_d <= stop:
                    # 跳空低开按开盘价成交(更保守); open 缺失(停牌)则用 stop。
                    # 与 build 的止损口径一致(zt_ml_tb.py 标签段)。
                    fill = min(open_d, stop) if np.isfinite(open_d) else stop
                    reason = (("移动止盈" if armed else "止损") if exit_mode == "ladder"
                              else ("移动止损" if p["activated"] else "初始止损"))
                    _close(sym, p, d, fill, max(1, hd), reason)
                    pos.pop(sym)
                    continue
                # 3) 当日结束后更新状态（顺序不能颠倒: 当日决策用的是昨日状态）
                p["peak"] = max(p["peak"], float(bh[j]))
                if not p["activated"] and p["peak"] >= E * (1 + trail_trig):
                    p["activated"] = True
                # 4) 到期: 可卖日数 hd >= max_hold → 收盘离场
                #    (issue #19: max_hold 默认=WINDOW=5, hd=5 即 T+6 收盘,
                #    与 ver=4 标签到期日 close.shift(-(W+1)) 天然对齐)
                if hd >= max_hold:
                    cl = float(bc[j])
                    _close(sym, p, d, cl if np.isfinite(cl) else E, hd, "到期")
                    pos.pop(sym)
        else:
            # 2) 障碍/到期离场（预计算离场价）
            for sym in [s for s, p in pos.items() if p["exit_date"] == d]:
                p = pos[sym]
                xpx = p["exit_px"]
                if not np.isfinite(xpx):
                    xpx = p["entry_px"] * (1 - config.DN_PCT)
                r = xpx / p["entry_px"] - 1
                if config.LABEL_MODE == "compound":
                    # issue #29: compound 无止盈障碍, 到期收益可能 ≥ UP_PCT,
                    # 不能按 UP_PCT 归类「止盈」; 只有止损/到期两种出场。
                    why = "止损" if r <= -config.DN_PCT + 0.001 else "到期"
                else:
                    why = ("止盈" if r >= config.UP_PCT - 0.001
                           else ("止损" if r <= -config.DN_PCT + 0.001 else "到期"))
                # 止盈放开: 预计算止盈离场不兑现, 改挂单跟踪 entry*(1+config.TP_PCT),
                # 宽限期 = 进场日 + config.WINDOW 个交易日（与标签 horizon 同窗口）
                if tp_pct > 0 and why == "止盈" and tp_pct > config.UP_PCT:
                    # 注意: 数据集的 high/low 是「打分日 T」日内价, 而持仓从 T+1 开盘起,
                    # 直接按 (date,symbol) 查会错位一天（进场日价格全丢、止损误判）→ 不用日内路径。
                    # 挂单成交用标签 max_ret（T+1..T+config.WINDOW 最大涨幅, 与障碍口径同源）判定:
                    #   max_ret >= tp → 按 entry*(1+tp) 成交「止盈放开」;
                    #   否则 → 挂单跟踪, 宽限期满按 exit_price 离场。
                    # 本分支的持仓按构造 max_ret >= UP, 不会触发止损, 无需再判 -DN。
                    # 局限: 无法建模「先摸 +20% 后跌 -6%」的日内顺序, 结果偏乐观。
                    ei = int(np.searchsorted(dates, p["entry_date"]))
                    p["tp_target"] = p["entry_px"] * (1 + tp_pct)
                    p["tp_deadline"] = dates[min(ei + config.WINDOW, len(dates) - 1)]
                    mr = p.get("max_ret", np.nan)
                    if np.isfinite(mr) and mr >= tp_pct:
                        _close(sym, p, d, p["tp_target"], p["hold"], "止盈放开")
                        pos.pop(sym)
                    continue
                if why == "止盈" and (fill_mode != "barrier" or limit_filter):
                    # issue #7: 止盈侧保守结算（close/next_open 或封板顺延）, 止损/到期不变
                    xpx = _tp_fill(sym, d, xpx)
                pos.pop(sym)
                _close(sym, p, d, xpx, p["hold"], why)
            # 2b) 止盈放开跟踪（max_ret 标签口径, 见 2) 注释）: 挂单未成交的持仓
            # 在宽限期满按预计算 exit_price 离场
            if tp_pct > 0:
                for sym in [s for s, p in pos.items() if "tp_target" in p]:
                    p = pos[sym]
                    if d < p["tp_deadline"]:
                        continue
                    xpx = p["exit_px"]
                    if not np.isfinite(xpx):
                        xpx = p["entry_px"] * (1 - config.DN_PCT)
                    _close(sym, p, d, xpx, p["hold"], "止盈放开到期")
                    pos.pop(sym)
        # 3) 排名轮换: 持有≥min_hold 且排名跌出 top_n+buffer → 收盘卖出
        if rotate and allow_new:
            row = close_wide.loc[d] if d in close_wide.index else None
            for sym in list(pos):
                p = pos[sym]
                hd = di - date_idx[p["entry_date"]]   # 可卖日计数: 买入日=0
                rk = rank_map.get((d, sym))
                if rk is None:            # 当日无打分（如停牌/涨停被筛掉）→ 不动
                    continue
                # issue #19: T+1 不可卖——至少持有 1 个可卖日才允许排名换出
                if hd >= max(1, min_hold) and rk > top_n + rank_buffer:
                    px = row[sym] if (row is not None and sym in row.index) else np.nan
                    if not np.isfinite(px):
                        px = p["entry_px"]
                    _close(sym, p, d, px, hd, "排名换出")
                    pos.pop(sym)
        # 4) 收盘估值
        row = close_wide.loc[d] if d in close_wide.index else None
        mv = 0.0
        for sym, p in pos.items():
            px = np.nan
            if row is not None and sym in row.index:
                px = row[sym]
            if not np.isfinite(px):
                px = p["entry_px"]
            mv += p["shares"] * px
        equity_dates.append(d)
        equity.append(cash + mv)
        if len(trades) > n_before:      # 当日有离场 → 记录冷静期起点
            last_exit_idx = di

    # 收尾平仓（正常不应有）
    if pos:
        lastd = equity_dates[-1]
        for sym in list(pos):
            p = pos.pop(sym)
            if exit_mode in ("trail", "ladder"):    # 无预计算离场价可用, 按末日收盘平仓
                arr = bars.get(sym)
                xpx = np.nan
                if arr is not None:
                    bd, bo, bh, bl, bc = arr
                    j = int(np.searchsorted(bd, lastd))
                    if j < len(bd) and bd[j] == lastd:
                        xpx = float(bc[j])
                if not np.isfinite(xpx):
                    xpx = p["entry_px"]
                hd = max(1, date_idx[lastd] - date_idx[p["entry_date"]])
                _close(sym, p, lastd, xpx, hd, "收尾平仓")
            else:
                xpx = p["exit_px"]
                if not np.isfinite(xpx):
                    xpx = p["entry_px"] * (1 - config.DN_PCT)
                _close(sym, p, p["exit_date"], xpx, p["hold"], "收尾平仓")
        equity[-1] = cash

    eq = np.asarray(equity, dtype="float64")
    rets = pd.Series(eq).pct_change().dropna()
    daily_mean = float(rets.mean()) if len(rets) else float("nan")
    n_days = len(eq)
    total = eq[-1] / eq[0] - 1
    ann = (1 + total) ** (252 / max(n_days, 1)) - 1
    sharpe = float(np.sqrt(252) * rets.mean() / rets.std()) if rets.std() > 0 else float("nan")
    tr = pd.DataFrame(trades)
    win = float((tr["ret"] > 0).mean()) if len(tr) else float("nan")
    avg_w = float(tr.loc[tr["ret"] > 0, "ret"].mean()) if (tr["ret"] > 0).any() else float("nan")
    avg_l = float(tr.loc[tr["ret"] <= 0, "ret"].mean()) if (tr["ret"] <= 0).any() else float("nan")
    payoff = abs(avg_w / avg_l) if avg_l and np.isfinite(avg_l) else float("nan")
    years_n = max(n_days / 252, 1e-9)
    turnover = bought_notional / max(float(eq.mean()), 1.0) / years_n

    bmk = _benchmark(min(equity_dates), max(equity_dates))
    bmk = bmk.reindex(equity_dates).fillna(0)
    bmk_eq = (1 + bmk).cumprod()
    bmk_total = float(bmk_eq.iloc[-1] - 1)
    bmk_ann = float((1 + bmk_total) ** (252 / max(n_days, 1)) - 1)
    # 问题4: 双基准——标的池等权（全市场等权在单边牛市窗口不可比, 池子口径看选股层超额）
    bmkp_ann = _benchmark_pool_annual(ctx["df"], equity_dates, n_days)

    per_year = {}
    eqs = pd.Series(eq, index=pd.to_datetime(equity_dates))
    for y, s in eqs.groupby(eqs.index.year):
        r = float(s.iloc[-1] / s.iloc[0] - 1)
        per_year[str(y)] = dict(ret=round(r, 4), mdd=round(_max_dd(s.to_numpy()), 4))

    out = dict(
        cost=round(cost, 4),
        rotate=bool(rotate), cooldown=int(cooldown),
        entry_rank=int(entry_rank or top_n), tp_pct=round(float(tp_pct), 4),
        exit_mode=exit_mode, trail_trig=round(float(trail_trig), 4),
        trail_pct=round(float(trail_pct), 4), init_stop=round(float(init_stop), 4),
        ladder_arm=round(float(ladder_arm), 4),
        ladder_slope=round(float(ladder_slope), 4),
        ladder_base=round(float(ladder_base), 4),
        max_hold=int(max_hold),
        exit_breakdown=_exit_breakdown(tr),
        hold_histogram=({int(k): int(v) for k, v in
                        tr["hold"].value_counts().sort_index().items()}
                        if len(tr) else {}),
        total_return=round(float(total), 4),
        annual_return=round(float(ann), 4),
        max_drawdown=round(_max_dd(eq), 4),
        sharpe=round(sharpe, 3),
        daily_mean_ret=round(daily_mean, 6) if np.isfinite(daily_mean) else None,
        target_daily=TARGET_DAILY,
        days=int(n_days),
        trades=int(len(tr)),
        turnover_annual=round(float(turnover), 2),
        win_rate=round(win, 4),
        avg_win=round(avg_w, 4) if np.isfinite(avg_w) else None,
        avg_loss=round(avg_l, 4) if np.isfinite(avg_l) else None,
        payoff=round(float(payoff), 3) if np.isfinite(payoff) else None,
        avg_hold=round(float(tr["hold"].mean()), 2) if len(tr) else None,
        median_ret=round(float(tr["ret"].median()), 5) if len(tr) else None,
        per_trade_avg=round(float(tr["ret"].mean()), 5) if len(tr) else None,
        benchmark_total=round(bmk_total, 4),
        benchmark_annual=round(bmk_ann, 4),
        excess_annual=round(float(ann - bmk_ann), 4),
        # issue #41 Step 2 门禁诊断字段: cost_drag = 换手×双边费率(2×COST),
        # gross_excess = 扣费超额 + cost_drag (毛超额); G3 单位换手效率仅诊断。
        cost_drag=round(float(turnover) * 2 * float(cost), 4),
        gross_excess_annual=round(float(ann - bmk_ann) + float(turnover) * 2 * float(cost), 4),
        net_excess_per_turnover=(round(float(ann - bmk_ann) / float(turnover), 5)
                                 if turnover and float(turnover) > 0 else None),
        benchmark_pool_annual=(round(bmkp_ann, 4) if bmkp_ann is not None else None),
        excess_pool_annual=(round(float(ann - bmkp_ann), 4) if bmkp_ann is not None else None),
        gate=(gate_thresh if gate else None),
        per_year=per_year,
        fill_mode=fill_mode, limit_filter=bool(limit_filter),
        fill_stats=fill_stats,
        flows=flows, flows_count=len(flows),   # issue #8: 买卖双向流水（4 元组返回不变）
    )
    return out, eq, equity_dates, tr


def _sim_once(gate: bool, cost: float, data: pd.DataFrame = None,
              oos: pd.DataFrame = None, bars: dict = None):
    """保持原签名/行为（zt_ml_auto.py 依赖）: 加载 ctx + 以当前全局参数模拟。
    bars 仅供测试注入日内日线（tp/trail 路径共用）。"""
    return _sim_ctx(_load_ctx(data=data, oos=oos, bars=bars), gate, cost)


def sim(gate: bool = True, ctx: dict = None, params: dict = None):
    """组合模拟并追加写 RESULT。
    issue #43 Step1.4: ctx/params 可注入 —— sim_grid 同进程复用 ctx + 逐组
    执行参数(与单步 sim 完全同口径); 缺省 None 时行为与旧版完全一致。"""
    _status(running=True, stage="sim", progress=5, message="加载样本外打分")
    if ctx is None:
        ctx = _load_ctx()                           # issue #18: sim() 自身要用 ctx 报告排雷统计
    net, eq, equity_dates, tr = _sim_ctx(ctx, gate, COST, params)
    gross, _, _, _ = _sim_ctx(ctx, gate, 0.0, params)   # 零成本(gross)只跑这一次, 敏感性档复用
    pr = params or {}
    out = dict(net)
    out["benchmark_annual_etf"] = _benchmark_etf(min(equity_dates), max(equity_dates))
    # 成本敏感性: 每档各跑一遍 _sim_ctx; 主成本档与零成本档复用已有结果, 不重复跑
    # (issue #43: 复用已加载 ctx, 不再经 _sim_once 重复加载)
    sens = []
    for c in COST_SENS:
        if c == COST:
            m = net
        elif c == 0.0:
            m = gross
        else:
            m = _sim_ctx(ctx, gate, c, params)[0]
        sens.append(dict(cost=round(c, 4),
                         annual_return=m["annual_return"],
                         excess_annual=m["excess_annual"],
                         max_drawdown=m["max_drawdown"],
                         sharpe=m["sharpe"],
                         daily_mean_ret=m["daily_mean_ret"]))
    if sens:
        out["cost_sensitivity"] = sens
    gross_excess = round(float(gross["annual_return"] - net["benchmark_annual"]), 4)
    out["gross_annual_return"] = gross["annual_return"]
    out["gross_total_return"] = gross["total_return"]
    out["gross_per_trade_avg"] = gross["per_trade_avg"]
    out["gross_win_rate"] = gross["win_rate"]
    out["gross_payoff"] = gross["payoff"]
    out["gross_trades"] = gross["trades"]
    out["gross_daily_mean_ret"] = gross["daily_mean_ret"]
    out["window"] = config.WINDOW
    out["label"] = config.LABEL_NAME
    out["up"] = config.UP_PCT
    out["dn"] = config.DN_PCT
    out["target_pos"] = pr.get("target_pos", TARGET_POS)
    out["min_hold"] = pr.get("minhold", config.MIN_HOLD)
    out["rank_buffer"] = pr.get("buffer", config.RANK_BUFFER)
    out["rotate"] = config.ROTATE
    out["cooldown"] = config.COOLDOWN
    out["entry_rank"] = config.ENTRY_RANK or pr.get("topn", config.TOP_N)
    out["tag"] = TAG
    # issue #18: 报告口径补全（成本来源/目标变体/中性化/排雷）
    out["cost_source"] = config.COST_SOURCE
    out["target_mode"] = config.TARGET_MODE_OUT
    out["neutral"] = config.NEUTRAL
    if ctx.get("fin_risk"):
        out["fin_risk"] = ctx["fin_risk"]
        out["fin_risk_mode"] = config.FIN_RISK_MODE
    elif config.FIN_RISK:
        out["fin_risk"] = dict(mode=config.FIN_RISK_MODE,
                               note="fin_risk_flag 列缺失, 数据集未按 FIN_RISK=1 构建")
    # issue #19 阶段二: 高位票过滤剔除计数进报告
    if ctx.get("pos_cap"):
        out["pos_cap"] = ctx["pos_cap"]

    print("\n=== 组合模拟（Top%d, %s, 窗口%d日, 止盈%.0f%%/止损%.0f%%, 仓位%.0f%%%s）==="
          % (config.TOP_N, config.LABEL_NAME, config.WINDOW, config.UP_PCT * 100, config.DN_PCT * 100, TARGET_POS * 100,
             ", 宽度门控" if gate else ""))
    for k, v in out.items():
        if k not in ("per_year", "cost_sensitivity"):
            print(f"  {k:<22} {v}")
    print("  分年:", json.dumps(out["per_year"], ensure_ascii=False))
    print(f"  成本口径: COST={COST:.6f} 单边（买入 ×(1+cost), 卖出 ×(1-cost), "
          f"双边合计 {2 * COST:.2%}）· 来源: {COST_SOURCE}")
    if COST_DIAG:
        b = _sim_ctx(ctx, gate, 0.001, params)[0]   # issue #43: 复用 ctx, 不重复加载
        out["cost_diag"] = dict(
            effective_cost=COST,
            convention="单边: 买入×(1+cost), 卖出×(1-cost), 双边合计2×cost",
            stage_a=dict(cost=COST, annual_return=net["annual_return"],
                         excess_annual=net["excess_annual"]),
            stage_b=dict(cost=0.001, annual_return=b["annual_return"],
                         excess_annual=b["excess_annual"]))
        print(f"  [cost_diag] 档A({COST:.4f}) 年化 {net['annual_return']:+.2%} vs "
              f"档B(0.001) 年化 {b['annual_return']:+.2%}")
    print(f"  扣费超额(单边成本 {COST:.2%}): {net['excess_annual']:+.2%}/年")
    if net.get("excess_pool_annual") is not None:
        print(f"  扣费超额(标的池等权基准 {net['benchmark_pool_annual']:+.2%}): "
              f"{net['excess_pool_annual']:+.2%}/年")
    print(f"  零成本超额(gross): {gross_excess:+.2%}/年 → 成本吃掉 "
          f"{round(gross_excess - net['excess_annual'], 4):+.2%}/年 "
          f"(换手 {net['turnover_annual']} 倍/年)")
    if sens:
        print("  成本敏感性(单边成本 → 年化/超额/回撤/夏普/日均):")
        for s in sens:
            print(f"    {s['cost']:.4f}: 年化 {s['annual_return']:+.2%} · 超额 "
                  f"{s['excess_annual']:+.2%} · 回撤 {s['max_drawdown']:+.2%} · "
                  f"夏普 {s['sharpe']} · 日均 {s['daily_mean_ret']}")

    eq_path = EQUITY.replace(".csv", "_gated.csv" if gate else ".csv")
    pd.DataFrame({"date": equity_dates, "equity": eq.astype("float64")}).to_csv(
        eq_path, index=False)
    out["equity_file"] = os.path.basename(eq_path)
    tr_path = TRADES.replace(".csv", "_gated.csv" if gate else ".csv")
    if len(tr):
        tr.sort_values(["entry", "exit", "sym"]).to_csv(
            tr_path, index=False, encoding="utf-8-sig")
    out["trades_file"] = os.path.basename(tr_path)
    with open(RESULT, encoding="utf-8") as f:
        res = json.load(f)
    res["sim_gated" if gate else "sim"] = out
    with open(RESULT, "w", encoding="utf-8") as f:
        json.dump(res, f, ensure_ascii=False, indent=1)
    print(f"\n结果已写入 {RESULT}", flush=True)
    _status(running=False, stage="sim_done", progress=100,
            message="组合模拟完成", **{"sim_gated" if gate else "sim": out})
    return out    # issue #43: sim_grid 需要返回值逐组回收(旧调用方忽略返回值, 无影响)


SWEEP_MAX = 200          # 网格展开上限（超过报错退出, 防闷头跑几小时; --force 可越过）


def _cfg_params(cfg: dict) -> dict:
    """issue #43 Step1.4: EXEC_GRID cfg → _sim_ctx params 映射。
    与单步 sim 环境变量路径(ZT_ML_TOPN/GATE/MINHOLD/BUFFER/POS/TP)完全同口径;
    entry_rank 显式跟随 topn(单步模式里 config.ENTRY_RANK 未设时即为 TOP_N)。
    cand/pending 在 ctx 层构建: pool_n = max(config.TOP_N + config.RANK_BUFFER + 5, 14),
    EXEC_GRID 全组合该值恒为 14 → ctx 共享不改变候选池宽度。"""
    return dict(topn=int(cfg["topn"]), minhold=int(cfg["minhold"]),
                buffer=int(cfg["buffer"]), gate=float(cfg["gate"]),
                target_pos=float(cfg["pos"]), tp_pct=float(cfg["tp"]),
                entry_rank=int(cfg["topn"]))


def sim_grid(grid_path: str):
    """issue #43 Step1.4: 同标签 EXEC_GRID 一次 ctx × 多组执行参数。
    ctx/_load_ctx 只付一次加载成本(列裁剪+面板缓存), 逐组 sim(True)+sim(False)
    与单步 `sim` 命令(sim(True)+sim(False))完全同口径, 结果指标必须逐位一致。
    每组完成即原子回写 grid json(父进程 rc≠0 也能回收已完成组, 未完成组下轮
    重试——断点续跑); RESULT 逐组覆盖写(与单步一致, 终态=最后一组)。"""
    with open(grid_path, encoding="utf-8") as f:
        man = json.load(f)
    items = man["items"]
    print(f"[sim-grid] {len(items)} 组执行参数, ctx 只加载一次", flush=True)
    _status(running=True, stage="sim", progress=5, message="加载样本外打分")
    ctx = _load_ctx()
    for i, it in enumerate(items):
        t0 = time.time()
        pr = _cfg_params(it["cfg"])
        out_g = sim(True, ctx=ctx, params=pr)    # gated
        out_u = sim(False, ctx=ctx, params=pr)   # ungated
        it["sim_gated"] = out_g
        it["sim"] = out_u
        it["seconds"] = round(time.time() - t0, 1)
        # 原子回写: tmp+replace, 父进程任何时刻读到的都是完整 JSON
        tmp = grid_path + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(man, f, ensure_ascii=False, indent=1)
        os.replace(tmp, grid_path)
        print(f"[sim-grid] {i + 1}/{len(items)} 完成 {it['name']} "
              f"({it['seconds']}s)", flush=True)
    _status(running=False, stage="sim_done", progress=100,
            message=f"grid {len(items)} 组完成")
    print(f"[sim-grid] 全部完成, 结果回写 {grid_path}", flush=True)


def sweep(grid_path: str, oos_path: str, out_path: str, force: bool = False):
    """P13 批处理网格: ctx 只读一次（2GB parquet + DB 日线不重复 I/O）,
    逐组合 _sim_ctx, 每行输出参数 + 绩效 + exit_breakdown/hold_histogram。

    硬性要求: 启动时打印 OOS 路径/日期范围/行数（必须人工核对与阶段匹配:
    val 段约 2019-2021, 留出段 2021-08 之后）, 并写进 CSV 每行。"""
    with open(grid_path, encoding="utf-8") as f:
        grid = json.load(f)
    keys = list(grid.keys())
    combos = [dict(zip(keys, v)) for v in itertools.product(*[grid[k] for k in keys])]
    if len(combos) > SWEEP_MAX and not force:
        print(f"[sweep] 网格展开 {len(combos)} 组 > {SWEEP_MAX}, 拒绝执行: "
              f"请缩小网格（确需运行加 --force）")
        return 1
    ctx = _load_ctx(oos=oos_path)
    print(f"[sweep] OOS={ctx['oos_path']} 日期范围={ctx['oos_dmin']} ~ {ctx['oos_dmax']} "
          f"行数={ctx['oos_rows']} 组合数={len(combos)}", flush=True)
    perf_keys = ["annual_return", "benchmark_annual", "excess_annual",
                 "benchmark_pool_annual", "excess_pool_annual", "max_drawdown",
                 "sharpe", "turnover_annual", "trades", "win_rate", "avg_hold",
                 "median_ret", "per_trade_avg"]
    rows = []
    for i, prm in enumerate(combos):
        gthr = float(prm.get("gate", config.GATE))
        res, _, _, _ = _sim_ctx(ctx, gate=gthr > 0, cost=COST, params=prm)
        gross = _sim_ctx(ctx, gate=gthr > 0, cost=0.0, params=prm)[0]
        row = {k: prm.get(k) for k in keys}
        row.update(oos_path=ctx["oos_path"],
                   oos_range=f"{ctx['oos_dmin']}~{ctx['oos_dmax']}",
                   oos_rows=ctx["oos_rows"])
        row.update({k: res.get(k) for k in perf_keys})
        row["gross_annual_return"] = gross["annual_return"]
        row["exit_breakdown"] = json.dumps(res["exit_breakdown"], ensure_ascii=False)
        row["hold_histogram"] = json.dumps(res["hold_histogram"], ensure_ascii=False)
        rows.append(row)
        print(f"[sweep {i + 1}/{len(combos)}] {row.get('exit_mode')} topn={row.get('topn')}"
              f" mh={row.get('minhold')} bf={row.get('buffer')} gate={row.get('gate')}"
              f" rot={row.get('rotate')} cd={row.get('cooldown')}"
              f" → 换手={row['turnover_annual']} 扣费超额={row['excess_annual']}",
              flush=True)
    pd.DataFrame(rows).to_csv(out_path, index=False, encoding="utf-8-sig")
    print(f"[sweep] 完成 {len(rows)} 行 → {out_path}", flush=True)
    return 0


def roll(step_months: int = 6):
    """滚动重训: 从 75% 切点起, 每 step_months 个月用此前全部数据重训并评估。

    对应「达不到目标就不断滚动训练」: 每次只前进一段, 用最新数据刷新模型,
    逐段写状态, 容器界面可看到进度与每段成绩。新数据入库后重跑本命令即可。
    """
    _status(running=True, stage="roll", progress=2, message="加载数据集")
    df = load_out()
    df["ym"] = df["date"].str[:7]
    dates = np.sort(df["date"].unique())
    i0 = int(len(dates) * TRAIN_RATIO)
    start = dates[i0]
    months = sorted(df.loc[df["date"] >= start, "ym"].unique())
    blocks = [months[i:i + step_months] for i in range(0, len(months), step_months)]
    params = _lgb_params()
    oos_parts, rows, imp_acc = [], [], []
    for bi, blk in enumerate(blocks):
        m0, m1 = blk[0], blk[-1]
        first_idx = int(np.searchsorted(dates, m0 + "-01"))
        purge_n = _purge_days()
        purge = dates[max(0, first_idx - purge_n)]
        tr = df[df["date"] <= purge].copy()
        te = df[(df["ym"] >= m0) & (df["ym"] <= m1)].copy()
        if len(tr) < 200000 or len(te) < 5000:
            continue
        tr["target"] = tr["label_ret"] - tr.groupby("date")["label_ret"].transform("mean")
        model = _lgb_train_valid(params, tr)
        p = model.predict(te[FEATURES], num_threads=_THREADS)
        mm = {**_year_metrics(te, p), **_alpha_metrics(te, p)}
        mm["best_iter"] = int(model.best_iteration)
        rows.append(dict(block=f"{m0}~{m1}", purge_days=int(purge_n), **mm))
        oos_parts.append(pd.DataFrame({"date": te["date"].to_numpy(),
                                       "symbol": te["symbol"].to_numpy(),
                                       "score": p.astype("float32")}))
        imp = model.feature_importance("gain"); imp_acc.append(imp / imp.sum())
        prog = int(100 * (bi + 1) / max(len(blocks), 1))
        print(f"[{prog:3d}%] {m0}~{m1}: IC {mm['ic']:+.3f} Top5 {mm['top5']:+.2%} "
              f"全市场 {mm['univ']:+.2%} 涨停 {mm['top5_limit']:.1%}", flush=True)
        _status(stage="roll", progress=prog,
                message=f"已完成 {bi+1}/{len(blocks)} 段: {m0}~{m1}",
                roll_blocks=rows, roll_model=f"{m0}~{m1}", overall=mm)
    if oos_parts:
        pd.concat(oos_parts, ignore_index=True).to_parquet(OOS_PARQ, index=False)
    imp = np.mean(imp_acc, axis=0) if imp_acc else np.zeros(len(FEATURES))
    order = np.argsort(imp)[::-1][:20]
    importance = [dict(name=FEATURES[i], gain=round(float(imp[i]), 4)) for i in order]
    with open(ROLL_RESULT, "w", encoding="utf-8") as f:
        json.dump(dict(mode=f"rolling_{step_months}m", cost=COST, top_n=config.TOP_N,
                       min_amount=MIN_AMOUNT, dataset=dict(rows=int(len(df))),
                       blocks=rows, importance=importance),
                  f, ensure_ascii=False, indent=1)
    _status(running=False, stage="roll_done", progress=100,
            message=f"滚动重训完成, 共 {len(rows)} 段", roll_blocks=rows,
            importance=importance)
    print(f"滚动重训完成: {len(rows)} 段 → {OOS_PARQ}", flush=True)


def cv(k: int = CV_FOLDS):
    """训练集（前 75%）内部 Purged 滚动 K 折交叉验证。

    目的: 给调参与稳健性评估一个时序正确的「K 折」, 而不是随机打乱。
    - 只用前 TRAIN_RATIO 的日期（与 75/25 的 25% 留出完全隔离, 不偷看）
    - 先预留 40% 作为初始训练段, 其余 60% 按日期切成 k 个连续验证块
    - 每折只用「验证块起点前 _purge_days()(≥config.WINDOW) 个交易日」之前的数据训练, 去掉标签重叠
    - 逐折记录 IC / Top5 / 全市场 / 涨停率, 最后给均值与标准差
    结果写 ml_cv_result.json, 不覆盖 75/25 主结果与 OOS 打分。
    """
    _status(running=True, stage="cv", progress=2, message="加载数据集")
    df = load_out()
    dates = np.sort(df["date"].unique())
    i_cut = int(len(dates) * TRAIN_RATIO)
    cut = dates[i_cut]                       # 25% 留出起点, CV 阶段完全不碰
    tr_all = df[df["date"] < cut].copy()
    # 目标 = 当日截面超额收益（训练标签: 连续 max_ret 或三重障碍）
    tr_all["target"] = (tr_all["label_ret"]
                        - tr_all.groupby("date")["label_ret"].transform("mean"))
    tdates = np.sort(tr_all["date"].unique())
    print(f"CV 训练域 {len(tr_all)} 行 / {tdates[0]}~{tdates[-1]}（留出起点 {cut} 不参与）",
          flush=True)

    init = int(len(tdates) * 0.4)            # 初始训练段
    pool = tdates[init:]
    bounds = np.linspace(0, len(pool), k + 1).astype(int)
    blocks = [pool[bounds[i]:bounds[i + 1]] for i in range(k)]
    params = _lgb_params()
    folds, imp_acc = [], []
    for j, blk in enumerate(blocks, 1):
        if len(blk) == 0:
            continue
        v_start, v_end = blk[0], blk[-1]
        vi = int(np.searchsorted(tdates, v_start))
        purge_n = _purge_days()
        train_end = tdates[max(0, vi - purge_n)]
        tr = tr_all[tr_all["date"] <= train_end]
        va = tr_all[(tr_all["date"] >= v_start) & (tr_all["date"] <= v_end)]
        if len(tr) < 200000 or len(va) < 5000:
            print(f"F{j} {v_start}~{v_end}: 样本不足 (train {len(tr)}, val {len(va)}), 跳过",
                  flush=True)
            continue
        _status(stage="cv", progress=int(100 * j / (k + 1)),
                message=f"第 {j}/{k} 折训练: {v_start}~{v_end}")
        model = _lgb_train_valid(params, tr)
        p = model.predict(va[FEATURES], num_threads=_THREADS)
        m = {**_year_metrics(va, p), **_alpha_metrics(va, p)}
        m["best_iter"] = int(model.best_iteration)
        folds.append(dict(fold=f"F{j}", val=f"{v_start}~{v_end}",
                          train_end=str(train_end), purge_days=int(purge_n),
                          train_rows=int(len(tr)), **m))
        imp = model.feature_importance("gain")
        imp_acc.append(imp / imp.sum())
        print(f"[{j}/{k}] {v_start}~{v_end}: IC {m['ic']:+.3f} "
              f"Top5 {m['top5']:+.2%} 全市场 {m['univ']:+.2%} "
              f"涨停 {m['top5_limit']:.1%} vs {m['univ_limit']:.1%}", flush=True)
        _status(stage="cv", progress=int(100 * j / (k + 1)),
                message=f"已完成 {j}/{k} 折: {v_start}~{v_end}", cv_folds=folds)

    def _agg(key):
        vals = [f[key] for f in folds if f.get(key) is not None
                and np.isfinite(f[key])]
        return (round(float(np.mean(vals)), 5), round(float(np.std(vals)), 5)) \
            if vals else (None, None)

    summary = {}
    for key in ("ic", "top5", "univ", "top5_hit", "univ_hit", "top5_limit",
                "univ_limit", "ic_mean", "ic_ir", "ic_pos_ratio",
                "decile_monotonic", "top5_excess", "ls_spread"):
        mu, sd = _agg(key)
        summary[key] = dict(mean=mu, std=sd)
    ic_pos = int(sum(1 for f in folds if np.isfinite(f.get("ic", np.nan)) and f["ic"] > 0))
    summary["ic_positive_folds"] = dict(mean=ic_pos, std=None, n=len(folds))
    imp = np.mean(imp_acc, axis=0) if imp_acc else np.zeros(len(FEATURES))
    order = np.argsort(imp)[::-1][:15]
    importance = [dict(name=FEATURES[i], gain=round(float(imp[i]), 4)) for i in order]

    out = dict(mode=f"purged_walkforward_cv_{k}", folds=folds, summary=summary,
               importance=importance, cv_folds=k, cv_purge=int(_purge_days()),
               train_domain=dict(start=str(tdates[0]), end=str(tdates[-1]),
                                 rows=int(len(tr_all)), holdout_start=str(cut)))
    with open(CV_RESULT, "w", encoding="utf-8") as f:
        json.dump(out, f, ensure_ascii=False, indent=1)
    print("\n=== Purged 滚动 K 折汇总（训练集内部）===")
    print(f"  IC    均值 {summary['ic']['mean']:+.4f} ± {summary['ic']['std']:.4f}  "
          f"({ic_pos}/{len(folds)} 折为正)")
    print(f"  Top5  均值 {summary['top5']['mean']:+.2%} ± {summary['top5']['std']:.2%}")
    print(f"  全市场 均值 {summary['univ']['mean']:+.2%}")
    print(f"  涨停率 Top5 {summary['top5_limit']['mean']:.2%} vs "
          f"全市场 {summary['univ_limit']['mean']:.2%}")
    print(f"结果已写入 {CV_RESULT}", flush=True)
    _status(running=False, stage="cv_done", progress=100,
            message=f"交叉验证完成: {len(folds)} 折", cv_summary=summary, cv_folds=folds)





