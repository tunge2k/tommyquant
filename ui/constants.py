"""共享常量: 策略表 / 参数默认值 / 设置存取 (拆分自 streamlit_app.py)"""
import json
import streamlit as st
import pandas as pd
import os
import data_store
from datetime import datetime
from backtest_engine import STRATEGIES

VISIBLE_STRATEGIES = ("ETF策略", "ETF调仓策略", "ETF网格策略", "市值策略")
# 走 MarketCapStrategy 类的策略: 参数由 _bt_params 组装, 不依赖 STRATEGIES 函数表
CLASS_STRATEGIES = ("市值策略", "ETF策略")
STRATEGY_NAMES = ([k for k in STRATEGIES if k in VISIBLE_STRATEGIES]
                  + [k for k in VISIBLE_STRATEGIES if k not in STRATEGIES])

# 「今日选股」页下拉白名单 (独立于 VISIBLE_STRATEGIES, 不影响回测页):
# 前 4 个走 STRATEGIES 函数表, 后 3 个走 engine.pick_adapters 适配层
PICK_STRATEGIES = (
    "小市值轮动·戴维斯双击", "动量+均线+小市值", "市值策略", "ETF策略",
    "ML涨停概率", "ETF调仓策略", "ETF网格策略",
)
# 今日选股中走 ETF 列分支 (无财务/市值字段) 的策略
PICK_ETF_STRATEGIES = ("ETF策略", "ETF调仓策略", "ETF网格策略")

# 首页「策略绩效概览」并排对比的策略 (ETF调仓策略回测较慢, 不放进首页对比)
DASH_STRATEGIES = ["ETF策略", "市值策略"]

# 参数寻优: 每个策略可扫描的数值参数
SWEEP_TUNABLES = {
    "小市值轮动·戴维斯双击": {
        "cap_max": "市值上限(亿)", "ret_20_min": "20日涨幅下限(%)",
        "ret_60_min": "60日涨幅下限(%)", "turn_min": "换手率下限(%)",
        "turn_max": "换手率上限(%)", "volume_ratio_min": "量比下限",
    },
    "动量+均线+小市值": {
        "ret_20_min": "20日涨幅下限(%)", "cap_max": "市值上限(亿)",
        "turn_min": "换手率下限(%)", "turn_max": "换手率上限(%)",
    },
}


def _parse_series(txt: str) -> list:
    """'3,5,8' / '3 5 8' -> [3, 5, 8]"""
    out = []
    for tok in str(txt).replace(",", " ").replace("，", " ").split():
        try:
            v = float(tok)
        except ValueError:
            continue
        out.append(int(v) if v.is_integer() else v)
    return out

CLOSE_TIME_DISPLAY = f"{os.environ.get('CLOSE_HOUR', '15')}:{os.environ.get('CLOSE_MINUTE', '35')}"

# 成交流水「原因」的中文展示 (引擎内部代号 → 用户可读说明)
FILL_REASON_LABELS = {
    "mc_new_entry": "市值建仓",
    "mc_rebalance": "市值调仓",
    "rebalance": "调仓换股",
    "ma30_exit": "MA30走弱清仓",
    "abs_mom_exit": "绝对动量清仓",
    "rank_drop": "排名跌出换股",
    "hold_expire": "持有到期",
    "limit_up": "涨停卖出",
    "现金安全垫补足": "现金保护加卖",
}


def _parse_codes(txt: str) -> list:
    """'159509, 600719' -> ['sz159509', 'sh600719'] (6位数字自动补交易所前缀)"""
    out = []
    for tok in str(txt).replace(",", " ").replace("，", " ").split():
        c = tok.strip().lower()
        if c[:2] in ("sh", "sz") and len(c) >= 8:
            out.append(c)
            continue
        if len(c) == 6 and c.isdigit():
            out.append(("sh" if c[0] in "569" else "sz") + c)
    return out




# ==================== session_state 默认参数 ====================
# 回测结束日默认取「全市场有数据的最后交易日」(而不是 MAX(date)):
# 个别标的先补了单根K线会把 MAX(date) 抬高, 用它当终点会让持仓取不到行情。
try:
    _db_last = data_store.db_stats().get("coverage_last_date") or ""
except Exception:
    _db_last = ""
DEFAULT_END = _db_last if _db_last not in ("", "-") else datetime.now().strftime("%Y-%m-%d")
# 各策略回测起点默认值: ETF 历史数据充足, 给 10 年; 股票/选股策略保持较短区间避免冷启动慢
DEFAULT_START_MC = "2023-01-01"
DEFAULT_START_ETF = (datetime.now() - pd.DateOffset(years=10)).strftime("%Y-%m-%d")
# ETF调仓策略要求「回测年限≥10年」: 多留 1 个月, 避免起点落在周末/节假日导致
# 实际交易日跨度不足 10 年而被内置校验判红
DEFAULT_START_ERC = (datetime.now() - pd.DateOffset(years=10, days=30)).strftime("%Y-%m-%d")

DEFAULTS = {
    "initial_capital": 1_000_000,   # 100万
    "hold_days": 5,
    "top_n": 5,
    "limit_up_pct": 9.5,
    "backtest_start": DEFAULT_START_ETF,  # 默认策略为 ETF → 默认 10 年区间;
                                          # 切到市值策略时按策略默认自动替换 (见回测页)
    "backtest_end": DEFAULT_END,
    "lang": "zh",                   # zh / en
}


def _init_session_defaults():
    """会话默认值初始化 —— 必须由主脚本每次运行调用。

    不能放模块级: Streamlit 每进程只 import 模块一次, 模块级代码只在首跑执行;
    新会话的 session_state 是空的 → 读 initial_capital 等键直接 KeyError 白屏。
    (拆分前这段在 streamlit_app.py 主脚本里, 每次 rerun 都跑, 因此无此问题)
    """
    for k, v in DEFAULTS.items():
        if k not in st.session_state:
            st.session_state[k] = v

# 回测策略参数默认值 (全局初始化: 首页「策略绩效概览」与回测页共用同一套参数)
BT_PARAM_DEFAULTS = {
    "sd_cap_max": 30, "sd_ret20": 5, "sd_ma20": True, "sd_ma60": True,
    "sd_turn_min": 3, "sd_turn_max": 20,
    "ret_20_min": 5, "cap_max": 200, "require_ma20": True,
    "mc_cap_min": 15, "mc_cap_max": 200, "mc_weight_frac": 0.75,
    "mc_cap_chg_th": 0.04, "mc_rebal_th": 0.05, "mc_listed_yrs": 3.0,
    "mc_ma30_lookback": 5, "mc_ma30_exit": True,
    "mc_entry_weeks": 2,
    "mc_ex_st": True, "mc_ex_ocf": True, "mc_ex_nonop": True,
    "mc_ex_nodiv": True, "mc_div_years": 3,
    "mc_rank_buffer": 2, "mc_rebal_mode": "topk_drop", "mc_rank_swap": False,
    # 机器学习排序 (阶段 5): 用涨停概率模型重排候选池, 默认关闭; 门槛单位亿元
    "mc_ml_rank": False, "mc_ml_min_amount": 0.5,
    # ETF 策略 (池选品: 动量排名 + 流动性/趋势门槛, 无财务/分红参数)
    "etf_top_n": 1,
    "etf_mom_days": 60, "etf_min_amount": 0.01, "etf_min_history": 120,
    "etf_weight_frac": 1.0, "etf_cap_chg_th": 0.04, "etf_rebal_th": 0.05,
    "etf_ma30_lookback": 10, "etf_ma30_exit": True, "etf_entry_weeks": 2,
    # MA30 止损确认周数: 连续 N 周走弱才清仓, 过滤长牛单周假摔 (1=旧行为)
    "etf_ma30_exit_confirm": 3,
    # v16: 止损还要求收盘跌破周 MA30 (价格未失守趋势线不清仓)
    "etf_ma30_exit_below": True,
    # v16: 止损后只回补原标的, 原标的未修复前该槽位留现金 (不买替代标的)
    "etf_standin": False,
    "etf_rank_buffer": 5, "etf_rebal_mode": "topk_drop", "etf_rank_swap": False,
    "etf_check_freq": "weekly",
    # 换股/补位复核周期: weekly/monthly/quarterly/yearly/off (默认每年, 降低换手)
    "etf_rank_check_freq": "yearly",
    # ETF 风控因子 (华泰柏瑞增强数据: 溢价率 / 资金流 / 全市场资金流)
    "etf_premium_cap": 0.0, "etf_flow_on": True, "etf_flow_min": -3.0,
    "etf_mkt_flow_guard": False, "etf_mkt_flow_days": 5,
    # 绝对动量过滤 (池选品时的强弱过滤): 60日涨幅 < 阈值则不买/强制卖出
    "etf_abs_mom_days": 60, "etf_abs_mom_min": 0.0,
    # ETF 优质标的过滤 (中长期向上趋势 + 低回撤, 对标纳指科技ETF 159509 周K形态)
    "etf_max_dd_th": 30, "etf_ma60_up": True,
    "etf_ret20_min": 0, "etf_ret60_min": 0,
    # 选品范围: 只做跨境(外盘)ETF, 剔除港股系 (恒生/港股通/H股/中概)
    "etf_overseas_only": True,
    # ETF 调仓策略 (独立策略: 可配置排序指标 + 偏差网格调仓 + 可配换股 + 目标仓位再平衡)
    # 与「ETF策略」的区别: 无趋势止损(用户 2026-11-28 确认的口径), 纯规则化调仓
    # 2026-11-28 参数包: 对比「513100 买入持有」后收紧默认值——
    # 仓位 75%→95% 减少现金拖累, 偏差 4%→15% 减少噪声交易, 关闭年度换股避免追高;
    # 后续 95%→90%: 对照回测 85/90/95% 补仓放弃 0/1/76 次, 90% 为收益与现金垫折中
    "erc_metric": "momentum", "erc_top_n": 2, "erc_weight_pct": 90,
    "erc_dev_pct": 15, "erc_dev_basis": "center",
    "erc_rank_freq": "off", "erc_rebal_period": "1y",
    "erc_min_amount": 0.01, "erc_min_history": 250,
    # 现金安全垫保护: 余额低于「倍数 × 单次偏差调仓所需资金」时, 卖出调仓额外加卖
    "erc_cash_guard": True, "erc_guard_mult": 4.0, "erc_guard_max_extra": 50,
    # ETF 网格策略 (研究独立策略, 2026-11-29): 只由价格触发, 无指标信号/止损/换股;
    # 与「ETF调仓策略」互不影响, 默认参数取 513100 单标的对照的中性值
    "eg_top_n": 2, "eg_base_weight_pct": 50, "eg_grid_pct": 4,
    "eg_safety_k": 2.0, "eg_n0": 3, "eg_min_amount": 0.01, "eg_min_history": 250,
}
for _k, _v in BT_PARAM_DEFAULTS.items():
    st.session_state.setdefault(_k, _v)

# ===== 回测设置持久化: 记住最近一次「确定」的设置, 重启/新会话不再回到默认值 =====
_BT_PERSIST_KEYS = ("initial_capital", "hold_days", "top_n", "limit_up_pct",
                    "backtest_start", "backtest_end") + tuple(BT_PARAM_DEFAULTS)


def _bt_settings_snapshot() -> dict:
    """当前生效的回测设置 (只含需要持久化的键, 不含草稿键)"""
    out = {}
    for k in _BT_PERSIST_KEYS:
        v = st.session_state.get(k)
        if isinstance(v, (pd.Timestamp, datetime)):
            v = v.strftime("%Y-%m-%d")
        out[k] = v
    return out


# 迁移版本号: 一次性迁移守卫。
# 旧实现每次会话都按「值 == 旧默认值」改写, 用户手动选成旧默认值(如 MA30回看=8、
# 持仓数=2)会被静默改回, 表现为「改了设置没用」——必须只迁移一次。
_BT_MIG_VER = "v21"


def _load_bt_settings():
    raw = data_store.get_setting("bt_settings")
    if not raw:
        return
    try:
        saved = json.loads(raw)
    except Exception:
        return
    if not isinstance(saved, dict):
        return
    for k in ("backtest_start", "backtest_end"):
        if saved.get(k):
            try:
                saved[k] = pd.to_datetime(saved[k])
            except Exception:
                saved.pop(k, None)
    try:
        _mig_done = data_store.get_setting("bt_settings_mig") or ""
    except Exception:
        _mig_done = ""
    if _mig_done != _BT_MIG_VER:
        # v17 及以前的历史迁移只在跨版本升级时执行, 避免每次升版把用户手改值再改回去
        if _mig_done not in ("v17", "v18", _BT_MIG_VER):
            # 2026-11-20 迁移: etf_max_dd_th 上一版误存为小数(0.30), 现统一为百分比整数(30)
            _mdd = saved.get("etf_max_dd_th")
            if isinstance(_mdd, (int, float)) and _mdd < 1:
                saved["etf_max_dd_th"] = int(round(_mdd * 100))
            # 2026-11-26 均衡方案默认值迁移
            if "etf_top_n" not in saved:
                saved["etf_top_n"] = 2
                if saved.get("etf_abs_mom_min", 3.0) == 3.0:
                    saved["etf_abs_mom_min"] = 0.0
                if saved.get("etf_weight_frac", 0.75) == 0.75:
                    saved["etf_weight_frac"] = 0.95
            # v16 迁移: 把上一版默认值 (2只/95%/回看5或8周/确认1或2周) 升到新默认
            if saved.get("etf_top_n") == 2:
                saved["etf_top_n"] = 1
            if saved.get("etf_weight_frac") == 0.95:
                saved["etf_weight_frac"] = 1.0
            if saved.get("etf_ma30_lookback") in (5, 8):
                saved["etf_ma30_lookback"] = 10
            if saved.get("etf_ma30_exit_confirm") in (1, 2):
                saved["etf_ma30_exit_confirm"] = 3
            # v14: 仅迁移旧默认流动性门槛; 早期跨境 ETF 成交额远低于 0.5 亿
            if saved.get("etf_min_amount", 0.01) == 0.5:
                saved["etf_min_amount"] = 0.01
        # 2026-11-29 基准回退迁移: v18 曾把 erc_dev_basis 默认设为 dynamic, 但小阈值
        # 配置下网格会被钝化(用户参数 375.18% → 359.66%), 已回退默认; 被动存下的
        # dynamic 一并改回 center, 用户后续手动选择不再被覆盖(迁移只跑一次)
        # 2026-11-29: 「ETF网格策略」首次注册, eg_* 必须从默认值起步;
        # 旧版本反推曾把调仓策略参数写成 eg_*(1只/80%底仓/N0=1), 一次性清掉
        for _egk in [k for k in saved if k.startswith("eg_")]:
            saved.pop(_egk)
        if saved.get("erc_dev_basis") == "dynamic":
            saved["erc_dev_basis"] = "center"
        # 2026-11-28 参数包迁移: 「ETF调仓策略」旧默认 (3只/75%/4%/每年换股)
        # 升级为 (2只/95%/15%/不换股); 只迁移仍等于旧默认的值, 用户自定义值不动
        if saved.get("erc_top_n") == 3:
            saved["erc_top_n"] = 2
        if saved.get("erc_weight_pct") == 75:
            saved["erc_weight_pct"] = 95
        if saved.get("erc_dev_pct") == 4:
            saved["erc_dev_pct"] = 15
        if saved.get("erc_rank_freq") in ("1y", "yearly"):
            saved["erc_rank_freq"] = "off"
        # 2026-11-28 目标仓位迁移: 95%→90% (85/90/95% 对照: 补仓放弃 0/1/76 次)
        if saved.get("erc_weight_pct") == 95:
            saved["erc_weight_pct"] = 90
        try:
            data_store.set_setting("bt_settings_mig", _BT_MIG_VER)
        except Exception:
            pass
    for k in _BT_PERSIST_KEYS:
        if k in saved:
            st.session_state[k] = saved[k]


def _persist_bt_settings():
    """设置变化时写库 (每次 rerun 末尾调用, 任何页面的改动都能记住)"""
    raw = json.dumps(_bt_settings_snapshot(), sort_keys=True,
                     ensure_ascii=False, default=str)
    if st.session_state.get("_bt_settings_raw") == raw:
        return
    st.session_state["_bt_settings_raw"] = raw
    try:
        data_store.set_setting("bt_settings", raw)
    except Exception:
        pass


# ===== 最优结果参数快照的恢复 / 核对 =====
_COST_KEYS = ("commission_rate", "commission_min", "etf_commission_rate",
              "etf_commission_min", "stamp_tax_rate", "transfer_fee_rate",
              "slippage_rate")


def _restore_bt_settings(snap: dict) -> list[dict]:
    """把最优结果的完整设置快照逐项写回会话, 返回核对明细 (只读最优记录, 不改动它)"""
    rows = []
    for k, v in (snap or {}).items():
        if k not in _BT_PERSIST_KEYS:
            continue
        if k in ("backtest_start", "backtest_end"):
            try:
                v = pd.to_datetime(v)
            except Exception:
                continue
        before = st.session_state.get(k)
        same = (str(before) == str(v))
        st.session_state[k] = v
        rows.append({"参数项": k, "最优值": str(v)[:19], "恢复前": str(before)[:19],
                     "状态": "原本一致" if same else "已恢复"})
    _persist_bt_settings()
    return rows


def _settings_from_params(strategy_key: str, p: dict) -> dict:
    """旧最优记录(无 settings 快照)兜底: 由规范化参数反推设置键"""
    out = {}
    if p.get("start"):
        out["backtest_start"] = p["start"]
    if p.get("end"):
        out["backtest_end"] = p["end"]
    if p.get("initial_capital"):
        out["initial_capital"] = p["initial_capital"]
    if strategy_key == "ETF调仓策略":
        if p.get("top_n") is not None:
            out["erc_top_n"] = int(p["top_n"])
        if p.get("weight_fraction") is not None:
            out["erc_weight_pct"] = int(round(float(p["weight_fraction"]) * 100))
        if p.get("deviation_threshold") is not None:
            out["erc_dev_pct"] = int(round(float(p["deviation_threshold"]) * 100))
        if p.get("rank_metric"):
            out["erc_metric"] = p["rank_metric"]
        if p.get("rank_check_freq"):
            out["erc_rank_freq"] = p["rank_check_freq"]
        if p.get("rebalance_period"):
            out["erc_rebal_period"] = p["rebalance_period"]
        if p.get("min_amount") is not None:
            out["erc_min_amount"] = p["min_amount"]
        if p.get("min_history") is not None:
            out["erc_min_history"] = int(p["min_history"])
        if p.get("cash_guard_enabled") is not None:
            out["erc_cash_guard"] = bool(p["cash_guard_enabled"])
        if p.get("cash_guard_mult") is not None:
            out["erc_guard_mult"] = float(p["cash_guard_mult"])
        if p.get("cash_guard_max_extra") is not None:
            out["erc_guard_max_extra"] = int(round(float(p["cash_guard_max_extra"]) * 100))
    # 「ETF网格策略」不做参数反推: 它没有历史最优记录, 且反推会把调仓策略的
    # 参数(如 1只/80%底仓)误写成网格默认值, 2026-11-29 已确认排除
    return out


def _restore_cost_settings(cost: dict) -> list[dict]:
    """还原交易成本设置 (佣金/印花税/过户费/滑点), 返回核对明细"""
    rows = []
    for k in _COST_KEYS:
        if k not in (cost or {}):
            continue
        v = cost[k]
        key = f"cost_{k}"
        before = data_store.get_setting(key)
        data_store.set_setting(key, str(v))
        rows.append({"参数项": key, "最优值": str(v), "恢复前": str(before),
                     "状态": "原本一致" if str(before) == str(v) else "已恢复"})
    return rows


# 只在会话首次运行读库回填; 后续 rerun 若再回填会用旧值覆盖刚改的新值
# (同上: 由主脚本每次运行调用, 不能放模块级)
def _load_bt_settings_once():
    if not st.session_state.get("_bt_settings_loaded"):
        _load_bt_settings()
        st.session_state["_bt_settings_loaded"] = True

# 设置弹窗点「确定」时, 各策略从草稿键回写到生效键的列表
_APPLY_KEYS = {
    "小市值轮动·戴维斯双击": ("sd_cap_max", "sd_ret20", "sd_ma20", "sd_ma60",
                               "sd_turn_min", "sd_turn_max"),
    "动量+均线+小市值": ("ret_20_min", "cap_max", "require_ma20"),
    "市值策略": ("mc_cap_min", "mc_cap_max", "mc_listed_yrs",
                 "mc_div_years", "mc_ex_st", "mc_ex_ocf", "mc_ex_nonop",
                 "mc_ex_nodiv", "mc_ma30_exit", "mc_ma30_lookback",
                 "mc_entry_weeks",
                 "mc_weight_frac", "mc_rank_buffer", "mc_rank_swap",
                 "mc_rebal_mode", "mc_ml_rank", "mc_ml_min_amount",
                 "mc_cap_chg_th", "mc_rebal_th"),
    "ETF策略": ("etf_mom_days", "etf_min_amount", "etf_min_history",
                 "etf_weight_frac", "etf_rank_buffer", "etf_rank_swap",
                 "etf_rebal_mode",
                 "etf_check_freq", "etf_rank_check_freq",
                 "etf_cap_chg_th", "etf_rebal_th", "etf_ma30_exit",
                 "etf_ma30_lookback", "etf_entry_weeks", "etf_ma30_exit_confirm",
                 "etf_ma30_exit_below", "etf_standin",
                 "etf_premium_cap", "etf_flow_on", "etf_flow_min",
                 "etf_mkt_flow_guard", "etf_mkt_flow_days",
                 "etf_max_dd_th", "etf_ma60_up",
                 "etf_ret20_min", "etf_ret60_min", "etf_overseas_only",
                 "etf_abs_mom_days", "etf_abs_mom_min"),
    "ETF调仓策略": ("erc_metric", "erc_top_n", "erc_weight_pct", "erc_dev_pct",
                    "erc_dev_basis",
                    "erc_rank_freq", "erc_rebal_period", "erc_min_amount",
                    "erc_min_history", "erc_cash_guard", "erc_guard_mult",
                    "erc_guard_max_extra"),
    "ETF网格策略": ("eg_top_n", "eg_base_weight_pct", "eg_grid_pct",
                    "eg_safety_k", "eg_n0", "eg_min_amount", "eg_min_history"),
}

# 函数式策略: 引擎参数名 -> 界面 session_state 键
_FN_PARAM_MAP = {
    "小市值轮动·戴维斯双击": {
        "cap_max": "sd_cap_max", "ret_20_min": "sd_ret20",
        "require_ma20": "sd_ma20", "require_ma60": "sd_ma60",
        "turn_min": "sd_turn_min", "turn_max": "sd_turn_max",
    },
    "动量+均线+小市值": {
        "ret_20_min": "ret_20_min", "cap_max": "cap_max",
        "require_ma20": "require_ma20",
    },
}

# 语言选择写入 URL (?lang=en), 刷新页面后仍然保持
try:
    _q_lang = st.query_params.get("lang")
    if _q_lang in ("zh", "en"):
        st.session_state["lang"] = _q_lang
except Exception:
    pass

