# -*- coding: utf-8 -*-
"""ML 训练监控页

读取研究库目录下的 ml_tb_status.json / ml_tb_result.json / 净值 CSV,
在容器界面展示训练进度、样本外绩效、分年表现与因子重要度。
"""
import json
import os
from datetime import datetime

import pandas as pd
import streamlit as st


def _research_dir() -> str:
    cands = [
        os.environ.get("ZT_RESEARCH_DIR"),
        "/app/data/zt_research",
        os.path.join(os.path.dirname(os.path.abspath(__file__)), "data", "zt_research"),
    ]
    for p in cands:
        if p and os.path.isdir(p):
            return p
    return "/app/data/zt_research"


def _status_name() -> str:
    """issue #22 T0: STATUS 已按 tag 后缀隔离 (ml_tb_status_<tag>.json),
    界面按 mtime 展示最新的 ml_tb_status*.json (兼容旧无后缀文件)。"""
    d = _research_dir()
    try:
        cands = [n for n in os.listdir(d)
                 if n.startswith("ml_tb_status") and n.endswith(".json")]
    except OSError:
        cands = []
    if not cands:
        return "ml_tb_status.json"
    try:
        return max(cands, key=lambda n: os.path.getmtime(os.path.join(d, n)))
    except OSError:
        return "ml_tb_status.json"


def _load(name):
    path = os.path.join(_research_dir(), name)
    if not os.path.exists(path):
        return None
    try:
        if name.endswith(".json"):
            with open(path, encoding="utf-8") as f:
                return json.load(f)
        return pd.read_csv(path)
    except Exception:
        return None


# ---- 研究循环暂停开关 (2026-12-12) ----
# 标志文件与 zt_ml_auto.py / entrypoint.sh 共用同一路径; 容器内 Streamlit 进程
# 与守护进程共享 NAS 持久卷, 写/删立即生效。
PAUSE_FLAG_NAME = "ml_tb_paused"


def _pause_path() -> str:
    return os.path.join(_research_dir(), PAUSE_FLAG_NAME)


def _is_paused() -> bool:
    return os.path.exists(_pause_path())


def _set_paused(paused: bool) -> str:
    """写/删暂停标志文件; 返回操作结果文案"""
    p = _pause_path()
    try:
        if paused:
            if not os.path.exists(p):
                with open(p, "w", encoding="utf-8") as f:
                    f.write("paused by UI\n")
            return "ok"
        if os.path.exists(p):
            os.remove(p)
        return "ok"
    except OSError as e:
        return f"err:{e}"


def _result_names() -> list:
    """所有训练结果文件, 按 mtime 从新到旧"""
    items = []
    try:
        for n in os.listdir(_research_dir()):
            if n.startswith("ml_tb_result") and n.endswith(".json"):
                items.append((os.path.getmtime(os.path.join(_research_dir(), n)), n))
    except OSError:
        pass
    return [n for _, n in sorted(items, reverse=True)]


def _has_sim(res: dict) -> bool:
    """结果里是否已有完整组合回测（训练刚结束、sim 未跑时不完整）"""
    m = (res or {}).get("sim_gated") or (res or {}).get("sim") or {}
    return bool(m) and m.get("trades") is not None


def _mtime(name: str) -> str:
    try:
        return datetime.fromtimestamp(
            os.path.getmtime(os.path.join(_research_dir(), name))).strftime("%m-%d %H:%M")
    except OSError:
        return "-"


def _trades_for(res_name: str, sim: dict) -> str:
    """只取当前结果自己的交易明细, 绝不回退到其它实验的文件"""
    t = sim.get("trades_file")
    if t and os.path.exists(os.path.join(_research_dir(), t)):
        return t
    tag = ""
    if res_name.startswith("ml_tb_result") and res_name.endswith(".json"):
        tag = res_name[len("ml_tb_result"):-len(".json")]
    gated = sim.get("gate") is not None
    cands = ([f"ml_tb_trades{tag}_gated.csv"] if gated else []) + \
            [f"ml_tb_trades{tag}.csv", f"ml_tb_trades{tag}_gated.csv"]
    for n in cands:
        if os.path.exists(os.path.join(_research_dir(), n)):
            return n
    return ""


def _pct(v, nd=2):
    try:
        return f"{float(v) * 100:.{nd}f}%"
    except (TypeError, ValueError):
        return "-"


# =====================================================================
# issue #23: 展示层纯函数（主KPI同源选择 / 口径徽标 / best 回填 / 产物派生）
# 与 streamlit 解耦, 便于单测; 全部只读, 不改任何研究产物。
# =====================================================================

def _tag_of(res_name: str) -> str:
    """从结果文件名派生 tag 后缀(含前导下划线):
    ml_tb_result_w10_u20_d10_triple_v2.json -> _w10_u20_d10_triple_v2;
    ml_tb_result.json -> ''。与 zt_ml_tb.config._SFX 同构。"""
    if res_name.startswith("ml_tb_result") and res_name.endswith(".json"):
        return res_name[len("ml_tb_result"):-len(".json")]
    return ""


def _artifact_name(res_name: str, base: str, extra: str = "", ext: str = ".json") -> str:
    """issue #23 P0-4: 按当前结果文件的 tag 派生同名同 tag 的实验产物文件名
    (净值/CV/roll)。结果带 tag 时绝不回退无后缀旧文件——跨实验串数根因。"""
    return f"{base}{_tag_of(res_name)}{extra}{ext}"


def _pick_main_result(cands: list) -> str:
    """最新实验选择器(issue #32 起不再作为主展示/主 KPI 来源)。
    cands=[(name, res)] 按 mtime 新→旧; 优先最新 mode=walk_forward
    （与 zt_ml_auto 当前评估口径一致）; 无 wf 时取最近一个有完整组合回测的;
    全都没有则退回最新一个文件。仅用于「最新实验」折叠区。"""
    # issue #28: 已证伪基线(cont)结果不参与主 KPI 与冠军展示
    wf = [n for n, r in cands if (r or {}).get("mode") == "walk_forward"
          and not _is_refuted(r, n)]
    if wf:
        return wf[0]
    done = [n for n, r in cands
            if _has_sim(r) and not _is_refuted(r, n)]
    if done:
        return done[0]
    return cands[0][0] if cands else ""


def _pick_hero_result(cands: list, champ: dict) -> tuple:
    """issue #32: 主展示(hero)结果选择器 —— 冻结冠军/终判结果, 不随新实验 mtime 漂移。

    cands=[(name, res)] (mtime 新→旧, 已包含 champion 指向的文件); champ 为
    ml_tb_champion.json 内容。返回 (name, res, reason):
      - reason="champion": 冠军文件存在且未被证伪 → 主展示绑定冠军;
      - reason="unverified_fallback": 冠军缺失/不可读/已证伪 → 回退最新实验
        (_pick_main_result), 界面必须打红色警示。
    严禁按 annual_return 排序挑选(选择偏差); 已证伪(cont)结果一律不参与。
    """
    champ = champ or {}
    champ_file = champ.get("file") or ""
    if champ_file:
        hit = next(((n, r) for n, r in cands if n == champ_file), None)
        if hit is not None and not _is_refuted(hit[1], hit[0]):
            return hit[0], hit[1], "champion"
    name = _pick_main_result(cands)
    res = next((r for n, r in cands if n == name), None) or {}
    return name, res, "unverified_fallback"


def _is_refuted(res: dict, res_name: str = "") -> bool:
    """issue #28: 已证伪基线(cont)结果 —— 不参与主 KPI 与冠军展示。
    判据: 结果 JSON 的 refuted/role 标(#28 起新产物), 或文件名 tag 含 cont(历史产物)。"""
    r = res or {}
    if r.get("refuted") or r.get("role") or r.get("label") == "cont":
        return True
    return "cont" in _tag_of(res_name or "")


def _is_archived(res: dict) -> bool:
    """75/25 旧口径结果: 不得无标注冒充「当前模型」, 展示时须打历史归档标"""
    return (res or {}).get("mode") == "holdout_75_25"


def _caliber_badge(res: dict, res_name: str, sim: dict) -> dict:
    """issue #23 P0-1: 口径徽标字段, 全部取自同一结果 JSON;
    旧结果缺 label_logic_ver/fill_mode 时回退 research.zt_ml_tb.config 现值。"""
    llv = res.get("label_logic_ver")
    fm = res.get("fill_mode") or sim.get("fill_mode")
    if llv is None or fm is None:
        try:
            from research.zt_ml_tb import config as _cfg
            llv = llv if llv is not None else _cfg.LABEL_LOGIC_VER
            fm = fm if fm is not None else _cfg.FILL_MODE
        except Exception:
            pass
    sim = sim or {}
    return dict(mode=res.get("mode") or "-", phase=res.get("phase") or "-",
                cost=res.get("cost"), cost_source=res.get("cost_source"),
                fill_mode=fm, label_logic_ver=llv, file=res_name,
                # issue #28: 口径徽标扩展 —— 标签/特征集/目标模式/超额口径与基准定义
                label=res.get("label"), featset=res.get("featset"),
                target_mode=res.get("target_mode"),
                excess_annual=sim.get("excess_annual"),
                excess_pool_annual=sim.get("excess_pool_annual"),
                benchmark_annual=sim.get("benchmark_annual"),
                benchmark_pool_annual=sim.get("benchmark_pool_annual"))


def _same_val(a, b) -> bool:
    """口径字段等值比较: 数值按浮点容差, 其余按字符串"""
    try:
        return abs(float(a) - float(b)) < 1e-12
    except (TypeError, ValueError):
        return str(a) == str(b)


def _backfill_best(bm: dict, r_json: dict) -> dict:
    """issue #23 P0-3: 旧 ml_tb_auto.json.best 缺 cost/cost_source/fill_mode 时,
    从其指向的结果 JSON 回填（r_json 为 None/空 时原样返回）。返回新 dict, 不改入参。"""
    out = dict(bm or {})
    src = r_json or {}
    sim = src.get("sim") or src.get("sim_gated") or {}
    for k in ("cost", "cost_source"):
        if out.get(k) is None and src.get(k) is not None:
            out[k] = src.get(k)
    if out.get("fill_mode") is None:
        fm = sim.get("fill_mode") or src.get("fill_mode")
        if fm is not None:
            out["fill_mode"] = fm
    return out


def _caliber_diff(bm: dict, res: dict, sim: dict) -> list:
    """issue #23 P0-3: 回填后 best 与当前结果的口径差异清单（空=一致可比）。
    两侧都为 None 的字段不比较; 不一致时返回具体差异值供界面展示, 不再静默隐藏。"""
    diffs = []
    pairs = (("cost", bm.get("cost"), res.get("cost")),
             ("cost_source", bm.get("cost_source"), res.get("cost_source")),
             ("fill_mode", bm.get("fill_mode"),
              sim.get("fill_mode") or res.get("fill_mode")))
    for k, a, b in pairs:
        if a is None and b is None:
            continue
        if not _same_val(a, b):
            diffs.append(f"{k}: best={a if a is not None else '-'} vs "
                         f"当前={b if b is not None else '-'}")
    return diffs


# =====================================================================
# issue #8: 买卖双向流水展示层纯函数（与 streamlit 解耦, 便于单测; 只读）
# =====================================================================

FLOW_COLS = ("side", "sym", "date", "price", "shares", "notional", "fee",
             "cash_after", "pnl", "ret", "hold", "reason", "score")


def flows_summary(flows: list) -> dict:
    """issue #8: 买卖流水汇总/配平校验（界面顶部指标与单测共用）。
    cash_flow 为按流水重放的净现金流: 买 = -(notional+fee), 卖 = notional-fee;
    与 sim 的现金口径一致, 故「起始现金 + cash_flow」应闭合到期末权益。"""
    buys = sells = 0
    fee_total = 0.0
    cash_flow = 0.0
    for f in flows or []:
        notional = float(f.get("notional") or 0.0)
        fee = float(f.get("fee") or 0.0)
        fee_total += fee
        if f.get("side") == "buy":
            buys += 1
            cash_flow -= notional + fee
        elif f.get("side") == "sell":
            sells += 1
            cash_flow += notional - fee
    return dict(buys=buys, sells=sells, imbalance=buys - sells,
                fee_total=fee_total, cash_flow=cash_flow)


def flows_table(flows: list, side: str = None):
    """issue #8: 流水展示表。side 取 None/全部、'buy'、'sell' 过滤;
    按 date,sym,side 排序（同日同标的买卖配对显示）。空输入返回带表头的空表。"""
    df = pd.DataFrame(flows or [])
    if df.empty:
        return pd.DataFrame(columns=list(FLOW_COLS))
    if side in ("buy", "sell"):
        df = df[df["side"] == side]
    cols = [c for c in FLOW_COLS if c in df.columns]
    df = df.sort_values(["date", "sym", "side"])[cols].reset_index(drop=True)
    # 记录层保留全精度（验收3 要求流水重放严格等于现金路径）, 展示层按金额取 2 位
    return df.round({"price": 3, "notional": 2, "fee": 2, "cash_after": 2,
                     "pnl": 2, "ret": 6})


def render(lang: str = "zh"):
    zh = lang == "zh"

    def T(a, b):
        return a if zh else b

    # 中文环境下所有数据表表头统一中文, 不出现英文/混合列名
    HDR_CN = {
        "date": "日期", "side": "方向", "sym": "代码", "price": "成交价",
        "shares": "股数", "notional": "成交额", "fee": "手续费",
        "cash_after": "现金余额", "hold": "持有天数", "hold_days": "持有天数",
        "reason": "离场原因", "pnl": "盈亏(元)", "ret": "收益率",
        "exit": "离场日", "exit_px": "离场价", "entry": "买入日",
        "entry_px": "买入价", "entry_date": "买入日期", "score": "模型分",
    }

    def _cn(df):
        return df.rename(columns=HDR_CN) if zh else df

    st.title(T("🧪 ML 训练监控", "🧪 ML Training Monitor"))

    # issue #23 P0-1: 先确定主 KPI 来源再渲染说明文案/徽标, 保证口径文字与下方数值同源。
    # issue #32: 主展示已改为冻结冠军(hero), 最新实验只在折叠区展示。
    auto = _load("ml_tb_auto.json") or {}
    champ = _load("ml_tb_champion.json") or {}
    champ_file = champ.get("file") if champ else ""
    names = _result_names()
    cands = []
    for n in names[:12]:            # 只探测最近 12 个结果, 避免整目录全量读盘
        r = _load(n)
        if r:
            cands.append((n, r))
    # issue #32: 主展示(hero)冻结冠军/终判结果, 不再随最新实验 mtime 漂移。
    # 冠军文件可能早于最近 12 个实验 → 单独读入, 保证 hero 能绑定到它。
    if champ_file and all(n != champ_file for n, _ in cands):
        _champ_res = _load(champ_file)
        if _champ_res:
            cands.append((champ_file, _champ_res))
    hero_name, hero_res, hero_reason = _pick_hero_result(cands, champ)
    hero_name = hero_name or "ml_tb_result.json"
    hero_res = hero_res or _load(hero_name) or {}
    hero_sim = hero_res.get("sim_gated") or hero_res.get("sim") or {}
    # 下方展示沿用短名: 与 hero_* 指向同一对象(同一数据源, 非副本)
    res_name, res, sim = hero_name, hero_res, hero_sim
    if hero_reason != "champion":
        st.error(T("⚠️ 当前无终判冠军，主展示为最新实验（未经验证）",
                   "⚠️ No final-judged champion; hero shows latest experiment"))

    # issue #23 P1: 页首口径说明改为 walk-forward 实况, 数值从当前结果/config 动态取
    _w = res.get("window")
    _bdg = _caliber_badge(res, res_name, sim)
    try:
        from research.zt_ml_tb import config as _zcfg
        _fy = res.get("first_test_year") or _zcfg.FIRST_TEST_YEAR
    except Exception:
        _fy = res.get("first_test_year") or "-"
    _sell_to = f"T+{int(_w) + 1}" if isinstance(_w, (int, float)) else "T+W+1"
    st.caption(T(
        f"walk-forward 年度样本外（{_fy} 起, 排除不完整年） · 标签口径 "
        f"LABEL_LOGIC_VER={_bdg['label_logic_ver']} · "
        f"UP {_pct(res.get('up'), 0)} / DN {_pct(res.get('dn'), 0)} / "
        f"W={_w if _w is not None else '-'}（可卖日 T+2~{_sell_to}） · 主板非 ST",
        f"Walk-forward yearly OOS (since {_fy}, incomplete years excluded) · "
        f"LABEL_LOGIC_VER={_bdg['label_logic_ver']} · "
        f"UP {_pct(res.get('up'), 0)} / DN {_pct(res.get('dn'), 0)} / "
        f"W={_w if _w is not None else '-'} · main-board non-ST"))
    # 用户反馈: metric 数值字体偏大占空间 → 缩小本页指标卡字号（仅作用于 stMetric）
    st.markdown(
        "<style>.stMetric [data-testid='stMetricValue']{font-size:1.15rem;}"
        ".stMetric [data-testid='stMetricLabel']{font-size:0.78rem;"
        "white-space:nowrap;}</style>",
        unsafe_allow_html=True)

    if st.button(T("🔄 刷新状态", "🔄 Refresh")):
        st.rerun()

    # 方案 A v2 (2026-12-13): 主进度条改为「当前实验阶段进度」。
    # issue #45 Step 2: 诚实计时——running=True 优先用子进程真实 progress
    # (sim/build/train 已写 5/15/25/85/100), 无 progress 的旧状态文件才退到
    # 按阶段历史耗时估计; 未知阶段显示「耗时统计中」, 禁止 300s 万能兜底;
    # running=False(*_done) 不再画进度条(旧版 0.0%/预计约5分钟 是误导读数)。
    # 批次总进度降级为 caption; 保留心跳时间。
    _STAGE_SECONDS = {"build": 420, "holdout": 900, "sim": 300, "val": 600,
                      "cv": 900, "roll": 900, "wf": 2700,
                      # issue #10: walk-forward 12 个年度段 ≈ 45 分钟
                      "build_done": 420, "holdout_done": 900, "sim_done": 300,
                      "val_done": 600, "cv_done": 900, "roll_done": 900,
                      "wf_done": 2700}

    @st.fragment(run_every="5s")
    def _live_progress():
        status = _load(_status_name()) or {}
        auto = _load("ml_tb_auto.json") or {}
        running = bool(status.get("running"))
        stage = str(status.get("stage", "-") or "-")
        msg = status.get("message", "")
        upd = str(status.get("updated_at", "-") or "-")
        paused = os.path.exists(os.path.join(_research_dir(), "ml_tb_paused"))

        # updated_at 只在阶段切换时写入, 「now - updated_at」即当前阶段已耗时
        elapsed = 0.0
        try:
            t0 = datetime.strptime(upd[:19], "%Y-%m-%d %H:%M:%S")
            elapsed = max(0.0, (datetime.now() - t0).total_seconds())
        except Exception:
            pass
        mins, secs = divmod(int(elapsed), 60)
        try:
            prog = (float(status["progress"])
                    if status.get("progress") is not None else None)
        except (TypeError, ValueError):
            prog = None

        head = T(f"阶段: {stage} · {msg}", f"Stage: {stage} · {msg}")
        if paused:
            st.warning(head + T(" · ⏸ 研究循环已暂停 (ml_tb_paused)",
                                " · loop paused (ml_tb_paused)"))
        elif running:
            st.success(head)
        else:
            st.info(head)
        if not running:
            # issue #45: *_done 阶段给客观状态行, 不再画 0% 进度条
            st.caption(T(
                f"上次阶段完成于 {upd} · 当前处于记账/下一阶段排队",
                f"Last stage finished {upd} · accounting / queued for next"))
        elif prog is not None:
            frac = min(max(prog, 0.0), 100.0) / 100.0
            st.progress(frac, text=T(
                f"当前实验 {stage} · {msg} · 进度 {prog:.0f}%"
                f" · 已进行 {mins}分{secs:02d}秒",
                f"Current run {stage} · {msg} · progress {prog:.0f}%"
                f" · elapsed {mins}m{secs:02d}s"))
        elif stage in _STAGE_SECONDS:
            # 旧状态文件无 progress 字段: 退到按阶段历史耗时估计
            typ = float(_STAGE_SECONDS[stage])
            frac = min(elapsed / typ, 0.95)
            st.progress(frac, text=T(
                f"当前实验 {stage}: 已进行 {mins}分{secs:02d}秒"
                f" · 按历史阶段耗时约 {typ / 60:.0f} 分钟（{frac * 100:.1f}%）",
                f"Current run {stage}: {mins}m{secs:02d}s elapsed"
                f" · ~{typ / 60:.0f}min by stage history ({frac * 100:.1f}%)"))
        else:
            # 未知阶段: 只报已进行时间, 不编造预计值
            st.caption(T(
                f"当前实验 {stage}: 已进行 {mins}分{secs:02d}秒 · 耗时统计中",
                f"Current run {stage}: {mins}m{secs:02d}s elapsed"
                f" · stage timing stats pending"))
        # 批次总进度: 只作说明性小字
        cycle = int(auto.get("cycle", 1) or 1)
        exps = auto.get("experiments") or []
        tried = sum(1 for e in exps if int(e.get("cycle", 0) or 0) == cycle)
        try:  # 配置池/执行网格大小直接复用研究循环定义, 避免两处口径漂移
            from zt_ml_auto import EXEC_GRID, configs
            total = max(1, len(list(configs(cycle))) * len(EXEC_GRID))
        except Exception:
            total = max(1, tried)
        pct = min(100.0, tried / total * 100.0)
        st.caption(T(
            f"批次 {cycle} 总进度: {tried}/{total} 组实验 ({pct:.1f}%) · 心跳 {upd}"
            f" · 累计已试 {auto.get('round', '-')} 组",
            f"Cycle {cycle}: {tried}/{total} experiments ({pct:.1f}%) · beat {upd}"
            f" · total tried {auto.get('round', '-')}"))
        if auto:
            tgt = float(auto.get("target_daily", 0.01) or 0.01)
            bst = auto.get("best") or {}
            fin = auto.get("final") or {}
            stt = auto.get("status", "-")
            badge = {"passed": "✅", "failed": "❌", "error": "❌"}.get(stt, "⏳")
            st.caption(T(
                f"{badge} 研究循环 {stt} · 批次 {auto.get('cycle', '-')} · "
                f"累计已试 {auto.get('round', '-')} 组 · 目标 {tgt * 100:.2f}%/日 · "
                f"当前最优 {_pct(bst.get('daily_mean_ret'), 3)}/日 "
                f"({bst.get('label') or '-'}) · 终判 {_pct(fin.get('daily_mean_ret'), 3)}/日",
                f"{badge} Research loop {stt} · cycle {auto.get('cycle', '-')} · "
                f"tried {auto.get('round', '-')} · target {tgt * 100:.2f}%/day · "
                f"best {_pct(bst.get('daily_mean_ret'), 3)}/day "
                f"({bst.get('label') or '-'}) · final {_pct(fin.get('daily_mean_ret'), 3)}/day"))
            # issue #28: status=running 且暂停标志不在位时, 不显示残留的暂停文案
            if auto.get("message") and not (
                    stt == "running" and "暂停" in auto["message"]
                    and not _is_paused()):
                st.caption(auto["message"])
            if auto.get("last_error"):
                st.caption(T(f"最近一次异常: {auto['last_error']}（循环会自动重试）",
                             f"Last error: {auto['last_error']} (auto retry)"))
            # issue #39 P0.4: 三态一致性红色告警 —— 留出段已消费但无终判结果属异常
            _hc = auto.get("holdout_consumed") or []
            if _hc and not fin:
                _fc = auto.get("final_cache") or {}
                _failed = [k for k, v in _fc.items() if isinstance(v, dict) and v.get("failed")]
                st.error(T(
                    f"⚠️ 状态异常: 留出段已被消费但无终判结果。已消费 {len(_hc)} 个标签 "
                    f"({', '.join(_hc[-3:])})，其中失败记录 {len(_failed)} 条"
                    f"（{', '.join(_failed[-3:]) or '-'}）。终判结果缺失时不得据此晋升模型；"
                    f"请查看 final_cache 的 failed 记录与最近一次异常。",
                    f"⚠️ Inconsistent state: holdout consumed but no final result. "
                    f"Consumed {len(_hc)} tag(s), failed {len(_failed)}."))

    _live_progress()

    latest = names[0] if names else ""
    if names and not _has_sim(res):
        st.info(T("最新训练已完成，正在跑组合模拟，结果出来后本页自动更新。",
                  "Training finished, simulation running. This page updates when done."))

    # ---- issue #23 P0-2: 选股口径卡与组合口径卡分离 ----
    # alpha 冠军只展示选股指标(alpha_score/Top5超额/IC_IR), 组合卡只展示回测指标,
    # 各自标注口径与来源, 消除「-0.6076 与 +26.63% 并列无解释」的误读
    cA, cB = st.columns(2)
    with cA:
        st.markdown(T("**🏆 alpha 冠军（选股口径 · 验证区间）**",
                      "**🏆 Alpha champion (selection · validation)**"))
        if champ:
            st.caption(T(
                f"{champ.get('label') or '-'} · 来源 {champ_file or '-'} · "
                f"{champ.get('saved_at') or (_mtime(champ_file) if champ_file else '-')} · "
                f"alpha_score {champ.get('alpha_score', '-')} · "
                f"Top5超额 {_pct(champ.get('top5_excess_mean'), 3)} · "
                f"IC_IR {champ.get('alpha_ic_ir', '-')}",
                f"{champ.get('label') or '-'} · source {champ_file or '-'} · "
                f"{champ.get('saved_at') or '-'} · "
                f"alpha_score {champ.get('alpha_score', '-')} · "
                f"Top5 excess {_pct(champ.get('top5_excess_mean'), 3)} · "
                f"IC_IR {champ.get('alpha_ic_ir', '-')}"))
            st.caption(T("按 alpha_score 排序的选股口径，与扣费后收益无关；"
                         "本卡数值不可与下方组合回测指标直接对比",
                         "Selection-ranked; not comparable with portfolio metrics below"))
            # issue #32: 一致性状态行 —— 主展示是否就是冠军结果(同源)
            if champ_file and champ_file == hero_name and hero_reason == "champion":
                st.caption(T("✅ 主展示 = 冠军结果（同源）",
                             "Hero = champion result (same file)"))
            elif champ_file:
                st.caption(T(
                    f"⚠️ 主展示 {hero_name} ≠ 冠军来源 {champ_file}"
                    f"（选择原因 {hero_reason}）",
                    f"Hero {hero_name} differs from champion {champ_file}"))
        else:
            st.caption(T("暂无冠军记录（ml_tb_champion.json 不存在）", "No champion yet"))
    with cB:
        st.markdown(T("**💰 收益最优模型（组合口径 · 回测区间 · 扣费后）**",
                      "**💰 Best net-return model (portfolio · net)**"))
        bm = (auto or {}).get("best") or {}
        if bm:
            # issue #23 P0-3: 旧 best 行缺 cost/cost_source/fill_mode 时先从其指向的
            # 结果 JSON 回填; 回填后仍不一致才隐藏, 且必须显示具体差异值
            # (旧实现守卫恒 False → 卡片永久静默隐藏)。
            _bm_file = bm.get("file") or (
                f"ml_tb_result_{bm['label']}.json" if bm.get("label") else "")
            bm = _backfill_best(bm, _load(_bm_file) if _bm_file else None)
            _diffs = _caliber_diff(bm, res, sim)
            if not _diffs:
                st.caption(T(
                    f"{bm.get('label') or '-'} · 年化 {_pct(bm.get('annual_return'))} · "
                    f"基准 {_pct(bm.get('benchmark_annual'))} · "
                    f"超额 {_pct(bm.get('excess_annual'))} · "
                    f"回撤 {_pct(bm.get('max_drawdown'))} · "
                    f"日均 {_pct(bm.get('daily_mean_ret'), 3)}/日",
                    f"{bm.get('label') or '-'} · annual {_pct(bm.get('annual_return'))} · "
                    f"bench {_pct(bm.get('benchmark_annual'))} · "
                    f"excess {_pct(bm.get('excess_annual'))} · "
                    f"DD {_pct(bm.get('max_drawdown'))} · "
                    f"daily {_pct(bm.get('daily_mean_ret'), 3)}/day"))
                st.caption(T(
                    f"口径: cost {bm.get('cost') if bm.get('cost') is not None else '-'}"
                    f"（{bm.get('cost_source') or '-'}） · "
                    f"fill_mode {bm.get('fill_mode') or '-'} · 来源 {_bm_file or 'ml_tb_auto.json.best'}",
                    f"Caliber: cost {bm.get('cost')} ({bm.get('cost_source') or '-'}) · "
                    f"fill {bm.get('fill_mode') or '-'} · source {_bm_file or 'auto.best'}"))
            else:
                st.caption(T(
                    "历史收益最优记录与当前口径不可比，已隐藏。差异: " + "；".join(_diffs)
                    + "。待新口径实验产生新纪录后自动恢复",
                    "Historical best hidden, caliber mismatch: " + " / ".join(_diffs)))
        else:
            st.caption(T("暂无收益最优记录", "No best-return record yet"))
    # issue #23 P2.2: DSR/PBO 多重检验结论 —— 最高 DSR 不达标时明确「无达标模型」,
    # 防止 best 卡的年化数字被当成可交付收益
    dsr = _load("ml_dsr_pbo.json") or {}
    if dsr:
        _top0 = (dsr.get("top") or [{}])[0]
        _d0 = _top0.get("dsr")
        _tgt = dsr.get("dsr_target", 0.95)
        try:
            _pass = _d0 is not None and float(_d0) >= float(_tgt)
        except (TypeError, ValueError):
            _pass = False
        if _pass:
            st.success(T(f"DSR/PBO: {dsr.get('n_trials', '-')} 次试验最高 DSR {_d0} ≥ {_tgt}",
                         f"Max DSR {_d0} >= {_tgt}"))
        else:
            st.warning(T(
                f"DSR/PBO: {dsr.get('n_trials', '-')} 次试验后最高 DSR "
                f"{_d0 if _d0 is not None else '-'} < 目标 {_tgt} → "
                f"当前无达标模型，上方年化数字不构成可交付收益",
                f"Max DSR {_d0} < {_tgt} → no production-ready model"))
    # ---- issue #44: 最新成果折叠区(研究态高水位, 只增不减) —— 不覆盖主展示 ----
    # 状态文件由 zt_ml_auto._record_result 挂钩维护; 本处只读, 不初始化不写盘。
    # hero 主展示/75/25 归档红条/_pick_hero_result anti-bias 纪律一行不动。
    import ml_achievement as _ach
    _ach_state = _ach.load_state(_research_dir()) or {}
    _ach_cur = _ach_state.get("current")
    _ach_stale = _ach_state.get("stale") or {}
    lat_name = _pick_main_result(cands)
    with st.expander(T("🏆 最新成果（研究态高水位 · 非可交付冠军）",
                       "🏆 Best achievement (research high-water mark, "
                       "not deliverable)"), expanded=True):
        if not _ach_cur:
            st.caption(T("成果状态尚未初始化（等待研究循环写入）",
                         "Achievement state not initialized yet"))
        else:
            _dsr_all = _load("ml_dsr_pbo.json") or {}
            _dsr_top0 = (_dsr_all.get("top") or [{}])[0]
            st.caption(T(
                f"{_ach_cur.get('label')} · "
                f"刷新于 {_ach_cur.get('first_seen_at', '-')} · "
                f"来源 {_ach_cur.get('file') or '-'}",
                f"{_ach_cur.get('label')} · "
                f"refreshed {_ach_cur.get('first_seen_at', '-')} · "
                f"source {_ach_cur.get('file') or '-'}"))
            st.caption(T(
                f"年化 {_pct(_ach_cur.get('annual_return'))} · "
                f"超额 {_pct(_ach_cur.get('excess_annual'))} · "
                f"回撤 {_pct(_ach_cur.get('max_drawdown'))} · "
                f"换手 {_ach_cur.get('turnover_annual', '-')} 倍/年 · "
                f"成交 {_ach_cur.get('trades', '-')} 笔 · "
                f"n_trials {_dsr_all.get('n_trials', '-')} · "
                f"top1_dsr {_dsr_top0.get('dsr', '-')} · "
                f"pbo {_dsr_top0.get('pbo', '-')}",
                f"annual {_pct(_ach_cur.get('annual_return'))} · "
                f"excess {_pct(_ach_cur.get('excess_annual'))} · "
                f"DD {_pct(_ach_cur.get('max_drawdown'))} · "
                f"turnover {_ach_cur.get('turnover_annual', '-')}x · "
                f"trades {_ach_cur.get('trades', '-')} · "
                f"n_trials {_dsr_all.get('n_trials', '-')} · "
                f"top1_dsr {_dsr_top0.get('dsr', '-')} · "
                f"pbo {_dsr_top0.get('pbo', '-')}"))
            # 净值图读 current 来源实验自己的净值产物, 不串数: 优先用状态文件
            # 记录的 equity_file(来自 sim_gated); 缺失时按结果文件名派生兜底
            # （_artifact_name 首参须是结果文件名, 裸 tag 会丢 tag）
            _aeq = (_ach_cur.get("equity_file")
                    or _artifact_name(
                        f"ml_tb_result_{_ach_cur.get('label') or ''}.json",
                        "ml_tb_equity", "_gated", ".csv"))
            _aeq_df = _load(_aeq)
            if _aeq_df is not None and {"date", "equity"}.issubset(_aeq_df.columns):
                import plotly.graph_objects as go
                _afig = go.Figure(go.Scatter(x=_aeq_df["date"], y=_aeq_df["equity"],
                                             mode="lines"))
                _afig.update_layout(height=280, margin=dict(l=10, r=10, t=20, b=10),
                                    yaxis_title=T("净值", "Equity"), xaxis_title="")
                st.plotly_chart(_afig, width="stretch")
            else:
                st.caption(T(f"该实验无净值产物（{_aeq} 不存在）",
                             f"No equity artifact ({_aeq})"))
        # 停滞检测: 连续 N 个新完工实验未刷新高水位 → 诊断提示（不自动放宽门槛）
        _sn = int(_ach_state.get("stale_n") or _ach.STALE_N)
        _sc = int(_ach_stale.get("count") or 0)
        if _sc >= _sn:
            _dist = _ach_stale.get("reject_dist") or {}
            _dist_s = " · ".join(f"{k}={v}" for k, v in
                                 sorted(_dist.items(), key=lambda kv: -kv[1]))
            st.warning(T(
                f"⚠️ 成果停滞待检讨: 已连续 {_sc} 个新完工实验未刷新高水位"
                f"（阈值 N={_sn}）。拒因分布: {_dist_s or '-'}。"
                f"本提示仅为诊断, 不自动放宽 L0 门槛",
                f"⚠️ Stale: {_sc} new experiments without a record refresh "
                f"(N={_sn}). Reject dist: {_dist_s or '-'}"))
        else:
            st.caption(T(
                f"停滞计数: {_sc}/{_sn}（连续 N 个新完工实验未刷新时提示检讨）",
                f"Stale counter: {_sc}/{_sn}"))
        # 原「最新实验」降级为一行小字, 保留排障可见性 + 门禁透明化
        # （纠偏评论: 附 L0 拒因, 如「回撤 -55.27% < -28%, L0 拒入」）
        if lat_name:
            lres = dict(cands).get(lat_name) or _load(lat_name) or {}
            lsim = lres.get("sim_gated") or lres.get("sim") or {}
            lnorm = _ach.normalize_result(lat_name, lres)
            lwhy = _ach.human_reason(lnorm) if lnorm else _ach.REASON_INCOMPLETE
            st.caption(T(
                f"最近一次实验: {lat_name} · 年化 {_pct(lsim.get('annual_return'))}"
                f" · 超额 {_pct(lsim.get('excess_annual'))}"
                + (f" · {lwhy}" if lwhy else ""),
                f"Latest experiment: {lat_name} · annual "
                f"{_pct(lsim.get('annual_return'))} · excess "
                f"{_pct(lsim.get('excess_annual'))}"
                + (f" · {lwhy}" if lwhy else "")))
        st.caption(T(
            "⚠️ 研究态历史最高 ≠ 可交付策略; DSR≥0.95 未达标前不构成收益承诺。"
            "高水位只增不减: 仅同口径 L0 合格且严格优于记录的实验才刷新",
            "Research high-water mark ≠ deliverable; not a return promise "
            "before DSR>=0.95. Monotonic: only L0-qualified strictly-better "
            "experiments refresh it"))
        st.caption(T("口径: 差结果不物理删除（删了会破坏 DSR 分母与 OOS 统计完整性），"
                     "只做主次分栏展示",
                     "Poor results are kept (deleting them breaks DSR/OOS statistics)"))

    # ---- issue #38 P1: 诊断谱系折叠区（失败驱动自动闭环, 最近 10 条只读展示） ----
    _lin_all = auto.get("lineage") or []
    with st.expander(T("🧭 诊断谱系（失败驱动自动闭环，最近 10 条）",
                       "🧭 Diagnosis lineage (last 10)"), expanded=False):
        if not _lin_all:
            st.caption(T("尚未触发（当前失败均在 train 阶段，或尚未进入终判）；"
                         "训练/模拟阶段的工程失败也会从 issue #39 起写入此处",
                         "Not triggered yet (failures still in train stage, "
                         "or final judge not reached)"))
        else:
            _rows = []
            for _h in reversed(_lin_all[-10:]):
                _vm = _h.get("val_metrics") or {}
                _rows.append(dict(
                    轮次=_h.get("round"), 父轮=_h.get("parent_round"),
                    轴=_h.get("axis"), 动作=_h.get("action"),
                    alpha=_vm.get("alpha_score"), IC=_vm.get("ic_mean"),
                    回撤=_pct(_vm.get("max_drawdown")),
                    超额=_pct(_vm.get("excess_annual")),
                    DSR=_h.get("dsr_top1"), 试验数=_h.get("dsr_n"),
                    类型=_h.get("kind"),
                    失败原因="; ".join(_h.get("fail_reasons") or []),
                    时间=_h.get("timestamp")))
            st.dataframe(pd.DataFrame(_rows), width="stretch", hide_index=True)
            _last = _lin_all[-1]
            st.caption(T(f"最近假设: {_last.get('hypothesis') or '-'}",
                         f"Latest hypothesis: {_last.get('hypothesis') or '-'}"))
            if _last.get("deferred_final"):
                st.warning(T(f"终判延后: {_last['deferred_final']}",
                             f"Final deferred: {_last['deferred_final']}"))
        _bl = auto.get("blacklist") or []
        if _bl:
            st.caption(T(
                "⛔ 已拉黑动作（连续失败 %d 次）: " % len(_bl)
                + " · ".join(f"{b.get('axis')}:{b.get('action')}" for b in _bl),
                "⛔ Blacklisted actions: "
                + " · ".join(f"{b.get('axis')}:{b.get('action')}" for b in _bl)))
        # issue #39 P0.1: 终判工程失败记录（含错误尾巴, 供人工复核）
        _fc_all = auto.get("final_cache") or {}
        _fc_bad = {k: v for k, v in _fc_all.items()
                   if isinstance(v, dict) and v.get("failed")}
        if _fc_bad:
            st.caption(T(f"❌ 终判工程失败记录 {len(_fc_bad)} 条（不重判, 由新候选重开终判）",
                         f"❌ Failed final-judge records: {len(_fc_bad)}"))
            for _k, _v in list(_fc_bad.items())[-3:]:
                _tail = (_v.get("error_tail") or "").strip().splitlines()[-3:]
                with st.expander(T(f"❌ {_k} · 阶段 {_v.get('stage')} · {_v.get('at')}",
                                   f"❌ {_k} · {_v.get('stage')} · {_v.get('at')}"),
                                 expanded=False):
                    st.code("\n".join(_tail) or "(无错误尾巴)", language="text")
    # ---- issue #23 P0-1: 单行口径徽标, mode/phase/cost/fill_mode/label_logic_ver/
    # 文件名/时间全部取自同一结果 JSON(_caliber_badge), 与下方 13 项 KPI 同源 ----
    if _is_archived(res):
        st.error(T("⛔ 历史归档 · 非现状: 下方主 KPI 来自 75/25 旧口径结果"
                   "（mode=holdout_75_25），产生新的 walk-forward 结果后自动替换",
                   "Archived 75/25 result — not the current model"))
    st.caption(T(
        f"🏷 口径徽标（与下方 KPI 同源）: label={_bdg['label'] or '-'} · "
        f"featset={_bdg['featset'] or '-'} · target_mode={_bdg['target_mode'] or '-'} · "
        f"mode={_bdg['mode']} · phase={_bdg['phase']} · "
        f"cost={_bdg['cost'] if _bdg['cost'] is not None else '-'}"
        f"（{_bdg['cost_source'] or '-'}） · fill_mode={_bdg['fill_mode'] or '-'} · "
        f"label_logic_ver={_bdg['label_logic_ver'] if _bdg['label_logic_ver'] is not None else '-'} · "
        f"{res_name} · {res.get('saved_at') or _mtime(res_name)}",
        f"Caliber badge (same source as KPIs): label={_bdg['label'] or '-'} · "
        f"featset={_bdg['featset'] or '-'} · target_mode={_bdg['target_mode'] or '-'} · "
        f"mode={_bdg['mode']} · phase={_bdg['phase']} · "
        f"cost={_bdg['cost']} ({_bdg['cost_source'] or '-'}) · fill={_bdg['fill_mode']} · "
        f"label_logic_ver={_bdg['label_logic_ver']} · {res_name} · "
        f"{res.get('saved_at') or _mtime(res_name)}"))
    # issue #28: 超额口径与基准定义 (excess_annual=组合年化−全市场等权; pool=vs 标的池等权)
    st.caption(T(
        f"超额口径: excess_annual={_pct(_bdg['excess_annual'])}"
        f"（组合年化 − 全市场等权基准 {_pct(_bdg['benchmark_annual'])}） · "
        f"excess_pool_annual={_pct(_bdg['excess_pool_annual'])}"
        f"（组合年化 − 标的池等权基准 {_pct(_bdg['benchmark_pool_annual'])}）",
        f"Excess: excess_annual={_pct(_bdg['excess_annual'])}"
        f" (vs equal-weight all-market {_pct(_bdg['benchmark_annual'])}) · "
        f"excess_pool_annual={_pct(_bdg['excess_pool_annual'])}"
        f" (vs equal-weight pool {_pct(_bdg['benchmark_pool_annual'])})"))
    split = res.get("split", {})
    if split:
        _ph = split.get("phase") or "holdout"
        st.caption(T(f"[{_ph}] 训练截止 {split.get('train_end')} / 回测起点 {split.get('test_start')}",
                     f"[{_ph}] train end {split.get('train_end')} / OOS start {split.get('test_start')}"))
    # issue #23 P1: 成交口径提示从 config.FILL_MODE 动态生成——barrier 为生产默认,
    # close/next_open 已废弃; 不再把 close 写死成「当前生产默认」
    _fm = sim.get("fill_mode") or res.get("fill_mode")
    try:
        from research.zt_ml_tb import config as _zcfg2
        _fm = _fm or _zcfg2.FILL_MODE
        _prod_fm = _zcfg2.FILL_MODE
    except Exception:
        _prod_fm = "barrier"
    if _fm:
        _fm_txt = {"barrier": "障碍价成交（触发价即成交）",
                   "close": "触发日收盘成交",
                   "next_open": "次日开盘成交"}.get(_fm, _fm)
        _fm_tag = "当前生产默认" if _fm == _prod_fm else "已废弃口径，非生产默认"
        st.caption(T(f"成交口径: {_fm_txt}（{_fm_tag}）",
                     f"Fill assumption: {_fm} ({_fm_tag})"))

    if not res:
        st.warning(T("暂无训练结果。请先在容器内运行：",
                     "No result yet. Run inside the container:"))
        st.code("docker exec -it tommyquant python -m research.zt_ml_tb all", language="bash")
        return
    if not sim:
        st.warning(T("该结果还没有组合回测（sim）数据，请等待自动循环跑完或手动执行 sim。",
                     "No simulation attached yet; wait for the auto loop or run sim."))
        return

    # ---- issue #32: 阶段标识条(只读) —— 说明这组数值在研究流程中的位置 ----
    st.markdown(T(
        "**📌 阶段性研究成果 · 数据源 `sim_gated`（组合模拟，扣费后） · "
        "位于终判之前、达标部署生产之前 · 非实盘收益**",
        "**📌 Research-stage result · source `sim_gated` (portfolio sim, net) · "
        "before final judge / production · not live PnL**"))
    st.caption(T(
        f"主展示来源: {hero_name} · {res.get('saved_at') or _mtime(hero_name)}"
        f"（{'冠军结果' if hero_reason == 'champion' else '最新实验回退（无终判冠军）'}）",
        f"Hero source: {hero_name} · {res.get('saved_at') or _mtime(hero_name)}"
        f" ({hero_reason})"))
    # 冠军文件口径与现行配置不符时只打警示, 不静默改选其它文件(避免隐性选择偏差)
    _exp_llv, _exp_fm = 4, "barrier"
    try:
        from research.zt_ml_tb import config as _zcfg3
        _exp_llv, _exp_fm = _zcfg3.LABEL_LOGIC_VER, _zcfg3.FILL_MODE
    except Exception:
        pass
    if hero_reason == "champion" and not (
            _same_val(_bdg.get("label_logic_ver"), _exp_llv)
            and str(_bdg.get("fill_mode") or "") == str(_exp_fm)):
        st.warning(T(
            f"⚠️ 冠军结果口径与现行配置不同: label_logic_ver="
            f"{_bdg.get('label_logic_ver')} / fill_mode={_bdg.get('fill_mode')}"
            f"（现行 {_exp_llv} / {_exp_fm}）—— 保留展示，不自动改选其它文件",
            "Champion caliber differs from current config; kept as-is"))

    # 用户要求: 13 个指标不再用三行大卡片, 压成一行紧凑 KPI 条（窄屏自动换行）
    # issue #32: 13 项 KPI 全部取 hero_sim（与上方阶段条/冠军结果同一数据源）
    tgt = float(hero_sim.get("target_daily", 0.01) or 0.01)
    dly = hero_sim.get("daily_mean_ret")
    kpis = [
        (T("年化", "Annual"), _pct(hero_sim.get("annual_return"))),
        (T("基准", "Bench"), _pct(hero_sim.get("benchmark_annual"))),
        (T("超额", "Excess"), _pct(hero_sim.get("excess_annual"))),
        (T("回撤", "MaxDD"), _pct(hero_sim.get("max_drawdown"))),
        (T("胜率", "Win"), _pct(hero_sim.get("win_rate"), 1)),
        (T("夏普", "Sharpe"), f"{hero_sim.get('sharpe', '-')}"),
        (T("盈亏比", "Payoff"), f"{hero_sim.get('payoff', '-')}"),
        (T("笔数", "Trades"), f"{hero_sim.get('trades', '-')}"),
        (T("均持日", "Hold"), f"{hero_sim.get('avg_hold', '-')}"),
        (T("日均扣费", "Net"), _pct(dly, 3)),
        (T("日均零成本", "Gross"), _pct(hero_sim.get("gross_daily_mean_ret"), 3)),
        (T("目标", "Target"), f"{tgt * 100:.2f}%"),
        (T("距目标", "Gap"), _pct((dly - tgt) if dly is not None else None, 3)),
    ]
    chips = "".join(f"<span class='kpi'><i>{lab}</i>{val}</span>"
                    for lab, val in kpis)
    st.markdown(
        "<style>.kpi-strip{display:flex;flex-wrap:wrap;gap:4px 8px;}"
        ".kpi{background:rgba(80,160,255,.08);border:1px solid rgba(80,160,255,.25);"
        "border-radius:6px;padding:1px 8px;font-size:0.8rem;white-space:nowrap;}"
        ".kpi i{color:#8aa4c8;font-style:normal;margin-right:6px;}</style>"
        f"<div class='kpi-strip'>{chips}</div>",
        unsafe_allow_html=True)

    tab1, tab2, tab3, tab7, tab4, tab5, tab6 = st.tabs([
        T("净值曲线", "Equity"),
        T("分年表现", "By year"),
        T("交易明细", "Trades"),
        T("买卖流水", "Cash flows"),
        T("因子与诊断", "Factors"),
        T("交叉验证", "CV"),
        T("运行说明", "How to run"),
    ])

    with tab1:
        # issue #23 P0-4: 净值文件按当前结果 tag 派生 (ml_tb_equity{_SFX}_gated.csv),
        # 缺失只提示「当前实验无此产物」, 绝不回退无后缀旧文件
        # issue #32: 默认净值曲线固定取 hero(冠军)结果, 不随新实验 mtime 漂移
        eq_name = hero_sim.get("equity_file") or _artifact_name(
            hero_name, "ml_tb_equity", "_gated", ".csv")
        eq = _load(eq_name)
        if eq is not None and {"date", "equity"}.issubset(eq.columns):
            import plotly.graph_objects as go
            # 净值是指数级增长(万倍), 线性轴下早年贴底看似"没变化" → 提供对数刻度切换
            logsc = st.checkbox(T("对数刻度（看长期复利形态）", "Log scale"), value=False,
                                key="eq_log_scale")
            fig = go.Figure(go.Scatter(x=eq["date"], y=eq["equity"],
                                       mode="lines", name=T("策略", "Strategy")))
            fig.update_layout(height=340, margin=dict(l=10, r=10, t=20, b=10),
                              yaxis_title=T("净值", "Equity"), xaxis_title="",
                              yaxis_type="log" if logsc else "linear")
            st.plotly_chart(fig, width="stretch")
        else:
            st.info(T(f"当前实验无净值产物（{eq_name} 不存在），先运行 sim 后刷新。",
                      f"No equity artifact for this experiment ({eq_name})."))

    with tab2:
        per_year = sim.get("per_year") or {}
        if per_year:
            rows = [{"年份" if zh else "Year": y,
                     "收益" if zh else "Return": v.get("ret"),
                     "最大回撤" if zh else "MaxDD": v.get("mdd")}
                    for y, v in per_year.items()]
            st.dataframe(pd.DataFrame(rows), width="stretch", hide_index=True)
        years = res.get("years") or {}
        if not years:
            # issue #23 P0-4: roll 产物同 tag 派生, 不回退旧 ml_tb_roll.json
            roll = _load(_artifact_name(res_name, "ml_tb_roll")) or {}
            years = {b.get("block"): b for b in roll.get("blocks", [])}
        if years:
            rows = [{"期" if zh else "Period": k,
                     "IC": v.get("ic"), "Top5": v.get("top5"),
                     "全市场" if zh else "Universe": v.get("univ"),
                     "Top5涨停率" if zh else "Top5 limit": v.get("top5_limit"),
                     "全市场涨停率" if zh else "Univ limit": v.get("univ_limit")}
                    for k, v in years.items()]
            st.dataframe(pd.DataFrame(rows), width="stretch", hide_index=True)

    with tab3:
        tname = _trades_for(res_name, sim)
        trd = _load(tname) if tname else None
        if trd is None or not len(trd):
            st.info(T("当前展示的结果没有逐笔交易明细（旧结果文件已清理，或尚未运行 sim）。",
                      "No trade log for the displayed result (old artifacts removed or sim not run)."))
            st.caption(T("为避免与上方指标混淆，不会拿其它实验的成交来充数。",
                         "Trades from other experiments are not shown here."))
            st.code("docker exec -it tommyquant python -m research.zt_ml_tb sim", language="bash")
        else:
            st.caption(T(f"逐笔明细: {tname}", f"Trade log: {tname}"))
            trd["entry"] = trd["entry"].astype(str)
            trd["year"] = trd["entry"].str[:4]
            f1, f2, f3 = st.columns(3)
            years = sorted(trd["year"].unique().tolist())
            sel_y = f1.multiselect(T("年份", "Year"), years, default=years)
            reasons = (sorted(trd["reason"].dropna().unique().tolist())
                       if "reason" in trd.columns else [])
            sel_r = f2.multiselect(T("离场原因", "Exit reason"), reasons, default=reasons)
            pnl_opt = f3.selectbox(T("盈亏筛选", "PnL filter"),
                                   [T("全部", "All"), T("盈利", "Wins"),
                                    T("亏损", "Losses")])
            v = trd[trd["year"].isin(sel_y)]
            if sel_r:
                v = v[v["reason"].isin(sel_r)]
            if pnl_opt == T("盈利", "Wins"):
                v = v[v["pnl"] > 0]
            elif pnl_opt == T("亏损", "Losses"):
                v = v[v["pnl"] <= 0]
            cc = st.columns(4)
            cc[0].metric(T("笔数", "Trades"), len(v))
            cc[1].metric(T("总盈亏(元)", "Total PnL"), f"{v['pnl'].sum():,.0f}" if len(v) else "-")
            cc[2].metric(T("胜率", "Win rate"),
                         _pct((v["ret"] > 0).mean(), 1) if len(v) else "-")
            cc[3].metric(T("平均单笔", "Avg trade"),
                         _pct(v["ret"].mean(), 3) if len(v) else "-")
            cols = [c for c in ("sym", "entry", "entry_px", "exit", "exit_px",
                                "shares", "notional", "pnl", "ret", "hold",
                                "reason", "score") if c in v.columns]
            st.dataframe(_cn(v[cols].sort_values(["entry", "exit"])),
                         width="stretch", hide_index=True)
            if "reason" in v.columns and len(v):
                st.caption(T("按离场原因汇总", "Summary by exit reason"))
                grp = v.groupby("reason").agg(
                    笔数=("ret", "size"), 平均收益=("ret", "mean"),
                    总盈亏=("pnl", "sum")).reset_index()
                grp["平均收益"] = grp["平均收益"].map(lambda x: f"{x * 100:+.2f}%")
                grp["总盈亏"] = grp["总盈亏"].map(lambda x: f"{x:,.0f}")
                st.dataframe(_cn(grp), width="stretch", hide_index=True)

    with tab7:
        # issue #8: 买卖双向流水（每行带 side）, 数据来自结果 JSON 的 sim.flows
        flows = sim.get("flows") or []
        if not flows:
            st.info(T("该结果早于流水功能上线，重跑 sim 后可见买卖双向流水。",
                      "Result predates flow logging; rerun sim to populate flows."))
        else:
            fs = flows_summary(flows)
            mm = st.columns(4)
            mm[0].metric(T("买入笔数", "Buys"), fs["buys"])
            mm[1].metric(T("卖出笔数", "Sells"), fs["sells"])
            mm[2].metric(T("配平差额", "Imbalance"), fs["imbalance"])
            mm[3].metric(T("总手续费(元)", "Total fees"), f"{fs['fee_total']:,.0f}")
            opt_all, opt_buy, opt_sell = (T("全部", "All"), T("买入", "Buy"), T("卖出", "Sell"))
            sel_s = st.selectbox(T("方向筛选", "Side filter"), [opt_all, opt_buy, opt_sell])
            v = flows_table(flows, {opt_all: None, opt_buy: "buy", opt_sell: "sell"}[sel_s])
            if zh:  # 方向取值也一并中文化, 表头由 _cn 统一映射
                v = v.assign(side=v["side"].map({"buy": "买入", "sell": "卖出"}))
            st.dataframe(_cn(v), width="stretch", hide_index=True)

    with tab4:
        overall = res.get("overall") or {}
        if overall:
            st.json(overall)
        imp = res.get("importance") or []
        if not imp:
            imp = (_load(_artifact_name(res_name, "ml_tb_roll")) or {}).get("importance") or []
        if imp:
            d = pd.DataFrame(imp)
            st.bar_chart(d.set_index("name")["gain"], height=320)
        ev = res.get("event_study") or []
        if ev:
            # issue #23 P1: VER=4 标签窗口为 T+1~T+W+1, 天数按当前结果 WINDOW 动态生成
            _ev_days = (int(_w) + 1) if isinstance(_w, (int, float)) else "W+1"
            st.caption(T(f"单因子区分「未来 {_ev_days} 日出现涨停」的能力（全样本抽样）",
                         f"Single-factor AUC for a limit-up within next {_ev_days} days"))
            st.dataframe(pd.DataFrame(ev), width="stretch", hide_index=True)

    with tab5:
        # issue #23 P0-4: CV 产物按当前结果 tag 派生 (ml_cv_result{_SFX}.json),
        # 禁止回退无后缀旧文件（旧口径数据跨实验串数）
        _cv_name = _artifact_name(res_name, "ml_cv_result")
        cvres = _load(_cv_name) or {}
        folds = cvres.get("folds") or []
        summ = cvres.get("summary") or {}
        # issue #23 P1: 明确「训练段内部」, 不再提 75/25 的 25%
        st.caption(T("训练段内部 Purged 滚动 K 折（时序版交叉验证, 不触碰留出段）",
                     "Purged walk-forward CV inside the train window (holdout untouched)"))
        if not folds:
            st.info(T(f"当前实验无交叉验证产物（{_cv_name} 不存在）。运行下方命令后刷新：",
                      f"No CV artifact for this experiment ({_cv_name}). Run:"))
            st.code("docker exec -it tommyquant python -m research.zt_ml_tb cv", language="bash")
        else:
            ic = summ.get("ic") or {}
            t5 = summ.get("top5") or {}
            ic_pos = summ.get("ic_positive_folds") or {}
            cc = st.columns(3)
            cc[0].metric(T("IC 均值", "Mean IC"),
                         f"{ic.get('mean', '-')} ± {ic.get('std', '-')}")
            cc[1].metric(T("Top5 均值", "Mean Top5"), _pct(t5.get("mean")))
            cc[2].metric(T("IC 为正的折", "IC>0 folds"),
                         f"{ic_pos.get('mean', '-')}/{ic_pos.get('n', '-')}")
            rows = [{"折" if zh else "Fold": f.get("fold"),
                     "验证区间" if zh else "Val": f.get("val"),
                     "IC": f.get("ic"),
                     "Top5": f.get("top5"),
                     "全市场" if zh else "Univ": f.get("univ"),
                     "Top5涨停率" if zh else "Top5 limit": f.get("top5_limit"),
                     "全市场涨停率" if zh else "Univ limit": f.get("univ_limit")}
                    for f in folds]
            st.dataframe(pd.DataFrame(rows), width="stretch", hide_index=True)

    with tab6:
        st.markdown(T("**自动研究循环（未达标就持续调参/重训, 达标才放行生产）**",
                      "**Auto research loop (keep tuning until target, then production)**"))
        # ---- 暂停开关 (调试用): 循环仍以"是否达标"为依据, 暂停只是临时闸门 ----
        # widget key 随标志文件状态变化: 外部改文件后开关显示也跟着变（Streamlit
        # 对已存在的 key 会保留旧状态, 换 key 才能让 value= 重新生效）
        _paused_now = _is_paused()
        _tgl = st.toggle(
            T("⏸ 暂停研究循环（调试用）", "⏸ Pause research loop (debug)"),
            value=_paused_now,
            key=f"ml_auto_pause_{int(_paused_now)}",
            help=T("打开后研究循环在当前配置跑完后停止，守护进程不再拉起；"
                   "关闭后 30 秒内自动恢复。不影响数据更新与生产策略。",
                   "Stops the research loop after the current config finishes; "
                   "closing resumes within 30s."))
        if _tgl != _paused_now:
            _r = _set_paused(_tgl)
            if _r.startswith("err:"):
                st.error(T(f"暂停开关操作失败: {_r}", f"Failed to toggle pause: {_r}"))
            else:
                st.success(T("已暂停，恢复后守护进程会自动拉起" if _tgl else "已恢复，研究循环将自动重启",
                             "Paused" if _tgl else "Resumed"))
            st.rerun()
        st.caption(T(f"标志文件: `{_pause_path()}` · 当前状态: "
                     f"{'已暂停' if _paused_now else '运行中'}",
                     f"Flag file: `{_pause_path()}` · "
                     f"{'paused' if _paused_now else 'running'}"))
        st.code("docker exec -d tommyquant sh -c 'cd /app && python zt_ml_auto.py "
                "> /app/data/zt_research/ml_auto_run.log 2>&1'", language="bash")
        st.caption(T("只看实验计划: python zt_ml_auto.py --plan",
                     "Plan only: python zt_ml_auto.py --plan"))
        # issue #23 P1: 主评估已是 walk-forward 年度 OOS, 不再写 75/25
        st.markdown(T("**一键重跑（构建→walk-forward 年度 OOS 训练→组合模拟）**",
                      "**Full rerun (build → walk-forward OOS train → sim)**"))
        st.code("docker exec -it tommyquant python -m research.zt_ml_tb all", language="bash")
        st.markdown(T("**Purged 滚动 K 折（训练集内部调参/稳健性）**",
                      "**Purged walk-forward CV (inside train split)**"))
        st.code("docker exec -it tommyquant python -m research.zt_ml_tb cv", language="bash")
        st.markdown(T("**滚动重训（每 6 个月用最新数据重训一段）**",
                      "**Rolling retrain (6-month blocks)**"))
        st.code("docker exec -it tommyquant python -m research.zt_ml_tb roll", language="bash")
        st.markdown(T("**后台运行并写入日志**", "**Run in background**"))
        st.code("docker exec -d tommyquant sh -c 'cd /app && python -m research.zt_ml_tb all "
                "> /app/data/zt_research/ml_tb.log 2>&1'", language="bash")
