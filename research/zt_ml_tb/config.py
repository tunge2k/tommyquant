# -*- coding: utf-8 -*-
"""涨停前择时 ML · 实验参数与路径常量 (从 zt_ml_tb.py 拆分, 行为不变)

环境变量可覆盖的对照实验开关集中在此; 子模块 (build/features/train/sim) 一律
从本模块读取, 保证实验口径单源。
"""
from __future__ import annotations

import os


import itertools
import json
import os
import sqlite3
import sys
import time

import numpy as np
import pandas as pd

DB = os.environ.get("ZT_DB_PATH") or "/app/data/zt_research/zt_research.db"
OUT_DIR = os.path.dirname(DB)

# ---- 实验参数（环境变量可覆盖, 用于标签/窗口/执行的对照实验）----
TAG = os.environ.get("ZT_ML_TAG", "")                    # 输出后缀, 如 w10_cont
WINDOW = int(os.environ.get("ZT_ML_WINDOW", "5"))        # 预测/持有窗口（交易日）
LABEL_MODE = os.environ.get("ZT_ML_LABEL", "cont")       # cont=连续max_ret; triple=三重障碍
FEATSET = os.environ.get("ZT_ML_FEATSET", "v1")          # v1=基础量价; v2=+涨停事件/估值/情绪; v5=+公告/龙虎榜/停复牌事件(issue #12); v6=+财报基本面(issue #16)
UP_PCT = float(os.environ.get("ZT_ML_UP", "0.10"))       # 止盈阈值
DN_PCT = float(os.environ.get("ZT_ML_DN", "0.06"))       # 止损阈值
TARGET_POS = float(os.environ.get("ZT_ML_POS", "0.75"))  # 目标仓位（75%）
MIN_HOLD = int(os.environ.get("ZT_ML_MINHOLD", "3"))     # 排名轮换最短持有（交易日）
RANK_BUFFER = int(os.environ.get("ZT_ML_BUFFER", "2"))   # 排名缓冲（新标的需高出几名）
MONO = os.environ.get("ZT_ML_MONO", "0") == "1"          # 位置因子是否加单调约束
TOP_N = int(os.environ.get("ZT_ML_TOPN", "5"))           # 组合持仓数
GATE = float(os.environ.get("ZT_ML_GATE", "0.90"))       # 市场宽度门槛, <=0 表示关闭
# ---- 执行层实验开关（2026-12-08 根因 B/C 修复, 只影响 sim 离场, 不碰训练/标签）----
# 排名换出总开关, 0=关闭。默认值 0（2026-12-12 问题2 诊断结论, 与生产 zt_ml_auto.py 对齐）:
#   val 段 (2019-07~2021-09 单边上涨) rotate1 3/3 年全赢, 但 holdout 段 (2021-08~2026-12)
#   rotate1 6/6 年全输, 全段年化 0.0784 vs rotate0 0.1859 (-10.75pp), 夏普 0.405 vs 0.690。
#   机制: 排名换出把「+20% 止盈」截断成「+1.17% 小赚」(止盈 90 笔 → 58 笔, PnL 903 万 → 369 万),
#   止损端只少亏 324 万, 净亏 > 净省; 且换手 +34% 再叠成本。
#   详见 research/_rotate_diag_result.md。待办: rotate 仅在强趋势/标的接力行情下可能有条件成立,
#   需市场状态识别（新增功能, 须走 6A）。
ROTATE = os.environ.get("ZT_ML_ROTATE",
                        os.environ.get("ZT_ML_RANK_EXIT", "0")) == "1"
TP_PCT = float(os.environ.get("ZT_ML_TP", "0"))            # >0 放开止盈: 忽略预计算止盈离场,
                                                           # 挂单跟踪 entry*(1+TP), 宽限 WINDOW 日
COOLDOWN = int(os.environ.get("ZT_ML_COOLDOWN", "0"))      # 卖出后冷静期(交易日), 0=关闭
ENTRY_RANK = int(os.environ.get("ZT_ML_ENTRY_RANK", "0"))  # 换入最高排名, 0=等于 TOP_N
# ---- P12 移动止损（trail 模式, 2026-12-08: 兑现 max_ret 标签学到的信息, 去掉 +10% 封顶）----
EXIT_MODE = os.environ.get("ZT_ML_EXIT", "fixed")          # fixed=原三重障碍 | trail=移动止损 |
                                                           # ladder=移动止盈(阶梯回撤, 2026-12-10)
# ---- 移动止盈 ladder（2026-12-10 用户口径: 达到目标后按回落卖出, 回落幅度与涨幅挂钩）----
# 2026-12-12 参数重标定（问题1 网格扫描, 详见 research/_ladder_sweep_result.md）:
#   止盈线 = peak × (1 − max(0, slope×gp − base)),  gp = 峰值涨幅
#   回落 = 涨幅×slope − base。base 为负 = 给容忍度垫底, 避免「启动当天止盈线=峰值,
#   跌破峰值即被扫出」。val 段最优 (arm0.05/slope0.2/base−0.03): 回落 = 涨幅×0.2+3%。
#
#   ⚠ 2026-12-12 holdout 独立验证未通过: 该参数在 holdout 段 (2021-08~2026-11) 年化 -0.057,
#     显著跑输 fixed+rotate0 (+0.186)。移动止盈会把「+20% 单笔大盈利」截断成 +3%,
#     在下跌/震荡市里截断盈利的代价远大于「不被振出」的收益 → **不作为默认值落地**,
#     保持原值。ladder 仍是研究模式, 需通过 holdout 才能改为默认。
LADDER_ARM = float(os.environ.get("ZT_ML_LADDER_ARM", "0.05"))     # 峰值涨幅≥5% 才启用移动止盈
LADDER_SLOPE = float(os.environ.get("ZT_ML_LADDER_SLOPE", "0.4"))  # 回落比例斜率
LADDER_BASE = float(os.environ.get("ZT_ML_LADDER_BASE", "0.01"))   # 回落比例基数
TRAIL_TRIG = float(os.environ.get("ZT_ML_TRAIL_TRIG", "0.10"))  # 移动止损启动阈值(相对入场价涨幅)
TRAIL_PCT = float(os.environ.get("ZT_ML_TRAIL", "0.05"))   # 移动止损回撤幅度(相对前高)
INIT_STOP = float(os.environ.get("ZT_ML_INIT_STOP", "0.06"))    # 启动前的保护止损
MAX_HOLD = int(os.environ.get("ZT_ML_MAXHOLD", "0"))       # 最长持有交易日, 0=用 WINDOW
# ---- 成交口径（2026-12-12 用户拍板: 正式口径回到 barrier「触发价即成交」）----
# barrier   = 触发价即成交: 等价于把限价单提前挂在障碍价上, 电脑自动下单触发即成交
# close     = 触发日收盘成交（已废弃: 已触发却要等收盘才卖, 与现实不符）
# next_open = 次日开盘成交（已废弃: 已触发却拖到次日, 与现实不符）
# 可验证约束: 任何一笔成交价必须落在当日 [最低价, 最高价] 内, 越界即视为回测错误。
# 跳空处理: 止盈跳空高开按 max(开盘价, 障碍价); 止损跳空低开按 min(开盘价, 止损价)。
# 滑点: COST 单边固定费率近似, 默认系统真实费率(issue #14), 买卖各扣一次; 档位级模型待议。
FILL_MODE = os.environ.get("ZT_ML_FILL_MODE", "barrier")  # barrier=障碍价 | close=触发日收盘 | next_open=次日开盘
LIMIT_FILTER = os.environ.get("ZT_ML_LIMIT_FILTER", "0") == "1"  # 止盈触发日封板→顺延下一可交易日按开盘成交
COST_DIAG = os.environ.get("ZT_ML_COST_DIAG", "0") == "1"        # 打印实际生效 COST 口径 + 0.002/0.001 两档对照
PHASE = os.environ.get("ZT_ML_PHASE", "holdout")         # holdout=75/25 终判 | val=训练段内验证
VAL_RATIO = float(os.environ.get("ZT_ML_VAL_RATIO", "0.10"))  # val 段占全样本比例（不碰 25% 留出）
TARGET_DAILY = float(os.environ.get("ZT_ML_TARGET_DAILY", "0.01"))  # 达标线: 日均净收益 1%
# 标签生成逻辑版本: 3 = 止盈跳空高开按开盘价成交（2026-12-12, 旧版一律记障碍价,
# 使跳空高开日的成交价低于当日最低价, 违反「成交价∈[最低价,最高价]」约束）。
# 2 = UP/DN/OP 首触修复（2026-12-09, 旧版按最后触碰记录, triple 的 ret_tb/exit_price
# 系统性乐观）。meta 低于此版本的数据集必须重建。
LABEL_LOGIC_VER = 3

_SFX = f"_{TAG}" if TAG else ""
DATA_PARQ = (os.environ.get("ZT_ML_DATA")
             or f"{OUT_DIR}/ml_tb_dataset{_SFX}.parquet")   # 可指定外部数据集复用
OOS_PARQ = f"{OUT_DIR}/ml_tb_oos{_SFX}.parquet"
RESULT = f"{OUT_DIR}/ml_tb_result{_SFX}.json"
ROLL_RESULT = f"{OUT_DIR}/ml_tb_roll{_SFX}.json"   # 滚动重训独立落盘, 不覆盖 75/25 主结果
CV_RESULT = f"{OUT_DIR}/ml_cv_result{_SFX}.json"   # 训练集内部 Purged 滚动 K 折, 独立落盘
STATUS = f"{OUT_DIR}/ml_tb_status.json"            # 进度文件共用, 界面实时观察
EQUITY = f"{OUT_DIR}/ml_tb_equity{_SFX}.csv"
TRADES = f"{OUT_DIR}/ml_tb_trades{_SFX}.csv"       # 回测逐笔交易明细（含价格/股数/盈亏/原因）
MODEL = f"{OUT_DIR}/ml_tb_model{_SFX}.txt"
META = f"{OUT_DIR}/ml_tb_meta{_SFX}.json"

START_DATE = "2005-01-01"     # 数据起点（早期市场结构差异过大）
FIRST_TEST_YEAR = 2014        # 样本外评估起始年（walk-forward 模式）
TRAIN_RATIO = 0.75            # 75% 时间训练 / 25% 回测（用户口径）
CV_FOLDS = 5                  # 训练集内部 Purged 滚动 K 折的折数
CV_PURGE = 12                 # purge 下限: 每折验证集前至少留 12 个交易日, 防标签重叠泄漏



# ---- 成本口径（issue #14 改动一: 默认对齐系统真实费率, 不再写死 0.002）----
# 系统费率存于生产 stock.db 的 app_settings 表（views/settings.py 可改）:
#   买入单边 = 佣金 + 过户费 + 滑点;  卖出单边 = 佣金 + 印花税 + 过户费 + 滑点
# 默认值(佣金 0.000115 / 印花 0.0005 / 过户 0.00001 / 滑点 0.001)对应
# 买入 0.1125% + 卖出 0.1625%, 双边合计 ≈0.275%。
# ML 回测沿用对称单边费率结构（买入×(1+cost), 卖出×(1-cost)）, COST 取买卖两侧
# 均值, 双边合计与真实一致。佣金最低额(默认 1 元)忽略: 组合单笔成交额远超免佣
# 门槛, 固定费率近似误差可忽略。
# 显式设置 ZT_ML_COST 即回退旧口径对照（如 ZT_ML_COST=0.002 复现历史实验）。
# 这是校准口径, 不是放松门槛——四道门槛数值不变。
_REAL_FEES_DEFAULT = dict(commission=0.000115, stamp=0.0005,
                          transfer=0.00001, slip=0.001)


def _system_fees() -> dict:
    """读系统真实费率(app_settings, 只读); 读取失败回退默认值, 不阻塞研究链路"""
    import sqlite3
    sys_db = (os.environ.get("ZT_SYS_DB")
              or os.path.join(os.path.dirname(os.path.dirname(DB)), "stock.db"))
    if not os.path.exists(sys_db):
        return dict(_REAL_FEES_DEFAULT)
    try:
        conn = sqlite3.connect(f"file:{sys_db}?mode=ro", uri=True, timeout=10)
        try:
            out = {}
            for key, name in (("cost_commission_rate", "commission"),
                              ("cost_stamp_tax_rate", "stamp"),
                              ("cost_transfer_fee_rate", "transfer"),
                              ("cost_slippage_rate", "slip")):
                row = conn.execute(
                    "SELECT value FROM app_settings WHERE key=?", (key,)).fetchone()
                out[name] = float(row[0]) if row else _REAL_FEES_DEFAULT[name]
            return out
        finally:
            conn.close()
    except Exception:
        return dict(_REAL_FEES_DEFAULT)


def _real_single_side_cost() -> float:
    """真实费率的对称单边近似 = (买入单边 + 卖出单边) / 2"""
    f = _system_fees()
    buy = f["commission"] + f["transfer"] + f["slip"]
    sell = f["commission"] + f["stamp"] + f["transfer"] + f["slip"]
    return (buy + sell) / 2


if os.environ.get("ZT_ML_COST", "").strip():
    COST = float(os.environ["ZT_ML_COST"])
    COST_SOURCE = f"env ZT_ML_COST={COST} (旧口径对照)"
else:
    COST = _real_single_side_cost()
    COST_SOURCE = "系统真实费率(app_settings)"
COST_SENS = [float(x) for x in os.environ.get("ZT_ML_COST_SENS", "").split(",")
             if x.strip()]        # 成本敏感性扫描档位(单边), 如 ZT_ML_COST_SENS=0.0015,0.002,0.003
MIN_AMOUNT = 5e7              # 20 日均成交额门槛（元）= 5000 万

# 与引擎对齐的可得特征（训练/推理同口径）
# 预筛(§6.6): 已剔除 is_star（is_main==1 后恒 0）与 log_close（与 ma*_dev 共线）。
FEATURES_V1 = [
    "pct", "pct_lag", "ret_5", "ret_10", "ret_20", "ret_60", "ret_120", "ret_250",
    "amp", "amp5", "amp20", "amp_ratio",
    "ma5_dev", "ma10_dev", "ma20_dev", "ma60_dev", "ma120_dev",
    "ma20_slope5", "ma60_slope", "max_dd_250",
    "vol5", "vol20", "vol60", "vol_ratio_5_20", "vol_ratio_20_60",
    "turn", "turn5", "turn20", "turn_ratio", "turn5_ratio",
    "volume_ratio", "vol_ma5_ratio",
    "high60_dist", "low60_dist", "pos60", "range20",
    "up_days20", "limit20", "limit60",
    "log_cap",
    # ---- 量价行为/形态因子（2026-12 新增, 参考 Alpha101 子集与公开研报方向）----
    "close_pos", "upper_shadow", "lower_shadow", "gap", "vwap_dev",
    "amount_ratio5", "log_amount20", "turn_cv20",
    "big_up20", "limit_fail20", "down_vol20", "ret_skew20",
    "ma5_ma20_spread", "new_high20_dist",
    # ---- 低位启动特征（§6.5: 低位 / 缩量 / 均线粘合 / 底部抬高）----
    "pos120", "ma_spread", "higher_low20",
    # ---- 量比 × 换手 × 位置（用户经验规则; 经单因子IC筛选后仅留 vr5/vp_state）----
    # 已剔除: first_surge(与 vr5 代数等价)、turn_accel(IC≈0)、low_pos(与 pos120 共线)
    "vr5", "vp_state",
]

# v2 扩展特征: 涨停事件强度 / 估值与换手分位 / 市场情绪
# 注: zt_toplist / zt_express / zt_forecast 的代码字段在库中为空, 无法按股票关联, 暂不纳入
FEATURES_V2 = [
    "streak", "one_price20", "lu_cnt20", "lu_cnt60", "first_board20", "high_streak20",
    "pe_rank", "pb_rank", "mv_rank", "turn_rank", "turn_z20",
    "env_up_z20", "env_star_ratio",
]

# v3 扩展特征: 首板回调 / Alpha158 衍生 / 炸板率等情绪指标
# 来源: 华安证券《涨停板背后的Alpha: 首板回调策略》(2026-03)、Qlib Alpha158 因子集
FEATURES_V3 = [
    "days_since_lu", "lu_ret_since", "lu_turn_ratio", "lu_amt_ratio",
    "days_since_high20", "rsvr20", "sumd20", "vstd20",
    "env_fail_ratio", "env_fail_ma5", "env_up_chg3",
]
_V2_SETS = ("v2", "v3")
# v4（issue #6）: 放巨量极端事件因子。诊断集 = 全部 6 个候选（feat 单因子 IC 用）;
# 模型集 = V1 + 通过筛选的因子（|ic_ret|>=0.02 且十分位单调一致, 与 vr5/volume_ratio
# 相关 ≤0.9; 筛选结论见容器 data/zt_research/vol_spike_ic.json 与 issue #6 回复）。
VOL_SPIKE_ALL = ["vol_spike5", "vol_spike20", "amt_spike20",
                 "vol_spike_x_ret", "vol_spike_x_pos", "limit_up_spike"]
FEATURES_V4 = FEATURES_V1 + [
    f for f in os.environ.get("ZT_ML_V4_EXTRA", "").split(",") if f.strip()]
# v5（issue #12）: 事件特征集 — 龙虎榜/业绩预告/业绩快报/停复牌, PIT 对齐。
# 严禁修改 V1~V4 与现有基线行为; v5 独立枚举, 不进入 FEATSETS 自动循环
# （数据/特征就绪后的评估另行安排, 遵循 holdout 只终判一次纪律）。
FEATURES_V5_EXTRA = [
    # 业绩预告: 距公告日天数 / 预增幅度中值 (p_change_min+max)/2 / 是否预增 / 近20日有公告
    "fc_days", "fc_pc_mid", "fc_pre_inc", "has_forecast_20",
    # 业绩快报: 收入/净利同比 / 近20日有快报
    "ex_income_yoy", "ex_rev_yoy", "has_express_20",
    # 龙虎榜: 近5/20日上榜次数 / 最近一次净买额占流通市值比
    "lhb_cnt5", "lhb_cnt20", "lhb_net_ratio",
    # 停复牌: 近20日是否停牌过
    "susp20",
]
FEATURES_V5 = FEATURES_V1 + FEATURES_V5_EXTRA
# v6（issue #16）: 财报基本面特征 — 生产 fundamental 表 (ann_date PIT 对齐)。
# 独立特征集, 不进入 FEATSETS 自动循环 (先单因子 IC 筛查, 达标字段另行安排入模)。
# 注: fundamental 表的 pe_ttm/pb/total_mv 是「估值快照」写在最新一期上, 无 PIT 性,
#     不入特征 (估值分位已由 v2 的 pe_rank/pb_rank 从 zt_daily_basic 日频提供)。
FEATURES_V6_EXTRA = [
    # 财务健康
    "fun_roe", "fun_gross_margin", "fun_debt_ratio",
    "fun_current_ratio", "fun_quick_ratio", "fun_roic",
    # 成长
    "fun_revenue_yoy", "fun_profit_yoy",
    # 现金流
    "fun_ocf_rev", "fun_fcff_rev",
    # 无财报标志位 (NaN≠0, 无数据时 0)
    "fun_has",
]
FEATURES_V6 = FEATURES_V1 + FEATURES_V6_EXTRA
FEATURES = (FEATURES_V1
            + (FEATURES_V2 if FEATSET in _V2_SETS else [])
            + (FEATURES_V3 if FEATSET == "v3" else [])
            + (FEATURES_V4 if FEATSET == "v4" else [])
            + (FEATURES_V5_EXTRA if FEATSET == "v5" else [])
            + (FEATURES_V6_EXTRA if FEATSET == "v6" else []))

# 「位置越高越不该买」的因子: 可选单调约束 -1（ZT_ML_MONO=1 时强制分数随位置升高而下降）
MONO_DOWN = [
    "pos60", "pos120", "high60_dist", "low60_dist", "new_high20_dist",
    "ma60_dev", "ma120_dev", "ret_60", "ret_120", "ret_250",
]
