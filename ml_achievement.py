# -*- coding: utf-8 -*-
"""issue #44: 研究态「最新成果」高水位状态（同口径 L0 门禁下单调只增不减）

判定源（纠偏评论 issuecomment-8174157742, 替换正文旧口径）:
  ml_tb_result_*.json 的顶层口径字段（cost/fill_mode/label_logic_ver/mode/phase/
  refuted/role）+ sim_gated 指标（excess_annual/max_drawdown/turnover_annual/
  annual_return/trades/equity_file）。experiments 行仅作辅助留痕, 不参与门禁判定
  ——其 max_drawdown/fill_mode 混着未 gate 的 sim 指标与旧配置行（如
  w30_u21_d11_triple_v3 行记 -0.6060 而 sim_gated 为 -0.2514）, 按行判定会把
  95.99% 的真正高水位误杀。sim_gated.cost=0.0022 是顶层 0.00216 的四舍五入
  展示值, 门禁只用顶层 cost。

L0 准入判据（全部满足才算合格; 97.58% 那条因回撤 -0.5527 被拒是正确行为,
  不得放宽）:
  - 口径: cost==0.00216 / fill_mode==barrier / label_logic_ver==4（结果文件
    顶层必有, 缺失即拒入, 不缺省放行） / mode==walk_forward / phase==wf /
    非 refuted（cont 基线） / 非 holdout_75_25 归档
  - 门禁: 无 reject_reason / excess_annual>0 / turnover_annual<=25 /
    max_drawdown>=-0.28
排序键: (excess_annual, annual_return), 严格大于才刷新（同值并列不刷新）。

停滞检测: 阈值候选集 {50,100,200}, STALE_N=200（2026-12-28 回放 experiments
  刷新间隔 534/780 轮, 远大于候选上限; 纠偏评论确认 N=200 不变）。计数单位
  改为「新完工结果文件」(与判定源同源); 基线纠错迁移时重置为 0 并留痕。
  停滞标记只做诊断提示, 不放宽任何门槛。

初始化: 状态文件不存在时回放结果文件生成基线; 旧 schema=1(experiments 判定源)
  状态文件做一次性基线纠错迁移（supersedes 留痕 + history 追加
  baseline_correction 条目）; schema=2 直接使用, 不重放, 保证单调性。
"""
from __future__ import annotations

import json
import os
import time

STATE_NAME = "ml_tb_best_achievement.json"
SCHEMA = 2

# L0 判据常量（与 research/zt_ml_tb/config.py 的 COST / FILL_MODE /
# LABEL_LOGIC_VER / TURN_GATE_T / MAX_DD_FLOOR 同值; 此处独立钉住,
# 防止上游默认值漂移悄悄改变成果口径——漂移时由单测比对报警）
L0_COST = 0.00216
L0_FILL_MODE = "barrier"
L0_LABEL_VER = 4
L0_TURNOVER_MAX = 25          # 沿用 issue #41 Step 2 已启用值, 不得放宽
L0_DD_FLOOR = -0.28           # 项目既定回撤地板

# 停滞阈值（纠偏评论确认不变; 见模块 docstring）
STALE_N_CANDIDATES = (50, 100, 200)
STALE_N = 200

# 拒因分类（界面拒因分布展示用, 顺序即判定优先级）
REASON_REFUTED = "refuted(cont/已证伪)"
REASON_ARCHIVED = "archived(75/25归档)"
REASON_LABEL_VER = "label_ver异口径"
REASON_FILL = "fill_mode异口径"
REASON_COST = "cost异口径"
REASON_MODE_PHASE = "mode/phase非walk_forward-wf"
REASON_GATE = "reject_reason(门禁)"
REASON_EXCESS = "excess_annual<=0"
REASON_TURNOVER = "turnover>25"
REASON_DD = "dd<-0.28"
REASON_NOT_BETTER = "合格但未超记录"
REASON_INCOMPLETE = "未完工(无sim_gated)"


def _tag_of(res_name: str) -> str:
    """结果文件名 → tag: ml_tb_result_w30_u21_d11_triple_v3.json →
    w30_u21_d11_triple_v3（无前导下划线, 与 zt_ml_auto._tag 口径一致;
    ml_monitor._tag_of 的带下划线版本用于文件名后缀拼接, 两者不同用途）;
    非 result 命名返回原样。"""
    if res_name and res_name.startswith("ml_tb_result") and res_name.endswith(".json"):
        tag = res_name[len("ml_tb_result"):-len(".json")]
        return tag[1:] if tag.startswith("_") else tag
    return res_name or ""


def normalize_result(res_name: str, res: dict) -> dict | None:
    """结果 JSON → 判定行: 顶层口径字段 + sim_gated 指标。
    sim_gated 缺失/未完工（无 trades）返回 None —— 不参与门禁判定,
    由 replay 计入「未完工」分布, update 忽略。"""
    res = res or {}
    sim = res.get("sim_gated") or {}
    if not sim or sim.get("trades") is None:
        return None
    return dict(label=_tag_of(res_name), file=res_name,
                cost=res.get("cost"), fill_mode=res.get("fill_mode"),
                label_logic_ver=res.get("label_logic_ver"),
                mode=res.get("mode"), phase=res.get("phase"),
                refuted=res.get("refuted"), role=res.get("role"),
                label_mode=res.get("label"),
                reject_reason=res.get("reject_reason"),
                annual_return=sim.get("annual_return"),
                excess_annual=sim.get("excess_annual"),
                max_drawdown=sim.get("max_drawdown"),
                turnover_annual=sim.get("turnover_annual"),
                trades=sim.get("trades"),
                equity_file=sim.get("equity_file"),
                saved_at=res.get("saved_at"))


def l0_reject_reason(row: dict) -> str | None:
    """L0 准入判定: 返回拒因（None=合格）。纯函数, 只读 normalized row 字段。
    结果文件顶层 label_logic_ver/mode/phase 缺失即拒入, 不缺省放行。"""
    r = row or {}
    if r.get("refuted") or r.get("role") or r.get("label_mode") == "cont" \
            or r.get("mode") == "cont":
        return REASON_REFUTED
    if r.get("mode") == "holdout_75_25":
        return REASON_ARCHIVED
    llv = r.get("label_logic_ver")
    if llv is None or llv != L0_LABEL_VER:
        return REASON_LABEL_VER
    fm = r.get("fill_mode")
    if fm is None or fm != L0_FILL_MODE:
        return REASON_FILL
    c = r.get("cost")
    if c is None or abs(float(c) - L0_COST) > 1e-9:
        return REASON_COST
    if r.get("mode") != "walk_forward" or r.get("phase") != "wf":
        return REASON_MODE_PHASE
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


def human_reason(row: dict) -> str | None:
    """拒因的人话版（含具体数字, 页面「最近一次实验」小字用, 门禁透明化）"""
    why = l0_reject_reason(row)
    if why is None:
        return None
    r = row or {}
    fmt = lambda v, nd=2: (f"{float(v) * 100:.{nd}f}%" if v is not None else "-")
    if why == REASON_DD:
        return f"回撤 {fmt(r.get('max_drawdown'))} < -28%, L0 拒入"
    if why == REASON_TURNOVER:
        tv = r.get("turnover_annual")
        return f"换手 {float(tv):.2f} > 25, L0 拒入" if tv is not None else why
    if why == REASON_EXCESS:
        return f"扣费超额 {fmt(r.get('excess_annual'))} <= 0, L0 拒入"
    if why == REASON_COST:
        return f"异口径费率 cost={r.get('cost')}, L0 拒入"
    if why == REASON_LABEL_VER:
        return f"label_logic_ver={r.get('label_logic_ver')} != 4, L0 拒入"
    if why == REASON_FILL:
        return f"fill_mode={r.get('fill_mode')} != barrier, L0 拒入"
    if why == REASON_MODE_PHASE:
        return f"mode={r.get('mode')}/phase={r.get('phase')} 非 walk_forward/wf, L0 拒入"
    if why == REASON_GATE:
        return f"门禁拒入: {r.get('reject_reason')}"
    if why == REASON_REFUTED:
        return "已证伪基线(cont), 不参与成果判定"
    if why == REASON_ARCHIVED:
        return "75/25 旧口径归档, 不参与成果判定"
    if why == REASON_INCOMPLETE:
        return "sim_gated 未完工"
    return why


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


def _record_of(norm: dict, now: str) -> dict:
    """判定行 → 高水位记录（展示/留痕子集, 含净值文件与落盘时间）"""
    return dict(label=norm.get("label"), file=norm.get("file"),
                annual_return=norm.get("annual_return"),
                excess_annual=norm.get("excess_annual"),
                max_drawdown=norm.get("max_drawdown"),
                turnover_annual=norm.get("turnover_annual"),
                trades=norm.get("trades"),
                cost=norm.get("cost"), fill_mode=norm.get("fill_mode"),
                label_logic_ver=norm.get("label_logic_ver"),
                mode=norm.get("mode"), phase=norm.get("phase"),
                equity_file=norm.get("equity_file"),
                saved_at=norm.get("saved_at"), first_seen_at=now)


def _state_path(state_dir: str) -> str:
    return os.path.join(state_dir, STATE_NAME)


def _save_atomic(path: str, state: dict):
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(state, f, ensure_ascii=False, indent=1)
    os.replace(tmp, path)


def _load_result(state_dir: str, name: str) -> dict | None:
    try:
        with open(os.path.join(state_dir, name), encoding="utf-8") as f:
            return json.load(f)
    except Exception:
        return None


def replay(state_dir: str, now: str = None) -> dict:
    """按 L0 判据回放 state_dir 下全部 ml_tb_result*.json, 生成基线状态。
    只读结果文件, 不改任何历史产物。"""
    now = now or time.strftime("%Y-%m-%d %H:%M:%S")
    dist: dict = {REASON_INCOMPLETE: 0}
    qual = []
    scanned = 0
    try:
        names = sorted(n for n in os.listdir(state_dir)
                       if n.startswith("ml_tb_result") and n.endswith(".json"))
    except OSError:
        names = []
    for name in names:
        scanned += 1
        norm = normalize_result(name, _load_result(state_dir, name))
        if norm is None:
            dist[REASON_INCOMPLETE] += 1
            continue
        why = l0_reject_reason(norm)
        if why:
            dist[why] = dist.get(why, 0) + 1
        else:
            qual.append(norm)
    best = max(qual, key=_sort_key) if qual else None
    state = dict(
        schema=SCHEMA, stale_n=STALE_N, stale_n_candidates=list(STALE_N_CANDIDATES),
        stale_n_rationale=("候选集{50,100,200}; 2026-12-28 experiments 刷新间隔"
                           "回放 534/780 轮均远大于候选上限, 取最大候选 200; "
                           "纠偏评论(issuecomment-8174157742)确认 N=200 不变, "
                           "计数单位改为新完工结果文件"),
        baseline=dict(
            replayed_at=now, source="ml_tb_result_*.json(顶层口径+sim_gated)",
            scanned_files=scanned, qualified_files=len(qual),
            criteria=dict(cost=L0_COST, fill_mode=L0_FILL_MODE,
                          label_logic_ver=L0_LABEL_VER,
                          mode="walk_forward", phase="wf",
                          turnover_max=L0_TURNOVER_MAX, dd_floor=L0_DD_FLOOR,
                          sort_key="(excess_annual, annual_return)"),
            reject_dist=dist,
            best=(_record_of(best, now) if best is not None else None)),
        current=(_record_of(best, now) if best is not None else None),
        history=[],                       # 只追加, 不覆盖、不删除
        stale=dict(count=0, since_file=(best.get("file") if best else None),
                   reject_dist={}))
    return state


def _migrate_v1(state_dir: str, old: dict, now: str) -> dict:
    """一次性基线纠错迁移（纠偏评论规格）: 旧 schema=1 判定源错配 experiments 行,
    基线 76.60% 漏检 sim_gated 合格项。supersedes 留痕旧错基线, history 追加
    kind=baseline_correction 条目, stale 重置 0 并注明。"""
    new = replay(state_dir, now)
    old_cur = old.get("current")
    old_base = old.get("baseline") or {}
    sup = dict(current=dict(old_cur) if old_cur else None,
               scanned_rows=old_base.get("scanned_rows"),
               qualified_rows=old_base.get("qualified_rows"),
               replayed_at=old_base.get("replayed_at"),
               stale_count_before=int((old.get("stale") or {}).get("count") or 0),
               reason="判定源错配 experiments 行, 漏检 sim_gated 合格项"
                      "(纠偏评论 issuecomment-8174157742)")
    new["baseline"]["supersedes"] = sup
    new["baseline"]["stale_reset_reason"] = (
        f"旧口径按 experiments round 增量累积 stale={sup['stale_count_before']}, "
        "迁移时重置 0, 改按新完工结果文件计")
    hist = list(old.get("history") or [])
    if old_cur and new.get("current"):
        new_rec, old_rec = new["current"], dict(old_cur)
        hist.append(dict(
            kind="baseline_correction", refreshed_at=now,
            label=new_rec.get("label"), file=new_rec.get("file"),
            prev=old_rec, new=dict(new_rec),
            jump=dict(
                excess_annual=round(float(new_rec["excess_annual"])
                                    - float(old_rec.get("excess_annual") or 0), 6),
                annual_return=round(float(new_rec["annual_return"])
                                    - float(old_rec.get("annual_return") or 0), 6)),
            reason=sup["reason"]))
    new["history"] = hist
    return new


def ensure_state(state_dir: str, now: str = None) -> dict:
    """读状态文件; schema=2 直接用（不重放, 保证单调性）; schema=1 旧口径做
    一次性基线纠错迁移; 不存在时回放结果文件初始化（仅一次）。"""
    path = _state_path(state_dir)
    if os.path.exists(path):
        try:
            with open(path, encoding="utf-8") as f:
                state = json.load(f)
            if state.get("schema") == SCHEMA:
                return state
            now = now or time.strftime("%Y-%m-%d %H:%M:%S")
            state = _migrate_v1(state_dir, state, now)
            _save_atomic(path, state)
            return state
        except Exception:
            pass                          # 损坏时按缺状态处理(重新初始化)
    now = now or time.strftime("%Y-%m-%d %H:%M:%S")
    state = replay(state_dir, now)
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


def update(state_dir: str, res_name: str, res: dict = None,
           now: str = None) -> dict:
    """新结果文件完工后的单点更新（zt_ml_auto._record_result 挂钩, 按结果文件
    判定）。合格且严格优于 current 才刷新并追加 history; 其余计入
    stale/拒因分布; 未完工(无 sim_gated)忽略不计。返回更新后的 state。"""
    now = now or time.strftime("%Y-%m-%d %H:%M:%S")
    path = _state_path(state_dir)
    if not res:
        res = _load_result(state_dir, res_name)
    norm = normalize_result(res_name, res)
    if norm is None:
        return load_state(state_dir) or replay(state_dir, now)
    state = ensure_state(state_dir, now)
    cur = state.get("current")
    why = l0_reject_reason(norm)
    stale = state.setdefault("stale", dict(count=0, since_file=cur.get("file")
                                           if cur else None, reject_dist={}))
    if why:
        stale["reject_dist"] = stale.get("reject_dist") or {}
        stale["reject_dist"][why] = stale["reject_dist"].get(why, 0) + 1
    if why is None and strictly_better(norm, cur):
        rec = _record_of(norm, now)
        if cur is None:
            # 无既有记录 → 初始化, 不记 history: history 只记「打破既有记录」的跃迁
            state["current"] = rec
        else:
            prev = dict(cur)
            jump = {"excess_annual": round(rec["excess_annual"]
                                           - (prev.get("excess_annual") or 0), 6),
                    "annual_return": round(rec["annual_return"]
                                           - (prev.get("annual_return") or 0), 6)}
            state["history"].append(dict(
                kind="refresh", refreshed_at=now, label=norm.get("label"),
                file=norm.get("file"), prev=prev, new=rec, jump=jump))
            state["current"] = rec
        stale["count"] = 0
        stale["since_file"] = norm.get("file")
    else:
        if why is None:
            stale["reject_dist"] = stale.get("reject_dist") or {}
            stale["reject_dist"][REASON_NOT_BETTER] = \
                stale["reject_dist"].get(REASON_NOT_BETTER, 0) + 1
        stale["count"] = int(stale.get("count") or 0) + 1
    _save_atomic(path, state)
    return state
