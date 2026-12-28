# -*- coding: utf-8 -*-
"""issue #44: 研究态「最新成果」高水位状态（同口径 L0 门禁下单调只增不减）

背景: ml_monitor「最新实验」折叠区按 mtime 漂移, 年化在 70/30/40/4.76 之间乱跳,
无法判断研究是否在进步。本模块维护一个持久化高水位状态文件
ml_tb_best_achievement.json: 只有严格优于当前记录（按扣费超额为主键）的
L0 合格实验才刷新, 其余一律计入停滞统计。

L0 准入判据（issue #44 第二章, 全部满足才算合格）:
  - 口径: cost==0.00216 / fill_mode==barrier / label_logic_ver==4(缺省视为通过,
    experiments 行不记录该字段, cost==0.00216 的行均产生于 VER=4 时代) /
    非 refuted(cont 标签行即已证伪基线) / 非 holdout_75_25 归档
  - 门禁: 无 reject_reason / excess_annual>0 / turnover_annual<=25 /
    max_drawdown>=-0.28
排序键: (excess_annual, annual_return), 严格大于才刷新（同值并列不刷新）。

停滞检测: 阈值 N 候选集 {50,100,200}。2026-12-28 容器回放（3,679 行, 合格 14 行）
高水位刷新间隔仅 2 个样本: 534、780 轮 —— 全部远大于候选集上限, 取
STALE_N=200（候选集中不超过历史最短间隔 534 的最大候选）; 选 50/100 会在
历史上正常推进期就频繁误报。停滞标记只做诊断提示, 不放宽任何门槛。

初始化仅一次: 状态文件不存在时按 L0 回放 ml_tb_auto.json experiments 生成基线;
已有文件后不再重放、不因参数改动重置, 保证单调性。
"""
from __future__ import annotations

import json
import os
import time

STATE_NAME = "ml_tb_best_achievement.json"

# L0 判据常量（与 research/zt_ml_tb/config.py 的 COST / FILL_MODE /
# LABEL_LOGIC_VER / TURN_GATE_T / MAX_DD_FLOOR 同值; 此处独立钉住,
# 防止上游默认值漂移悄悄改变成果口径——漂移时由单测比对报警）
L0_COST = 0.00216
L0_FILL_MODE = "barrier"
L0_LABEL_VER = 4
L0_TURNOVER_MAX = 25          # 沿用 issue #41 Step 2 已启用值, 不得放宽
L0_DD_FLOOR = -0.28           # 项目既定回撤地板

# 停滞阈值（见模块 docstring 的选定依据）
STALE_N_CANDIDATES = (50, 100, 200)
STALE_N = 200

# 拒因分类（界面拒因分布展示用, 顺序即判定优先级）
REASON_REFUTED = "refuted(cont/已证伪)"
REASON_ARCHIVED = "archived(75/25归档)"
REASON_LABEL_VER = "label_ver异口径"
REASON_FILL = "fill_mode异口径"
REASON_COST = "cost异口径"
REASON_GATE = "reject_reason(门禁)"
REASON_EXCESS = "excess_annual<=0"
REASON_TURNOVER = "turnover>25"
REASON_DD = "dd<-0.28"
REASON_NOT_BETTER = "合格但未超记录"


def l0_reject_reason(row: dict) -> str | None:
    """L0 准入判定: 返回拒因（None=合格）。纯函数, 只读 row 字段。
    兼容两种行: experiments 行(mode=标签模式, 无 phase)与结果 JSON(mode=运行模式)。"""
    r = row or {}
    if r.get("refuted") or r.get("role") or r.get("label") == "cont" \
            or r.get("mode") == "cont":
        return REASON_REFUTED
    if r.get("mode") == "holdout_75_25":
        return REASON_ARCHIVED
    llv = r.get("label_logic_ver")
    if llv is not None and llv != L0_LABEL_VER:
        return REASON_LABEL_VER
    fm = r.get("fill_mode")
    if fm is not None and fm != L0_FILL_MODE:
        return REASON_FILL
    c = r.get("cost")
    if c is None or abs(float(c) - L0_COST) > 1e-9:
        return REASON_COST
    if r.get("reject_reason"):
        return REASON_GATE
    ex = r.get("excess_annual")
    if ex is None or float(ex) <= 0:
        return REASON_EXCESS
    tv = r.get("turnover_annual")
    if tv is None or float(tv) > L0_TURNOVER_MAX:
        return REASON_TURNOVER
    dd = r.get("max_drawdown")
    if dd is None or float(dd) < L0_DD_FLOOR:
        return REASON_DD
    return None


def is_qualified(row: dict) -> bool:
    return l0_reject_reason(row) is None


def _sort_key(row: dict) -> tuple:
    """高水位排序键: 扣费超额为主、同值比年化（禁止仅按裸年化刷新）"""
    ex = row.get("excess_annual")
    ar = row.get("annual_return")
    return (float(ex) if ex is not None else float("-inf"),
            float(ar) if ar is not None else float("-inf"))


def strictly_better(cand: dict, cur: dict) -> bool:
    """严格优于当前记录才刷新; cur 为 None(空状态)时任意合格行可入。"""
    if cur is None:
        return True
    return _sort_key(cand) > _sort_key(cur)


def _record_of(row: dict, now: str) -> dict:
    """从实验行提炼展示/留痕所需的指标子集"""
    return dict(round=row.get("round"), label=row.get("label"),
                file=row.get("file"),
                annual_return=row.get("annual_return"),
                excess_annual=row.get("excess_annual"),
                max_drawdown=row.get("max_drawdown"),
                turnover_annual=row.get("turnover_annual"),
                trades=row.get("trades"),
                cost=row.get("cost"), fill_mode=row.get("fill_mode"),
                label_logic_ver=row.get("label_logic_ver"),
                first_seen_at=now)


def _state_path(state_dir: str) -> str:
    return os.path.join(state_dir, STATE_NAME)


def _save_atomic(path: str, state: dict):
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(state, f, ensure_ascii=False, indent=1)
    os.replace(tmp, path)


def replay(rows: list, now: str = None) -> dict:
    """按 L0 判据回放 experiments 行, 生成基线状态（不含 stale 计数）。
    只读入参, 不改任何历史行。"""
    now = now or time.strftime("%Y-%m-%d %H:%M:%S")
    qual = [r for r in (rows or []) if is_qualified(r)]
    best = max(qual, key=_sort_key) if qual else None
    dist: dict = {}
    for r in (rows or []):
        why = l0_reject_reason(r)
        if why:
            dist[why] = dist.get(why, 0) + 1
    state = dict(
        schema=1, stale_n=STALE_N, stale_n_candidates=list(STALE_N_CANDIDATES),
        stale_n_rationale=("回放刷新间隔样本 534/780 轮均远大于候选集上限, "
                           "取不超过历史最短间隔的最大候选 200"),
        baseline=dict(
            replayed_at=now, scanned_rows=len(rows or []),
            qualified_rows=len(qual),
            criteria=dict(cost=L0_COST, fill_mode=L0_FILL_MODE,
                          label_logic_ver=L0_LABEL_VER,
                          turnover_max=L0_TURNOVER_MAX, dd_floor=L0_DD_FLOOR,
                          sort_key="(excess_annual, annual_return)"),
            reject_dist=dist,
            best=(_record_of(best, now) if best is not None else None)),
        current=(_record_of(best, now) if best is not None else None),
        history=[],                       # 只追加, 不覆盖、不删除
        stale=dict(count=0, since_round=(best.get("round") if best else None),
                   reject_dist={}))

    return state


def ensure_state(state_dir: str, rows: list = None, now: str = None) -> dict:
    """读状态文件; 不存在时按 L0 回放 rows 初始化（仅一次, 之后不再重放）。"""
    path = _state_path(state_dir)
    if os.path.exists(path):
        try:
            with open(path, encoding="utf-8") as f:
                return json.load(f)
        except Exception:
            pass                          # 损坏时按缺状态处理(重新初始化)
    state = replay(rows or [], now)
    os.makedirs(state_dir, exist_ok=True)
    _save_atomic(path, state)
    return state


def load_state(state_dir: str) -> dict | None:
    """只读加载状态文件（ml_monitor 展示用, 不触发初始化/写盘）。"""
    path = _state_path(state_dir)
    try:
        with open(path, encoding="utf-8") as f:
            return json.load(f)
    except Exception:
        return None


def update(state_dir: str, row: dict, now: str = None) -> dict:
    """experiments 新增行后的单点更新（zt_ml_auto._record_result 挂钩）。
    合格且严格优于 current 才刷新并追加 history; 其余计入 stale/拒因分布。
    返回更新后的 state（读方 ml_monitor 直接用文件即可）。"""
    now = now or time.strftime("%Y-%m-%d %H:%M:%S")
    path = _state_path(state_dir)
    if os.path.exists(path):
        try:
            with open(path, encoding="utf-8") as f:
                state = json.load(f)
        except Exception:
            state = replay([], now)
    else:
        state = replay([], now)           # 无基线时先落空状态, 行级更新照常
    cur = state.get("current")
    why = l0_reject_reason(row)
    stale = state.setdefault("stale", dict(count=0, since_round=cur.get("round")
                                           if cur else None, reject_dist={}))
    if why:
        stale["reject_dist"] = stale.get("reject_dist") or {}
        stale["reject_dist"][why] = stale["reject_dist"].get(why, 0) + 1
    if why is None and strictly_better(row, cur):
        rec = _record_of(row, now)
        if cur is None:
            # 无既有记录 → 视为初始化（production 由 ensure_state 回放生成基线,
            # 此路径仅在状态文件缺失时兜底）, 不记 history: history 只记
            # 「打破既有记录」的跃迁
            state["current"] = rec
        else:
            prev = dict(cur)
            jump = {"excess_annual": round(rec["excess_annual"]
                                           - (prev.get("excess_annual") or 0), 6),
                    "annual_return": round(rec["annual_return"]
                                           - (prev.get("annual_return") or 0), 6)}
            state["history"].append(dict(
                refreshed_at=now, round=row.get("round"), label=row.get("label"),
                file=row.get("file"), prev=prev, new=rec, jump=jump))
            state["current"] = rec
        stale["count"] = 0
        stale["since_round"] = row.get("round")
    else:
        if why is None:
            stale["reject_dist"] = stale.get("reject_dist") or {}
            stale["reject_dist"][REASON_NOT_BETTER] = \
                stale["reject_dist"].get(REASON_NOT_BETTER, 0) + 1
        stale["count"] = int(stale.get("count") or 0) + 1
    _save_atomic(path, state)
    return state
