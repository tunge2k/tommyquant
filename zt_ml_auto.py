# -*- coding: utf-8 -*-
"""ML 自动研究循环（常驻）: 自动扩展标签/特征，直到日均净收益达标

目标（用户口径, 默认 benchmark_excess 模式）: 扣费后年化超额 >= ZT_ML_TARGET_EXCESS
（默认 3%）且 留出段 Rank IC 均值为正且 IC>0 年份占比 >= 60% 且 回撤不劣于 -28%,
多指标同时达标才算 passed; ZT_ML_TARGET_MODE=daily 可复现旧的日均 1% 口径。

与旧版的差别:
  - 不再是「跑完固定 16 组就退出」, 而是按批次自动生成标签/特征配置, 跑完自动下一批;
  - 标签维度: 窗口 / 连续·三重障碍 / 多组涨跌阈值; 特征维度: v1 基础量价, v2 +龙虎榜/涨停/估值/业绩;
  - 全程不等待人工确认, 未达标只记录继续跑, 只有真实异常才写 error;
  - 断点续跑（记录已试配置）、单实例锁、磁盘自动清理、崩溃后由容器守护重启。

用法（容器内）:
  python zt_ml_auto.py            # 常驻, 直到达标
  python zt_ml_auto.py --once     # 只跑一轮配置池（调试用）
  python zt_ml_auto.py --plan     # 只打印配置池
  python zt_ml_auto.py --rebuild  # 强制重建数据集
  python zt_ml_auto.py --optuna   # issue #37 P1: 超参搜索臂（需 optuna; 预算取
                                  # ZT_ML_OPTUNA_TRIALS 或满额 50）, 跑完即退出
"""
from __future__ import annotations

import itertools
import json
import math
import os
import random
import re
import shutil
import subprocess
import sys
import time

import numpy as np

# issue #22 T1/T2: 环境自适应并行度（ZT_ML_AUTO_ENV=0 回退旧串行行为）
from research.env_probe import plan as _env_plan, probe as _env_probe

HERE = os.path.dirname(os.path.abspath(__file__))
DB = os.environ.get("ZT_DB_PATH") or "/app/data/zt_research/zt_research.db"
OUT_DIR = os.path.dirname(DB)
AUTO_LOG = os.path.join(OUT_DIR, "ml_tb_auto.json")
CHAMPION = os.path.join(OUT_DIR, "ml_tb_champion.json")   # 当前保留的冠军模型
TARGET_FLAG = os.path.join(OUT_DIR, "ml_tb_target_reached.json")
AUTO_STDOUT = os.path.join(OUT_DIR, "ml_auto.log")
# issue #23 P2.3: ml_auto.log 曾涨到 ~686MB, 编排层按大小轮转(批次边界执行,
# 此刻无子进程持句柄), 保留最近 LOG_KEEP 份; 阈值集中在此, 不散落魔法数字。
LOG_MAX_BYTES = int(os.environ.get("ZT_ML_LOG_MAX_MB", "64")) * 1024 * 1024
LOG_KEEP = int(os.environ.get("ZT_ML_LOG_KEEP", "3"))
LOCK = os.path.join(OUT_DIR, "ml_tb_auto.pid")
# 暂停标志（2026-12-12 用户口径: 界面加临时开关用于调试, 循环仍以"是否达标"为依据）。
# 文件落在 NAS 持久卷, 容器重建不丢; 存在即暂停, 删除即恢复。
# 生效时机: 当前标签配置(构建+训练+模拟)跑完后, 在下一个配置开始前退出。
PAUSE_FLAG = os.path.join(OUT_DIR, "ml_tb_paused")
# issue #13 改动一: 研究循环启动前按策略声明做数据缺口判断的口径
STRATEGY_NAME = "涨停事件研究"
RESEARCH_START = "2005-01-01"   # 与 research/zt_ml_tb/config.py START_DATE 保持一致
TARGET_DAILY = float(os.environ.get("ZT_ML_TARGET_DAILY", "0.01"))
DISK_LOW_GB = float(os.environ.get("ZT_ML_DISK_LOW_GB", "6.0"))     # 低于此剩余空间触发清理
DISK_TARGET_GB = float(os.environ.get("ZT_ML_DISK_TARGET_GB", "8.0"))  # 清理到此目标
# issue #39 P0.3: 终判前置健康门槛 —— 留出段是一次性资源, 磁盘/落盘/输入先体检,
# 避免「已消费留出段却拿不到结果」(2026-12-13 w10_u21_d11_triple_v3 事故)
FINAL_MIN_DISK_GB = float(os.environ.get("ZT_ML_FINAL_MIN_DISK_GB", "2.0"))
# issue #22 T2: 并行度上限（#21 评估「P=4~6 起, 不追求 28 核满开」）; 批内配置数再多
# 也不超过此值, 防止 want_n=len(batch) 把 P 顶到内存公式上限导致单 worker 线程过少。
PARALLEL_MAX = int(os.environ.get("ZT_ML_PARALLEL_MAX", "6"))
TARGET_MODE = os.environ.get("ZT_ML_TARGET_MODE", "benchmark_excess")
TARGET_EXCESS = float(os.environ.get("ZT_ML_TARGET_EXCESS", "0.03"))   # 扣费后年化超额目标
TARGET_IC = float(os.environ.get("ZT_ML_TARGET_IC", "0.02"))          # 留出段 Rank IC 均值目标
MAX_DD_FLOOR = float(os.environ.get("ZT_ML_MAX_DD", "-0.28"))        # 回撤下限(不劣于 -28%)
POS = float(os.environ.get("ZT_ML_POS", "0.75"))
VAL_RATIO = float(os.environ.get("ZT_ML_VAL_RATIO", "0.10"))
# ---- issue #41 Step 2: 成本换手门禁 ----
# 开关与判据常量定义在 research/zt_ml_tb/config.py (COST 口径附近, 单一事实源);
# 候选集/选用规则/证据链见该处注释与 zt_ml_auto._gate_reject_reason。
from research.zt_ml_tb.config import (TURN_GATE_ENABLE, TURN_GATE_T,
                                      TURN_GATE_COST, TURN_GROSS_KEEP_RATIO)


def _gate_reject_reason(row: dict) -> str | None:
    """成本换手门禁: 返回拒绝原因 (None=通过)。纯函数, 只读 row 字段。"""
    if not TURN_GATE_ENABLE:
        return None
    c = row.get("cost")
    if c is None or abs(float(c) - TURN_GATE_COST) > 1e-9:
        return f"异口径费率 cost={c} ≠ {TURN_GATE_COST} (L0 统一口径, 不得晋级)"
    ex = row.get("excess_annual")
    tv = row.get("turnover_annual")
    if ex is None or ex <= 0:
        return f"扣费超额 {ex} ≤ 0 (G1 成本回收)"
    drag = (tv or 0.0) * 2 * TURN_GATE_COST
    if drag > TURN_GROSS_KEEP_RATIO * (ex + drag):
        return (f"成本拖累 {drag:.1%} > {(1 - TURN_GROSS_KEEP_RATIO):.0%}毛超额 "
                f"(G1, 换手 {tv})")
    if tv is None or tv > TURN_GATE_T:
        return f"换手 {tv} > T={TURN_GATE_T:g} (G2 换手上限)"
    return None
# ---- issue #5 出场三改（2026-12-08, val 段网格验证后固化）----
EXIT_MODE = os.environ.get("ZT_ML_EXIT", "fixed")   # 研究循环固定 fixed; trail 已两段实测负收益, 禁用
ROTATE = os.environ.get("ZT_ML_ROTATE", "0") == "1"  # 排名换出默认关（单项收益最大: val 67.64%→100.55%）
# 止盈放开(val 复扫 2bbb26f): TP=0.20 止盈笔均 +19.5%>9.56% 硬顶✓, 但年化 41.9%<<基线 110.1%✗
# ——宽限期 20 日占住仓位, 换手 19.45→12.83, 策略优势在快速换仓; 且到期按旧 +10% 障碍价
# 成交属乐观偏差仍亏 → 验收标准2不达标, 默认回退 0; 机制开关保留供后续实验。
TP = float(os.environ.get("ZT_ML_TP", "0"))          # 0=维持 +10% 障碍, >UP 挂单放飞到 entry*(1+TP)
TP_GRID = [float(x) for x in os.environ.get("ZT_ML_TP_GRID", "0").split(",") if x.strip()]
# ---- 成交口径（2026-12-12 用户拍板: 正式口径回到 barrier「触发价即成交」）----
# barrier = 触发价即成交: 等价于把限价单提前挂在障碍价上, 电脑自动下单触发即成交,
# 与现实相符; close/next_open 已废弃(已触发却要等收盘/次日才卖, 与现实不符)。
# 显式钉住并写进实验行, 避免将来改默认值导致历史实验不可比。
# 注意: 2026-12-12 之前的历史实验行是在 close 口径下跑的, 与新口径不可直接横向比较。
FILL_MODE = os.environ.get("ZT_ML_FILL_MODE", "barrier")
LIMIT_FILTER = os.environ.get("ZT_ML_LIMIT_FILTER", "0") == "1"
# issue #43 Step1.4: sim-grid 开关(同标签 EXEC_GRID 单进程 ctx 复用), =0 回退旧路径
SIMGRID = os.environ.get("ZT_ML_SIMGRID", "1") != "0"
# issue #43 Step2.1: 单 worker 内存预算(GB), env 可调。
# 容器实测(2026-12-27, i43ab 标签): sim worker(列裁剪+面板缓存) 3.68GB,
# train worker(全列底座+LightGBM 12 年 walk-forward) RSS 峰值 15.23GB,
# build 侧画像同量级(~14GB)。旧默认 4.5 严重低估 train——6 路并发同时进
# train 段 = 6×15.2≈91GB > 宿主可用(~75GB), 即 rc=-9(OOM kill) 的根因。
# 预算必须覆盖批次内最重 worker(train), 校准为 15.5:
#   p_mem = ⌊(可用-保留)/15.5⌋ ≈ 4(可用 75GB 时), 并行度由 6 降到 4,
#   4×15.2=61GB 留有裕量; sim 段轻(3.68GB)不受影响。
# 只想调并行度用 ZT_ML_NJOBS / ZT_ML_PARALLEL_MAX, 不要用此值凑数。
MEM_PER_WORKER_GB = float(os.environ.get("ZT_ML_MEM_PER_WORKER_GB", "15.5"))

# ---- 自动扩展的配置池 ----
WINDOWS = [20, 10, 5, 30, 3]
LABEL_MODES = os.environ.get("ZT_ML_LABEL_MODES", "triple").split()   # issue #28: cont 已证伪(#24 实测无增量且有害), 默认只跑 triple; cont 仅作显式复现开关
FEATSETS = ["v3", "v2", "v1"]            # v3 最新特征先试, 再退 v2/v1
# v4（issue #6 放巨量因子）只走专项对照, 不加入自动循环网格（避免稀释批次效率）
UPDN = [(0.10, 0.06), (0.08, 0.05), (0.15, 0.08),
        (0.06, 0.04), (0.20, 0.10), (0.12, 0.07)]

# 执行参数网格（复用同一份模型, 只重跑组合模拟, 成本低）。
# exit_mode/rotate 由环境常量固化（trail 禁用、换出关闭）; tp 纳入网格维度;
# issue #10: TARGET_POS 90/70 两档条件部署进枚举, 让数据说话（固定 75% 的
# 闲置资金既是钝刀也是机会成本——信号强时没钱可买, 信号弱时空闲照付）。
# 冠军比较仍在主评估段进行（留出段只终判一次, 语义不变）
EXEC_GRID = [dict(gate=g, topn=n, minhold=h, buffer=2, tp=tp, pos=p)
             for g in (0.90, 0.0) for n in (3, 5) for h in (3, 5)
             for tp in TP_GRID for p in (0.90, 0.70)]


def _exec_key(cfg: dict) -> str:
    """执行参数唯一键（tried 去重用）: 与 EXEC_GRID 字段一一对应, 消除两处拼接漂移"""
    return (f"{cfg['gate']:.2f}|{cfg['topn']}|{cfg['minhold']}"
            f"|{cfg['buffer']}|{cfg['tp']:.2f}|{cfg['pos']:.2f}")


def _wf_ic_gate(wf_report: dict) -> tuple:
    """issue #10 四道门槛之「IC 方向一致」新口径:
    12 个年度 OOS 段 Rank IC 方向一致 —— 允许个别年份为负,
    但不得连续两年以上为负（≥3 年连续负 IC 说明策略方向不稳定）。
    返回 (passed, 最长连续负 IC 年数, 年度段数)"""
    ics = [v.get("ic") for v in (wf_report or {}).values()
           if isinstance(v, dict) and v.get("ic") is not None]
    run = worst = 0
    for ic in ics:
        run = run + 1 if ic < 0 else 0
        worst = max(worst, run)
    return worst <= 2, worst, len(ics)


def _tag(lb: dict) -> str:
    """参数标签(结果文件名用, 多处依赖, 不可变更): 含 up/dn"""
    return (f"w{int(lb['window'])}_u{int(round(lb['up'] * 100))}"
            f"_d{int(round(lb['dn'] * 100))}_{lb['label']}_{lb['featset']}")


def _data_tag(lb: dict) -> str:
    """数据标签(数据集文件名/meta 比对用): 只由影响数据集内容的参数决定。
    - cont: max_ret 与 up/dn 无关(涨跌阈值只作用于三重障碍), 6 组 up/dn 共用
      同一份数据集 → 标识不含 up/dn, 消除 6 倍冗余构建;
    - triple: up/dn 就是止盈/止损障碍, 直接改变标签内容 → 必须保持独立数据集,
      标识含 up/dn, 不得合并。"""
    if lb["label"] == "cont":
        return f"w{int(lb['window'])}_{lb['label']}_{lb['featset']}"
    return _tag(lb)


def _lb_from_tag(tag: str) -> dict:
    """从结果文件名反推标签配置（w20_u10_d6_cont_v2）"""
    parts = tag.split("_")
    return dict(window=int(parts[0][1:]),
                up=int(parts[1][1:]) / 100, dn=int(parts[2][1:]) / 100,
                label=parts[3], featset=parts[4])


def configs(cycle: int = 1):
    """按批次产出标签配置; cycle 递增时微调阈值, 保证循环不会结束"""
    adj = [0.0, 0.01, -0.01][(max(cycle, 1) - 1) % 3]
    for w, mode, fs, (u, d) in itertools.product(WINDOWS, LABEL_MODES, FEATSETS, UPDN):
        yield dict(window=w, label=mode, featset=fs,
                   up=round(max(0.03, u + adj), 4),
                   dn=round(max(0.02, d + adj), 4))


def _dataset_path(lb: dict) -> str:
    """数据集落盘路径: 按 _data_tag 唯一。cont 不含 up/dn(6 组共用一份,
    避免 6 倍冗余构建); triple 含 up/dn(障碍参数改变标签, 保持独立数据集)"""
    return os.path.join(OUT_DIR, f"ml_tb_dataset_{_data_tag(lb)}.parquet")


# ---- issue #30: 特征底座与标签窄表拆层 ----
# 底座 ml_tb_feat_<featset>.parquet 只随 featset/源库变化, 各标签配置共享;
# 窄标签 ml_tb_lbl_<tag>.parquet 只存 ~15 列标签。旧宽表不再新建, 已有的
# 旧宽表经 load_out() 回退兼容读取。

def _feat_path(fs: str) -> str:
    return os.path.join(OUT_DIR, f"ml_tb_feat_{fs}.parquet")


def _lbl_path(lb: dict) -> str:
    """窄标签落盘路径: 与 build 侧 config.LBL_PARQ 命名一致(triple/compound 用
    _tag; cont 用 _data_tag 无 up/dn, 与宽表去重口径相同)"""
    if lb["label"] == "cont":
        return os.path.join(OUT_DIR, f"ml_tb_lbl_{_data_tag(lb)}.parquet")
    return os.path.join(OUT_DIR, f"ml_tb_lbl_{_tag(lb)}.parquet")


# 特征依赖源表 → 指纹锚点(与 build._FP_TABLES 同口径, 改动必须两处同步)。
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
_FP_CACHE = {"ts": 0.0, "val": None}   # 单批内多配置复用, 避免重复扫全表


def _db_fingerprint() -> dict:
    """源库指纹(issue #30): 特征依赖各源表的 (行数, 最大业务日期)。
    不含整库 db_bytes——容器启动回填 zt_stk_limit/zt_namechange 会让 db_bytes
    抖动、底座被误判失效(详见 build._FP_TABLES 注释)。探测失败返回空 dict。
    60s 缓存: 编排层单批多配置反复调用, 全表 COUNT 代价高, 按时间窗复用。"""
    now = time.time()
    if _FP_CACHE["val"] is not None and now - _FP_CACHE["ts"] < 60:
        return _FP_CACHE["val"]
    fp = None
    try:
        import sqlite3
        c = sqlite3.connect(f"file:{DB}?mode=ro", uri=True, timeout=60)
        try:
            fp = {}
            for t, dc in _FP_TABLES:
                if c.execute("SELECT 1 FROM sqlite_master WHERE type='table' "
                             "AND name=?", (t,)).fetchone() is None:
                    continue
                n, mx = c.execute(
                    f"SELECT COUNT(*), MAX({dc}) FROM {t}").fetchone()
                fp[t] = [int(n or 0), str(mx)]
        finally:
            c.close()
    except Exception:
        fp = None
    if fp is None:            # 探测失败不缓存, 下次重试(宁重建不误用)
        return {}
    _FP_CACHE["ts"] = now
    _FP_CACHE["val"] = fp
    return fp


def _expected_features(fs: str) -> list:
    """当前代码下某 featset 的特征列清单: 临时切 ZT_ML_FEATSET + reload
    research 配置取 FEATURES, 用完立即还原(编排进程自身不长期依赖该模块状态)"""
    import importlib
    from research.zt_ml_tb import config as _tc
    old = os.environ.get("ZT_ML_FEATSET")
    os.environ["ZT_ML_FEATSET"] = fs
    try:
        importlib.reload(_tc)
        return list(_tc.FEATURES)
    finally:
        if old is None:
            os.environ.pop("ZT_ML_FEATSET", None)
        else:
            os.environ["ZT_ML_FEATSET"] = old
        importlib.reload(_tc)


def _base_ok(base: str, fs: str) -> bool:
    """底座 meta 校验(issue #30): featset 一致 + 特征列清单与当前代码一致 +
    源库指纹一致, 任一不满足即失效"""
    try:
        with open(base.replace(".parquet", ".meta.json"), encoding="utf-8") as f:
            bm = json.load(f)
    except Exception:
        return False
    if str(bm.get("featset")) != fs:
        return False
    if list(bm.get("feature_cols") or []) != _expected_features(fs):
        return False
    fp = _db_fingerprint()
    if not fp or bm.get("fingerprint") != fp:
        return False
    return int(bm.get("rows", 0)) > 0


def _lbl_ok(lbl: str, base: str, lb: dict) -> bool:
    """窄标签 meta 双校验(issue #30): 沿用 _meta_ok 的 _data_tag/purge/logic_ver
    规则 + 引用的底座文件与特征列清单一致"""
    try:
        with open(lbl.replace(".parquet", ".meta.json"), encoding="utf-8") as f:
            m = json.load(f)
    except Exception:
        return False
    meta_lb = dict(window=int(m.get("window", -1)),
                   label=m.get("label", ""),
                   featset=m.get("featset", "v1"),
                   up=float(m.get("up", -1)), dn=float(m.get("dn", -1)))
    if _data_tag(meta_lb) != _data_tag(lb):
        return False
    if m.get("purge") is None or int(m["purge"]) != max(12, lb["window"] + 1):
        return False
    if int(m.get("logic_ver", 1)) < 4:
        return False
    if str(m.get("base", "")) != os.path.basename(base):
        return False
    try:
        with open(base.replace(".parquet", ".meta.json"), encoding="utf-8") as f:
            bm = json.load(f)
        if list(m.get("feature_cols") or []) != list(bm.get("feature_cols") or []):
            return False
    except Exception:
        return False
    return True


def _dataset_ok(lb: dict) -> bool:
    """数据集可用性判定(issue #30 双路径):
    - 拆层路径: 底座(_base_ok: featset/特征列/源库指纹) + 窄标签(_lbl_ok:
      _data_tag/purge/logic_ver/引用一致) 双校验通过才复用;
    - 过渡兼容: 拆层文件不存在但旧宽表 + meta 合规 → 沿用旧宽表;
    - 拆层文件残缺(只有一半) → 视为失效重建"""
    lbl, base = _lbl_path(lb), _feat_path(lb["featset"])
    if os.path.exists(lbl) and os.path.exists(base):
        # 双校验: 底座(featset/特征列/源库指纹) + 窄标签(_data_tag/purge/logic_ver)
        return _lbl_ok(lbl, base, lb) and _base_ok(base, lb["featset"])
    if os.path.exists(lbl) or os.path.exists(base):
        return False
    wide = _dataset_path(lb)
    return os.path.exists(wide) and _meta_ok(
        wide.replace(".parquet", ".meta.json"), lb)


def _meta_ok(meta: str, lb: dict) -> bool:
    """meta 与当前【数据标签】一致(且 purge 口径正确)才复用, 否则重建。
    一致性以 _data_tag 为准: cont 忽略 up/dn(6 组共用一份数据集),
    triple 的 up/dn 是障碍参数、影响标签内容, 必须完全一致。
    meta 缺 purge 字段 = 旧版泄漏数据集 → 一律重建"""
    if not os.path.exists(meta):
        return False
    try:
        with open(meta, encoding="utf-8") as f:
            m = json.load(f)
        meta_lb = dict(window=int(m.get("window", -1)),
                       label=m.get("label", ""),
                       featset=m.get("featset", "v1"),
                       up=float(m.get("up", -1)), dn=float(m.get("dn", -1)))
        if _data_tag(meta_lb) != _data_tag(lb):
            return False
        if m.get("purge") is None or int(m["purge"]) != max(12, lb["window"] + 1):
            return False
        # 2026-12-09 首触修复: UP/DN/OP 旧版按窗口内最后触碰记录, triple 的
        # ret_tb/exit_price 系统性乐观(实测每笔 +3.1pp)。logic_ver<2 的数据集一律重建。
        # 2026-12-12 止盈跳空高开修正: 旧版一律记障碍价, 跳空高开日成交价会低于当日
        # 最低价, 违反「成交价∈[最低价,最高价]」约束。logic_ver<3 的数据集一律重建。
        # 2026-12-16 issue #19 T+1 可实现口径: 旧版买入日(T+1)参与障碍触碰/到期结算,
        # 当日触发当日卖, 高估可实现收益。logic_ver<4 的数据集一律重建。
        if int(m.get("logic_ver", 1)) < 4:
            return False
        return True
    except Exception:
        return False


def _status_file() -> str:
    """issue #22 T0: STATUS 已按 tag 后缀隔离, 读取端兼容——优先当前 ZT_ML_TAG
    对应文件, 缺失时按 mtime 取最新的 ml_tb_status*.json 兜底（旧无后缀文件、
    界面与编排器都能工作）。"""
    tag = os.environ.get("ZT_ML_TAG", "")
    exact = os.path.join(OUT_DIR, f"ml_tb_status_{tag}.json" if tag
                         else "ml_tb_status.json")
    if os.path.exists(exact):
        return exact
    try:
        cands = [os.path.join(OUT_DIR, n) for n in os.listdir(OUT_DIR)
                 if n.startswith("ml_tb_status") and n.endswith(".json")]
    except OSError:
        return exact
    if not cands:
        return exact
    try:
        return max(cands, key=os.path.getmtime)
    except OSError:
        return exact


def _untagged_dataset(lb: dict) -> str:
    """无 tag 数据集若参数一致则复用; 老数据集没有 meta 时退回 status.mode。
    v2 新特征只能靠 sidecar meta 判定, 老数据集一律视为 v1。"""
    data = os.path.join(OUT_DIR, "ml_tb_dataset.parquet")
    if not os.path.exists(data):
        return ""
    if _meta_ok(data.replace(".parquet", ".meta.json"), lb):
        return data
    if lb["featset"] != "v1":
        return ""
    try:
        with open(_status_file(), encoding="utf-8") as f:
            mode = json.load(f).get("mode") or {}
        # 与 _data_tag 同口径: cont 忽略 up/dn, triple 必须一致
        ok = (int(mode.get("window", -1)) == lb["window"]
              and mode.get("label") == lb["label"]
              and (lb["label"] == "cont"
                   or (abs(float(mode.get("up", -1)) - lb["up"]) < 1e-9
                       and abs(float(mode.get("dn", -1)) - lb["dn"]) < 1e-9)))
        return data if ok else ""
    except Exception:
        return ""


def _val_done(tag: str, data_path: str) -> bool:
    """主评估已训练完（结果晚于数据集）则跳过重训, 便于中断后续跑。
    issue #10: 接受 wf（walk-forward 主评估, train 产出）与旧 val 两种 phase,
    旧结果保留断点续跑能力; 留出段终判(phase=holdout)不算主评估完成。"""
    p = os.path.join(OUT_DIR, f"ml_tb_result_{tag}.json")
    if not (os.path.exists(p) and data_path and os.path.exists(data_path)):
        return False
    res = _read(tag)
    if res.get("phase") == "wf":
        return os.path.getmtime(p) >= os.path.getmtime(data_path)
    if res.get("phase") != "val" or not res.get("split"):
        return False
    return os.path.getmtime(p) >= os.path.getmtime(data_path)


def _env_for(lb: dict, **extra) -> dict:
    env = dict(
        ZT_ML_TAG=_tag(lb),
        ZT_ML_WINDOW=str(lb["window"]),
        ZT_ML_UP=str(lb["up"]),
        ZT_ML_DN=str(lb["dn"]),
        ZT_ML_LABEL=lb["label"],
        ZT_ML_FEATSET=lb["featset"],
        PYTHONIOENCODING="utf-8",
    )
    env.update({k: str(v) for k, v in extra.items()})
    return env


def _save(log: dict):
    log["updated_at"] = time.strftime("%Y-%m-%d %H:%M:%S")
    os.makedirs(OUT_DIR, exist_ok=True)
    tmp = AUTO_LOG + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(log, f, ensure_ascii=False, indent=1)
    os.replace(tmp, AUTO_LOG)


def _run(args: list, env_extra: dict) -> int:
    """子进程执行 zt_ml_tb 包 (python -m research.zt_ml_tb), 输出追加到 ml_auto.log（容器页面可看）

    注意: zt_ml_tb 已于 2026-12-11 从根目录单文件拆分为 research/zt_ml_tb 包,
    入口改为包模块。cwd=HERE(/app) 保证 `research` 包可被解析。
    """
    env = dict(os.environ)
    env.update({k: str(v) for k, v in env_extra.items()})
    cmd = [sys.executable, "-X", "utf8", "-m", "research.zt_ml_tb"] + args
    # issue #30 验收5: 批次边界轮转不够——单批次几十个步骤连续追加可把
    # ml_auto.log 顶到 374MB(实测)。改为每次子进程启动前按大小轮转,
    # 本 worker 此刻无句柄; 并行 worker 在途子进程只会写进已改名的旧文件,
    # 主日志仍回到阈值内, 单文件不再无上限增长。
    _rotate_log()
    with open(AUTO_STDOUT, "a", encoding="utf-8") as f:
        f.write(f"\n[{time.strftime('%Y-%m-%d %H:%M:%S')}] {' '.join(cmd)}\n")
        f.flush()
        p = subprocess.run(cmd, cwd=HERE, env=env, stdout=f, stderr=subprocess.STDOUT)
    return p.returncode


# =====================================================================
# issue #22 T0/T2: 磁盘 gate、同 tag 去重、P 路并发子进程池
# =====================================================================

def _disk_free_gb() -> float:
    """研究产物目录剩余磁盘 GB。探测失败返回 inf（不阻塞, 与改造前行为一致）。"""
    try:
        return shutil.disk_usage(OUT_DIR).free / 1024 ** 3
    except OSError:
        return float("inf")


def _disk_gate(needs_build: bool, free_gb: float = None) -> bool:
    """issue #22 T0 磁盘 gate: 需要重建数据集的配置, 剩余磁盘 < DISK_LOW_GB 时
    禁止启动 build（返回 True = 延后）。不重建数据的配置不受影响。"""
    if not needs_build:
        return False
    free = _disk_free_gb() if free_gb is None else free_gb
    return free < DISK_LOW_GB


def _plan_steps(lb: dict, tag: str, rebuild: bool, tried: set):
    """为单个标签配置规划子进程步骤序列: build(如需) → train(如需) → sim×未试。
    配置级串行、批内并发由 _pool_run 调度; 判定逻辑与旧串行循环一致
    （issue #22 T2 仅搬移, 不改任何口径）。
    issue #30 拆层: 需要重建时按底座是否有效插 build --stage=feat / --stage=label,
    命中有效底座只跑 label 阶段(不再触发 read_sql 与特征计算); 旧宽表有效则沿用。"""
    data = _dataset_path(lb)
    lbl = _lbl_path(lb)
    env = _env_for(lb)
    if lb["label"] == "cont":
        env["ZT_ML_DATA"] = data   # cont 数据集按 (窗口,特征) 唯一, up/dn 共用
        env["ZT_ML_LBL"] = lbl
    reuse = ""
    tagged_ok = _dataset_ok(lb)
    if not (rebuild or tagged_ok):
        reuse = "" if lb["label"] == "cont" else _untagged_dataset(lb)
    needs_build = bool(rebuild or not (tagged_ok or reuse))
    steps = []
    base = _feat_path(lb["featset"])
    base_ok = os.path.exists(base) and _base_ok(base, lb["featset"])
    if needs_build:
        if not base_ok:
            steps.append(dict(args=["build", "--stage=feat"], env=dict(env),
                              kind="build", label=f"build-feat {tag} (底座)"))
        steps.append(dict(args=["build", "--stage=label"], env=dict(env),
                          kind="build", label=f"build-label {tag} (窄标签)"))
        data = lbl
    elif reuse:
        env["ZT_ML_DATA"] = reuse
        data = reuse
        print(f"[reuse] {tag} ← {os.path.basename(reuse)}", flush=True)
    elif os.path.exists(lbl):
        data = lbl              # 拆层命中: 主评估完成判定按窄标签 mtime
    if not _val_done(tag, data):
        steps.append(dict(args=["train"], env=dict(env), kind="train",
                          label=f"wf {tag} (12 个年度 OOS 段)"))
    # issue #43 Step1.4: 同标签未试 EXEC_GRID 合并为一个 sim-grid 子进程
    # （ctx/_load_ctx 只付一次加载成本, 预期消除 15/16 的重复 3.5GB 加载）;
    # 逐组仍独立记账（_grid_done → _record_result, DSR 分母不变）。
    # ZT_ML_SIMGRID=0 回退旧「每组一个 sim 子进程」路径。
    pend = []
    for cfg in EXEC_GRID:
        key = f"{tag}|{_exec_key(cfg)}"
        if key in tried:
            continue
        name = (f"{tag} gate={cfg['gate']:.2f} top{cfg['topn']} "
                f"hold{cfg['minhold']} buf{cfg['buffer']} "
                f"tp{cfg['tp']:.2f} pos{cfg['pos']:.0%}")
        pend.append((cfg, key, name))
    if not pend:
        return steps, data, needs_build
    if SIMGRID and len(pend) > 1:
        grid_path = os.path.join(OUT_DIR, f"ml_tb_grid_{tag}.json")
        man = {"tag": tag, "items": [dict(cfg=c, key=k, name=n)
                                     for c, k, n in pend]}
        tmp = grid_path + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(man, f, ensure_ascii=False, indent=1)
        os.replace(tmp, grid_path)
        steps.append(dict(args=["simgrid", f"--grid={grid_path}"],
                          env=dict(env), kind="simgrid",
                          label=f"sim-grid {tag} ({len(pend)} 组执行参数, ctx 复用)"))
    else:
        for cfg, key, name in pend:
            sim_env = dict(env)
            sim_env.update(
                ZT_ML_TOPN=cfg["topn"], ZT_ML_GATE=cfg["gate"],
                ZT_ML_MINHOLD=cfg["minhold"], ZT_ML_BUFFER=cfg["buffer"],
                ZT_ML_POS=cfg["pos"], ZT_ML_EXIT=EXIT_MODE,
                ZT_ML_ROTATE=int(ROTATE), ZT_ML_TP=cfg["tp"],
                ZT_ML_FILL_MODE=FILL_MODE,
                ZT_ML_LIMIT_FILTER=int(LIMIT_FILTER))
            steps.append(dict(args=["sim"], env=sim_env, kind="sim", cfg=cfg,
                              key=key, name=name, label=f"sim {name}"))
    return steps, data, needs_build


def _launch(job: dict, threads: int):
    """启动一个步骤子进程（非阻塞 Popen, issue #22 T2）, 输出追加 ml_auto.log;
    注入 ZT_ML_THREADS 保证批内线程一致（train/sim 内 env_probe.lgb_threads 读取）。
    返回 (proc, 日志句柄)。"""
    env = dict(os.environ)
    env.update({k: str(v) for k, v in job["env"].items()})
    env["ZT_ML_THREADS"] = str(threads)
    cmd = [sys.executable, "-X", "utf8", "-m", "research.zt_ml_tb"] + job["args"]
    f = open(AUTO_STDOUT, "a", encoding="utf-8")
    f.write(f"\n[{time.strftime('%Y-%m-%d %H:%M:%S')}] [pool] {job['label']} :: "
            f"{' '.join(cmd)}\n")
    f.flush()
    p = subprocess.Popen(cmd, cwd=HERE, env=env, stdout=f, stderr=subprocess.STDOUT)
    return p, f


def _mark_cont_result(tag: str):
    """issue #28: cont 结果 JSON 打「已证伪基线」标 (只标注, 不改指标) ——
    cont 仅作 A0 对照, 不参与 best 与冠军候选。"""
    p = os.path.join(OUT_DIR, f"ml_tb_result_{tag}.json")
    try:
        with open(p, encoding="utf-8") as f:
            r = json.load(f)
        r["refuted"] = True
        r["role"] = "已证伪基线（仅作 A0 对照）"
        with open(p, "w", encoding="utf-8") as f:
            json.dump(r, f, ensure_ascii=False, indent=1)
    except Exception:
        pass


def _record_result(lb: dict, tag: str, data: str, log: dict, tried: set,
                   best: dict, cycle: int, r_json: dict, cfg: dict,
                   key: str, name: str):
    """sim 成功后父进程单点记账: 指标 → 实验行 → 最优判定 → tried/DSR 报告 →
    落盘。逻辑与旧串行循环一致（issue #22 T2 仅搬移, 口径不变）。
    issue #43 Step1.4: 从 _sim_done 抽出本函数 —— r_json/cfg/key/name 参数化,
    供 sim-grid 逐组记账复用, 每组仍独立写 experiments/reject_reason/tried
    （DSR 分母语义不变）。返回新的 best。"""
    if lb["label"] == "cont":
        # issue #28: cont 产物打标 (已证伪基线/A0 对照), 不参与 best 与冠军候选
        _mark_cont_result(tag)
    m = _metrics(r_json)
    row = dict(round=len(log["experiments"]) + 1, label=tag, cycle=cycle,
               featset=lb["featset"], window=lb["window"],
               mode=lb["label"], up=lb["up"], dn=lb["dn"],
               data=data, exit_mode=EXIT_MODE, rotate=int(ROTATE), **cfg,
               # issue #14: 成本口径切换(0.002→系统真实费率)后实验表
               # 新旧行不可直接横向比较, 每行显式记录 cost
               cost=(r_json or {}).get("cost"),
               cost_source=(r_json or {}).get("cost_source"),
               fill_mode=FILL_MODE, target_mode=TARGET_MODE,
               # issue #23 P0-3: 记录来源结果文件, 供界面缺字段时回填口径
               file=f"ml_tb_result_{tag}.json",
               daily_mean_ret=m.get("daily_mean_ret"),
               excess_annual=m.get("excess_annual"),
               excess_annual_ungated=m.get("excess_annual_ungated"),
               excess_annual_gated=m.get("excess_annual_gated"),
               ic_mean=m.get("ic_mean"),
               ic_pos_ratio=m.get("ic_pos_ratio"),
               alpha_score=m.get("alpha_score"),
               alpha_ic_ir=m.get("alpha_ic_ir"),
               alpha_ic_mean=m.get("alpha_ic_mean"),
               alpha_day_pos_ratio=m.get("alpha_day_pos_ratio"),
               decile_monotonic=m.get("decile_monotonic"),
               top5_excess=m.get("top5_excess"),
               ls_spread=m.get("ls_spread"),
               max_drawdown=m.get("max_drawdown"),
               annual_return=m.get("annual_return"),
               benchmark_annual=m.get("benchmark_annual"),
               benchmark_pool_annual=m.get("benchmark_pool_annual"),
               excess_pool_annual=m.get("excess_pool_annual"),
               win_rate=m.get("win_rate"), trades=m.get("trades"),
               turnover_annual=m.get("turnover_annual"),
               wf_report=m.get("wf_report"))
    print(f"[{row['round']}] {name}", flush=True)
    # 排序键: 复合 alpha 分数优先(比日均净值收益稳健,
    # 5 仓组合靠几笔运气交易刷出的日均收益不再主导排序);
    # alpha_score 缺失(旧结果无 overall 段)时退回旧口径
    # issue #41: 门禁拒绝的候选不参与 best 竞争, 但行保留进 experiments
    # (reject_reason 留痕) 并继续计入 DSR 分母。
    reject = _gate_reject_reason(row)
    row["reject_reason"] = reject
    if reject:
        print(f"    ✗ 门禁拒绝: {reject}", flush=True)
    a = m.get("alpha_score")
    if a is not None:
        keep = (m.get("max_drawdown") is not None and reject is None
                and (best is None
                     or (a > (best.get("alpha_score") or -9e9)
                         and m["max_drawdown"] > (best.get("max_drawdown") or -9e9))))
    else:
        key_ret = ("daily_mean_ret" if TARGET_MODE == "daily"
                   else "excess_annual")
        keep = (m.get("max_drawdown") is not None and reject is None
                and m.get(key_ret) is not None
                and (best is None
                     or (m[key_ret] > (best.get(key_ret) or -9e9)
                         and m["max_drawdown"] > (best.get("max_drawdown") or -9e9))))
    if lb["label"] == "cont":
        keep = False      # issue #28: 已证伪基线不参与 best 竞争
    row["kept"] = bool(keep)
    if keep:
        best = dict(row)
        best["data"] = data
        log["best"] = best
        ex_s = ("-" if m.get("excess_annual") is None
                else f"{m['excess_annual']:+.2%}")
        dd_s = ("-" if m.get("max_drawdown") is None
                else f"{m['max_drawdown']:.2%}")
        print(f"    ✓ 本轮最优: alpha_score {a} · 超额 {ex_s} "
              f"(日均 {_fmt_daily(m.get('daily_mean_ret'))}), "
              f"回撤 {dd_s}", flush=True)
    else:
        ex_s = ("-" if m.get("excess_annual") is None
                else f"{m['excess_annual']:+.2%}")
        dd_s = ("-" if m.get("max_drawdown") is None
                else f"{m['max_drawdown']:.2%}")
        print(f"    · 不保留: alpha_score {a} · 超额 {ex_s} "
              f"(日均 {_fmt_daily(m.get('daily_mean_ret'))}), "
              f"回撤 {dd_s}", flush=True)
    log["experiments"].append(row)
    tried.add(key)
    _t_dp = time.perf_counter()
    _dsr_pbo_report(log)          # issue #18 3.3: 每个实验后刷新 DSR/PBO 报告
    # issue #45 Step 3: 父进程记账耗时打点, 区分「卡死」与「记账」
    print(f"[parent] dsr_pbo_report {time.perf_counter() - _t_dp:.2f}s"
          f" · n_trials={len(log.get('experiments') or [])}", flush=True)
    _save(log)
    # issue #44: 「最新成果」高水位单点更新（判定源=结果文件顶层口径+sim_gated,
    # 纠偏评论 issuecomment-8174157742; 合格且严格优于 current 才刷新;
    # 基线只在状态文件缺失/旧 schema 时初始化或迁移一次）。
    # try 包裹, 任何异常不影响主循环。
    try:
        import ml_achievement as _ach
        _ach.ensure_state(OUT_DIR)
        _ach.update(OUT_DIR, row.get("file") or "")
    except Exception as e:
        print(f"[warn] issue#44 成果高水位更新失败(不影响研究循环): {e}", flush=True)
    return best


def _sim_done(lb: dict, tag: str, data: str, job: dict, log: dict, tried: set,
              best: dict, cycle: int):
    """单步 sim 记账（issue #43 前的原路径, 保留作 ZT_ML_SIMGRID=0 回退开关）:
    读 RESULT → _record_result 记账。"""
    return _record_result(lb, tag, data, log, tried, best, cycle,
                          r_json=_read(tag), cfg=job["cfg"], key=job["key"],
                          name=job["name"])


def _grid_done(lb: dict, tag: str, data: str, job: dict, log: dict, tried: set,
               best: dict, cycle: int):
    """issue #43 Step1.4: sim-grid 完成后逐组记账, 每组与 _sim_done 完全同一
    口径（experiments/reject_reason/tried/DSR 分母逐位一致, 无静默丢行）。
    grid json 由子进程逐组原子回写: rc≠0 时已完成组照常回收（断点续跑）,
    未完成组不进 tried → 下轮 _plan_steps 自动重试, 不从头重跑整批。"""
    gp = os.path.join(OUT_DIR, f"ml_tb_grid_{tag}.json")
    try:
        with open(gp, encoding="utf-8") as f:
            man = json.load(f)
    except Exception as e:
        print(f"[error] grid 结果读取失败 {tag}: {e}", flush=True)
        return best
    base = _read(tag)             # wf 段(train 写入), 供 alpha_score/overall 口径
    n_rec = 0
    for it in man["items"]:
        if not it.get("sim_gated") and not it.get("sim"):
            continue              # 未完成组(进程中断) → 不记账, 下轮重试
        r_json = dict(base) if base else {}
        r_json["sim_gated"] = it.get("sim_gated")
        r_json["sim"] = it.get("sim")
        best = _record_result(lb, tag, data, log, tried, best, cycle,
                              r_json=r_json, cfg=it["cfg"], key=it["key"],
                              name=it["name"])
        n_rec += 1
    print(f"[grid-done] {tag}: {n_rec}/{len(man['items'])} 组记账", flush=True)
    return best


def _pool_run(batch: list, p: int, threads: int, log: dict, tried: set,
              best: dict, cycle: int, limit: int, done_cfgs: int):
    """issue #22 T2: P 路并发子进程池。同一配置的步骤串行执行, 不同配置并发,
    同时存活子进程 ≤ p。champion/AUTO_LOG/TARGET_FLAG 等全局文件仍只由父进程写。
    单配置失败（returncode≠0）只终止该配置步骤链, 不拖垮整批;
    PAUSE_FLAG / 调试限额在派发新步骤时生效, 在跑步骤自然跑完（等价旧「当前配置
    跑完后退出」语义）。返回 (best, done_cfgs, paused)。"""
    for st in batch:
        st["i"] = 0
        st["proc"] = None
        st["fh"] = None
        st["finished"] = False
    stop = False
    while True:
        # 1) 回收已结束的进程并推进各配置
        for st in batch:
            if st["finished"] or st["proc"] is None or st["proc"].poll() is None:
                continue
            rc = st["proc"].returncode
            try:
                st["fh"].close()
            except OSError:
                pass
            st["proc"] = st["fh"] = None
            job = st["steps"][st["i"]]
            if rc != 0:
                log["last_error"] = f"{job['kind']} {st['tag']} 失败 (rc={rc})"
                if job["kind"] == "simgrid":
                    # issue #43 Step1.4: grid 由子进程逐组原子回写, rc≠0(如 rc=-9
                    # OOM)时已完成组照常记账, 未完成组不进 tried → 下轮单独重试
                    best = _grid_done(st["lb"], st["tag"], st["data"], job,
                                      log, tried, best, cycle)
                _save(log)
                print(f"[error] {log['last_error']}", flush=True)
                st["finished"] = True
                continue
            if job["kind"] == "sim":
                best = _sim_done(st["lb"], st["tag"], st["data"], job,
                                 log, tried, best, cycle)
            elif job["kind"] == "simgrid":
                best = _grid_done(st["lb"], st["tag"], st["data"], job,
                                  log, tried, best, cycle)
            st["i"] += 1
            if st["i"] >= len(st["steps"]):
                st["finished"] = True
                done_cfgs += 1
        # 2) 暂停/调试限额: 停止派发新步骤, 在跑步骤自然跑完
        if not stop and (_paused() or (limit and done_cfgs >= limit)):
            stop = True
        # 3) 派发: 维持 ≤p 个并发子进程
        running = sum(1 for st in batch if st["proc"] is not None)
        if not stop:
            for st in batch:
                if st["finished"] or st["proc"] is not None:
                    continue
                if running >= p:
                    break
                if st["i"] >= len(st["steps"]):
                    st["finished"] = True
                    continue
                st["proc"], st["fh"] = _launch(st["steps"][st["i"]], threads)
                running += 1
        live = [st for st in batch if not st["finished"]]
        if not live or (stop and all(st["proc"] is None for st in live)):
            break
        time.sleep(2)
    for st in batch:               # 兜底: 关闭未回收的日志句柄
        if st.get("fh") is not None:
            try:
                st["fh"].close()
            except OSError:
                pass
    return best, done_cfgs, stop and _paused()


def _read(tag: str) -> dict:
    path = os.path.join(OUT_DIR, f"ml_tb_result_{tag}.json")
    if not os.path.exists(path):
        return {}
    try:
        with open(path, encoding="utf-8") as f:
            return json.load(f)
    except Exception:
        return {}


def _pick(res: dict) -> dict:
    """组合成绩(主口径): 优先未门控 sim(门控是执行参数, 不参与冠军比较)"""
    return res.get("sim") or res.get("sim_gated") or {}


def _pick_pair(res: dict):
    """两种口径一起返回: (未门控 sim, 门控 sim_gated)"""
    return res.get("sim") or {}, res.get("sim_gated") or {}


def _alpha_score(t5_mean, ic_ir, days):
    """复合 alpha 分数 = mean(top5_excess) × IC_IR × sqrt(有效天数)。
    选股层面(与成本无关)的超额 × IC 信息比率 × 信心权重(样本天数)。
    任一因子缺失返回 None —— 缺失时调用方退回旧排序键, 不瞎猜。"""
    if t5_mean is None or ic_ir is None or not days:
        return None
    try:
        return round(float(t5_mean) * float(ic_ir) * (float(days) ** 0.5), 5)
    except (TypeError, ValueError):
        return None


def _metrics(res: dict) -> dict:
    """三档达标指标一次算全(写进结果 JSON), 判定时按 TARGET_MODE 只取对应字段:
      daily          → daily_mean_ret >= TARGET_DAILY
      benchmark_excess → 扣费后年化超额 excess_annual >= TARGET_EXCESS
      ic             → 留出段 Rank IC 均值 >= TARGET_IC 且 IC>0 年份占比 >= 60%
    alpha 指标来自结果 JSON 的 overall 段(zt_ml_tb._alpha_metrics 产出):
      alpha_ic_mean/std/ir(逐日 Rank IC)、alpha_day_pos_ratio(IC>0 交易日占比)、
      decile_monotonic(5 档分层单调性)、top5_excess/ls_spread(与成本无关)。"""
    sim, gated = _pick_pair(res)
    years = res.get("years") or {}
    ics = [float(m["ic"]) for m in years.values()
           if isinstance(m, dict) and m.get("ic") is not None]
    ov = res.get("overall") or {}
    years_t5 = [float(v["top5_excess"]) for v in years.values()
                if isinstance(v, dict) and v.get("top5_excess") is not None]
    t5_mean = (sum(years_t5) / len(years_t5)) if years_t5 else ov.get("top5_excess")
    days = ov.get("days")

    def _ex(m):
        try:
            return float(m["excess_annual"])
        except (TypeError, KeyError, ValueError):
            return None

    # issue #10: walk-forward 分年报告 = train() 逐年 IC × sim per_year 分年收益/回撤
    sim_years = sim.get("per_year") or {}
    wf_report = {}
    for y, m in (res.get("years") or {}).items():
        if not (isinstance(m, dict) and m.get("ic") is not None):
            continue
        py = sim_years.get(str(y)) or {}
        wf_report[str(y)] = dict(ic=m.get("ic"), annual_return=py.get("ret"),
                                 max_drawdown=py.get("mdd"))

    return dict(
        daily_mean_ret=sim.get("daily_mean_ret"),
        excess_annual=_ex(sim),                    # 扣费后年化超额(主口径)
        excess_annual_ungated=_ex(sim),
        excess_annual_gated=_ex(gated),
        ic_mean=(round(sum(ics) / len(ics), 4) if ics else None),
        ic_pos_ratio=(round(sum(1 for x in ics if x > 0) / len(ics), 4)
                      if ics else None),
        ic_pos_years=int(sum(1 for x in ics if x > 0)),
        ic_n_years=len(ics),
        alpha_score=_alpha_score(t5_mean, ov.get("ic_ir"), days),
        alpha_ic_mean=ov.get("ic_mean"),
        alpha_ic_std=ov.get("ic_std"),
        alpha_ic_ir=ov.get("ic_ir"),
        alpha_day_pos_ratio=ov.get("ic_pos_ratio"),
        decile_monotonic=ov.get("decile_monotonic"),
        top5_excess=ov.get("top5_excess"),
        top5_excess_mean=(round(t5_mean, 5) if t5_mean is not None else None),
        ls_spread=ov.get("ls_spread"),
        days=days,
        max_drawdown=sim.get("max_drawdown"),
        annual_return=sim.get("annual_return"),
        benchmark_annual=sim.get("benchmark_annual"),
        # 问题4 双基准: 标的池等权口径（只记录展示, 暂不参与达标判定）
        benchmark_pool_annual=sim.get("benchmark_pool_annual"),
        excess_pool_annual=sim.get("excess_pool_annual"),
        win_rate=sim.get("win_rate"), trades=sim.get("trades"),
        turnover_annual=sim.get("turnover_annual"),
        exit_mode=sim.get("exit_mode"), rotate=sim.get("rotate"),
        tp_pct=sim.get("tp_pct"),
        # issue #23 P0-3: 口径字段随实验行一次写全(值来自结果 JSON, 即 train/sim 当时
        # 生效的 config 口径)。旧实现不写 → 界面守卫 cost/fill_mode 恒 None 不相等,
        # 「收益最优模型」卡永久隐藏。
        cost=res.get("cost"), cost_source=res.get("cost_source"),
        fill_mode=sim.get("fill_mode") or res.get("fill_mode") or FILL_MODE,
        wf_report=wf_report)                      # 12 个年度 OOS 段分年报告


# =====================================================================
# issue #18 3.3: DSR / PBO 多重检验报告（只落 JSON 与实验表, 不加晋升硬门槛）
# 动机: 自动循环已积累上百个实验配置, 「挑最好的那个」天然存在选择偏差 ——
# 即使全是噪声, N 个配置里也总能挑出一个看起来很好的。DSR 把试验次数 N
# 计入 Sharpe 的显著性检验, PBO 用组合对称交叉验证估计「IS 最优在 OOS
# 落入后半」的概率。N_trials 从实验行实际条数取, 不手填。
# =====================================================================
DSR_PBO_PATH = os.path.join(OUT_DIR, "ml_dsr_pbo.json")
_EULER_GAMMA = 0.5772156649015329


def _norm_cdf(x: float) -> float:
    return 0.5 * (1.0 + math.erf(x / math.sqrt(2.0)))


def _norm_ppf(p: float) -> float:
    from statistics import NormalDist
    return NormalDist().inv_cdf(p)


def _ann_sharpe(annual_rets):
    """年度收益序列 → (Sharpe=mean/std, 偏度, 四阶矩γ4(含3), 有效年数)"""
    a = np.asarray([x for x in annual_rets if x is not None], dtype="float64")
    if len(a) < 2:
        return None, None, None, None
    mu, sd = float(a.mean()), float(a.std(ddof=1))
    if sd <= 0:
        return None, None, None, None
    z = (a - mu) / sd
    return mu / sd, float((z ** 3).mean()), float((z ** 4).mean()), len(a)


def _expected_max_sharpe(sr_list):
    """Bailey & de Prado: N 次试验下的期望最大 Sharpe
    SR0 = std(SR) × ((1−γ)·Φ⁻¹(1−1/N) + γ·Φ⁻¹(1−1/(N·e)))"""
    a = np.asarray([s for s in sr_list if s is not None], dtype="float64")
    if len(a) < 2:
        return 0.0
    g = _EULER_GAMMA
    return float(a.std(ddof=1)
                 * ((1 - g) * _norm_ppf(1 - 1.0 / len(a))
                    + g * _norm_ppf(1 - 1.0 / (len(a) * math.e))))


def _dsr(sr, skew, kurt, n, sr0):
    """Deflated Sharpe Ratio: DSR = Φ( (SR−SR0)·√(n−1) /
    √(1 − γ3·SR + ((γ4−1)/4)·SR²) ), γ4 为四阶矩（含 3）"""
    denom2 = 1.0 - skew * sr + (kurt - 1.0) / 4.0 * sr * sr
    if denom2 <= 0 or n is None or n < 2 or sr is None:
        return None
    return _norm_cdf((sr - sr0) * math.sqrt(n - 1) / math.sqrt(denom2))


def _min_backtest_years(sr, skew, kurt, sr0, target=0.95):
    """使 DSR >= target 所需的最短回测年数（解析解向上取整, 不可达返回 None）"""
    denom2 = 1.0 - skew * sr + (kurt - 1.0) / 4.0 * sr * sr
    if sr is None or sr <= sr0 or denom2 <= 0:
        return None
    n = 1.0 + (_norm_ppf(target) * math.sqrt(denom2) / (sr - sr0)) ** 2
    return max(2, int(math.ceil(n)))


def _pbo_cscv(year_matrix):
    """组合对称交叉验证 PBO（Bailey et al. 2017）。
    year_matrix: {配置键: {年份: 年度收益}} —— 只保留年份覆盖完全一致的配置。
    年份均分 S 块（偶数, ≤12）, 枚举 C(S, S/2) 组合: 一半年份上选 IS Sharpe
    最优配置, 在另一半年份上评价其 OOS 排名, 相对排名 < 0.5（落入后半）
    记为过拟合事件。返回 (pbo, 组合数, 配置数, 年份数) 或 None。"""
    labels = sorted(year_matrix)
    if len(labels) < 2:
        return None
    years = sorted(set.intersection(*(set(year_matrix[l]) for l in labels)))
    if len(years) < 4:
        return None
    M = np.array([[year_matrix[l][y] for y in years] for l in labels], dtype="float64")
    if not np.isfinite(M).all():
        return None
    S = min(12, len(years) - len(years) % 2)
    if S < 4:
        return None
    blocks = np.array_split(np.arange(len(years)), S)
    from itertools import combinations
    K = len(labels)
    n_over = n_tot = 0
    # issue #45 Step 1: 等价向量化（206s→0.56s）。np.where(sd>0, m/sd, -1e9)
    # 与原「r.std(ddof=1)>0 才算, 否则 -1e9」边界语义一致; 结果四元组逐字段不变。
    for combo in combinations(range(S), S // 2):
        is_idx = np.concatenate([blocks[i] for i in combo])
        oos_idx = np.concatenate([blocks[i] for i in range(S) if i not in combo])
        a = M[:, is_idx]
        sd = a.std(axis=1, ddof=1)
        # np.divide(where=) 只对 sd>0 行做除法, 与旧「std>0 才算否则 -1e9」
        # 语义一致, 且避免 np.where 双分支求值带来的 divide-by-zero 告警
        is_sh = np.divide(a.mean(axis=1), sd,
                          out=np.full(K, -1e9), where=sd > 0)
        i_best = int(np.argmax(is_sh))
        b = M[:, oos_idx]
        sd2 = b.std(axis=1, ddof=1)
        oos_sh = np.divide(b.mean(axis=1), sd2,
                           out=np.full(K, -1e9), where=sd2 > 0)
        order = np.argsort(oos_sh)[::-1]           # OOS 从优到劣的配置下标
        rank_of = np.empty(K, dtype=int)
        rank_of[order] = np.arange(1, K + 1)       # 1=最好
        rel = 1.0 - rank_of[i_best] / K
        n_tot += 1
        if rel < 0.5:
            n_over += 1
    return (n_over / n_tot if n_tot else None), n_tot, K, len(years)


def _dsr_pbo_report(log: dict) -> dict:
    """对当前全部实验行生成 DSR/PBO 报告: 落 ml_dsr_pbo.json（与
    fundamental_ic.json 同级）并写 log["dsr_pbo"] 摘要。
    PBO 仅当 N_trials>=20 且有足够配置的完整年度 OOS 序列时计算,
    否则记 insufficient_trials（issue #18 3.3 口径）。"""
    exps = log.get("experiments") or []
    n_trials = len(exps)
    sr_list, per_cfg = [], {}
    for e in exps:
        wf = e.get("wf_report") or {}
        series = {y: (v or {}).get("annual_return") for y, v in wf.items()}
        if sum(1 for v in series.values() if v is not None) < 2:
            continue
        sr, skew, kurt, n = _ann_sharpe(list(series.values()))
        if sr is None:
            continue
        sr_list.append(sr)
        key = f"{e.get('label')}#r{e.get('round')}"
        per_cfg[key] = dict(sr=round(sr, 4), skew=round(skew, 4),
                            kurt=round(kurt, 4), n_years=n,
                            alpha_score=e.get("alpha_score"),
                            excess_annual=e.get("excess_annual"),
                            max_drawdown=e.get("max_drawdown"),
                            series={y: v for y, v in sorted(series.items())})
    sr0 = _expected_max_sharpe(sr_list)
    ranked = sorted(per_cfg.items(),
                    key=lambda kv: (kv[1]["alpha_score"]
                                    if kv[1]["alpha_score"] is not None else -9e9),
                    reverse=True)
    # issue #41: DSR 分母 (n_trials / sr_list / PBO) 用全部行不动;
    # top 排名只保留门禁通过的候选 (晋级资格口径), 同时留全行 top1 做前后对照。
    gate_ok = set()
    for e in exps:
        if _gate_reject_reason(e) is None:
            gate_ok.add(f"{e.get('label')}#r{e.get('round')}")
    n_gate_pass = len(gate_ok)
    ranked_all = ranked
    ranked = [(k, v) for k, v in ranked if k in gate_ok]
    top = []
    for label, info in ranked[:10]:
        d = _dsr(info["sr"], info["skew"], info["kurt"], info["n_years"], sr0)
        top.append(dict(label=label,
                        **{k: info[k] for k in ("sr", "skew", "kurt", "n_years",
                                                "alpha_score", "excess_annual",
                                                "max_drawdown")},
                        dsr=round(d, 4) if d is not None else None,
                        min_backtest_years=_min_backtest_years(
                            info["sr"], info["skew"], info["kurt"], sr0)))
    pbo = "insufficient_trials"
    if n_trials >= 20 and len(per_cfg) >= 20:
        try:
            r = _pbo_cscv({k: v["series"] for k, v in per_cfg.items()})
            pbo = (dict(pbo=r[0], combos=r[1], configs=r[2], years=r[3])
                   if r else "insufficient_trials")
        except Exception as e_:                      # 报告失败不阻塞主循环
            pbo = f"error: {e_}"
    def _dsr_of(info: dict) -> float | None:
        return _dsr(info["sr"], info["skew"], info["kurt"], info["n_years"], sr0)

    _top1_all = _dsr_of(ranked_all[0][1]) if ranked_all else None
    rep = dict(generated_at=time.strftime("%Y-%m-%d %H:%M:%S"),
               n_trials=n_trials, n_configs_with_oos=len(per_cfg),
               expected_max_sharpe=round(sr0, 4), dsr_target=0.95,
               n_gate_pass=n_gate_pass,
               top1_dsr_all_rows=(round(_top1_all, 4)
                                  if _top1_all is not None else None),
               top=top, pbo=pbo)
    try:
        with open(DSR_PBO_PATH, "w", encoding="utf-8") as f:
            json.dump(rep, f, ensure_ascii=False, indent=1)
    except Exception:
        pass
    log["dsr_pbo"] = dict(n_trials=n_trials, configs=len(per_cfg),
                          expected_max_sharpe=round(sr0, 4),
                          n_gate_pass=n_gate_pass,
                          top1_dsr=(top[0]["dsr"] if top else None),
                          top1_dsr_all_rows=(round(_top1_all, 4)
                                             if _top1_all is not None else None),
                          pbo=(pbo if isinstance(pbo, str) else pbo.get("pbo")))
    return rep


# =====================================================================
# issue #37 P1: Optuna val 段超参搜索臂（独立实验臂, 默认关闭）
# 纪律: 固定标签配置与非模型口径, 只动 6 个 LGB 超参; 每个 trial 的结果行写入
# log["experiments"] 并刷新 DSR（n_trials 如实计入分母）; 产物写
# ml_tb_result_<tag>__opt<k>.json, 不覆盖 ml_tb_champion.json / 生产模型;
# 不改 log["best"]、不写 holdout_consumed（只有最终选中的配置另行终判时才消耗）。
# =====================================================================
OPTUNA_TRIALS_ENV = "ZT_ML_OPTUNA_TRIALS"


def _optuna_trials(flag: bool) -> int:
    """搜索预算: 环境变量 ZT_ML_OPTUNA_TRIALS 优先(默认 0=关闭), --optuna 单独
    使用时取满额 50; 上限 50（issue #37 预算约束）。"""
    raw = os.environ.get(OPTUNA_TRIALS_ENV, "").strip()
    try:
        n = int(raw) if raw else (50 if flag else 0)
    except ValueError:
        n = 50 if flag else 0
    return max(0, min(n, 50))


def _optuna_base_lb(champ: dict, log: dict) -> dict:
    """超参搜索固定的标签配置: 现行冠军 > log.best > triple 基线。
    一次只动模型超参, 保证单变量归因（issue #37 执行纪律 1）。"""
    for tag in ((champ or {}).get("label"), (log.get("best") or {}).get("label")):
        if not tag:
            continue
        try:
            return _lb_from_tag(tag)
        except (ValueError, IndexError):
            continue
    return dict(window=5, up=0.10, dn=0.06, label="triple", featset="v3")


def _optuna_exec(log: dict) -> dict:
    """超参搜索固定的执行口径: 现行 best > EXEC_GRID 首档（只动模型超参,
    执行参数一律沿用现行组合, 保证单变量归因）。"""
    b = log.get("best") or {}
    if all(k in b for k in ("topn", "gate", "minhold", "buffer", "tp", "pos")):
        return {k: b[k] for k in ("topn", "gate", "minhold", "buffer", "tp", "pos")}
    return dict(EXEC_GRID[0])


def _optuna_ensure_data(lb: dict) -> str:
    """确保基础标签数据集存在（与主循环同口径拆层）, 返回数据路径。
    已落盘则直接复用, 不在 trial 内重复构建底座。"""
    base = _feat_path(lb["featset"])
    if not (os.path.exists(base) and _base_ok(base, lb["featset"])):
        if _run(["build", "--stage=feat"], _env_for(lb)) != 0:
            return ""
    lbl = _lbl_path(lb)
    if not os.path.exists(lbl) and _run(["build", "--stage=label"], _env_for(lb)) != 0:
        return ""
    return lbl if os.path.exists(lbl) else _dataset_path(lb)


def _optuna_arm(log: dict, lb: dict, n_trials: int, cfg: dict = None,
                logger=print) -> dict:
    """执行超参搜索臂（walk-forward 主评估段评分, 完全不碰留出段）。

    每个 trial: train(wf) → sim → 实验行 → DSR 刷新 → 落盘。返回 search 汇总。
    """
    from research.zt_ml_tb import optuna_tune
    n = optuna_tune.clip_trials(n_trials)
    base_tag = _tag(lb)
    if n <= 0:
        return {}
    cfg = cfg or _optuna_exec(log)
    log.setdefault("experiments", [])
    if not optuna_tune.available():
        logger("[optuna] 未安装 optuna, 跳过超参搜索（主循环不受影响）")
        log["optuna"] = dict(skipped=True, reason="optuna not installed",
                             label=base_tag)
        _save(log)
        return {}
    data = _optuna_ensure_data(lb)
    if not data:
        logger(f"[optuna] 基础数据集构建失败, 跳过超参搜索: {base_tag}")
        log["optuna"] = dict(skipped=True, reason="dataset build failed",
                             label=base_tag)
        _save(log)
        return {}
    done = []
    # issue #39 P1 修复: data 是窄标签表(只含标签列, 无特征), 必须用 ZT_ML_LBL
    # 传入, 让 build.load_out() 走「底座+窄标签」拼接; 传 ZT_ML_DATA 会被当成
    # 整表直读 → train._event_study 处 KeyError: 'pct'
    # (2026-12-23 演练 50 trials 全因此失败, 产物 0 个)
    dkey = "ZT_ML_LBL" if data == _lbl_path(lb) else "ZT_ML_DATA"

    def _score(params: dict):
        k = len(done) + 1
        tag = f"{base_tag}__opt{k}"
        env = _env_for(lb, ZT_ML_TAG=tag, **{dkey: data},
                       ZT_ML_LGB_PARAMS=json.dumps(params, ensure_ascii=False))
        logger(f"[optuna] trial {k}/{n} {tag}: "
               f"{json.dumps(params, ensure_ascii=False)}")
        done.append(tag)
        if _run(["train"], dict(env)) != 0:
            logger(f"[optuna] trial {k} 训练失败, 记无效")
            return None
        env.update(ZT_ML_TOPN=cfg["topn"], ZT_ML_GATE=cfg["gate"],
                   ZT_ML_MINHOLD=cfg["minhold"], ZT_ML_BUFFER=cfg["buffer"],
                   ZT_ML_POS=cfg["pos"], ZT_ML_EXIT=EXIT_MODE,
                   ZT_ML_ROTATE=int(ROTATE), ZT_ML_TP=cfg["tp"],
                   ZT_ML_FILL_MODE=FILL_MODE,
                   ZT_ML_LIMIT_FILTER=int(LIMIT_FILTER))
        if _run(["sim"], dict(env)) != 0:
            logger(f"[optuna] trial {k} 模拟失败, 记无效")
            return None
        r = _read(tag)
        m = _metrics(r)
        # issue #39 P1.2: m 自带 exit_mode/rotate/cost/cost_source/fill_mode,
        # 用 dict(**m, 同名键=...) 会 TypeError("got multiple values"); 先铺 m
        # 再 update 覆盖, 让执行口径以本次臂的显式值为准(与主循环 L569 一致)
        row = dict(m)
        row.update(dict(
            round=len(log["experiments"]) + 1, label=tag, cycle=0,
            arm="optuna", trial=k, params=dict(params), kept=False,
            featset=lb["featset"], window=lb["window"], mode=lb["label"],
            up=lb["up"], dn=lb["dn"], data=os.path.basename(data),
            exit_mode=EXIT_MODE, rotate=int(ROTATE), gate=cfg["gate"],
            topn=cfg["topn"], minhold=cfg["minhold"],
            buffer=cfg["buffer"], tp=cfg["tp"], pos=cfg["pos"],
            cost=r.get("cost"), cost_source=r.get("cost_source"),
            fill_mode=FILL_MODE, target_mode=TARGET_MODE,
            # issue #41: optuna 行同样过门禁留痕 (不参与 best 竞争, 但进 DSR 分母)
            reject_reason=_gate_reject_reason(
                dict(cost=r.get("cost"), excess_annual=m.get("excess_annual"),
                     turnover_annual=m.get("turnover_annual"))),
            file=f"ml_tb_result_{tag}.json"))
        log["experiments"].append(row)
        _t_dp = time.perf_counter()
        _dsr_pbo_report(log)          # 试验数如实计入 DSR 分母
        # issue #45 Step 3: optuna 臂同样打点
        print(f"[parent] dsr_pbo_report {time.perf_counter() - _t_dp:.2f}s"
              f" · n_trials={len(log.get('experiments') or [])}", flush=True)
        _save(log)
        a = m.get("alpha_score")
        logger(f"[optuna] trial {k} alpha_score={a} "
               f"回撤={m.get('max_drawdown')} 超额={m.get('excess_annual')}")
        return a

    res = optuna_tune.search(n, _score, logger=logger)
    log["optuna"] = dict(label=base_tag, n_trials=len(res.get("trials") or []),
                         best_params=res.get("best_params"),
                         best_score=res.get("best_score"),
                         skipped=res.get("skipped"),
                         updated_at=time.strftime("%Y-%m-%d %H:%M:%S"))
    _save(log)
    return res


def _judge(m: dict) -> tuple:
    """达标判定: 多指标同时达标才算 passed, 返回 (passed, 未达标原因列表)。
    daily 模式仅按旧口径(日均)判定, 保证旧行为可复现;
    其余模式至少要求 超额达标 且 IC 为正 且 回撤不劣于 MAX_DD_FLOOR。"""
    reasons = []
    if TARGET_MODE == "daily":
        d = m.get("daily_mean_ret")
        if d is None or d < TARGET_DAILY:
            reasons.append(f"日均 {_fmt_daily(d)} 未达 {TARGET_DAILY * 100:.2f}%/日")
    else:
        ex = m.get("excess_annual")
        if ex is None or ex < TARGET_EXCESS:
            reasons.append(f"扣费后年化超额 "
                           f"{'-' if ex is None else f'{ex:+.2%}'} 未达 {TARGET_EXCESS:.0%}")
        ic = m.get("ic_mean")
        if ic is None or ic <= 0:
            reasons.append(f"留出段 Rank IC 均值 {ic} 非正")
        if TARGET_MODE == "ic":
            ratio = m.get("ic_pos_ratio")
            if ratio is None or ratio < 0.6:
                reasons.append(f"IC>0 年份占比 {ratio} < 60%")
        # issue #10 四道门槛: 主评估的 12 个年度 OOS 段 IC 方向一致
        # （允许个别年份为负, 但不得连续两年以上为负）。
        # 仅当主评估是 walk-forward（wf_report 存在）时判定; 旧结果与终判(75/25
        # holdout)不带 wf_report, 保持原口径不受影响。
        rep = m.get("wf_report")
        if rep:
            ok, worst, n = _wf_ic_gate(rep)
            if not ok:
                reasons.append(f"年度 OOS IC 连续 {worst} 年为负 ({n} 段)")
    dd = m.get("max_drawdown")
    if dd is None or dd < MAX_DD_FLOOR:
        reasons.append(f"回撤 {dd} 劣于下限 {MAX_DD_FLOOR:.0%}")
    return (not reasons), reasons


# =====================================================================
# issue #38 P0/P1/P2: 失败驱动诊断路由器 + 谱系记账 + 试验预算闸门
# 纪律: 单轴隔离(axis 单值)、动作只取白名单离散集、不碰留出段与终判门槛;
# 路由器是纯函数(无 IO/随机/时间), 便于单测与审计。
# =====================================================================
ROUND_TRIAL_BUDGET = int(os.environ.get("ZT_ML_ROUND_TRIAL_BUDGET", "50"))
DIAG_FAIL_STREAK = int(os.environ.get("ZT_ML_DIAG_FAIL_STREAK", "3"))
DIAG_PRIORITY_MAX = 5          # 路由器高先验候选上限（3~5 个优先, 其余 TPE/准随机补）
DEFER_FINAL_STREAK = int(os.environ.get("ZT_ML_DEFER_FINAL_STREAK", "3"))
DIAG_AXES = ("feature_label", "execution", "hyperparam", "data", "stats")
DIAG_ACTIONS = {
    "feature_label": ("prune_low_importance", "switch_updn_arm",
                      "feature_ic_screen"),
    "execution": ("tighten_drawdown", "tune_topn_gate", "tune_minhold"),
    "hyperparam": ("optuna_search", "shrink_search_space"),
    "data": ("repair_source_coverage",),
    "stats": ("cap_trial_budget", "raise_sample_years"),
}
# 失败信号 → 有序 (轴, 动作, 假设) 候选; 同信号连续出现时顺延下一个动作
_DIAG_ROUTES = {
    "data": [("data", "repair_source_coverage",
              "数据契约红灯（同源/覆盖率告警）: 先修数据, 缺口未补前禁止调参")],
    "ic_negative": [
        ("feature_label", "prune_low_importance",
         "IC 方向不稳定: 按 importance(gain) 剪掉低贡献特征, 标签与执行不动"),
        ("feature_label", "switch_updn_arm",
         "IC 仍非正: 在已定义 UPDN 臂内换一组止盈/止损障碍, 不改其它轴"),
        ("feature_label", "feature_ic_screen",
         "IC 连续不达标: 候选先过单因子 IC 筛查, 淘汰无区分度特征"),
    ],
    "drawdown": [
        ("execution", "tighten_drawdown",
         "回撤劣于下限: 收紧 gate=0.90 / minhold=5 风控档, 单轴试"),
        ("execution", "tune_minhold",
         "回撤仍劣: 只调 minhold 一维, 观察换手与回撤的取舍"),
        ("execution", "tune_topn_gate",
         "回撤仍劣: 只调 topn/gate 一维, 不动特征与标签"),
    ],
    "excess": [
        ("execution", "tune_topn_gate",
         "IC 为正但扣费后超额未达: 只在 EXEC_GRID 内调 topn/gate, 不动特征"),
        ("execution", "tune_minhold",
         "超额仍不足: 只调 minhold 一维, 以更低换手摊薄成本"),
        ("hyperparam", "optuna_search",
         "执行参数已试: 转 #37 TPE 超参臂（val 段, 高先验候选优先）"),
    ],
    "stats": [
        ("stats", "cap_trial_budget",
         "DSR 未达目标: 统计不显著, 禁止加试验次数硬堆, 收紧每轮预算"),
        ("stats", "raise_sample_years",
         "DSR 仍低: 提高回测有效年数, 不新增无信息试验"),
    ],
    "other": [
        ("execution", "tune_topn_gate",
         "未归类失败: 先在 EXEC_GRID 内做一维执行参数试验"),
        ("hyperparam", "optuna_search",
         "执行参数已试: 转 #37 TPE 超参臂"),
        ("feature_label", "prune_low_importance",
         "仍失败: 按 importance(gain) 剪掉低贡献特征"),
    ],
    # issue #39 P2.1: 终判在 train/sim 阶段工程失败（此前只挂统计失败分支, 谱系永远空）
    "runtime": [
        ("execution", "reduce_load",
         "终判未产出结果: 先降并行/分批排除资源因素, 再让新候选进终判"),
        ("execution", "tune_topn_gate",
         "仍运行时失败: 回到执行参数一维试验, 拿到可复现结果再谈终判"),
    ],
}


def _diag_signal(fin: dict, row: dict) -> str:
    """把失败原因归到 issue #38 P0 归因表的一类（确定性, 供路由与谱系复用）"""
    fin = fin or {}
    row = row or {}
    if (fin.get("data_contract") == "red" or row.get("data_contract") == "red"
            or fin.get("data_gaps")):
        return "data"
    if fin.get("runtime_error") or row.get("runtime_error"):
        return "runtime"
    txt = " ".join(str(x) for x in (fin.get("fail_reasons") or []))
    if "Rank IC" in txt or "IC>0" in txt or "OOS IC" in txt:
        return "ic_negative"
    if "回撤" in txt:
        return "drawdown"
    if "超额" in txt or "日均" in txt:
        return "excess"
    dsr, tgt = fin.get("dsr_top1"), fin.get("dsr_target", 0.95)
    if dsr is not None and tgt is not None and dsr < tgt:
        return "stats"
    return "other"


def _diag_hypothesis(sig: str, axis: str, action: str, fin: dict, row: dict) -> str:
    """假设文本: 归因模板 + 本轮实际数值（便于人工复核, 不参与判定）"""
    fin, row = fin or {}, row or {}
    tpl = next((t for a, act, t in (_DIAG_ROUTES.get(sig) or _DIAG_ROUTES["other"])
                if a == axis and act == action), "")
    ctx = (f"（IC {fin.get('ic_mean')} · 回撤 {fin.get('max_drawdown')} · "
           f"超额 {fin.get('excess_annual')} · alpha {row.get('alpha_score')} · "
           f"DSR {fin.get('dsr_top1')}）")
    return f"{tpl}{ctx}"


def _diagnose(fin: dict, row: dict, history: list) -> tuple:
    """issue #38 P0: 确定性诊断路由器（纯函数: 无 IO、无随机、无时间）。

    fin     = 终判指标（含 fail_reasons; 可选 data_contract / dsr_top1）
    row     = 本轮 val 冠军实验行
    history = log["lineage"]（末条含 signal/axis/action; 已拉黑条目标 blacklisted）
    返回 (axis, action, hypothesis): axis 取 DIAG_AXES 单值, action 属该轴白名单。
    规则: 同一失败信号连续出现时顺延下一个动作; 已拉黑动作不再选。
    """
    sig = _diag_signal(fin, row)
    routes = list(_DIAG_ROUTES.get(sig) or _DIAG_ROUTES["other"])
    hist = [h for h in (history or []) if isinstance(h, dict)]
    black = {(h.get("axis"), h.get("action")) for h in hist if h.get("blacklisted")}
    pool = [(a, act) for a, act, _ in routes if (a, act) not in black] or \
           [(a, act) for a, act, _ in routes]
    axis, action = pool[0]
    last = hist[-1] if hist else {}
    if len(pool) > 1 and (last.get("signal") == sig
                          and last.get("axis") == axis
                          and last.get("action") == action):
        axis, action = pool[1]
    return axis, action, _diag_hypothesis(sig, axis, action, fin, row)


def _config_diff(row: dict, axis: str, action: str) -> dict:
    """谱系里的配置差异: 本轮实际配置 + 下一轮要动的轴/动作（单轴可归因）"""
    row = row or {}
    keys = ("label", "featset", "window", "up", "dn", "gate", "topn",
            "minhold", "buffer", "tp", "pos")
    return dict(axis=axis, action=action,
                before={k: row.get(k) for k in keys},
                after=f"下一轮按 {axis}:{action} 生成候选")


def _append_lineage(log: dict, fin: dict, row: dict, axis: str, action: str,
                    hypothesis: str, kind: str = "final_fail",
                    deferred: str = "") -> dict:
    """issue #38 P1: 每轮失败/延后追加一条谱系（与 experiments 同落 ml_tb_auto.json）"""
    hist = log.setdefault("lineage", [])
    fin, row = fin or {}, row or {}
    exps = log.get("experiments") or []
    dsr = log.get("dsr_pbo") or {}
    entry = dict(
        round=int(log.get("round") or len(exps)),
        parent_round=(hist[-1].get("round") if hist else None),
        axis=axis, action=action, hypothesis=hypothesis,
        signal=_diag_signal(fin, row), kind=kind,
        config_diff=_config_diff(row, axis, action),
        val_metrics=dict(alpha_score=row.get("alpha_score"),
                         ic_mean=fin.get("ic_mean", row.get("ic_mean")),
                         max_drawdown=fin.get("max_drawdown",
                                              row.get("max_drawdown")),
                         excess_annual=fin.get("excess_annual",
                                               row.get("excess_annual")),
                         wf_report=row.get("wf_report")),
        fail_reasons=list(fin.get("fail_reasons") or []),
        dsr_n=dsr.get("n_trials", len(exps)),
        dsr_top1=dsr.get("top1_dsr"),
        deferred_final=deferred,
        timestamp=time.strftime("%Y-%m-%d %H:%M:%S"))
    hist.append(entry)
    log["lineage"] = hist[-200:]       # 只留最近 200 条, 防自动日志无限膨胀
    return entry


def _update_blacklist(log: dict, axis: str, action: str,
                      n: int = DIAG_FAIL_STREAK) -> bool:
    """issue #38 P0 硬规则 3: 同一 (axis, action) 连续失败 n 次 → 拉黑并给末条打标"""
    hist = log.get("lineage") or []
    streak = 0
    for h in reversed(hist):
        if h.get("axis") == axis and h.get("action") == action:
            streak += 1
        else:
            break
    if streak < max(1, int(n)):
        return False
    bl = log.setdefault("blacklist", [])
    if not any(b.get("axis") == axis and b.get("action") == action for b in bl):
        bl.append(dict(axis=axis, action=action, streak=streak,
                       at=time.strftime("%Y-%m-%d %H:%M:%S")))
    if hist:
        hist[-1]["blacklisted"] = True
    return True


def _defer_final(log: dict, best: dict) -> str:
    """issue #38 P3: 终判前置只读准入（不消耗一次性留出段）。

    判据: val 冠军 max_drawdown < MAX_DD_FLOOR 且 alpha_score 未改善于上一轮
    终判候选 → 只记谱系与 deferred_final。不改任何终判门槛数值。
    返回延后原因; 空串表示放行。
    """
    best = best or {}
    dd, alpha = best.get("max_drawdown"), best.get("alpha_score")
    prev = log.get("final_candidate") or {}
    prev_alpha = prev.get("alpha_score")
    low_dd = dd is not None and dd < MAX_DD_FLOOR
    improved = prev_alpha is None or (alpha is not None and alpha > prev_alpha)
    log["final_candidate"] = dict(label=best.get("label"), alpha_score=alpha,
                                  max_drawdown=dd)
    if not (low_dd and not improved):
        log["defer_streak"] = 0
        return ""
    streak = int(log.get("defer_streak") or 0) + 1
    log["defer_streak"] = streak
    reason = (f"val 冠军回撤 {dd:.2%} 劣于下限 {MAX_DD_FLOOR:.0%} 且 alpha_score "
              f"{alpha} 未改善于上一轮终判候选 {prev_alpha}")
    log["deferred_final"] = dict(label=best.get("label"), reason=reason,
                                 streak=streak,
                                 at=time.strftime("%Y-%m-%d %H:%M:%S"))
    if streak >= DEFER_FINAL_STREAK:
        print(f"[warn] 终判已连续 {streak} 轮延后（阈值 {DEFER_FINAL_STREAK}）, "
              f"请检查路由器是否在空转: {reason}", flush=True)
    return reason


def _round_budget() -> int:
    """issue #38 P2: 每轮新增试验硬上限（默认 50, 至少 1）"""
    try:
        n = int(os.environ.get("ZT_ML_ROUND_TRIAL_BUDGET", "50"))
    except ValueError:
        n = 50
    return max(1, n)


def _round_rows(log: dict, cycle: int) -> int:
    """本轮已新增试验行数（只数主循环行; optuna 臂行 cycle=0 另算）"""
    return sum(1 for e in (log.get("experiments") or [])
               if int(e.get("cycle", 0) or 0) == int(cycle))


def _diag_axis(log: dict) -> tuple:
    """当前待执行的路由动作（终判失败/延后后写入 log["diagnose"]）"""
    d = log.get("diagnose") or {}
    return d.get("axis"), d.get("action")


def _quasi_random(items: list, cycle: int) -> list:
    """#37 未装 optuna 时的带 seed 准随机回退（确定性, 不依赖系统随机源）"""
    out = list(items)
    random.Random(38 * 1000 + int(cycle)).shuffle(out)
    return out


def _exec_hit(x: dict, action: str) -> bool:
    """执行轴候选命中: 与动作一致的执行档优先（EXEC_GRID 顺序内取首条 sim）"""
    sims = [s for s in (x.get("steps") or []) if s.get("kind") == "sim"]
    if not sims:
        return False
    cfg = sims[0].get("cfg") or {}
    if action == "tighten_drawdown":
        return cfg.get("gate") == 0.90 and cfg.get("minhold") == 5
    if action == "tune_minhold":
        return cfg.get("minhold") == 5
    if action == "tune_topn_gate":
        return cfg.get("gate") == 0.90
    return False


def _prioritize(planned: list, log: dict, cycle: int) -> list:
    """issue #38 P2: 路由器高先验候选优先(≤5) + 带 seed 准随机补充,
    补充部分做一层 SuccessiveHalving 粗筛（保留一半, 低潜力早淘汰）。

    只重排/粗筛候选, 不改训练/标签/执行口径; 数据/统计轴不产生新试验。
    """
    axis, action = _diag_axis(log)
    if not axis:
        return planned
    if axis == "data":
        return []                  # 数据轴: 阻断调参（先修同源与覆盖率）
    if axis not in ("feature_label", "execution", "hyperparam"):
        return planned             # 统计轴: 只靠每轮预算闸门(≤50), 不加试验硬堆
    head, rest = [], []
    for x in planned:
        lb = x.get("lb") or {}
        hit = (axis == "hyperparam"
               or (axis == "feature_label" and lb.get("featset") == "v3")
               or (axis == "execution" and _exec_hit(x, action)))
        (head if hit else rest).append(x)
    head = head[:DIAG_PRIORITY_MAX]
    filler = _quasi_random(rest, cycle)
    if len(filler) > 1:
        filler = filler[:max(1, len(filler) // 2)]
    return head + filler


def _trim_budget(batch: list, left: int) -> list:
    """issue #38 P2: 按「新增试验行数」截断批次（单配置 sim 数可超剩余预算时
    只跑前 left 条 sim; train/build 仍照常, 不产出实验行）"""
    out, n = [], 0
    for x in batch:
        k = sum(1 for s in (x.get("steps") or []) if s.get("kind") == "sim")
        if k == 0:
            out.append(x)
            continue
        if n + k > left:
            rest = left - n
            if rest > 0:
                y = dict(x)
                y["steps"] = ([s for s in x["steps"] if s.get("kind") != "sim"]
                              + [s for s in x["steps"]
                                 if s.get("kind") == "sim"][:rest])
                out.append(y)
                n += rest
            break
        out.append(x)
        n += k
    return out


def _fmt_daily(v) -> str:
    try:
        return f"{float(v) * 100:+.3f}%/日"
    except (TypeError, ValueError):
        return "-"


def _annual_equiv(m: dict):
    """统一成年化口径: 有日均收益则按复利折算, 否则用年化字段（旧结果）"""
    d = m.get("daily_mean_ret")
    if d is not None:
        try:
            return float((1.0 + float(d)) ** 252 - 1.0)
        except (TypeError, ValueError):
            pass
    a = m.get("annual_return")
    return float(a) if a is not None else None


def _champ_from(m: dict, file: str, label: str = "", selected_on: str = "holdout",
                sel_metrics: dict = None) -> dict:
    rec = dict(file=file, label=m.get("tag") or label, phase="holdout",
               selected_on=selected_on,
               selected_metrics=sel_metrics or {},
               annual_return=m.get("annual_return"),
               annual_equiv=_annual_equiv(m),
               daily_mean_ret=m.get("daily_mean_ret"),
               excess_annual=m.get("excess_annual"),
               excess_annual_ungated=m.get("excess_annual_ungated"),
               excess_annual_gated=m.get("excess_annual_gated"),
               ic_mean=m.get("ic_mean"), ic_pos_ratio=m.get("ic_pos_ratio"),
               alpha_score=m.get("alpha_score"),
               alpha_ic_mean=m.get("alpha_ic_mean"),
               alpha_ic_ir=m.get("alpha_ic_ir"),
               alpha_day_pos_ratio=m.get("alpha_day_pos_ratio"),
               decile_monotonic=m.get("decile_monotonic"),
               top5_excess=m.get("top5_excess"),
               top5_excess_mean=m.get("top5_excess_mean"),
               ls_spread=m.get("ls_spread"),
               max_drawdown=m.get("max_drawdown"),
               win_rate=m.get("win_rate"), trades=m.get("trades"),
               turnover_annual=m.get("turnover_annual"),
               exit_mode=m.get("exit_mode"), rotate=m.get("rotate"),
               tp_pct=m.get("tp_pct"),
               # issue #23 P0-3: 冠军记录同样带口径字段, 界面可同源校验
               cost=m.get("cost"), cost_source=m.get("cost_source"),
               fill_mode=m.get("fill_mode"),
               equity_file=m.get("equity_file"), trades_file=m.get("trades_file"),
               saved_at=time.strftime("%Y-%m-%d %H:%M:%S"))
    return rec


def _save_champion(champ: dict):
    tmp = CHAMPION + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(champ, f, ensure_ascii=False, indent=1)
    os.replace(tmp, CHAMPION)


def _consumed_tags() -> set:
    """读取 ml_tb_auto.json 里 holdout_consumed —— 留出段已被消耗过的标签集合。
    留出段是只检验一次的资源: 这些标签的结果不得再用于模型选择。"""
    try:
        with open(AUTO_LOG, encoding="utf-8") as f:
            d = json.load(f)
        return set(d.get("holdout_consumed") or [])
    except Exception:
        return set()


def _load_champion() -> dict:
    """读取冠军; 首次运行时从 val 段历史结果里挑最优（收益高、回撤浅）。
    冠军只能来自 val 段(训练区内)——留出段是只检验一次的终判对象,
    从留出段结果里选冠军 = 用测试集选模型, 乐观偏差随轮次累积。"""
    if os.path.exists(CHAMPION):
        try:
            with open(CHAMPION, encoding="utf-8") as f:
                cached = json.load(f)
            # 缓存来源必须是 val 段(训练区内)。holdout 段的冠军只允许被终判读一次,
            # 不得作为「模型选择结果」被复用 —— 旧版在 purge 泄漏下从 holdout 取 max
            # 产生的冠军(annual_equiv 虚高)会短路本函数, 让「只在 val 选冠军」失效。
            if cached.get("selected_on") == "val" or cached.get("phase") == "val":
                return cached
            print("[champion] 旧冠军来源不合规(selected_on!=val), 已作废重选",
                  flush=True)
        except Exception:
            pass
    best_alpha, best_fallback = None, None
    try:
        names = [n for n in os.listdir(OUT_DIR)
                 if n.startswith("ml_tb_result") and n.endswith(".json")]
    except OSError:
        return {}
    for n in names:
        path = os.path.join(OUT_DIR, n)
        try:
            with open(path, encoding="utf-8") as f:
                r = json.load(f)
        except Exception:
            continue
        if r.get("phase") != "val":        # 只在 val 段(训练区内)结果里选冠军;
            continue                        # holdout 段结果只允许被终判读一次,
                                           # 不得参与模型选择(用测试集选模型=乐观偏差)
        if (r.get("tag") or "") in _consumed_tags():
            continue                        # 留出段已被消耗过的标签, 不得再用于选冠军
        m = _metrics(r)
        if not m or m.get("trades") is None or m.get("max_drawdown") is None:
            continue
        ann = _annual_equiv(m)
        if ann is None:
            continue
        eg, eu = m.get("excess_annual_gated"), m.get("excess_annual_ungated")
        if eg is not None and eu is not None and (eg > 0) != (eu > 0):
            print(f"[warn] {n}: 门控口径超额 {eg:+.2%} 与未门控 {eu:+.2%} 符号相反, "
                  f"冠军记录同时保留两个值", flush=True)
        a = m.get("alpha_score")
        # tag 从原始结果 r 取: m 是 _metrics(r) 的产物, 不含 tag 字段,
        # 直接传 m 会让冠军记录的 label 变成空串
        rtag = r.get("tag") or ""
        # 选择标准: 复合 alpha 分数优先(有 overall 段的新结果);
        # 旧结果没有 alpha_score 时退回 (年化, 回撤), 且只在没有 alpha 候选时启用
        if a is not None:
            if (best_alpha is None
                    or (a, m["max_drawdown"]) > (best_alpha["alpha_score"],
                                                 best_alpha["max_drawdown"])):
                best_alpha = _champ_from(m, n, label=rtag, selected_on="val",
                                         sel_metrics=m)
        elif (best_fallback is None
              or (ann, m["max_drawdown"]) > (best_fallback["annual_equiv"],
                                             best_fallback["max_drawdown"])):
            best_fallback = _champ_from(m, n, label=rtag, selected_on="val",
                                        sel_metrics=m)
    best = best_alpha or best_fallback
    if best:
        _save_champion(best)
    return best or {}


def _dataset_files() -> list:
    try:
        names = os.listdir(OUT_DIR)
    except OSError:
        return []
    return [os.path.join(OUT_DIR, n) for n in names
            if n.startswith(("ml_tb_dataset", "ml_tb_lbl"))
            and n.endswith(".parquet")]


def _feat_files() -> list:
    """特征底座文件(issue #30): ml_tb_feat_<featset>.parquet"""
    try:
        names = os.listdir(OUT_DIR)
    except OSError:
        return []
    return [os.path.join(OUT_DIR, n) for n in names
            if n.startswith("ml_tb_feat_") and n.endswith(".parquet")]


def _referenced_bases() -> set:
    """仍被任一窄标签 meta 引用的底座路径集合(issue #30 引用计数保护)"""
    refs = set()
    for p in _dataset_files():
        if not os.path.basename(p).startswith("ml_tb_lbl_"):
            continue
        try:
            with open(p.replace(".parquet", ".meta.json"), encoding="utf-8") as f:
                base = json.load(f).get("base") or ""
        except Exception:
            continue          # meta 缺失的窄标签不构成引用, 清理时可删
        if base:
            refs.add(os.path.join(OUT_DIR, base))
    return refs


def _is_cont_redundant(path: str) -> bool:
    """旧版 cont 数据集命名含 up/dn(ml_tb_dataset_w20_u10_d6_cont_v2.parquet),
    内容与 canonical 版(w20_cont_v2)完全相同 → 属 6 倍冗余副本, 清理时优先删"""
    base = os.path.basename(path)
    return bool(re.match(r"ml_tb_dataset_w\d+_u\d+_d\d+_cont_", base))


def _cleanup_datasets(keep_paths: set, low_gb: float = None, target_gb: float = None):
    """磁盘紧张时清理旧数据集(只删 parquet + meta), 返回 (删除文件数, 释放GB)。
    顺序: ① keep_paths 与最新 2 个永不删; ② 优先删 cont 模式的 up/dn 冗余副本
    (内容与 canonical 相同, 删了零损失); ③ 其余按修改时间从旧到新删, 够 target_gb 即停。
    issue #30 拆层: 清理对象扩展到窄标签; 底座按引用计数保护——仍被任一窄标签
    meta 或冠军依赖引用的底座不删; 无引用的底座在窄标签/宽表清完后才可删。
    阈值可由 ZT_ML_DISK_LOW_GB / ZT_ML_DISK_TARGET_GB 覆盖(默认 6/8 GB)"""
    low_gb = DISK_LOW_GB if low_gb is None else low_gb
    target_gb = DISK_TARGET_GB if target_gb is None else target_gb
    try:
        free = shutil.disk_usage(OUT_DIR).free / 1024 ** 3
    except OSError:
        return 0, 0.0
    if free >= low_gb:
        return 0, 0.0
    files = sorted(_dataset_files(), key=os.path.getmtime)
    bases = sorted(_feat_files(), key=os.path.getmtime)
    # 冠军依赖: 宽表路径(旧口径) + 拆层路径(窄标签及其引用的底座经 _referenced_bases 保护)
    champ = _champ_dataset(_load_champion_safe())
    protected = set(keep_paths) | set(files[-2:]) | _referenced_bases()
    if champ:
        protected.add(champ)
        champ_lbl = champ.replace("ml_tb_dataset", "ml_tb_lbl")
        if os.path.exists(champ_lbl):
            protected.add(champ_lbl)
    # 冗余副本优先(组内仍按时间旧→新), 其余其次; 底座最后(无引用才可删)
    order = ([p for p in files if _is_cont_redundant(p)]
             + [p for p in files if not _is_cont_redundant(p)]
             + [p for p in bases if p not in protected])
    deleted, freed = 0, 0.0
    for p in order:
        if p in protected or not os.path.exists(p):
            continue
        try:
            size = os.path.getsize(p)
            os.remove(p)
            meta = p.replace(".parquet", ".meta.json")
            if os.path.exists(meta):
                os.remove(meta)
            deleted += 1
            freed += size / 1024 ** 3
            kind = ("冗余" if _is_cont_redundant(p) else
                    "底座" if p in bases else "旧")
            print(f"[cleanup] 删除{kind}数据集 "
                  f"{os.path.basename(p)} ({size / 1024 ** 3:.2f}GB)", flush=True)
        except OSError:
            continue
        if shutil.disk_usage(OUT_DIR).free / 1024 ** 3 >= target_gb:
            break
    if deleted:
        print(f"[cleanup] 共删 {deleted} 个文件, 释放 {freed:.2f}GB", flush=True)
    return deleted, round(freed, 2)


def _load_champion_safe() -> dict:
    try:
        with open(CHAMPION, encoding="utf-8") as f:
            return json.load(f)
    except Exception:
        return {}


def _champ_dataset(champ: dict) -> str:
    f = (champ or {}).get("file") or ""
    if not (f.startswith("ml_tb_result") and f.endswith(".json")):
        return ""
    tag = f[len("ml_tb_result"):-len(".json")].lstrip("_")
    if not tag:
        return os.path.join(OUT_DIR, "ml_tb_dataset.parquet")
    try:
        return _dataset_path(_lb_from_tag(tag))   # 按 _data_tag 映射:
    except (IndexError, ValueError):              # cont 冠军 → canonical 路径
        return os.path.join(OUT_DIR, f"ml_tb_dataset_{tag}.parquet")


def _load_log() -> dict:
    if not os.path.exists(AUTO_LOG):
        return {}
    try:
        with open(AUTO_LOG, encoding="utf-8") as f:
            return json.load(f)
    except Exception:
        return {}


def _pid_is_auto(pid: int) -> bool:
    """pid 是否真的是本自动循环进程 (单实例锁的二次校验)

    只看 pid 存活会误判: 容器重启后 PID 空间重置, 锁文件里的旧 pid 很容易被
    update_worker 之类的进程复用, 新实例就会误以为"已有实例在跑"而永久停摆
    (2026-12-22 实证: pid 12 = update_worker.py, 循环停摆 3 小时)。
    """
    if not sys.platform.startswith("linux"):
        return True          # 非 Linux 无 /proc, 退回旧行为(仅判存活)
    try:
        with open(f"/proc/{pid}/cmdline", "rb") as f:
            cmd = f.read().decode("utf-8", "replace")
    except OSError:
        return False         # 命令行读不到: 视为非本进程, 允许接管(宁可重启也不静默停摆)
    return "zt_ml_auto" in cmd.replace("\0", " ")


def _lock() -> bool:
    """单实例锁: 已有「真正的」自动循环进程存活则拒绝启动"""
    try:
        if os.path.exists(LOCK):
            try:
                pid = int(open(LOCK).read().strip() or 0)
            except (OSError, ValueError):
                pid = 0
            if pid and pid != os.getpid():
                try:
                    os.kill(pid, 0)
                except OSError:
                    pass                 # 进程已不存在 → 陈旧锁, 接管
                else:
                    if _pid_is_auto(pid):
                        return False     # pid 存活且确是自动循环 → 尊重单实例
        with open(LOCK, "w") as f:
            f.write(str(os.getpid()))
        return True
    except OSError:
        return True


def _unlock():
    try:
        if os.path.exists(LOCK):
            with open(LOCK) as f:
                if f.read().strip() == str(os.getpid()):
                    os.remove(LOCK)
    except OSError:
        pass


def _paused() -> bool:
    """暂停标志存在 → 本轮跑完当前配置后退出循环"""
    return os.path.exists(PAUSE_FLAG)


def _rotate_log(path: str = None, max_bytes: int = None, keep: int = None) -> int:
    """issue #23 P2.3: 按大小轮转日志 ml_auto.log → .1 → … → .keep(最旧删除)。
    批次边界与每次子进程启动前调用(issue #30 加强); 返回是否执行了轮转(1/0)。"""
    path = path or AUTO_STDOUT
    max_bytes = LOG_MAX_BYTES if max_bytes is None else max_bytes
    keep = LOG_KEEP if keep is None else keep
    try:
        if os.path.getsize(path) < max_bytes:
            return 0
    except OSError:
        return 0
    try:
        oldest = f"{path}.{keep}"
        if os.path.exists(oldest):
            os.remove(oldest)
        for i in range(keep - 1, 0, -1):
            src, dst = f"{path}.{i}", f"{path}.{i + 1}"
            if os.path.exists(src):
                os.replace(src, dst)
        os.replace(path, f"{path}.1")
        print(f"[log] {os.path.basename(path)} 超过 {max_bytes / 1024 ** 2:.0f}MB, "
              f"已轮转(保留 {keep} 份)", flush=True)
        return 1
    except OSError:
        return 0


def _mark_paused(log: dict) -> None:
    """把暂停状态写进状态文件, 界面可见"""
    log["status"] = "paused"
    log["message"] = "已手动暂停 (ml_tb_paused 标志存在), 删除该文件即恢复"
    _save(log)
    print("[pause] " + log["message"], flush=True)


def _tried_keys(log: dict) -> set:
    keys = set()
    for e in log.get("experiments") or []:
        try:
            keys.add(f"{e['label']}|{float(e['gate']):.2f}|{int(e['topn'])}"
                     f"|{int(e['minhold'])}|{int(e['buffer'])}|{float(e.get('tp', 0)):.2f}")
        except (KeyError, TypeError, ValueError):
            continue
    return keys


def _mark_passed(log: dict, final: dict):
    log["status"] = "passed"
    log["production_ready"] = True
    log["message"] = (f"终判达标: 超额 {final.get('excess_annual'):+.2%} · "
                      f"IC {final.get('ic_mean'):+.4f} · 回撤 {final.get('max_drawdown'):+.2%} "
                      f"(模式 {TARGET_MODE})")
    _save(log)
    with open(TARGET_FLAG, "w", encoding="utf-8") as f:
        json.dump(dict(reached_at=time.strftime("%Y-%m-%d %H:%M:%S"),
                       target_mode=TARGET_MODE,
                       target_excess=TARGET_EXCESS, target_ic=TARGET_IC,
                       max_dd_floor=MAX_DD_FLOOR, final=final), f,
                  ensure_ascii=False, indent=1)
    print("\n[passed] " + log["message"], flush=True)


def _ensure_data() -> dict:
    """issue #13 改动一: 研究循环启动前按「涨停事件研究」声明查库补数。

    闭环: 启动前查库 → 事件四表(toplist/forecast/express/suspend)任一为空
    则触发 backfill_ann 补齐 → 补齐后再进入数据集构建。与 update_worker 的
    盘后增量是两条并列路径, 不可互替（启动判断兜底 + 盘后日常增量）。
    - ann 分支写入 zt_backfill.DB_PATH（随 ZT_DB_PATH 落研究库）,
      与 build 读的事件表同库;
    - daily_bar 分支检查的是 data_store(stock.db, 固定路径)的行情覆盖, 而研究
      行情由 zt_backfill 在研究库自建自维护 (zt_daily_bar), 故 symbols 传空,
      避免研究循环启动时误触生产库全市场下载;
    - 容错: 判断/补数失败只记警告, 不阻塞研究循环（缺事件数据时 build 的
      事件特征覆盖率日志会显式暴露）。
    """
    try:
        import data_manager
        r = data_manager.ensure_for_strategy(
            STRATEGY_NAME, [], RESEARCH_START, time.strftime("%Y-%m-%d"))
        print(f"[ensure] 启动前数据判断: {r}", flush=True)
        return r
    except Exception as e:
        print(f"[warn] 启动前数据判断失败, 不阻塞研究循环: "
              f"{type(e).__name__}: {e}", flush=True)
        return {"ok": False, "error": f"{type(e).__name__}: {e}"}


def main(plan_only: bool = False, rebuild: bool = False, once: bool = False,
         max_configs: int = 0, optuna: bool = False):
    if plan_only:
        print(f"目标模式 {TARGET_MODE}: "
              + (f"日均净收益 >= {TARGET_DAILY * 100:.2f}%/日"
                 if TARGET_MODE == "daily" else
                 f"扣费后年化超额 >= {TARGET_EXCESS:.0%} · IC 均值 >= {TARGET_IC:.2f}"
                 f"(IC>0 年份 >=60%) · 回撤 >= {MAX_DD_FLOOR:.0%}"))
        print(f"达标须多指标同时满足; 目标仓位 {POS * 100:.0f}%, val 段占比 "
              f"{VAL_RATIO * 100:.0f}%, 留出段只终判一次")
        pool = list(configs(1))
        for lb in pool:
            print(f"  {_tag(lb)}: up {lb['up']:.0%} / dn {lb['dn']:.0%} / "
                  f"窗口 {lb['window']} 日 / {lb['label']} / {lb['featset']}")
        print(f"\n每轮 {len(pool)} 个标签配置 × {len(EXEC_GRID)} 组执行参数; "
              f"未达标自动进入下一轮（阈值微调）")
        return

    if not _lock():
        print("[skip] 已有自动循环进程在运行", flush=True)
        return
    try:
        if os.path.exists(TARGET_FLAG):
            print("[done] 目标已达成, 不再启动", flush=True)
            return
        # issue #39 P1: 暂停标志只拦常驻主循环; --optuna 是显式请求的一次性臂,
        # 演练窗口内主循环在睡、由演练独占锁与 CPU
        if _paused() and not optuna:
            print("[pause] 暂停标志存在, 不启动", flush=True)
            return
        log = _load_log()
        if log.get("status") == "passed":
            print("[done] 目标已达成, 不再启动", flush=True)
            return
        champ = _load_champion()
        log.update(status="running", mode="research", target_mode=TARGET_MODE,
                   target_excess=TARGET_EXCESS, target_ic=TARGET_IC,
                   max_dd_floor=MAX_DD_FLOOR, target_daily=TARGET_DAILY,
                   champion=champ or None, production_ready=False,
                   started_at=log.get("started_at") or time.strftime("%Y-%m-%d %H:%M:%S"),
                   experiments=log.get("experiments") or [],
                   finalized=log.get("finalized") or [],
                   message="")     # issue #28: 重启清掉上轮 message 残留
        if not log.get("best"):
            log["best"] = None
        _save(log)
        if champ:
            print(f"[champion] 保留 {champ.get('file')} · 年化 "
                  f"{champ.get('annual_return', 0):+.2%} · 回撤 "
                  f"{champ.get('max_drawdown', 0):+.2%}", flush=True)

        # issue #37 P1: 超参搜索臂（默认关闭; 独立实验, 不参与 best/冠军/终判）
        n_opt = _optuna_trials(optuna)
        if n_opt:
            print(f"[optuna] 超参搜索臂启动: {n_opt} trials · "
                  f"配置 {_tag(_optuna_base_lb(champ, log))}", flush=True)
            _optuna_arm(log, _optuna_base_lb(champ, log), n_opt)
            print("[optuna] 超参搜索臂结束", flush=True)
            return

        # issue #13 改动一: 判断必须在特征构建之前 —— 启动前按策略声明查库,
        # 事件表缺失先补齐再进入配置循环（失败不阻塞, 结果落 log 界面可见）
        log["ensure"] = _ensure_data()
        _save(log)

        tried = _tried_keys(log)
        best = log.get("best")
        finalized = set(log.get("finalized") or [])
        cycle = int(log.get("cycle") or 1)
        t0 = time.time()
        limit = 1 if once else (max_configs or
                                int(os.environ.get("ZT_ML_AUTO_MAX_CONFIGS", "0") or 0))
        done_cfgs = 0

        while True:
            if _paused():
                _mark_paused(log)
                return
            # issue #23 P2.3: 批次边界轮转 ml_auto.log, 防重演 5.3GB 磁盘告警
            _rotate_log()
            # issue #38 P2: 试验预算闸门 + 路由动作接线（数据红灯阻断调参;
            # 统计轴不再新增试验; 超参轴交给 #37 TPE 臂, 严禁接在终判回路上）
            _budget = _round_budget()
            _axis, _action = _diag_axis(log)
            _left = _budget - _round_rows(log, cycle)
            if _axis == "hyperparam" and _left > 0:
                _n_h = min(_left, _optuna_trials(True))
                print(f"[route] 诊断轴 hyperparam:{_action} → #37 超参臂 "
                      f"{_n_h} trials", flush=True)
                _optuna_arm(log, _optuna_base_lb(champ, log), _n_h)
                log["diagnose"] = {}
                cycle += 1
                log["cycle"] = cycle
                _save(log)
                continue
            if _axis == "data":
                log["message"] = "数据契约红灯: 阻断调参, 先修同源与覆盖率"
                log["diagnose"] = {}   # 阻断一次即记账, 修好前不重复刷屏
                _save(log)
                print(f"[route] {log['message']}", flush=True)
                time.sleep(60)
                continue
            # ---- issue #22 T2: 收集本周期待跑配置（同 tag 去重）→ 磁盘 gate → P 路并行 ----
            planned, seen = [], set()
            for lb in configs(cycle):
                tag = _tag(lb)
                if tag in finalized or tag in seen:
                    continue      # 同 tag 去重: 池内同一 tag 同时只有一个任务(R5)
                seen.add(tag)
                res0 = _read(tag)
                if res0 and res0.get("phase") not in ("wf",):
                    # issue #10: 主评估已切 walk-forward。旧 val 结果的配置不再用
                    # 新 pos 网格重刷——180 配置 × 16 键的过时重刷要花数天,
                    # 且 val 口径结果与新 wf 口径不可比, 会污染实验表;
                    # 这些配置的历史行保留, 新评估只在 wf 口径上进行。
                    continue
                if all(f"{tag}|{_exec_key(c)}" in tried for c in EXEC_GRID):
                    continue
                steps, data, needs_build = _plan_steps(lb, tag, rebuild, tried)
                planned.append(dict(lb=lb, tag=tag, data=data, steps=steps,
                                    needs_build=needs_build))
            # issue #38 P2: 路由器高先验候选优先 + 准随机补充/SH 粗筛（只重排不删口径）
            planned = _prioritize(planned, log, cycle)
            # build 前磁盘保护: 剩余 < DISK_LOW_GB 先清理(cont 冗余副本优先),
            # 清理统计写进 log。issue #21 R1: 先清理后并行, 作为编排前置门
            if any(x["needs_build"] for x in planned):
                n_del, gb_freed = _cleanup_datasets(
                    {x["data"] for x in planned if x["needs_build"]}
                    | {_champ_dataset(champ)})
                if n_del:
                    log["disk_cleanup"] = dict(files=n_del, freed_gb=gb_freed,
                                               at=time.strftime("%Y-%m-%d %H:%M:%S"))
                    _save(log)
            # issue #22 T0 磁盘 gate: 低于阈值禁止启动需重建数据集的配置（延后重试）
            free = _disk_free_gb()
            batch, disk_blocked = [], 0
            for x in planned:
                if _disk_gate(x["needs_build"], free):
                    disk_blocked += 1
                    print(f"[disk] 余量 {free:.2f}GB < 阈值 {DISK_LOW_GB:.1f}GB, "
                          f"延后 {x['tag']}（不启动数据集重建）", flush=True)
                    continue
                batch.append(x)
            if limit:
                batch = batch[:max(0, limit - done_cfgs)]
            # issue #38 P2: 每轮新增试验行数 ≤ ROUND_TRIAL_BUDGET（预算耗尽即收口到终判）
            if _left <= 0:
                batch = []
            else:
                batch = _trim_budget(batch, _left)

            if not batch:
                if disk_blocked:
                    print(f"[disk] {disk_blocked} 个配置因磁盘不足延后, 60s 后重试",
                          flush=True)
                    time.sleep(60)
                    continue          # 批次不推进 cycle, 等磁盘腾出后重试
                if limit and done_cfgs >= limit:
                    log["message"] = (f"已完成 {done_cfgs} 个标签配置（调试模式），退出；"
                                      f"最优 {_fmt_daily(best.get('daily_mean_ret')) if best else '-'}")
                    _save(log)
                    print("[done] " + log["message"], flush=True)
                    return
                # 一轮配置池跑完: 对本轮最优做一次 75/25 终判(留出段只在此被检验,
                # 不再以不可达的 1%/日 为唯一触发条件), 之后进入下一批
                if best and best["label"] not in finalized:
                    lb_best = _lb_from_tag(best["label"])
                    _st = _final_judge(log, lb_best, best, champ)
                    champ = log.get("champion") or champ
                    # issue #39 P0.4: 只有终态才写 finalized; 前置门槛延后(deferred)
                    # 的标签保留候选权, 条件改善后仍可进终判
                    if _st != "deferred":
                        finalized.add(best["label"])
                        log["finalized"] = sorted(finalized)
                    _save(log)
                cycle += 1
                log["cycle"] = cycle
                log["message"] = f"批次 {cycle} · 扩展新标签/特征组合"
                _save(log)
                print(f"[cycle] 进入批次 {cycle}", flush=True)
                print(f"[running] 仍在探索, 已试 {len(tried)} 组, "
                      f"最优 {_fmt_daily(best.get('daily_mean_ret')) if best else '-'}",
                      flush=True)
                time.sleep(2)
                continue

            log["status"] = "running"
            log["cycle"] = cycle
            # P/threads 来自 env_probe（issue #22 T2）; ZT_ML_AUTO_ENV=0 → (1,8)
            # 完全回退旧串行行为（池内 p=1 即逐配置阻塞执行）
            # issue #43 Step2.1: 单 worker 内存预算可配; 实测 train 15.23GB /
            # sim 3.68GB(列裁剪+面板缓存后), 默认按最重 worker 校准为 15.5
            # （旧 4.5 低估 train, 并发同时进 train 段会 OOM → rc=-9 根因）
            p, threads = _env_plan(mem_per_worker_gb=MEM_PER_WORKER_GB,
                                   want_n=min(len(batch), PARALLEL_MAX))
            prof = _env_probe()
            try:                      # R7 防御: 记录本批数据集口径版本（当前恒单源）
                from research.zt_ml_tb.config import LABEL_LOGIC_VER as _lver
            except Exception:
                _lver = "?"
            print(f"[batch] 批次 {cycle} · {len(batch)} 配置 · P={p} threads={threads} · "
                  f"cores={prof['cores_logical']} load1={prof['load1']:.1f} "
                  f"mem_avail={prof['mem_avail_gb']:.1f}GB disk_free={free:.2f}GB "
                  f"LABEL_LOGIC_VER={_lver}", flush=True)
            best, done_cfgs, hit_pause = _pool_run(
                batch, p, threads, log, tried, best, cycle, limit, done_cfgs)
            champ = log.get("champion") or champ
            if log.get("status") == "passed":
                return
            if hit_pause:
                _mark_paused(log)
                return
            if limit and done_cfgs >= limit:
                log["message"] = (f"已完成 {done_cfgs} 个标签配置（调试模式），退出；"
                                  f"最优 {_fmt_daily(best.get('daily_mean_ret')) if best else '-'}")
                _save(log)
                print("[done] " + log["message"], flush=True)
                return
            # 批后终判（旧逐配置判定, 并行化后统一在批尾; 留出段仍只终判一次）
            if best and _judge(best)[0] and best["label"] not in finalized:
                lb_best = _lb_from_tag(best["label"])
                _st = _final_judge(log, lb_best, best, champ)
                champ = log.get("champion") or champ
                if log.get("status") == "passed":
                    return
                if _st != "deferred":     # issue #39 P0.4: 延后不锁定候选
                    finalized.add(best["label"])
                    log["finalized"] = sorted(finalized)
                _save(log)
            cycle += 1
            log["cycle"] = cycle
            _save(log)
            print(f"[running] 仍在探索, 已试 {len(tried)} 组, "
                  f"最优 {_fmt_daily(best.get('daily_mean_ret')) if best else '-'}",
                  flush=True)
            time.sleep(2)

        print(f"用时 {(time.time() - t0) / 60:.1f} 分钟", flush=True)
    finally:
        _unlock()


def _promote(lb: dict, tag: str, fin: dict | None = None):
    """终判通过 → 按生产契约晋升生产模型 (全自动化, 零人工)。
    issue #32: 把终判证据写进生产 meta, 事后可区分自动终判晋升与手工绕过。
    失败不影响研究循环: 生产模型保持不变, 只记日志。"""
    try:
        import prod_export
        champ = {"label": tag, "selected_on": "val", "phase": "val",
                 "file": os.path.basename(_dataset_path(lb))}
        fj = None
        if fin:
            fj = dict(passed=fin.get("passed"),
                      fail_reasons=fin.get("fail_reasons") or [],
                      judge_at=time.strftime("%Y-%m-%d %H:%M:%S"),
                      holdout_file=f"ml_tb_result_{tag}.json",
                      annual_equiv=fin.get("annual_equiv"),
                      excess_annual=fin.get("excess_annual"),
                      max_drawdown=fin.get("max_drawdown"))
        s = prod_export.export(champ=champ, promote_source="auto_final_judge",
                               final_judge=fj)
        print(f"[promote] 冠军 {tag} 已晋升生产模型: "
              f"特征 {s['features_kept']}/{s['features_in']}", flush=True)
    except Exception as e:
        print(f"[promote] 晋升失败, 生产模型保持不变: {e}", flush=True)


def _result_writable(tag: str) -> bool:
    """终判结果文件能否落盘: 目录可写 + 能在目标路径建/删探针文件"""
    try:
        os.makedirs(OUT_DIR, exist_ok=True)
        probe = os.path.join(OUT_DIR, f"ml_tb_result_{tag}.json.probe")
        with open(probe, "w", encoding="utf-8") as f:
            f.write("ok")
        os.remove(probe)
        return True
    except OSError:
        return False


def _final_preflight(best: dict) -> str:
    """issue #39 P0.3: 终判前置工程健康门槛（不消耗留出段）。

    三判据: 磁盘余量 ≥ FINAL_MIN_DISK_GB、结果文件可写、train 输入非空。
    返回空串=放行; 非空为具体原因（写进谱系 deferred_final）。
    """
    best = best or {}
    free = _disk_free_gb()
    if free < FINAL_MIN_DISK_GB:
        return (f"磁盘余量 {free:.1f}G < 门槛 {FINAL_MIN_DISK_GB:.1f}G")
    tag = best.get("label") or ""
    if not _result_writable(tag):
        return f"结果文件不可写: {OUT_DIR}/ml_tb_result_{tag}.json"
    data = best.get("data") or ""
    if data and not (os.path.exists(data) and os.path.getsize(data) > 0):
        return f"train 输入不存在或为空: {data}"
    return ""


def _log_mark() -> int:
    """记录 ml_auto.log 当前字节数, 供子进程失败时截取本步 traceback 尾巴"""
    try:
        return os.path.getsize(AUTO_STDOUT)
    except OSError:
        return 0


def _log_tail_from(mark: int, max_lines: int = 60) -> str:
    """取 mark 之后的日志尾巴（若期间被轮转则从头取）, 用于把 traceback 落进
    final_cache.failed —— 2026-12-13 事故的 traceback 就因日志轮转永久丢失。"""
    try:
        size = os.path.getsize(AUTO_STDOUT)
    except OSError:
        return ""
    start = 0 if size < mark else mark
    try:
        with open(AUTO_STDOUT, "r", encoding="utf-8", errors="replace") as f:
            f.seek(start)
            txt = f.read()
    except OSError:
        return ""
    return "\n".join(txt.splitlines()[-max_lines:]).strip()


def _record_final_fail(log: dict, best: dict, stage: str, err: str) -> None:
    """issue #39 P0.1/P2.1: 终判工程失败记账（train/sim 阶段）。

    - 不伪造 log["final"]（保留 None, 由监控页红色告警暴露三态不一致）;
    - final_cache[tag] 写 failed 记录并保留错误尾巴, 供人工复核;
    - 同一失败事件同时驱动 diagnose/lineage/blacklist, 补上 train 失败分支。
    """
    tag = best.get("label") or ""
    cache = log.setdefault("final_cache", {})
    stage_cn = "训练" if stage == "train" else "模拟"
    cache[tag] = dict(label=tag, failed=True, stage=stage,
                      at=time.strftime("%Y-%m-%d %H:%M:%S"),
                      error_tail=(err or "")[-4000:])
    log["final"] = None
    log["last_error"] = f"终判{stage_cn}失败: {tag}"
    fin = dict(best, fail_reasons=[f"终判{stage_cn}阶段工程失败"], runtime_error=stage)
    axis, action, hyp = _diagnose(fin, best, log.get("lineage"))
    _append_lineage(log, fin, best, axis, action, hyp, kind="final_error")
    _update_blacklist(log, axis, action)
    log["diagnose"] = dict(axis=axis, action=action, hypothesis=hyp,
                           at=time.strftime("%Y-%m-%d %H:%M:%S"))
    log["status"] = "running"
    log["message"] = log["last_error"]
    _save(log)
    print(f"[error] {log['last_error']}（已记 final_cache.failed, 不再重判该标签）",
          flush=True)
    print(f"[route] 下一轴 {axis}:{action} — {hyp}", flush=True)


def _final_judge(log: dict, lb: dict, best: dict, champ: dict):
    """val 达标后跑一次 75/25 终判(留出段); 通过且超越冠军才算真正达标。
    同一份 log 里同一标签只允许执行一次: 重复执行读缓存, reused=true, 不重算。
    留出段是"只检验一次"的资源: 已消耗过的标签记入 log['holdout_consumed'],
    后续任何冠军选取逻辑都必须跳过这些标签。

    返回值（issue #39 P0.4: 决定调用方是否把该标签写进 finalized）:
      "reused"/"judged"/"error" = 终态, 该标签不再进终判;
      "deferred" = 前置门槛未过, 不消耗留出段, 条件改善后仍可重试。"""
    tag = best["label"]
    cache = log.setdefault("final_cache", {})
    consumed = log.setdefault("holdout_consumed", [])
    # issue #41: 门禁拒绝的候选不消耗一次性留出段 (L2 纪律: 只对通过门禁的
    # 最终配置做 holdout 终判), 留谱系后按 deferred 处理。
    gate_rej = _gate_reject_reason(best or {})
    if gate_rej:
        fin_g = dict(best)
        fin_g["fail_reasons"] = [f"成本换手门禁: {gate_rej}"]
        axis, action, hyp = _diagnose(fin_g, best, log.get("lineage"))
        _append_lineage(log, fin_g, best, axis, action, hyp,
                        kind="deferred_final", deferred=f"gate: {gate_rej}")
        _update_blacklist(log, axis, action)
        log["status"] = "running"
        log["message"] = f"终判延后（门禁拒绝, 不消耗留出段）: {gate_rej}"
        _save(log)
        print(f"[defer] {log['message']}", flush=True)
        return "deferred"
    if tag in cache:
        fin = dict(cache[tag])
        if fin.get("failed"):
            print(f"[final] 终判缓存为失败记录, 不重算: {tag} "
                  f"(stage={fin.get('stage')})", flush=True)
            log["final"] = None
            return "error"
        fin["reused"] = True
        log["final"] = fin
        print(f"[final] 终判缓存命中 {tag} (reused=true, 不重算): "
              f"超额 {fin.get('excess_annual')}", flush=True)
        if fin.get("passed"):
            _mark_passed(log, fin)
        return "reused"
    # issue #38 P3: 终判前置只读准入 —— 明显不合格的 val 冠军不消耗一次性留出段
    defer = _defer_final(log, best)
    if defer:
        fin_d = dict(best)
        _ok_d, reasons_d = _judge(fin_d)
        fin_d["fail_reasons"] = reasons_d
        axis, action, hyp = _diagnose(fin_d, best, log.get("lineage"))
        _append_lineage(log, fin_d, best, axis, action, hyp,
                        kind="deferred_final", deferred=defer)
        _update_blacklist(log, axis, action)
        log["diagnose"] = dict(axis=axis, action=action, hypothesis=hyp,
                               at=time.strftime("%Y-%m-%d %H:%M:%S"))
        log["status"] = "running"
        log["message"] = f"终判延后（不消耗留出段）: {defer}"
        _save(log)
        print(f"[defer] {log['message']}", flush=True)
        print(f"[route] 下一轴 {axis}:{action} — {hyp}", flush=True)
        return "deferred"
    # issue #39 P0.3: 工程健康门槛（磁盘/落盘/输入）—— 过不了就不消耗留出段
    pre = _final_preflight(best)
    if pre:
        fin_p = dict(best)
        _ok_p, reasons_p = _judge(fin_p)
        fin_p["fail_reasons"] = reasons_p
        axis, action, hyp = _diagnose(fin_p, best, log.get("lineage"))
        _append_lineage(log, fin_p, best, axis, action, hyp,
                        kind="deferred_final", deferred=pre)
        _update_blacklist(log, axis, action)
        log["diagnose"] = dict(axis=axis, action=action, hypothesis=hyp,
                               at=time.strftime("%Y-%m-%d %H:%M:%S"))
        log["status"] = "running"
        log["message"] = f"终判前置体检未过（不消耗留出段）: {pre}"
        _save(log)
        print(f"[defer] {log['message']}", flush=True)
        print(f"[route] 下一轴 {axis}:{action} — {hyp}", flush=True)
        return "deferred"
    print(f"\n[final] 75/25 终判: {tag} · 模式 {TARGET_MODE}", flush=True)
    log["status"] = "running"
    log["message"] = f"终判 75/25: {tag}"
    # 标记留出段已被本标签消耗: 即使本次训练失败, 也不允许再用这个标签重跑终判
    if tag not in consumed:
        consumed.append(tag)
    _save(log)
    env = _env_for(lb, ZT_ML_PHASE="holdout")
    if best.get("data"):
        env["ZT_ML_DATA"] = best["data"]
    mark = _log_mark()
    if _run(["holdout"], env) != 0:
        _record_final_fail(log, best, "train", _log_tail_from(mark))
        return "error"
    env.update(ZT_ML_TOPN=best["topn"], ZT_ML_GATE=best["gate"],
               ZT_ML_MINHOLD=best["minhold"], ZT_ML_BUFFER=best["buffer"],
               ZT_ML_POS=(best.get("pos") or POS),   # issue #10: 复用冠军胜出的 pos 档位
               ZT_ML_EXIT=best.get("exit_mode", EXIT_MODE),
               ZT_ML_ROTATE=int(best.get("rotate", int(ROTATE))),
               ZT_ML_TP=best.get("tp", TP),
               ZT_ML_FILL_MODE=best.get("fill_mode", FILL_MODE),
               ZT_ML_LIMIT_FILTER=int(LIMIT_FILTER))
    mark = _log_mark()
    if _run(["sim"], env) != 0:
        _record_final_fail(log, best, "sim", _log_tail_from(mark))
        return "error"
    fin = _metrics(_read(tag))
    fin["label"] = tag
    fin["is_champion"] = False
    # issue #38 P0: 终判指标带上 DSR 口径, 供「统计未达标」归因（只读, 不参与 _judge）
    _dsr_log = log.get("dsr_pbo") or {}
    fin["dsr_n"] = _dsr_log.get("n_trials")
    fin["dsr_top1"] = _dsr_log.get("top1_dsr")
    fin["dsr_target"] = 0.95
    fin_ann = _annual_equiv(fin)
    fin["annual_equiv"] = fin_ann
    # 「超越现冠军」只在现冠军来自 val 段时才有意义 —— 两个留出段结果互相比,
    # 等于把留出段用了两次。只有 val 冠军(annual_equiv 不含留出段污染)才能当基准。
    # 无 champ 或 champ 非 val 来源 → 视为首次终判, 直接接受 fin(达标判定仍由 _judge 决定)。
    champ_is_baseline = bool(champ) and champ.get("selected_on") == "val"
    beats = bool(fin_ann is not None and fin.get("max_drawdown") is not None
                and (not champ_is_baseline
                     or (fin_ann > champ["annual_equiv"]
                         and fin["max_drawdown"] > champ["max_drawdown"])))
    if beats and lb["label"] != "cont":
        # issue #28: 已证伪基线(cont)不得晋升冠军
        champ = _champ_from(fin, f"ml_tb_result_{tag}.json", label=tag,
                           selected_on="holdout", sel_metrics=fin)
        _save_champion(champ)
        log["champion"] = champ
        print(f"[champion] 新冠军 {tag}: 年化 {champ['annual_return']:+.2%} · "
              f"回撤 {champ['max_drawdown']:+.2%}", flush=True)
    elif beats:
        print(f"[discard] cont 终判通过但已证伪, 不晋升冠军 (仅作 A0 对照)", flush=True)
    else:
        print(f"[discard] 终判未超越现冠军, 已丢弃 "
              f"(现冠军 {champ.get('file') if champ else '-'})", flush=True)
    passed, reasons = _judge(fin)
    fin["passed"] = passed
    fin["fail_reasons"] = reasons
    cache[tag] = dict(fin)
    log["final"] = fin
    if passed and lb["label"] != "cont":
        _mark_passed(log, fin)
        _promote(lb, tag, fin)     # 全自动化: 终判通过即晋升生产模型
    elif passed:
        print(f"[note] cont 终判通过但已证伪, 不晋升 (仅作 A0 对照)", flush=True)
    else:
        log["status"] = "running"
        log["message"] = (f"终判未达标/未超越冠军 {tag}: "
                          + "; ".join(reasons))
        # issue #38 P0/P1: 失败驱动路由 + 谱系记账（不回滚已晋升模型, 不写 production_ready）
        axis, action, hyp = _diagnose(fin, best, log.get("lineage"))
        _append_lineage(log, fin, best, axis, action, hyp, kind="final_fail")
        _update_blacklist(log, axis, action)
        log["diagnose"] = dict(axis=axis, action=action, hypothesis=hyp,
                               at=time.strftime("%Y-%m-%d %H:%M:%S"))
        _save(log)
        print("[running] " + log["message"], flush=True)
        print(f"[route] 下一轴 {axis}:{action} — {hyp}", flush=True)
    return "judged"


if __name__ == "__main__":
    main(plan_only="--plan" in sys.argv,
         rebuild="--rebuild" in sys.argv,
         once="--once" in sys.argv,
         optuna="--optuna" in sys.argv)
