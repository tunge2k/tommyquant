# -*- coding: utf-8 -*-
"""涨停前择时 · 三重障碍 ML（重做版）

背景: 阶段 4/5 用「次日是否涨停」二分类 + 负样本 10% 抽样, 预测目标与交易方式错位,
      A/B 显著跑输。本脚本按 2026-12-04 的决定重做:
      1) 标签 = 未来 5 日三重障碍（+5% 止盈 / -3% 止损 / 5 日到期）
      2) 模型 = LightGBM 回归（预测 5 日障碍收益, 按预测收益排序选股）
      3) 训练域 = 交易域: 主板非 ST、上市≥250 日、20 日均成交额≥5000 万、
         T 日未涨停、T+1 开盘买入且非一字板
      4) 评估 = 组合级模拟（TopK、逐日进场、障碍触发离场、双边 0.2% 成本）

特征口径与回测引擎 backtest_engine.add_factors 对齐（不复权价, pct=close.pct_change,
涨停=板块阈值-0.5, turnover_pct=turn, cap=流通市值亿）, 避免训练域/交易域漂移。

命令:
  python zt_ml_tb.py build    # 构建 ml_tb_dataset.parquet
  python zt_ml_tb.py train    # walk-forward 训练 + 样本外打分 → ml_tb_oos.parquet/json
  python zt_ml_tb.py sim      # 组合模拟（读 OOS 打分）→ 追加到 json
  python zt_ml_tb.py sweep --grid <grid.json> --oos <oos.parquet> --out <sweep.csv>
                              # 批处理网格（ctx 只读一次, 组合>200 拒绝, --force 越过）
  python zt_ml_tb.py cv       # 训练集内部 Purged 滚动 K 折（调参/稳健性）
  python zt_ml_tb.py feat     # 单因子诊断: 横截面 Rank IC + 十分位分层
  python zt_ml_tb.py all
"""
from __future__ import annotations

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
FEATSET = os.environ.get("ZT_ML_FEATSET", "v1")          # v1=基础量价; v2=+龙虎榜/涨停事件/估值/业绩
UP_PCT = float(os.environ.get("ZT_ML_UP", "0.10"))       # 止盈阈值
DN_PCT = float(os.environ.get("ZT_ML_DN", "0.06"))       # 止损阈值
TARGET_POS = float(os.environ.get("ZT_ML_POS", "0.75"))  # 目标仓位（75%）
MIN_HOLD = int(os.environ.get("ZT_ML_MINHOLD", "3"))     # 排名轮换最短持有（交易日）
RANK_BUFFER = int(os.environ.get("ZT_ML_BUFFER", "2"))   # 排名缓冲（新标的需高出几名）
MONO = os.environ.get("ZT_ML_MONO", "0") == "1"          # 位置因子是否加单调约束
TOP_N = int(os.environ.get("ZT_ML_TOPN", "5"))           # 组合持仓数
GATE = float(os.environ.get("ZT_ML_GATE", "0.90"))       # 市场宽度门槛, <=0 表示关闭
# ---- 执行层实验开关（2026-12-08 根因 B/C 修复, 只影响 sim 离场, 不碰训练/标签）----
ROTATE = os.environ.get("ZT_ML_ROTATE",
                        os.environ.get("ZT_ML_RANK_EXIT", "1")) == "1"  # 排名换出总开关, 0=关闭
TP_PCT = float(os.environ.get("ZT_ML_TP", "0"))            # >0 放开止盈: 忽略预计算止盈离场,
                                                           # 挂单跟踪 entry*(1+TP), 宽限 WINDOW 日
COOLDOWN = int(os.environ.get("ZT_ML_COOLDOWN", "0"))      # 卖出后冷静期(交易日), 0=关闭
ENTRY_RANK = int(os.environ.get("ZT_ML_ENTRY_RANK", "0"))  # 换入最高排名, 0=等于 TOP_N
# ---- P12 移动止损（trail 模式, 2026-12-08: 兑现 max_ret 标签学到的信息, 去掉 +10% 封顶）----
EXIT_MODE = os.environ.get("ZT_ML_EXIT", "fixed")          # fixed=原三重障碍 | trail=移动止损 |
                                                           # ladder=移动止盈(阶梯回撤, 2026-12-10)
# ---- 移动止盈 ladder（2026-12-10 用户口径: 达到目标后按回落卖出, 回落幅度与涨幅挂钩,
#      涨5%回落1% / 涨10%回落3% / 涨20%回落7% → 拟合为 回落 = 峰值涨幅×0.4 − 1%）----
LADDER_ARM = float(os.environ.get("ZT_ML_LADDER_ARM", "0.05"))     # 峰值涨幅≥5% 才启用移动止盈
LADDER_SLOPE = float(os.environ.get("ZT_ML_LADDER_SLOPE", "0.4"))  # 回落比例斜率
LADDER_BASE = float(os.environ.get("ZT_ML_LADDER_BASE", "0.01"))   # 回落比例基数
TRAIL_TRIG = float(os.environ.get("ZT_ML_TRAIL_TRIG", "0.10"))  # 移动止损启动阈值(相对入场价涨幅)
TRAIL_PCT = float(os.environ.get("ZT_ML_TRAIL", "0.05"))   # 移动止损回撤幅度(相对前高)
INIT_STOP = float(os.environ.get("ZT_ML_INIT_STOP", "0.06"))    # 启动前的保护止损
MAX_HOLD = int(os.environ.get("ZT_ML_MAXHOLD", "0"))       # 最长持有交易日, 0=用 WINDOW
# ---- issue #7 成交假设诊断开关（2026-12-11 用户拍板: 生产默认改 close, 禁止理想障碍价成交;
#      barrier 仅作历史口径复现用, 只影响 sim 结算, 不碰训练/标签）----
FILL_MODE = os.environ.get("ZT_ML_FILL_MODE", "close")    # barrier=障碍价 | close=触发日收盘 | next_open=次日开盘
LIMIT_FILTER = os.environ.get("ZT_ML_LIMIT_FILTER", "0") == "1"  # 止盈触发日封板→顺延下一可交易日按开盘成交
COST_DIAG = os.environ.get("ZT_ML_COST_DIAG", "0") == "1"        # 打印实际生效 COST 口径 + 0.002/0.001 两档对照
PHASE = os.environ.get("ZT_ML_PHASE", "holdout")         # holdout=75/25 终判 | val=训练段内验证
VAL_RATIO = float(os.environ.get("ZT_ML_VAL_RATIO", "0.10"))  # val 段占全样本比例（不碰 25% 留出）
TARGET_DAILY = float(os.environ.get("ZT_ML_TARGET_DAILY", "0.01"))  # 达标线: 日均净收益 1%
# 标签生成逻辑版本: 2 = UP/DN/OP 首触修复（2026-12-09, 旧版按最后触碰记录,
# triple 的 ret_tb/exit_price 系统性乐观）。meta 低于此版本的数据集必须重建。
LABEL_LOGIC_VER = 2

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


def _purge_days() -> int:
    """purge 交易日数：必须 >= 标签 horizon (WINDOW)，否则训练集末尾标签会伸进测试段"""
    return max(CV_PURGE, WINDOW)


def _train_cutoff(dates, ty):
    """逐年 walk-forward 的训练截止日: 取 ty-01-01 之前的交易日, 倒数第 WINDOW 个
    作为 cutoff —— cutoff 行的标签恰好在 ty 年开始前结束, 中间留出隔离交易日。
    WINDOW 大于可用历史时 max(0,...) 保护(早年样本不足由调用方跳过)。
    返回 (cutoff 日期, 隔离交易日数)"""
    prior = dates[dates < f"{ty}-01-01"]
    if not len(prior):
        return None, 0
    idx = max(0, len(prior) - WINDOW)
    return prior[idx], len(prior) - idx - 1


def _lgb_train_valid(params, tr):
    """统一早停训练: 训练集内部最后 8% 的交易日做验证集, 1200 轮 + early_stopping(80)。

    取舍说明: 早停验证集从训练集尾部切出, 验证行自身的标签会伸进训练期内部
    (验证行截至训练期末尾之后)——但真正要紧的是 train_end 与 test_start 的距离,
    这一点由 purge(_purge_days) 保证; 验证集只用于选 best_iteration, 不参与评估,
    因此内部少量标签重叠不影响样本外结论的干净程度。"""
    import lightgbm as lgb
    tdates = np.sort(tr["date"].unique())
    vcut = tdates[int(len(tdates) * 0.92)]
    fit, val = tr[tr["date"] < vcut], tr[tr["date"] >= vcut]
    dtr = lgb.Dataset(fit[FEATURES], label=fit["target"])
    dva = lgb.Dataset(val[FEATURES], label=val["target"], reference=dtr)
    return lgb.train(params, dtr, num_boost_round=1200, valid_sets=[dva],
                    callbacks=[lgb.early_stopping(80, verbose=False),
                               lgb.log_evaluation(0)])


COST = float(os.environ.get("ZT_ML_COST", "0.002"))   # 单边成本（佣金+印花+滑点）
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
FEATURES = (FEATURES_V1
            + (FEATURES_V2 if FEATSET in _V2_SETS else [])
            + (FEATURES_V3 if FEATSET == "v3" else [])
            + (FEATURES_V4 if FEATSET == "v4" else []))

# 「位置越高越不该买」的因子: 可选单调约束 -1（ZT_ML_MONO=1 时强制分数随位置升高而下降）
MONO_DOWN = [
    "pos60", "pos120", "high60_dist", "low60_dist", "new_high20_dist",
    "ma60_dev", "ma120_dev", "ret_60", "ret_120", "ret_250",
]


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


def _board_limit(sym: pd.Series) -> np.ndarray:
    """板块涨停阈值(%): 主板 10 / 创业·科创 20 / 北交 30"""
    pure = sym.str[2:]
    cond = [pure.str.startswith(("30", "688", "689")),
            pure.str.startswith(("8", "4", "92"))]
    return np.select(cond, [20.0, 30.0], default=10.0).astype("float32")


def _is_main(sym: pd.Series) -> np.ndarray:
    pure = sym.str[2:]
    return (~pure.str.startswith(("30", "688", "689", "8", "4", "92"))).to_numpy()


def _add_v2_features(df: pd.DataFrame) -> pd.DataFrame:
    """v2 扩展特征: 涨停事件强度、估值/换手分位、市场情绪"""
    df["streak"] = pd.to_numeric(df["streak"], errors="coerce").fillna(0).astype("float32")
    one = (pd.to_numeric(df["is_one_price"], errors="coerce").fillna(0) > 0)
    df["_one"] = one.astype("float32")
    df["_lu"] = (df["streak"] > 0).astype("float32")
    df["_first"] = (df["streak"] == 1).astype("float32")
    g = df.groupby("symbol", sort=False)
    df["one_price20"] = g["_one"].transform(lambda s: s.rolling(20, min_periods=5).sum())
    df["lu_cnt20"] = g["_lu"].transform(lambda s: s.rolling(20, min_periods=5).sum())
    df["lu_cnt60"] = g["_lu"].transform(lambda s: s.rolling(60, min_periods=10).sum())
    df["first_board20"] = g["_first"].transform(lambda s: s.rolling(20, min_periods=5).sum())
    df["high_streak20"] = g["streak"].transform(lambda s: s.rolling(20, min_periods=5).max())
    tma = g["turn"].transform(lambda s: s.rolling(20, min_periods=5).mean())
    tsd = g["turn"].transform(lambda s: s.rolling(20, min_periods=5).std())
    df["turn_z20"] = ((df["turn"] - tma) / tsd.replace(0, np.nan)).astype("float32")
    df = df.drop(columns=["_one", "_lu", "_first"])

    for src, dst in (("pe_ttm", "pe_rank"), ("pb", "pb_rank"),
                     ("circ_mv", "mv_rank"), ("turnover_rate", "turn_rank")):
        v = pd.to_numeric(df[src], errors="coerce")
        df[dst] = v.groupby(df["date"]).rank(pct=True).astype("float32")
    return df


def _add_v3_features(df: pd.DataFrame) -> pd.DataFrame:
    """v3 扩展特征: 首板回调 / Alpha158 衍生 / 市场炸板率（均只用 T 日及以前数据）

    来源: 华安证券《涨停板背后的Alpha: 首板回调策略》(2026-03)、Qlib Alpha158。
    """
    sym = df["symbol"].values
    close = df["close"]
    lu = (df["limit_up"] == 1).to_numpy()
    idx = np.arange(len(df), dtype="float64")
    g = df.groupby("symbol", sort=False)

    # 距最近一次涨停天数 / 涨停后累计收益 / 涨停当日量能强度（首板回调核心变量）
    lu_idx = pd.Series(np.where(lu, idx, np.nan)).groupby(sym, sort=False).ffill()
    df["days_since_lu"] = (idx - lu_idx).clip(upper=60).astype("float32")
    lu_close = close.where(lu).groupby(sym, sort=False).ffill()
    df["lu_ret_since"] = (close / lu_close - 1).astype("float32")
    amt20 = g["amount"].transform(lambda s: s.rolling(20, min_periods=5).mean())
    lu_turn = df["turn"].where(lu).groupby(sym, sort=False).ffill()
    df["lu_turn_ratio"] = (lu_turn / df["turn20"].replace(0, np.nan)).astype("float32")
    lu_amt = df["amount"].where(lu).groupby(sym, sort=False).ffill()
    df["lu_amt_ratio"] = (lu_amt / amt20.replace(0, np.nan)).astype("float32")

    # 距 20 日最高点的交易日数（0=当日创新高，越大越久未创新高）
    hmax = g["high"].transform(lambda s: s.rolling(20, min_periods=5).max())
    dist = pd.Series(np.nan, index=df.index, dtype="float64")
    for k in range(20):
        m = dist.isna() & (g["high"].shift(k) >= hmax)
        dist[m] = k
    df["days_since_high20"] = (dist / 20.0).astype("float32")

    # Alpha158 衍生: RSV20 / 涨跌强度差 / 成交量波动
    lmin20 = g["low"].transform(lambda s: s.rolling(20, min_periods=5).min())
    rmax20 = g["high"].transform(lambda s: s.rolling(20, min_periods=5).max())
    df["rsvr20"] = ((close - lmin20) / (rmax20 - lmin20).replace(0, np.nan)).astype("float32")
    up_gain = g["pct"].transform(
        lambda s: s.clip(lower=0).rolling(20, min_periods=5).sum())
    dn_loss = g["pct"].transform(
        lambda s: (-s.clip(upper=0)).rolling(20, min_periods=5).sum())
    df["sumd20"] = ((up_gain - dn_loss) / (up_gain + dn_loss).replace(0, np.nan)).astype("float32")
    vma20 = g["volume"].transform(lambda s: s.rolling(20, min_periods=5).mean())
    vstd20 = g["volume"].transform(lambda s: s.rolling(20, min_periods=5).std())
    df["vstd20"] = (vstd20 / vma20.replace(0, np.nan)).astype("float32")

    # 市场情绪（T-1 口径）: 炸板率 / 炸板率 5 日均 / 涨停家数 3 日变化
    day = pd.DataFrame({"fail": df.groupby("date")["limit_fail"].sum(),
                        "up": df.groupby("date")["limit_up"].sum()}).sort_index()
    up = day["up"].astype("float64")
    fr = day["fail"].astype("float64") / (day["fail"] + up).replace(0, np.nan)
    day["env_fail_ratio"] = fr
    day["env_fail_ma5"] = fr.rolling(5, min_periods=2).mean()
    day["env_up_chg3"] = up / up.shift(3).replace(0, np.nan) - 1
    day = day.shift(1)
    for col in ("env_fail_ratio", "env_fail_ma5", "env_up_chg3"):
        df[col] = df["date"].map(day[col]).astype("float32")
    return df


def _add_v4_features(df: pd.DataFrame) -> pd.DataFrame:
    """v4（issue #6）: 放巨量极端事件因子。只用 T 日及之前日线量价（PIT）,
    在 build 的 mask 过滤【之前】对全量日线计算——涨停日样本不在数据集内,
    limit_up_spike 等因子必须在全量序列上滚动, 否则窗口被过滤打散。
    诊断阶段全部 6 个候选都写入数据集列; 模型特征列表 FEATURES 只含筛选通过项。"""
    g = df.groupby("symbol", sort=False)
    vma5 = g["volume"].transform(lambda s: s.rolling(5, min_periods=2).mean())
    vma20 = g["volume"].transform(lambda s: s.rolling(20, min_periods=5).mean())
    ama20 = g["amount"].transform(lambda s: s.rolling(20, min_periods=5).mean())
    df["vol_spike5"] = np.maximum(0.0, df["volume"] / vma5.replace(0, np.nan) - 1)
    df["vol_spike20"] = np.maximum(0.0, df["volume"] / vma20.replace(0, np.nan) - 1)
    df["amt_spike20"] = np.maximum(0.0, df["amount"] / ama20.replace(0, np.nan) - 1)
    # 巨量×方向 / 巨量×位置: 区分启动(放量上涨/低位)与出货(放量下跌/高位)
    df["vol_spike_x_ret"] = df["vol_spike20"] * np.sign(df["pct"])
    df["vol_spike_x_pos"] = df["vol_spike20"] * df["pos60"]
    # 巨量涨停事件: 涨停 且 量比>3（首板启动强度）
    df["limit_up_spike"] = ((df["limit_up"] == 1)
                            & (df["volume"] / vma20.replace(0, np.nan) > 3)
                            ).astype("float32")
    for c in VOL_SPIKE_ALL:
        df[c] = df[c].astype("float32")
    return df


def build():
    t0 = time.time()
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
    c.close()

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


    df["is_one_price"] = pd.to_numeric(df["is_one_price"], errors="coerce").fillna(0)
    df["is_st"] = pd.to_numeric(df["is_st"], errors="coerce").fillna(0).astype("int8")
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

    print("计算标签（三重障碍 + 连续 max_ret）...", flush=True)
    g = df.groupby("symbol", sort=False)
    W = WINDOW
    entry = g["open"].shift(-1)
    E = entry.to_numpy(dtype="float64")
    up = entry * (1 + UP_PCT)
    dn = entry * (1 - DN_PCT)
    n = len(df)
    UP = np.full(n, 9, dtype="int8")
    DN = np.full(n, 9, dtype="int8")
    OP = np.full(n, np.nan, dtype="float32")
    LIMF = np.zeros(n, dtype="int8")
    BAD = (np.abs(df["pct"].to_numpy(dtype="float64")) > 11.5)
    hi_max = np.full(n, np.nan, dtype="float64")   # 连续标签: 窗口内最高价
    for k in range(1, W + 1):
        hi = g["high"].shift(-k).to_numpy(dtype="float64")
        lo = g["low"].shift(-k).to_numpy(dtype="float64")
        op = g["open"].shift(-k).to_numpy(dtype="float64")
        up_hit = (hi >= up.to_numpy(dtype="float64")) & ~np.isnan(E)
        dn_hit = (lo <= dn.to_numpy(dtype="float64")) & ~np.isnan(E)
        # 首触才写入（LABEL_LOGIC_VER=2 修复）: 旧版 UP[up_hit]=k 会被窗口内
        # 后续触碰覆盖成「最后触碰日」, 使 UP<DN 竞赛与 exit_date 错位,
        # triple 标签 ret_tb 系统性乐观（实测每笔 +3.1pp, 胜率 +10pp）。
        up_first = up_hit & (UP == 9)
        dn_first = dn_hit & (DN == 9)
        UP[up_first] = k
        DN[dn_first] = k
        OP[dn_first] = op[dn_first]
        LIMF |= g["limit_up"].shift(-k).fillna(0).to_numpy(dtype="int8")
        # 主板单日涨跌不可能超过 11.5%, 超出即为拆股/复权异常, 丢弃该样本
        BAD |= (np.abs(g["pct"].shift(-k).to_numpy(dtype="float64")) > 11.5)
        hi_max = np.where(np.isnan(hi_max), hi, np.maximum(hi_max, hi))
    df["bad_adj"] = BAD.astype("int8")
    CL = g["close"].shift(-W).to_numpy(dtype="float64")   # 窗口末收盘（到期价）

    ret_tb = np.where(UP < DN, UP_PCT,
              np.where((DN < UP) | ((UP == DN) & (UP < 9)), -DN_PCT,
                       CL / E - 1))
    # 止损跳空低开: 按开盘价成交更保守
    dn_mask = ((DN < UP) | ((UP == DN) & (UP < 9)))
    stop_px = np.minimum(OP, E * (1 - DN_PCT))
    ret_tb = np.where(dn_mask & ~np.isnan(stop_px), stop_px / E - 1, ret_tb)
    max_ret = hi_max / E - 1

    df["entry_open"] = E
    df["ret_tb"] = ret_tb            # 可交易结果（模拟出场用）
    df["max_ret"] = max_ret          # 连续标签（训练排序用）
    df["label_ret"] = max_ret if LABEL_MODE == "cont" else ret_tb
    df["days_held"] = np.where(np.minimum(UP, DN) < 9, np.minimum(UP, DN), W)
    df["fut_limit"] = LIMF
    exit_price = np.where(UP < DN, E * (1 + UP_PCT),
                  np.where(dn_mask, stop_px, CL))
    # 止损日开盘价缺失(停牌等): 用止损价保守成交, 与 ret_tb 口径保持一致
    exit_price = np.where(dn_mask & np.isnan(stop_px), E * (1 - DN_PCT), exit_price)
    df["exit_price"] = exit_price
    df["entry_date"] = g["date"].shift(-1)
    df["exit_date"] = g["date"].shift(-W)
    # 到期/障碍的实际离场日
    for k in range(1, W + 1):
        m = (np.minimum(UP, DN) == k)
        df.loc[m, "exit_date"] = g["date"].shift(-k)[m]
    df["t1_one_price"] = g["is_one_price"].shift(-1).fillna(0)
    df["t1_gap"] = entry / df["close"] - 1   # T+1 开盘相对 T 日收盘涨幅（可执行性过滤）

    del g
    print("过滤训练/交易域...", flush=True)
    df["amount_ma20"] = df.groupby("symbol", sort=False)["amount"].transform(
        lambda s: s.rolling(20, min_periods=5).mean())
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
    # v4 诊断: 全部 6 个候选因子列都保留（供 feat 单因子 IC）, 模型只用 FEATURES
    keep = (["symbol", "date", "entry_date", "exit_date", "entry_open", "exit_price",
             "days_held", "ret_tb", "max_ret", "label_ret", "fut_limit", "close",
             "amount_ma20", "limit_up", "env_up_ma5", "env_up_ratio", "t1_gap"]
            + FEATURES
            + ([f for f in VOL_SPIKE_ALL if f not in FEATURES]
               if FEATSET == "v4" else []))
    keep = list(dict.fromkeys(keep))   # 去重保序（v4 时 FEATURES_V4 已含通过项, 避免重复列）
    out = df.loc[mask, keep].copy()
    for col in FEATURES:
        out[col] = out[col].astype("float32")
    for col in ("entry_open", "exit_price", "ret_tb", "max_ret", "label_ret", "close",
                "amount_ma20", "env_up_ma5", "env_up_ratio", "t1_gap"):
        out[col] = out[col].astype("float32")
    out = out.sort_values(["date", "symbol"], kind="stable").reset_index(drop=True)
    out.to_parquet(DATA_PARQ, index=False)
    with open(DATA_PARQ.replace(".parquet", ".meta.json"), "w", encoding="utf-8") as f:
        json.dump(dict(tag=TAG, window=WINDOW, label=LABEL_MODE, featset=FEATSET,
                       up=UP_PCT, dn=DN_PCT, purge=_purge_days(),
                       logic_ver=LABEL_LOGIC_VER, rows=int(len(out)),
                       start=str(out["date"].min()), end=str(out["date"].max())),
                  f, ensure_ascii=False, indent=1)

    print(f"ml_tb_dataset.parquet: {len(out)} 行 x {out.shape[1]} 列", flush=True)
    print(f"  日期 {out['date'].min()} ~ {out['date'].max()}, "
          f"标的 {out['symbol'].nunique()}", flush=True)
    print(f"  正收益 {float((out['ret_tb'] > 0).mean()):.2%}, "
          f"止盈 {float((out['ret_tb'] >= UP_PCT - 0.001).mean()):.2%}, "
          f"止损 {float((out['ret_tb'] <= -DN_PCT + 0.001).mean()):.2%}", flush=True)
    print(f"  连续标签 max_ret 均值 {float(out['max_ret'].mean()):+.2%}, "
          f"≥10% 占比 {float((out['max_ret'] >= 0.10).mean()):.2%}", flush=True)
    print(f"  未来{W}日出现涨停 {float(out['fut_limit'].mean()):.2%}", flush=True)
    print(f"完成, 用时 {time.time()-t0:.0f}s", flush=True)
    _status(running=False, stage="build_done", progress=100,
            message=f"数据集 {len(out)} 行 / {out['symbol'].nunique()} 标的",
            mode=dict(tag=TAG, window=WINDOW, label=LABEL_MODE,
                      up=UP_PCT, dn=DN_PCT, target_pos=TARGET_POS),
            dataset=dict(rows=int(len(out)), start=str(out["date"].min()),
                         end=str(out["date"].max()),
                         symbols=int(out["symbol"].nunique())))


def _lgb_params():
    p = dict(objective="regression", metric="rmse", learning_rate=0.03,
             num_leaves=63, min_data_in_leaf=800, feature_fraction=0.8,
             bagging_fraction=0.8, bagging_freq=1, lambda_l2=10.0,
             max_bin=127, num_threads=8, verbose=-1)
    if MONO:
        p["monotone_constraints"] = [-1 if f in MONO_DOWN else 0 for f in FEATURES]
        p["monotone_constraints_method"] = "advanced"
    return p


def _year_metrics(te, p):
    """单年样本外诊断: Rank IC / Top-K 收益 / 胜率 AUC / 涨停命中"""
    from sklearn.metrics import roc_auc_score
    te = te.assign(score=p)
    ics, t5, t10, univ = [], [], [], []
    t5_hit, u_hit, t5_lim, u_lim = [], [], [], []
    for _, g_ in te.groupby("date", sort=False):
        if len(g_) < 30:
            continue
        ics.append(g_["score"].rank().corr(g_["ret_tb"].rank()))
        univ.append(g_["ret_tb"].mean())
        u_hit.append(float((g_["ret_tb"] >= UP_PCT - 0.001).mean()))
        u_lim.append(float(g_["fut_limit"].mean()))
        if len(g_) >= 5:
            top = g_.nlargest(5, "score")
            t5.append(top["ret_tb"].mean())
            t5_hit.append(float((top["ret_tb"] >= UP_PCT - 0.001).mean()))
            t5_lim.append(float(top["fut_limit"].mean()))
        if len(g_) >= 10:
            t10.append(g_.nlargest(10, "score")["ret_tb"].mean())
    auc = float(roc_auc_score((te["ret_tb"] > 0).astype("int8"), te["score"])) \
        if te["ret_tb"].gt(0).nunique() > 1 else float("nan")
    return dict(rows=int(len(te)), days=len(ics),
                ic=round(float(np.nanmean(ics)) if ics else float("nan"), 4),
                auc_win=round(auc, 4),
                top5=round(float(np.nanmean(t5)) if t5 else float("nan"), 5),
                top10=round(float(np.nanmean(t10)) if t10 else float("nan"), 5),
                univ=round(float(np.nanmean(univ)) if univ else float("nan"), 5),
                top5_hit=round(float(np.nanmean(t5_hit)) if t5_hit else float("nan"), 4),
                univ_hit=round(float(np.nanmean(u_hit)) if u_hit else float("nan"), 4),
                top5_limit=round(float(np.nanmean(t5_lim)) if t5_lim else float("nan"), 4),
                univ_limit=round(float(np.nanmean(u_lim)) if u_lim else float("nan"), 4))


def _rank_avg(x):
    """平均秩(并列值取平均), 手写 Spearman 避免引入 scipy 依赖"""
    x = np.asarray(x, dtype="float64")
    r = x.argsort().argsort().astype("float64") + 1.0
    for v in np.unique(x):
        m = x == v
        if m.sum() > 1:
            r[m] = r[m].mean()
    return r


def _alpha_metrics(te, p):
    """选股层面的 alpha 诊断(与成本、组合执行无关):
      - ic_mean/ic_std/ic_ir: 逐日 Rank IC 的均值/标准差/信息比率
      - ic_pos_ratio: IC > 0 的交易日占比
      - decile_monotonic: 当日 score 分 5 档(Q1 最低~Q5 最高)后, 各档平均 ret_tb
        与档位 1..5 的 Spearman 秩相关(越接近 1 分层越单调)
      - top5_excess: mean(top5 - univ), 选股层面超额
      - ls_spread: 多空价差 mean(top5 - bottom5)
    全部返回 float, 缺失时返回 None(不返回 NaN 字面量, 便于 JSON 与自动循环判定)"""
    te = te.assign(score=p)
    ics, q_means, t5, b5, univ = [], [], [], [], []
    for _, g_ in te.groupby("date", sort=False):
        if len(g_) < 30:
            continue
        ics.append(g_["score"].rank().corr(g_["ret_tb"].rank()))
        univ.append(float(g_["ret_tb"].mean()))
        try:
            q = pd.qcut(g_["score"], 5, labels=False, duplicates="drop")
        except ValueError:
            q = None
        if q is not None and q.nunique() == 5:
            q_means.append([float(g_.loc[q == qi, "ret_tb"].mean()) for qi in range(5)])
        if len(g_) >= 5:
            t5.append(float(g_.nlargest(5, "score")["ret_tb"].mean()))
            b5.append(float(g_.nsmallest(5, "score")["ret_tb"].mean()))
    if not ics:
        return dict(ic_mean=None, ic_std=None, ic_ir=None, ic_pos_ratio=None,
                    decile_monotonic=None, top5_excess=None, ls_spread=None,
                    days=0)
    ics = np.asarray(ics, dtype="float64")
    ic_mean, ic_std = float(np.nanmean(ics)), float(np.nanstd(ics))
    mono = None
    if q_means:
        qm = np.nanmean(np.asarray(q_means, dtype="float64"), axis=0)
        if np.isfinite(qm).all() and float(np.std(qm)) > 0:
            mono = float(np.corrcoef(_rank_avg(qm), np.arange(5.0))[0, 1])
    t5m = float(np.nanmean(t5)) if t5 else None
    b5m = float(np.nanmean(b5)) if b5 else None
    unm = float(np.nanmean(univ))

    def _r(v, n=5):
        return round(float(v), n) if v is not None and np.isfinite(v) else None

    return dict(ic_mean=_r(ic_mean, 4),
                ic_std=_r(ic_std, 4),
                ic_ir=_r(ic_mean / ic_std, 4) if ic_std > 0 else None,
                ic_pos_ratio=_r(float((ics > 0).mean()), 4),
                decile_monotonic=_r(mono, 4),
                top5_excess=_r(t5m - unm, 5) if t5m is not None else None,
                ls_spread=_r(t5m - b5m, 5) if (t5m is not None and b5m is not None) else None,
                days=len(ics))


def _event_study(df):
    """涨停前因子画像: 单特征区分「未来5日有涨停」的 AUC 与标准化均值差"""
    from sklearn.metrics import roc_auc_score
    rng = np.random.default_rng(42)
    n = min(len(df), 400000)
    idx = rng.choice(len(df), size=n, replace=False)
    s = df.iloc[idx]
    y = s["fut_limit"].to_numpy()
    rows = []
    for col in FEATURES:
        x = s[col].to_numpy(dtype="float64")
        m = np.isfinite(x)
        if m.sum() < 1000 or len(np.unique(y[m])) < 2:
            continue
        auc = float(roc_auc_score(y[m], x[m]))
        xm, xs = x[m & (y == 0)], x[m & (y == 1)]
        sd = float(np.sqrt((xm.var() + xs.var()) / 2)) or 1.0
        smd = (xs.mean() - xm.mean()) / sd
        rows.append(dict(name=col, auc=round(auc, 4), smd=round(float(smd), 3)))
    rows.sort(key=lambda r: -abs(r["auc"] - 0.5))
    return rows[:15]


def train():
    df = pd.read_parquet(DATA_PARQ)
    df["year"] = df["date"].str[:4].astype(int)
    # 排序目标 = 当日截面超额收益（训练标签: 连续 max_ret 或三重障碍）。
    # 截面常数（大盘情绪）被剔除, 模型专注选股而非择时。
    df["target"] = df["label_ret"] - df.groupby("date")["label_ret"].transform("mean")
    print(f"数据集 {len(df)} 行, {df['date'].min()} ~ {df['date'].max()}", flush=True)

    event = _event_study(df)
    print("\n=== 涨停前因子画像（OOS 无关, 全样本抽样; 按 |AUC-0.5| 排序）===")
    for r in event:
        print(f"  {r['name']:<18} AUC {r['auc']:.3f}  SMD {r['smd']:+.2f}")

    params = _lgb_params()
    dates = np.sort(df["date"].unique())
    years = {}
    oos_parts = []
    importances = []
    for ty in range(FIRST_TEST_YEAR, int(df["year"].max()) + 1):
        cutoff, gap = _train_cutoff(dates, ty)
        tr = df[df["date"] <= cutoff]
        te = df[df["year"] == ty]
        if len(te) < 5000 or len(tr) < 200000:
            print(f"{ty}: 样本不足 (train {len(tr)}, test {len(te)}), 跳过", flush=True)
            continue
        t1 = time.time()
        model = _lgb_train_valid(params, tr)
        p = model.predict(te[FEATURES], num_threads=8)
        m = _year_metrics(te, p)
        m["best_iter"] = int(model.best_iteration)
        years[ty] = m
        oos_parts.append(pd.DataFrame({"date": te["date"].to_numpy(),
                                       "symbol": te["symbol"].to_numpy(),
                                       "score": p.astype("float32")}))
        imp = model.feature_importance("gain")
        importances.append(imp / imp.sum())
        print(f"{ty}: cutoff {cutoff} (隔离 {gap} 交易日) | IC {m['ic']:+.3f} "
              f"AUC胜率 {m['auc_win']:.3f} | Top5 {m['top5']:+.2%} "
              f"Top10 {m['top10']:+.2%} 全市场 {m['univ']:+.2%} | "
              f"best_iter {model.best_iteration} [{time.time()-t1:.0f}s]", flush=True)

    oos = pd.concat(oos_parts, ignore_index=True)
    oos.to_parquet(OOS_PARQ, index=False)
    imp = np.mean(importances, axis=0) if importances else np.zeros(len(FEATURES))
    order = np.argsort(imp)[::-1][:15]
    importance = [dict(name=FEATURES[i], gain=round(float(imp[i]), 4)) for i in order]
    print("\n特征重要度 Top15:")
    for x in importance:
        print(f"  {x['name']:<18} {x['gain']:.3f}")

    res = dict(cost=COST, top_n=TOP_N, min_amount=MIN_AMOUNT,
               tag=TAG, window=WINDOW, label=LABEL_MODE, up=UP_PCT, dn=DN_PCT,
               dataset=dict(rows=int(len(df)),
                            start=str(df["date"].min()), end=str(df["date"].max()),
                            pos_rate=round(float((df["ret_tb"] > 0).mean()), 4),
                            hit_up=round(float((df["ret_tb"] >= UP_PCT - 0.001).mean()), 4),
                            hit_dn=round(float((df["ret_tb"] <= -DN_PCT + 0.001).mean()), 4),
                            max_ret_mean=round(float(df["max_ret"].mean()), 4),
                            fut_limit=round(float(df["fut_limit"].mean()), 4)),
               event_study=event, importance=importance, years={str(k): v for k, v in years.items()})
    with open(RESULT, "w", encoding="utf-8") as f:
        json.dump(res, f, ensure_ascii=False, indent=1)
    print(f"\nOOS 打分 {len(oos)} 行 → {OOS_PARQ}", flush=True)


def holdout():
    """按用户口径: 前 75% 时间训练, 后 25% 回测; 边界留 _purge_days()(≥WINDOW) 个交易日 purge

    ZT_ML_PHASE=val 时只用训练段内部：前 (75%-VAL_RATIO) 训练、val 段验证，
    完全不碰最后 25% 留出段（供自动循环调参）；默认 holdout 才是终判。
    """
    import lightgbm as lgb
    _status(running=True, stage="holdout", progress=5, message="加载数据集")
    df = pd.read_parquet(DATA_PARQ)
    dates = np.sort(df["date"].unique())
    i_out = int(len(dates) * TRAIN_RATIO)
    purge_n = _purge_days()          # purge 交易日数(≥WINDOW), 防标签重叠泄漏
    if PHASE == "val":
        i_te0 = int(len(dates) * max(TRAIN_RATIO - VAL_RATIO, 0.1))
        cut, purge = dates[i_te0], dates[max(0, i_te0 - purge_n)]
        te = df[(df["date"] >= cut) & (df["date"] < dates[i_out])].copy()
    else:
        cut, purge = dates[i_out], dates[max(0, i_out - purge_n)]
        te = df[df["date"] >= cut].copy()
    tr = df[df["date"] <= purge].copy()
    tr["target"] = tr["label_ret"] - tr.groupby("date")["label_ret"].transform("mean")
    print(f"[{PHASE}] 训练 {len(tr)} 行 (≤{purge}), 回测 {len(te)} 行 (≥{cut}), "
          f"purge {purge_n} 日 (purge_end {purge})", flush=True)
    _status(stage="holdout", progress=15,
            message=f"[{PHASE}] 训练 {len(tr)} 行 / 回测 {len(te)} 行",
            split=dict(train_end=purge, test_start=cut, phase=PHASE,
                       purge_days=int(purge_n), purge_end_date=str(purge),
                       train_rows=int(len(tr)), test_rows=int(len(te))))

    vd = np.sort(tr["date"].unique())
    vcut = vd[int(len(vd) * 0.92)]
    fit, val = tr[tr["date"] < vcut], tr[tr["date"] >= vcut]
    params = _lgb_params()
    t1 = time.time()
    _status(stage="holdout_train", progress=25, message="LightGBM 训练中")
    dtr = lgb.Dataset(fit[FEATURES], label=fit["target"])
    dva = lgb.Dataset(val[FEATURES], label=val["target"], reference=dtr)
    model = lgb.train(params, dtr, num_boost_round=800, valid_sets=[dva],
                      callbacks=[lgb.early_stopping(80, verbose=False),
                                 lgb.log_evaluation(0)])
    p = model.predict(te[FEATURES], num_threads=8)
    print(f"训练完成 {time.time()-t1:.0f}s, best_iter={model.best_iteration}", flush=True)
    _status(stage="holdout_score", progress=85, message="样本外打分与评估")

    years = {}
    for y in sorted(te["date"].str[:4].unique()):
        sub = te[te["date"].str[:4] == y]
        ps = model.predict(sub[FEATURES], num_threads=8)
        years[y] = {**_year_metrics(sub, ps), **_alpha_metrics(sub, ps)}
    overall = {**_year_metrics(te, p), **_alpha_metrics(te, p)}
    event = _event_study(df)
    imp = model.feature_importance("gain")
    imp = imp / imp.sum()
    order = np.argsort(imp)[::-1][:20]
    importance = [dict(name=FEATURES[i], gain=round(float(imp[i]), 4)) for i in order]

    pd.DataFrame({"date": te["date"].to_numpy(), "symbol": te["symbol"].to_numpy(),
                  "score": p.astype("float32")}).to_parquet(OOS_PARQ, index=False)
    model.save_model(MODEL)
    with open(META, "w", encoding="utf-8") as f:
        json.dump(dict(features=FEATURES, params=params,
                       best_iter=model.best_iteration, train_end=purge, test_start=cut,
                       train_rows=int(len(tr)), cost=COST, top_n=TOP_N,
                       tag=TAG, window=WINDOW, label=LABEL_MODE,
                       up=UP_PCT, dn=DN_PCT, target_pos=TARGET_POS,
                       purge=purge_n), f,
                  ensure_ascii=False, indent=1)

    res = dict(mode="holdout_75_25", phase=PHASE, cost=COST, top_n=TOP_N,
               min_amount=MIN_AMOUNT,
               tag=TAG, window=WINDOW, label=LABEL_MODE, up=UP_PCT, dn=DN_PCT,
               target_pos=TARGET_POS, min_hold=MIN_HOLD, rank_buffer=RANK_BUFFER,
               dataset=dict(rows=int(len(df)), start=str(df["date"].min()),
                            end=str(df["date"].max()),
                            pos_rate=round(float((df["ret_tb"] > 0).mean()), 4),
                            hit_up=round(float((df["ret_tb"] >= UP_PCT - 0.001).mean()), 4),
                            hit_dn=round(float((df["ret_tb"] <= -DN_PCT + 0.001).mean()), 4),
                            max_ret_mean=round(float(df["max_ret"].mean()), 4),
                            fut_limit=round(float(df["fut_limit"].mean()), 4)),
               split=dict(train_end=str(purge), test_start=str(cut),
                          purge_days=int(purge_n), purge_end_date=str(purge),
                          train_rows=int(len(tr)), test_rows=int(len(te))),
               overall=overall, years=years, event_study=event, importance=importance)
    with open(RESULT, "w", encoding="utf-8") as f:
        json.dump(res, f, ensure_ascii=False, indent=1)

    print("\n=== 75/25 样本外 ===")
    print(json.dumps(overall, ensure_ascii=False))
    print("分年 IC / Top5 / 全市场 / Top5涨停率 / 全市场涨停率:")
    for y, m in years.items():
        print(f"  {y}: IC {m['ic']:+.3f}  Top5 {m['top5']:+.2%}  全市场 {m['univ']:+.2%}  "
              f"涨停 {m['top5_limit']:.1%} vs {m['univ_limit']:.1%}")
    print("\n特征重要度 Top20:")
    for x in importance:
        print(f"  {x['name']:<18} {x['gain']:.3f}")
    _status(running=False, stage="holdout_done", progress=100,
            message="训练完成, 可运行 sim 查看组合结果",
            overall=overall, years=years, importance=importance)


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
    """src 可为 DataFrame(测试注入)/路径 str/None(默认路径)"""
    if isinstance(src, pd.DataFrame):
        return src
    return pd.read_parquet(src if src else default_path)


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
    （测试注入）或路径 str; 缺省用 DATA_PARQ / OOS_PARQ。"""
    df = _read_any(data, DATA_PARQ)
    oosdf = _read_any(oos, OOS_PARQ)
    df = df.merge(oosdf, on=["date", "symbol"], how="inner")
    if not len(df):
        raise RuntimeError("样本外打分为空: 请先运行 holdout 生成 OOS")
    print(f"模拟样本 {len(df)} 行, {df['date'].min()} ~ {df['date'].max()}", flush=True)
    env = df.groupby("date")["env_up_ratio"].first().to_dict()
    # 当日横截面排名（分数越高排名越靠前）, 用于排名轮换
    df["rank"] = df.groupby("date")["score"].rank(ascending=False, method="min")
    rank_map = df.set_index(["date", "symbol"])["rank"].to_dict()

    dates = np.array(sorted(
        set(df["date"]) | set(df["entry_date"].dropna()) | set(df["exit_date"].dropna())))
    # 真实交易日索引: MIN_HOLD / COOLDOWN 按交易日计数（busday_count 是工作日, 会高估约 4%）
    date_idx = {d: i for i, d in enumerate(dates)}
    close_wide = df.pivot_table(index="date", columns="symbol", values="close",
                                aggfunc="last").sort_index()
    close_wide = close_wide.reindex(dates).ffill()

    # 每日候选: 多取几名, 供补位/换手（排名缓冲需要备选）; rank 用于换入门槛 ENTRY_RANK。
    # pool_n 按全局参数取, 须覆盖网格内 topn+buffer+5 的最大值（sweep 网格 ≤ 5+4+5=14）
    pool_n = max(TOP_N + RANK_BUFFER + 5, 14)
    # max_ret 随候选元组传递（键是打分日, 离场日查 map 会错位一天 → 不用 map）
    cand = {}
    for d, g_ in df.groupby("date", sort=False):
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
                env=env, rank_map=rank_map, pending=pending,
                symbols=symbols, sym_idx=sym_idx, bars=bars,
                oos_path=oos_path, oos_rows=int(len(oosdf)),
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
    top_n = int(pr.get("topn", TOP_N))
    min_hold = int(pr.get("minhold", MIN_HOLD))
    rank_buffer = int(pr.get("buffer", RANK_BUFFER))
    gate_thresh = float(pr.get("gate", GATE))
    rotate = bool(pr.get("rotate", ROTATE))
    cooldown = int(pr.get("cooldown", COOLDOWN))
    entry_rank = int(pr.get("entry_rank", ENTRY_RANK))
    exit_mode = pr.get("exit_mode", EXIT_MODE)
    trail_trig = float(pr.get("trail_trig", TRAIL_TRIG))
    trail_pct = float(pr.get("trail_pct", TRAIL_PCT))
    init_stop = float(pr.get("init_stop", INIT_STOP))
    ladder_arm = float(pr.get("ladder_arm", LADDER_ARM))
    ladder_slope = float(pr.get("ladder_slope", LADDER_SLOPE))
    ladder_base = float(pr.get("ladder_base", LADDER_BASE))
    max_hold = int(pr.get("max_hold", MAX_HOLD)) or WINDOW
    tp_pct = float(pr.get("tp_pct", TP_PCT))
    target_pos = float(pr.get("target_pos", TARGET_POS))
    fill_mode = pr.get("fill_mode", FILL_MODE)        # issue #7: barrier|close|next_open
    limit_filter = bool(pr.get("limit_filter", LIMIT_FILTER))  # issue #7: 封板顺延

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
                      seal_defer_days=0)   # issue #7 诊断计数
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

    last_exit_idx = -10 ** 9   # 最近一次离场的交易日索引（COOLDOWN 用）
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
                            if armed else E * (1.0 - DN_PCT))
                else:
                    armed = False
                    stop = (p["peak"] * (1 - trail_pct) if p["activated"]
                            else E * (1 - init_stop))
                hd = di - date_idx[p["entry_date"]]
                low_d, open_d = float(bl[j]), float(bo[j])
                if np.isfinite(low_d) and low_d <= stop:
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
                # 4) 到期: held_days >= max_hold → 收盘离场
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
                    xpx = p["entry_px"] * (1 - DN_PCT)
                r = xpx / p["entry_px"] - 1
                why = ("止盈" if r >= UP_PCT - 0.001
                       else ("止损" if r <= -DN_PCT + 0.001 else "到期"))
                # 止盈放开: 预计算止盈离场不兑现, 改挂单跟踪 entry*(1+TP_PCT),
                # 宽限期 = 进场日 + WINDOW 个交易日（与标签 horizon 同窗口）
                if tp_pct > 0 and why == "止盈" and tp_pct > UP_PCT:
                    # 注意: 数据集的 high/low 是「打分日 T」日内价, 而持仓从 T+1 开盘起,
                    # 直接按 (date,symbol) 查会错位一天（进场日价格全丢、止损误判）→ 不用日内路径。
                    # 挂单成交用标签 max_ret（T+1..T+WINDOW 最大涨幅, 与障碍口径同源）判定:
                    #   max_ret >= tp → 按 entry*(1+tp) 成交「止盈放开」;
                    #   否则 → 挂单跟踪, 宽限期满按 exit_price 离场。
                    # 本分支的持仓按构造 max_ret >= UP, 不会触发止损, 无需再判 -DN。
                    # 局限: 无法建模「先摸 +20% 后跌 -6%」的日内顺序, 结果偏乐观。
                    ei = int(np.searchsorted(dates, p["entry_date"]))
                    p["tp_target"] = p["entry_px"] * (1 + tp_pct)
                    p["tp_deadline"] = dates[min(ei + WINDOW, len(dates) - 1)]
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
                        xpx = p["entry_px"] * (1 - DN_PCT)
                    _close(sym, p, d, xpx, p["hold"], "止盈放开到期")
                    pos.pop(sym)
        # 3) 排名轮换: 持有≥min_hold 且排名跌出 top_n+buffer → 收盘卖出
        if rotate and allow_new:
            row = close_wide.loc[d] if d in close_wide.index else None
            for sym in list(pos):
                p = pos[sym]
                hd = max(1, di - date_idx[p["entry_date"]])
                rk = rank_map.get((d, sym))
                if rk is None:            # 当日无打分（如停牌/涨停被筛掉）→ 不动
                    continue
                if hd >= min_hold and rk > top_n + rank_buffer:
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
                    xpx = p["entry_px"] * (1 - DN_PCT)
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


def sim(gate: bool = True):
    _status(running=True, stage="sim", progress=5, message="加载样本外打分")
    net, eq, equity_dates, tr = _sim_once(gate, COST)
    gross, _, _, _ = _sim_once(gate, 0.0)          # 零成本(gross)只跑这一次, 敏感性档复用
    out = dict(net)
    out["benchmark_annual_etf"] = _benchmark_etf(min(equity_dates), max(equity_dates))
    # 成本敏感性: 每档各跑一遍 _sim_once; 主成本档与零成本档复用已有结果, 不重复跑
    sens = []
    for c in COST_SENS:
        if c == COST:
            m = net
        elif c == 0.0:
            m = gross
        else:
            m = _sim_once(gate, c)[0]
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
    out["window"] = WINDOW
    out["label"] = LABEL_MODE
    out["up"] = UP_PCT
    out["dn"] = DN_PCT
    out["target_pos"] = TARGET_POS
    out["min_hold"] = MIN_HOLD
    out["rank_buffer"] = RANK_BUFFER
    out["rotate"] = ROTATE
    out["cooldown"] = COOLDOWN
    out["entry_rank"] = ENTRY_RANK or TOP_N
    out["tag"] = TAG

    print("\n=== 组合模拟（Top%d, %s, 窗口%d日, 止盈%.0f%%/止损%.0f%%, 仓位%.0f%%%s）==="
          % (TOP_N, LABEL_MODE, WINDOW, UP_PCT * 100, DN_PCT * 100, TARGET_POS * 100,
             ", 宽度门控" if gate else ""))
    for k, v in out.items():
        if k not in ("per_year", "cost_sensitivity"):
            print(f"  {k:<22} {v}")
    print("  分年:", json.dumps(out["per_year"], ensure_ascii=False))
    print(f"  成本口径: COST={COST} 为单边（买入 ×(1+cost), 卖出 ×(1-cost), 双边合计 {2 * COST:.2%}）")
    if COST_DIAG:
        b = _sim_once(gate, 0.001)[0]
        out["cost_diag"] = dict(
            effective_cost=COST,
            convention="单边: 买入×(1+cost), 卖出×(1-cost), 双边合计2×cost",
            stage_a=dict(cost=COST, annual_return=net["annual_return"],
                         excess_annual=net["excess_annual"]),
            stage_b=dict(cost=0.001, annual_return=b["annual_return"],
                         excess_annual=b["excess_annual"]))
        print(f"  [cost_diag] 档A(0.002) 年化 {net['annual_return']:+.2%} vs "
              f"档B(0.001) 年化 {b['annual_return']:+.2%}")
    print(f"  扣费超额(单边成本 {COST:.2%}): {net['excess_annual']:+.2%}/年")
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


SWEEP_MAX = 200          # 网格展开上限（超过报错退出, 防闷头跑几小时; --force 可越过）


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
    perf_keys = ["annual_return", "benchmark_annual", "excess_annual", "max_drawdown",
                 "sharpe", "turnover_annual", "trades", "win_rate", "avg_hold",
                 "median_ret", "per_trade_avg"]
    rows = []
    for i, prm in enumerate(combos):
        gthr = float(prm.get("gate", GATE))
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
    df = pd.read_parquet(DATA_PARQ)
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
        p = model.predict(te[FEATURES], num_threads=8)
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
        json.dump(dict(mode=f"rolling_{step_months}m", cost=COST, top_n=TOP_N,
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
    - 每折只用「验证块起点前 _purge_days()(≥WINDOW) 个交易日」之前的数据训练, 去掉标签重叠
    - 逐折记录 IC / Top5 / 全市场 / 涨停率, 最后给均值与标准差
    结果写 ml_cv_result.json, 不覆盖 75/25 主结果与 OOS 打分。
    """
    _status(running=True, stage="cv", progress=2, message="加载数据集")
    df = pd.read_parquet(DATA_PARQ)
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
        p = model.predict(va[FEATURES], num_threads=8)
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


FEAT_CHECK = ["vr5", "turn", "turn_accel", "vp_state", "low_pos",
              "volume_ratio", "turn_ratio", "pos120", "pos60",
              "first_surge", "amount_ratio5"]


def feat():
    """单因子诊断: 每日横截面 Rank IC(对 ret_tb / max_ret) + 十分位分层收益。

    ZT_ML_FEAT_CHECK=<逗号分隔> 覆盖因子清单; ZT_ML_FEAT_OUT=<路径> 覆盖输出文件
    （issue #6: 放巨量候选 → data/zt_research/vol_spike_ic.json）。"""
    t0 = time.time()
    check = ([x.strip() for x in
              os.environ.get("ZT_ML_FEAT_CHECK", "").split(",") if x.strip()]
             or FEAT_CHECK)
    df = pd.read_parquet(DATA_PARQ)
    print(f"载入 {len(df)} 行 / {df['date'].min()} ~ {df['date'].max()}", flush=True)
    if "vp_state" in df.columns:
        vc = df["vp_state"].value_counts().sort_index()
        print("vp_state 分布:", {str(k): int(v) for k, v in vc.items()}, flush=True)
    out = {}
    # 共线检查（issue #6 筛选标准）: 与现有量能因子的横截面平均 spearman 相关
    refs = [f for f in ("vr5", "volume_ratio") if f in df.columns]
    for f in check:
        if f not in df.columns:
            continue
        d = df[["date", f, "ret_tb", "max_ret"]].dropna()
        if len(d) < 1000:
            continue
        grp = d.groupby("date", sort=False)
        fr = grp[f].rank()
        tr = grp["ret_tb"].rank()
        tm = grp["max_ret"].rank()
        ic_r = fr.groupby(d["date"]).corr(tr)
        ic_m = fr.groupby(d["date"]).corr(tm)
        pct = grp[f].rank(pct=True).to_numpy()
        dec = np.clip((pct * 10).astype(int), 0, 9)
        dec_ret = {int(k): float(v) for k, v in d.groupby(dec)["ret_tb"].mean().items()}
        di = np.array(sorted(dec_ret))
        dv = np.array([dec_ret[i] for i in di])
        mono = (float(pd.Series(di).corr(pd.Series(dv), method="spearman"))
                if len(di) > 2 else float("nan"))
        # 与现有量能因子的日截面 spearman 相关均值（issue #6 共线剔除标准 >0.9）
        corr_ref = {}
        for r in refs:
            if r not in d.columns:
                continue
            dd = d[[r]].rename(columns={r: "_r"}).join(
                d[[f]].rename(columns={f: "_f"}))
            dd = dd.dropna()
            if len(dd) < 1000:
                continue
            cr = (dd.groupby("date")
                  .apply(lambda x: x["_f"].corr(x["_r"], method="spearman"),
                         include_groups=False))
            corr_ref[r] = round(float(cr.mean()), 3)
        out[f] = dict(
            ic_ret=round(float(ic_r.mean()), 4),
            icret_ir=(round(float(ic_r.mean() / ic_r.std()), 3)
                      if ic_r.std() > 0 else None),
            ic_ret_pos=round(float((ic_r > 0).mean()), 3),
            ic_max=round(float(ic_m.mean()), 4),
            decile_ret={str(k): round(v, 4) for k, v in dec_ret.items()},
            decile_mono=round(mono, 3) if np.isfinite(mono) else None,
            corr_ref=corr_ref,
        )
        print(f"  {f:<14} IC(ret) {out[f]['ic_ret']:+.4f}  ICIR {out[f]['icret_ir']}  "
              f"正占比 {out[f]['ic_ret_pos']:.0%}  IC(max) {out[f]['ic_max']:+.4f}  "
              f"分层单调 {out[f]['decile_mono']}  共线 {corr_ref}", flush=True)
    path = os.environ.get("ZT_ML_FEAT_OUT") or f"{OUT_DIR}/ml_feature_ic{_SFX}.json"
    with open(path, "w", encoding="utf-8") as fh:
        json.dump(dict(rows=int(len(df)), tag=TAG, factors=out), fh,
                  ensure_ascii=False, indent=1)
    print(f"结果写入 {path}, 用时 {time.time()-t0:.0f}s", flush=True)


if __name__ == "__main__":
    cmd = sys.argv[1] if len(sys.argv) > 1 else "all"
    if cmd == "build":
        build()
    elif cmd == "holdout":
        holdout()
    elif cmd == "train":
        train()
    elif cmd == "roll":
        roll()
    elif cmd == "cv":
        cv()
    elif cmd == "feat":
        feat()
    elif cmd == "sim":
        sim(True)
        sim(False)
    elif cmd == "sweep":
        argv = sys.argv[2:]

        def _opt(name):
            return argv[argv.index(name) + 1] if name in argv else None

        gp, op, outp = _opt("--grid"), _opt("--oos"), _opt("--out")
        if not (gp and op and outp):
            print("用法: python zt_ml_tb.py sweep --grid <grid.json> "
                  "--oos <oos.parquet> --out <sweep.csv> [--force]")
            sys.exit(2)
        sys.exit(sweep(gp, op, outp, force="--force" in argv))
    elif cmd == "all":
        build()
        holdout()
        sim(True)
        sim(False)
    else:
        print(__doc__)
