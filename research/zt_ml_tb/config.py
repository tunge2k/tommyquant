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
FEATSET = os.environ.get("ZT_ML_FEATSET", "v1")          # v1=基础量价; v2=+涨停事件/估值/情绪; v5=+公告/龙虎榜/停复牌事件(issue #12); v6=+财报基本面(issue #16); v7_dyn=静态因子动态化(issue #18); v8_rel=+行业相对强弱(issue #24 Step 1)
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
# 标签生成逻辑版本: 4 = T+1 可实现口径修复（issue #19）: 买入日(T+1)不可卖出——
# 标签窗口 T+1~T+W+1 (HORIZON=WINDOW+1), 可卖日 T+2~T+W+1, 到期价 CL=close.shift(-(W+1));
# 买入日触碰只记顺延标志、并入 T+2 首触按 T+2 开盘结算; hi_max 只累计 k>=2。
# 3 = 止盈跳空高开按开盘价成交（2026-12-12, 旧版一律记障碍价,
# 使跳空高开日的成交价低于当日最低价, 违反「成交价∈[最低价,最高价]」约束）。
# 2 = UP/DN/OP 首触修复（2026-12-09, 旧版按最后触碰记录, triple 的 ret_tb/exit_price
# 系统性乐观）。meta 低于此版本的数据集必须重建。
LABEL_LOGIC_VER = 4

_SFX = f"_{TAG}" if TAG else ""
DATA_PARQ = (os.environ.get("ZT_ML_DATA")
             or f"{OUT_DIR}/ml_tb_dataset{_SFX}.parquet")   # 可指定外部数据集复用
# issue #30 特征底座与标签窄表拆层:
#   FEAT_PARQ = 特征底座(只随 featset/源库变化, 各标签配置共享一份);
#   LBL_PARQ  = 窄标签(随 window/up/dn/label 变化, ~15 列)。
#   旧宽表 ml_tb_dataset*.parquet 不再新建, load_out() 双路径兼容读取。
FEAT_PARQ = f"{OUT_DIR}/ml_tb_feat_{FEATSET}.parquet"
LBL_PARQ = (os.environ.get("ZT_ML_LBL")
            or f"{OUT_DIR}/ml_tb_lbl{_SFX}.parquet")
OOS_PARQ = f"{OUT_DIR}/ml_tb_oos{_SFX}.parquet"
RESULT = f"{OUT_DIR}/ml_tb_result{_SFX}.json"
ROLL_RESULT = f"{OUT_DIR}/ml_tb_roll{_SFX}.json"   # 滚动重训独立落盘, 不覆盖 75/25 主结果
CV_RESULT = f"{OUT_DIR}/ml_cv_result{_SFX}.json"   # 训练集内部 Purged 滚动 K 折, 独立落盘
# issue #22 T0: 进度文件按 tag 后缀隔离, 消除多配置并行时的并发写竞争;
# TAG 为空时仍是 ml_tb_status.json, 旧文件与界面读取不受影响。
STATUS = f"{OUT_DIR}/ml_tb_status{_SFX}.json"
EQUITY = f"{OUT_DIR}/ml_tb_equity{_SFX}.csv"
TRADES = f"{OUT_DIR}/ml_tb_trades{_SFX}.csv"       # 回测逐笔交易明细（含价格/股数/盈亏/原因）
MODEL = f"{OUT_DIR}/ml_tb_model{_SFX}.txt"
META = f"{OUT_DIR}/ml_tb_meta{_SFX}.json"

START_DATE = "2005-01-01"     # 数据起点（早期市场结构差异过大）
FIRST_TEST_YEAR = 2014        # 样本外评估起始年（walk-forward 模式）
TRAIN_RATIO = 0.75            # 75% 时间训练 / 25% 回测（用户口径）
CV_FOLDS = 5                  # 训练集内部 Purged 滚动 K 折的折数
CV_PURGE = 12                 # purge 下限: 每折验证集前至少留 12 个交易日, 防标签重叠泄漏



# ---- 成本口径（issue #14 改动一: 默认读 stock.db app_settings 真实费率, 不再写死 0.002）----
# 系统费率存于生产 stock.db 的 app_settings 表（views/settings.py 可改）:
#   买入单边 = 佣金 + 过户费 + 滑点;  卖出单边 = 佣金 + 印花税 + 过户费 + 滑点
# 实际生效值以 DB 为准（issue #23 P2.1 实测基线: 佣金 0.0009/万9、印花 0.0005、
# 过户 0.00001、滑点 0.001 → 买 0.191% + 卖 0.241%, 双边 ≈0.432%, 对称单边 ≈0.00216）。
# 下方 _REAL_FEES_DEFAULT 仅是「DB 不可读时」的兜底（issue #14 校准值, 单边 0.001375,
# 被 tests/test_ml_cost_calib.py 钉死）, 不代表生产费率。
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

# ---- issue #41 Step 2: 成本换手门禁（先声明候选与判据, 再看 val 段结果）----
# L0 硬约束: 单一有效费率 0.00216 (app_settings 真实费率, issue #14);
#   异口径行 (0.0013754/0.002/None) 保留留痕参与 DSR 分母, 但不得晋级。
# 判据 (2026-12-26 声明于评估前, 非全样本挑最优):
#   G1 成本回收: excess_annual > 0 且 cost_drag=turnover_annual×2×COST
#      ≤ 0.8×毛超额, 即扣费后至少保留 20% 毛超额;
#   G2 换手上限: turnover_annual ≤ T, T 只从候选集 {20,25,30,35} 取,
#      选用规则 = 满足 G1 的最小候选 T (val 段证据: T=20 通过 0 行, T=25 通过
#      10 行 w20_u21_d11_triple_v2 系, 2014-2025 年度 OOS 全覆盖 → 固化 T=25);
#   G3 net_excess/turnover 仅诊断不设门槛。实现见 zt_ml_auto._gate_reject_reason。
TURN_GATE_ENABLE = os.environ.get("ZT_ML_TURNOVER_GATE", "1") == "1"
TURN_GATE_T = float(os.environ.get("ZT_ML_TURNOVER_GATE_T", "25"))
TURN_GATE_COST = float(os.environ.get("ZT_ML_TURNOVER_GATE_COST", "0.00216"))
TURN_GROSS_KEEP_RATIO = 0.8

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
# ---- 改动一: v7_dyn 静态因子动态化（独立特征集, 默认不进自动循环）----
# 注意: 必须定义在下方 FEATURES 组合式之前——三元分支虽惰性求值, 但全新进程
# 以 ZT_ML_FEATSET=v7_dyn 启动时若定义在后会直接 NameError (reload 不触发,
# 因为模块命名空间已含旧定义; 本地单测因此漏掉, 容器构建启动时才暴露)。
FEATURES_V7_EXTRA = [
    # 市值: 250 日滚动分位 / 60 日对数变化
    "cap_pct250", "cap_chg60",
    # 换手: 250 日滚动分位 / 60 日 z 分
    "turn_pct250", "turn_z60",
    # 成交额(20日均): 250 日滚动分位 / 20 日对数变化
    "amt_pct250", "amt_chg20",
    # 估值(zt_daily_basic 日频): 250 日滚动分位
    "pe_pct250", "pb_pct250",
    # 波动率(vol20): 250 日滚动分位（相对自身历史, 剥离市场水位）
    "vol_pct250",
    # 涨停频率差: 近20日频率 − 近60日频率（加速/减速）
    "limit_rate20",
    # 财报变化量（当前报告期 − 上一报告期, 按 ann_date PIT 生效）
    "fun_roe_chg", "fun_debt_chg", "fun_fcff_rev_chg",
]
FEATURES_V7 = FEATURES_V1 + FEATURES_V7_EXTRA

# ---- issue #24 Step 1: v8_rel 行业相对强弱（独立特征集, 不改 V1~V7）----
# rel_strength_w = ret_w − 同日同行业 ret_w 均值（个股超越行业的强度）;
# ind_mom_20 = 同日同行业 ret_20 均值（行业层面动量）。
# 行业身份 fun_industry 由 build._merge_fundamentals 按 ann_date PIT 前向填充,
# 特征本身只做同日截面 groupby 均值, 无全样本拟合、无未来数据。
FEATURES_V8_EXTRA = [
    "rel_strength_20", "rel_strength_60", "ind_mom_20",
]
FEATURES_V8 = FEATURES_V1 + FEATURES_V8_EXTRA

# ---- issue #37 P0: v9_ta TA 指标候选集（talib 6 指标纯 pandas/numpy 等价实现）----
# 独立枚举, 不进 FEATSETS 自动循环、不进 PROD_FEATURES; 先出单因子 IC 报告
# (data/zt_research/ta_features_ic.json) 再决定是否另立 A/B 臂。
# 不做归一的有: ta_rsi14 / ta_adx14 (0~100) / ta_cci14 (无量纲);
# 除以 close 或滚动量能归一的有: ta_macd_norm / ta_atr14_ratio / ta_obv_ratio。
FEATURES_V9_EXTRA = [
    "ta_rsi14",         # Wilder RSI(14)
    "ta_adx14",         # Wilder ADX(14), 趋势强度(不区分方向)
    "ta_cci14",         # (TP − SMA(TP,14)) / (0.015 × MeanDev(TP,14)), TP=(H+L+C)/3
    "ta_macd_norm",     # MACD(12,26,9) 的 DIF / close
    "ta_atr14_ratio",   # Wilder ATR(14) / close（含跳空）
    "ta_obv_ratio",     # (OBV − OBV.shift(20)) / (volume.rolling(20).sum() + 1)
]
FEATURES_V9 = FEATURES_V1 + FEATURES_V9_EXTRA

FEATURES = (FEATURES_V1
            + (FEATURES_V2 if FEATSET in _V2_SETS else [])
            + (FEATURES_V3 if FEATSET == "v3" else [])
            + (FEATURES_V4 if FEATSET == "v4" else [])
            + (FEATURES_V5_EXTRA if FEATSET == "v5" else [])
            + (FEATURES_V6_EXTRA if FEATSET in ("v6", "v6i42") else [])
            + (FEATURES_V7_EXTRA if FEATSET == "v7_dyn" else [])
            + (FEATURES_V8_EXTRA if FEATSET == "v8_rel" else [])
            + (FEATURES_V9_EXTRA if FEATSET == "v9_ta" else []))

# ---- issue #42 Step 2: fundamental_ext L1 增量 A/B 开关（研究态, 默认关闭）----
# FUND_EXT: 逗号分隔的扩展财务字段组, 取值 ⊆ {g2, g1}; 空 = 完全关闭（默认,
# 冠军链路零影响）。g2=盈利质量(q_dtprofit/profit_dedt/extra_item, 按组评估,
# q_dtprofit 与 profit_dedt 高度同源不当独立因子计数), g1=单季精选(q_roe/
# q_sales_qoq)。开启时 build 从研究库 fundamental_ext 按 ann_date PIT 合并,
# 并做 T 日横截面秩标准化（原始金额禁止跨期直接入模, issue #42 Simpson 悖论）。
# v6i42 = A/B 专用 featset（v6 财务特征 + 独立底座文件名, 不覆盖冠军 v6 底座）。
FUND_EXT = os.environ.get("ZT_ML_FUND_EXT", "").strip().lower()
FEATURES_FUND_EXT = {
    "g2": ["fun_q_dtprofit", "fun_profit_dedt", "fun_extra_item"],
    "g1": ["fun_q_roe", "fun_q_sales_qoq"],
}
_FUND_EXT_GROUPS = [g for g in FUND_EXT.replace(" ", "").split(",") if g]
if _FUND_EXT_GROUPS:
    _bad = [g for g in _FUND_EXT_GROUPS if g not in FEATURES_FUND_EXT]
    if _bad:
        raise ValueError(f"ZT_ML_FUND_EXT 非法组 {_bad}, 可选 "
                         f"{sorted(FEATURES_FUND_EXT)} 或留空")
    FEATURES = FEATURES + [f for g in _FUND_EXT_GROUPS
                           for f in FEATURES_FUND_EXT[g]
                           if f not in FEATURES]
# FEATURE_SUBSET: 训练特征列子集（逗号分隔）, 供多臂共享同一底座 parquet 时
# 按臂裁剪 FEATURES（底座 feature_cols 须为超集, build._read_base_verified 校验）。
# 默认空 = 用全部组合特征, 行为与改前一致。
FEATURE_SUBSET = os.environ.get("ZT_ML_FEATURE_SUBSET", "").strip()
if FEATURE_SUBSET:
    _req = {x.strip() for x in FEATURE_SUBSET.split(",") if x.strip()}
    _miss = sorted(_req - set(FEATURES))
    if _miss:
        raise RuntimeError(f"ZT_ML_FEATURE_SUBSET 含未组合特征 {_miss}")
    FEATURES = [f for f in FEATURES if f in _req]

# ---- issue #37 P1: Optuna val 段超参搜索（独立实验臂, 默认 0=关闭）----
# 只搜模型超参, 固定 objective/metric/max_bin/seed/deterministic 与标签配置;
# 上限 50 trials, 计入 DSR 分母（每个 trial 都写一行实验记录）。
OPTUNA_MAX_TRIALS = 50
OPTUNA_SEED = 42

# 「位置越高越不该买」的因子: 可选单调约束 -1（ZT_ML_MONO=1 时强制分数随位置升高而下降）
MONO_DOWN = [
    "pos60", "pos120", "high60_dist", "low60_dist", "new_high20_dist",
    "ma60_dev", "ma120_dev", "ret_60", "ret_120", "ret_250",
]

# =====================================================================
# issue #18（ML 信号侧研究态改造）: 以下开关全部默认关闭/基线, 不改冠军。
# 注意: ZT_ML_TARGET_MODE 与 zt_ml_auto.py 的达标模式共用 env 名, 两边取值集
# 不相交（达标: benchmark_excess/daily/ic; 标签: demean/cs_rank/cs_sign/
# industry_rank）; 非标签值在此回退 demean 基线, 互不干扰。
# =====================================================================
# 3.1 训练目标变体（只改训练 target, 不改 label_ret/ret_tb/exit_price 与 sim 口径）
_TARGET_MODES = ("demean", "cs_rank", "cs_sign", "industry_rank")
TARGET_MODE = os.environ.get("ZT_ML_TARGET_MODE", "demean").strip().lower()
if TARGET_MODE not in _TARGET_MODES:
    TARGET_MODE = "demean"     # 达标模式值(如 benchmark_excess)或非法值 → 回退基线
# 每日样本数下限: 低于该值的交易日不计算截面目标(cs_rank/cs_sign/industry_rank)
TARGET_CS_MIN = int(os.environ.get("ZT_ML_TARGET_CS_MIN", "30"))
# 3.2 标签重叠加权: 按某日被多少个标签窗口覆盖的倒数给 lgb.Dataset(weight),
# 权重自然落在 [1/W, 1]; 默认关闭做 A/B
LABEL_WEIGHT = os.environ.get("ZT_ML_LABEL_WEIGHT", "0") == "1"
# 3.2 embargo: 每个年度 OOS 段的隔离带再外扩的交易日数（默认 = WINDOW,
# 可 env 覆盖; _train_cutoff 的隔离从 WINDOW 扩到 WINDOW+EMBARGO_DAYS,
# 训练标签窗口结束日距年度 OOS 段开始至少 EMBARGO_DAYS 个交易日）
EMBARGO_DAYS = int(os.environ.get("ZT_ML_EMBARGO_DAYS", str(WINDOW)))
# 3.4 特征中性化: 对特征做 T 日横截面残差化（size 用 log_cap, industry 用
# fun_industry）; 只用当日截面, 不做全样本标准化拟合
_NEUTRAL_MODES = ("none", "size", "industry", "both")
NEUTRAL = os.environ.get("ZT_ML_NEUTRAL", "none").strip().lower()
if NEUTRAL not in _NEUTRAL_MODES:
    NEUTRAL = "none"

# ---- 改动二: 财务排雷过滤器（风险过滤, 不是选牛股信号; 默认关）----
FIN_RISK = os.environ.get("ZT_ML_FIN_RISK", "0") == "1"
FIN_RISK_MODE = os.environ.get("ZT_ML_FIN_RISK_MODE", "hard").strip().lower()
if FIN_RISK_MODE not in ("hard", "soft"):
    FIN_RISK_MODE = "hard"
# 判据阈值（v6 字段口径: roe/gross_margin/debt_ratio 等均为百分数; issue #18 2.1）
FIN_DEBT_MAX = float(os.environ.get("ZT_ML_FIN_DEBT_MAX", "70"))          # 非金融负债率上限(%)
FIN_DEBT_IND_MAX = float(os.environ.get("ZT_ML_FIN_DEBT_IND_MAX", "90"))  # 高负债行业上限(%)
# 负债率天然高的行业按 fundamental.industry 分层放宽（银行/地产等）
FIN_DEBT_RELAX_INDUSTRIES = ("银行", "保险", "证券", "非银金融", "房地产",
                             "多元金融", "信托", "租赁")
FIN_PROFIT_YOY_MIN = float(os.environ.get("ZT_ML_FIN_PROFIT_YOY", "-50"))  # 净利同比下限(%)
FIN_CR_MIN = 1.0               # current_ratio 下限
FIN_QR_MIN = 0.8               # quick_ratio 下限
FIN_OCF_MIN = 0.0              # ocf_to_revenue 下限(%)
FIN_FCFF_MIN = -10.0           # fcff/revenue 下限(%)
FIN_GM_CHG_MAX = 20.0          # |Δgross_margin| 超过该值(pp)标记背离
FIN_PROFIT_YOY_HIGH = 30.0     # 利润同比高于该值(%)且 OCF 为负 → 背离标记

# =====================================================================
# issue #19（T+1 可实现口径修复）: 阶段二/三开关, 全部默认关闭/基线, 不改冠军。
# =====================================================================
# 阶段二: 高位票买入过滤（只作用于 sim 进场候选, 不碰训练/标签）。
# POS_CAP>0 开启: T 日 ret_20 > POS_CAP_RET20 或 pos60 > POS_CAP_POS60 的候选剔除。
# 注意: 数据集 ret_20 单位为百分数(40 = 涨 40%), pos60 为 0~1 分位。
POS_CAP_RET20 = float(os.environ.get("ZT_ML_POS_CAP_RET20", "40.0"))
POS_CAP = float(os.environ.get("ZT_ML_POS_CAP", "0"))
POS_CAP_POS60 = float(os.environ.get("ZT_ML_POS_CAP_POS60", "0.90"))
# 阶段三: 标签变体（build 产出对应 target 列, train 的 _make_target 选用;
# 与 #18 的截面目标并列, 默认 demean 基线不变）
#   t1_limit_up    = T+2 是否涨停（可卖日首日的涨停延续, 二分类）
#   ret5_net_close = 到期净收益 CL/entry-1 >= 0.05 二分类
#   ret5_max_real  = 新口径 max_ret（T+2~T+W+1 最高价, 连续, 即 ver=4 的 max_ret）
#   pos_bucket_rank= T 日 pos60 分位桶内组内 rank(pct)-0.5
_LABEL_VARIANTS = ("none", "t1_limit_up", "ret5_net_close", "ret5_max_real",
                   "pos_bucket_rank")
LABEL_VARIANT = os.environ.get("ZT_ML_LABEL_VARIANT", "none").strip().lower()
if LABEL_VARIANT not in _LABEL_VARIANTS:
    LABEL_VARIANT = "none"
# ret5_net_close 达标线: CL/entry-1 >= LABEL_NET_RET（issue #19 原文口径, 不另减成本）
LABEL_NET_RET = float(os.environ.get("ZT_ML_LABEL_NET_RET", "0.05"))
# pos_bucket_rank 的 pos60 分桶数
LABEL_POS_BUCKETS = int(os.environ.get("ZT_ML_LABEL_POS_BUCKETS", "5"))

# ---- issue #29: 复合二分类目标（LABEL_MODE=compound, 独立 tag 手动 A/B, 不进自动循环）----
#   y_comp = 1{ CL/E - 1 >= COMPOUND_RET 且 min(low_{k=2..H})/E - 1 > -COMPOUND_DD }
#   E = T+1 开盘成交价（唯一基准）; CL = T+W+1 收盘（到期价）; 可卖日 k=2..H。
#   执行结算 = 无止盈障碍 + COMPOUND_DD 止损（E 基准, ver=4 障碍机器的退化形式,
#   触发价即成交）+ 到期收盘, 与 y_comp 同源: 无买日顺延时 ret_tb >= COMPOUND_RET
#   ⟺ y_comp = 1。涨幅取到期净收盘（非 max 类, 已两次证伪）, 回撤以 E 为基准
#   （非路径回撤）。LABEL_NAME/TARGET_MODE_OUT 落结果 JSON 供 UI 徽标区分。
COMPOUND_RET = float(os.environ.get("ZT_ML_COMPOUND_RET", "0.05"))
COMPOUND_DD = float(os.environ.get("ZT_ML_COMPOUND_DD", "0.06"))
LABEL_NAME = ("ret5_dd6_compound" if LABEL_MODE == "compound" else LABEL_MODE)
TARGET_MODE_OUT = ("binary" if LABEL_MODE == "compound" else TARGET_MODE)
