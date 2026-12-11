"""数据加载与回测执行入口 (拆分自 streamlit_app.py)"""
import json
import streamlit as st
import pandas as pd
from datetime import datetime
import data_store
from backtest_engine import (run_backtest, STRATEGIES, serialize_result,
                             deserialize_result, MarketCapStrategy)
from ui.i18n import lang, MAIN_PAGES, STRATEGY_SUBPAGES, MORE_SUBPAGES   # 拆分后本模块独立可导入, 必须显式引入
from ui.constants import CLASS_STRATEGIES, _FN_PARAM_MAP

try:
    import fast_backtest as fastbt
except Exception:      # 向量化内核缺失时自动退回旧引擎
    fastbt = None

def run_backtest_auto(feat, select_fn, strategy_params=None, **kwargs):
    """向量化引擎优先 (约 70x), 不支持时回退到事件驱动引擎"""
    if fastbt is not None and fastbt.supports_fast(select_fn):
        try:
            return fastbt.run_fast(feat, select_fn, strategy_params, **kwargs)
        except Exception:
            pass
    return run_backtest(feat, select_fn, strategy_params, **kwargs)


data_store.init_db()   # 幂等建表, 防止首次启动时表不存在


# feat 后台预热 + 指纹变更监听: feat_cache.pkl 约 1.2GB / 6476 标的, 冷读约 6~9s,
# 重算 (load_all_bars 38s + compute_factors 97s) 约 2 分钟。
# 放常驻守护线程在开机阶段就加载进 data_store._feat_memo; 每日盘后数据更新→指纹变化时
# 也自动后台重载, 用户点进计算页始终命中进程 memo。
# 盘后补全会把当日 K 线一条条写进来, 指纹每隔几十秒就变; 此时重算因子纯属浪费
# (算一次约 2 分钟, 没算完数据又变了), 因此等指纹稳定 FEAT_SETTLE_SEC 秒后再加载。


# ==================== 数据加载 (惰性: 只在需要计算的页面加载) ====================
# 数据指纹: 用于缓存失效判断 (数据更新→指纹变→重新加载/重算)
DATA_FINGERPRINT = data_store.data_fingerprint()


def get_feat_data(fingerprint: str = "", allow_stale: bool = False):
    """行情 + 因子。磁盘缓存命中直接读 (数秒), 未命中才重算 (~2 分钟)。

    不加 @st.cache_resource: data_store._feat_memo 已是进程级 memo, 而 cache_resource
    会把「数据更新期间返回的旧因子」按新指纹缓存住, 数据稳定后也一直吐旧数据。
    """
    return data_store.load_feat_cached(fingerprint, allow_stale=allow_stale)


def require_data() -> dict:
    """需要计算的页面调用: 首次加载时提示, 无数据则中止"""
    # 同一会话内已加载过 → 直接走 memo, 不再闪 spinner
    if st.session_state.get("_feat_ready"):
        feat = get_feat_data(DATA_FINGERPRINT, allow_stale=True)
    else:
        with st.spinner("📚 加载行情与因子..." if lang() == "zh" else "📚 Loading bars & factors..."):
            feat = get_feat_data(DATA_FINGERPRINT, allow_stale=True)
        if feat:
            st.session_state["_feat_ready"] = True
    # 盘后补全正在写数据时先复用上一次的因子, 明确告知, 避免用户以为回测用了当天数据
    _memo_fp = data_store.memo_fingerprint()
    if feat and _memo_fp and _memo_fp != DATA_FINGERPRINT:
        st.info("⏳ 行情数据正在更新（盘后补全/因子重算中），当前复用最近一次已算好的因子。"
                "回测结果只含更新前的数据，更新完成后刷新页面即可用最新行情。"
                if lang() == "zh" else
                "⏳ Market data is updating; showing factors from the last completed build. "
                "Refresh after the update finishes to backtest on the newest data.")
        if feat:
            st.session_state["_feat_ready"] = True
    if not feat:
        st.warning("📭 数据库正在初始化，Worker 已在后台自动自举全A股 + ETF 日线（首次约 20-40 分钟）。请稍后刷新页面，或到「💾 数据管理」页查看任务进度。"
                   if lang() == "zh" else
                   "📭 Database is initializing. The worker is bootstrapping all A-share + ETF daily bars (20-40 min on first run). Please refresh later.")
        st.stop()
    return feat

# ==================== 页面路由 ====================
def request_strategy_data(strategy_key: str, symbols: list, start, end) -> dict:
    """
    策略触发数据补全:
      只把"该策略声明需要 + 库内缺失"的区间写成后台任务, 由 update_worker 消费。
      不在请求线程里下载, 避免阻塞页面。
    """
    import data_manager
    out = {"bars": 0, "fundamental": False, "ranges": 0}
    try:
        p = data_manager.plan_bars(list(symbols), str(start)[:10], str(end)[:10])
        # Worker 侧 ensure_bars 会再按标的算一次缺口, 所以合并成一个任务即可
        need = sorted({s for syms in p["plan"].values() for s in syms})
        if p["plan"] and not any(
                t["dataset"] == "daily_bar"
                for t in data_store.task_list(limit=20, status="pending")):
            data_store.task_create(
                "daily_bar",
                {"symbols": need,
                 "start": str(start)[:10].replace("-", ""),
                 "end": str(end)[:10].replace("-", "")},
                f"{strategy_key} 需要补 {len(need)} 只标的的缺失区间")
            out["bars"] = len(need)
            out["ranges"] = len(p["plan"])
    except Exception:
        pass
    try:
        req = data_manager.requirements_for(strategy_key)
        if "fundamental" in req["datasets"]:
            fst = data_store.fundamental_stats()
            if fst["symbols"] < len(symbols) * 0.5:
                data_store.task_create("fundamental", {"quarters": 4},
                                       f"{strategy_key} 需要财务季报回填")
                out["fundamental"] = True
    except Exception:
        pass
    return out


def get_cost_params() -> dict:
    """从 app_settings 读取交易成本参数 (佣金/印花税/过户费/滑点)"""
    import paper_trading
    return paper_trading.get_current_fee()


def get_limit_rules() -> dict:
    """涨跌停撮合规则 (可在系统设置中关闭, 关闭后回到旧口径)"""
    return {
        "enforce": bool(int(data_store.get_setting("limit_fill_enforce", 1))),
        "strict_open": bool(int(data_store.get_setting("limit_fill_strict_open", 1))),
        "use_st": True,
    }


def _cost_str() -> str:
    """成本/撮合参数的指纹串, 参与缓存键"""
    cp = get_cost_params()
    lr = get_limit_rules()
    return (f"{cp['commission_rate']}|{cp['commission_min']}"
            f"|{cp['etf_commission_rate']}|{cp['etf_commission_min']}"
            f"|{cp['stamp_tax_rate']}"
            f"|{cp['transfer_fee_rate']}|{cp['slippage_rate']}"
            f"|limit:{int(lr['enforce'])}{int(lr['strict_open'])}{int(lr['use_st'])}")


BACKTEST_LOGIC_VERSION = 24  # 回测/调仓逻辑有实质变更时 +1, 使旧缓存失效
# v24: 双引擎撮合层收敛到 engine/matching.py (涨跌停/碎单/target_mv 单点维护),
#      fast 引擎补齐碎单过滤与 T+1 开盘价重算, 与事件引擎口径一致 →
#      fast 回测结果对碎单场景有变化, 旧缓存失效。
# v23: ETF 分红事件补入掘金权威数据 (GetDividendsSnapshot 批量同步, 只补不覆盖) →
#      分红后复权因子口径变化; 份额折算校验告警落 gm_split_alert (只告警不改推断逻辑)
# v19: 偏差基准默认回退为 center。v18 的 dynamic 在小阈值配置下会把偏离按总资产
#      稀释(5% 阈值≈价格涨 31% 才触发), 实测用户参数 375.18% → 359.66%;
#      仅 top_n=2/15%/年再平衡的大阈值配置下 dynamic 更优。default_params 同步回退。
# v18: 「ETF调仓策略」偏差基准默认改为 dynamic(当日总资产×仓位/持仓数, 跟随净值),
#      替代会持续削仓的固定市值中枢; 同时修复 _rank_swap 沿用旧 center_mv 导致
#      换股后仓位衰减; 验收清单的偏差校验改为按实际阈值匹配(原先硬编码 4% 已失效)
# v15: ETF 趋势止损加确认周数 (etf_ma30_exit_confirm 默认 2): MA30 走弱需连续 2 个
#      已完成周成立才清仓, 过滤长牛中的单周假摔; 1 = 原 v14 行为
# v7: 取消「标的列表」，改由「持仓数」决定仓位数；清仓当日即按当日排名补位
# v8: ETF 启用 Topk-Drop 排名换出；ETF 上涨不再因 +4% 削赢（仅下跌补仓 / 权重偏离≥5%）
# v9: ETF 绝对动量阈值默认 0% → 3%（top_n=5, 2024-01~2026-11: 收益 +22.0%→+53.8%,
#     最大回撤 -14.7%→-13.3%, 夏普 0.74→1.19; K=4 稳健分 0.17→0.45）
# v10: 买入按 T+1 实际开盘价重算股数, 建仓不再因跳空超配（跌 4% 触发后可正常补仓而非减仓）
# v11: ETF 数据改后复权（份额折算+分红）；ETF 选品池限定跨境(外盘)并剔除港股系
# v12: 排名跌出换股默认关闭 (rank_swap=False): 仅持仓数 < top_n 时补位, 不再频繁换股;
#      关闭时股票仍走偏离度调仓 (低买高卖 ±4% / ≥5% 权重)
# v13: ETF 多周期动量排名 + 止损后趋势修复快速再入场; 默认关闭绝对动量、95%仓位、持有2只
# v14: ETF 止损/再入场改用完整周K (周五确认本周); 再入场同时豁免 MA60/回撤/动量等新建仓过滤;
#      补位目标市值覆盖存量与候选 (等权); 历史周数不足按放行处理; ETF 流动性门槛默认 0.01 亿


def _bt_params(strategy_key, initial, hold, top, lu_pct, start_d, end_d) -> dict:
    """当前回测参数 (含成本/撮合指纹)。参数不变 → 直接复用库内最近结果"""
    ss = st.session_state
    p = {
        "logic_v": BACKTEST_LOGIC_VERSION,
        "initial_capital": int(float(initial)),
        "hold_days": int(hold),
        "top_n": int(top),
        "limit_up_pct": round(float(lu_pct), 4),
        "start": str(start_d)[:10],
        "end": str(end_d)[:10],
        "cost": _cost_str(),
    }
    if strategy_key == "市值策略":
        p.update({
            "universe": None,
            "top_n": int(top),
            "cap_min": float(ss["mc_cap_min"]),
            "cap_max": float(ss["mc_cap_max"]),
            "weight_fraction": float(ss["mc_weight_frac"]),
            "cap_change_threshold": float(ss["mc_cap_chg_th"]),
            "rebalance_threshold": float(ss["mc_rebal_th"]),
            "min_listed_years": float(ss["mc_listed_yrs"]),
            "exclude_st": bool(ss["mc_ex_st"]),
            "exclude_ocf_diverge": bool(ss["mc_ex_ocf"]),
            "exclude_nonop_profit": bool(ss["mc_ex_nonop"]),
            "exclude_no_dividend": bool(ss["mc_ex_nodiv"]),
            "dividend_years": int(ss["mc_div_years"]),
            "ma30_lookback": int(ss["mc_ma30_lookback"]),
            "ma30_exit": bool(ss["mc_ma30_exit"]),
            "ma30_entry_weeks": int(ss["mc_entry_weeks"]),
            "rebalance_mode": str(ss["mc_rebal_mode"]),
            "rank_buffer": int(ss["mc_rank_buffer"]),
            "rank_swap": bool(ss.get("mc_rank_swap", False)),
            "ml_rank": bool(ss.get("mc_ml_rank", False)),
            "ml_min_amount": float(ss.get("mc_ml_min_amount", 0.5) or 0),
        })
    elif strategy_key == "ETF策略":
        p.update({
            "pool_type": "etf",
            "universe": None,
            "top_n": int(ss.get("etf_top_n", 2)),
            "etf_mom_days": int(ss["etf_mom_days"]),
            "etf_min_amount": float(ss["etf_min_amount"]),
            "etf_min_history": int(ss["etf_min_history"]),
            "weight_fraction": float(ss["etf_weight_frac"]),
            "cap_change_threshold": float(ss["etf_cap_chg_th"]),
            "rebalance_threshold": float(ss["etf_rebal_th"]),
            "ma30_lookback": int(ss["etf_ma30_lookback"]),
            "ma30_exit": bool(ss["etf_ma30_exit"]),
            "ma30_entry_weeks": int(ss["etf_entry_weeks"]),
            "ma30_exit_confirm_weeks": int(ss.get("etf_ma30_exit_confirm", 3)),
            "ma30_exit_below": bool(ss.get("etf_ma30_exit_below", True)),
            "etf_standin": bool(ss.get("etf_standin", False)),
            "rebalance_mode": str(ss["etf_rebal_mode"]),
            "rank_buffer": int(ss["etf_rank_buffer"]),
            "rank_swap": bool(ss.get("etf_rank_swap", False)),
            "check_freq": str(ss["etf_check_freq"]),
            "rank_check_freq": str(ss.get("etf_rank_check_freq", "yearly")),
            "etf_premium_cap": float(ss["etf_premium_cap"]),
            "etf_flow_min": float(ss["etf_flow_min"]) if ss["etf_flow_on"] else None,
            "etf_mkt_flow_guard": bool(ss["etf_mkt_flow_guard"]),
            "etf_mkt_flow_days": int(ss["etf_mkt_flow_days"]),
            "etf_abs_mom_days": int(ss.get("etf_abs_mom_days", 60)),
            "etf_abs_mom_min": float(ss.get("etf_abs_mom_min", 0.0)),
            "etf_max_dd_threshold": float(ss.get("etf_max_dd_th", 30)) / 100.0,
            "etf_require_ma60_up": bool(ss.get("etf_ma60_up", True)),
            "etf_ret20_min": float(ss.get("etf_ret20_min", 0)),
            "etf_ret60_min": float(ss.get("etf_ret60_min", 0)),
            "etf_overseas_only": bool(ss.get("etf_overseas_only", True)),
        })
    elif strategy_key == "ETF调仓策略":
        p.update({
            "initial_capital": int(float(initial)),
            "start": str(start_d)[:10],
            "end": str(end_d)[:10],
            "top_n": int(ss.get("erc_top_n", 2)),
            "weight_fraction": float(ss.get("erc_weight_pct", 90)) / 100.0,
            "deviation_threshold": float(ss.get("erc_dev_pct", 15)) / 100.0,
            # 偏差基准: center = 固定市值中枢(默认); dynamic = 当日总资产×仓位/持仓数
            # (不削仓, 但会把偏离按总资产稀释, 小阈值下网格近乎失效, 仅大阈值更优)
            "deviation_basis": str(ss.get("erc_dev_basis", "center")),
            "rank_metric": str(ss.get("erc_metric", "momentum")),
            "rank_check_freq": str(ss.get("erc_rank_freq", "off")),
            "rebalance_period": str(ss.get("erc_rebal_period", "1y")),
            "min_amount": float(ss.get("erc_min_amount", 0.01)),
            "min_history": int(ss.get("erc_min_history", 250)),
            "overseas_only": True,
            "cash_guard_enabled": bool(ss.get("erc_cash_guard", True)),
            "cash_guard_mult": float(ss.get("erc_guard_mult", 4.0)),
            "cash_guard_max_extra": float(ss.get("erc_guard_max_extra", 50)) / 100.0,
        })
    elif strategy_key == "ETF网格策略":
        p.update({
            "initial_capital": int(float(initial)),
            "start": str(start_d)[:10],
            "end": str(end_d)[:10],
            "top_n": int(ss.get("eg_top_n", 2)),
            "base_weight": float(ss.get("eg_base_weight_pct", 50)) / 100.0,
            "grid_size": float(ss.get("eg_grid_pct", 4)) / 100.0,
            "safety_k": float(ss.get("eg_safety_k", 2.0)),
            "n0": int(ss.get("eg_n0", 3)),
            "min_amount": float(ss.get("eg_min_amount", 0.01)),
            "min_history": int(ss.get("eg_min_history", 250)),
            "overseas_only": True,
        })
    elif strategy_key in _FN_PARAM_MAP:
        p["params"] = {k: ss.get(v) for k, v in _FN_PARAM_MAP[strategy_key].items()}
    return p


def _bt_sig(params: dict) -> str:
    """参数签名: 参数/成本任一变化即换签名, 用于取「最近一次回测结果」"""
    import hashlib
    raw = json.dumps(params, sort_keys=True, ensure_ascii=False, default=str)
    return hashlib.sha1(raw.encode()).hexdigest()


def _run_backtest_params(strategy_key, params, feat_data):
    """按参数跑回测 (市值/ETF 策略走同一个 MarketCapStrategy, 只是 pool_type 不同)"""
    if strategy_key == "ETF调仓策略":
        # 独立引擎: 可配置排序指标 + 偏差网格调仓 + 定期换股 + 目标仓位再平衡 (无止损)
        import etf_rebalance
        _p = dict(params)
        _p["cost"] = get_cost_params()   # params["cost"] 只是缓存指纹串, 这里换成真实成本参数
        return etf_rebalance.run_etf_rebalance(feat_data, _p)
    if strategy_key == "ETF网格策略":
        # 独立研究引擎: 纯价格网格, 无指标信号/止损/换股/定期再平衡
        import etf_grid
        _p = dict(params)
        _p["cost"] = get_cost_params()
        return etf_grid.run_etf_grid(feat_data, _p)
    if strategy_key in CLASS_STRATEGIES:
        from backtest_engine import market_cap_from_params
        mc = market_cap_from_params(params)
        return run_backtest(
            feat_data, mc, strategy_params={},
            initial_capital=params["initial_capital"], top_n=mc.n_slots,
            hold_days=params["hold_days"], limit_up_pct=params["limit_up_pct"],
            start_date=params["start"], end_date=params["end"],
            cost_params=get_cost_params(), use_strategy_class=True,
            limit_rules=get_limit_rules())
    return run_backtest_auto(
        feat_data, STRATEGIES[strategy_key], strategy_params=dict(params.get("params") or {}),
        initial_capital=params["initial_capital"], hold_days=params["hold_days"],
        top_n=params["top_n"], limit_up_pct=params["limit_up_pct"],
        start_date=params["start"], end_date=params["end"],
        cost_params=get_cost_params(), limit_rules=get_limit_rules())


def _bt_result_from_rec(rec, stale_params=False):
    """库内记录 → 结果 dict (带展示用的 _meta)"""
    result = deserialize_result(rec["payload"])
    result["_meta"] = {
        "created_at": str(rec["created_at"]).replace("T", " "),
        "stale": rec["fingerprint"] != DATA_FINGERPRINT,
        "stale_params": stale_params,
        "origin": "cache",
        # 记录自身的参数/指纹: 参数已变时自动保存为最优也要用它, 不能用当前值
        "params": rec.get("params") or None,
        "fingerprint": rec.get("fingerprint"),
    }
    return result


def load_or_run_backtest(strategy_key, feat_data, initial, hold, top, lu_pct,
                         start_d, end_d, force=False, allow_run=True):
    """参数不变 → 回显库内最近一次回测 (含成交/持仓明细);
    参数变 → 先回显上次结果并标记 stale_params, 点「开始回测」(force=True) 才重跑覆盖。"""
    params = _bt_params(strategy_key, initial, hold, top, lu_pct, start_d, end_d)
    sig = _bt_sig(params)
    if not force:
        rec = data_store.get_backtest_result(strategy_key, sig)
        if rec:
            return _bt_result_from_rec(rec)
        rec = data_store.get_latest_backtest_result(strategy_key)
        if rec:
            return _bt_result_from_rec(rec, stale_params=True)
        if not allow_run:
            return None
    result = _run_backtest_params(strategy_key, params, feat_data)
    curve = result.get("curve")
    if curve is not None and len(curve) > 0:
        try:
            data_store.save_backtest_result(strategy_key, sig, params,
                                            DATA_FINGERPRINT, serialize_result(result))
        except Exception:
            pass
        result["_meta"] = {"created_at": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
                           "stale": False, "stale_params": False,
                           "origin": "fresh"}
    return result


def _goto(main_key: str, sub_key: str = None):
    """通过设置 session_state 下标跳转到指定页 (用于快捷入口按钮)"""
    for i, p in enumerate(MAIN_PAGES):
        if p[0] == main_key:
            st.session_state["main_idx"] = i
            break
    if sub_key is not None:
        subs = STRATEGY_SUBPAGES if main_key == "strategy" else MORE_SUBPAGES
        for i, p in enumerate(subs):
            if p[0] == sub_key:
                st.session_state["sub_idx"] = i
                break
    st.rerun()


# --- 🏠 量化大师 (首页) ---
# 回测页策略参数键 (收起/展开时用于快照与恢复)
_CFG_KEYS = ("sd_cap_max", "sd_ret20", "sd_ma20", "sd_ma60",
             "sd_turn_min", "sd_turn_max",
             "ret_20_min", "cap_max", "require_ma20",
             "mc_cap_min", "mc_cap_max", "mc_weight_frac", "mc_cap_chg_th",
             "mc_rebal_th", "mc_listed_yrs", "mc_ma30_lookback",
             "mc_ma30_exit", "mc_entry_weeks",
             "mc_ex_st", "mc_ex_ocf", "mc_ex_nonop", "mc_ex_nodiv", "mc_div_years")


