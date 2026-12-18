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
    st.caption(T("前 75% 时间训练 · 后 25% 回测 · 三重障碍 +5%/−3%/5 日 · 主板非 ST",
                 "75% train / 25% OOS · triple barrier +5%/−3%/5d · main-board non-ST"))
    # 用户反馈: metric 数值字体偏大占空间 → 缩小本页指标卡字号（仅作用于 stMetric）
    st.markdown(
        "<style>.stMetric [data-testid='stMetricValue']{font-size:1.15rem;}"
        ".stMetric [data-testid='stMetricLabel']{font-size:0.78rem;"
        "white-space:nowrap;}</style>",
        unsafe_allow_html=True)

    if st.button(T("🔄 刷新状态", "🔄 Refresh")):
        st.rerun()

    # 方案 A v2 (2026-12-13): 主进度条改为「当前实验阶段进度」, 按时间估算,
    # 5 秒刷新内必有可见变化 (已进行 X 分 Y 秒 每次都跳动)。
    # 批次总进度 (1440 组, 一组实验 20-40 分钟 ≈ 0.07%) 粒度太粗, 降级为 caption;
    # 顺带保留心跳时间——本次就是靠它发现循环被 ml_tb_paused 暂停了 19 小时。
    _STAGE_SECONDS = {"build": 420, "holdout": 900, "sim": 300, "val": 600, "cv": 900,
                      "wf": 2700}     # issue #10: walk-forward 12 个年度段 ≈ 45 分钟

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
        typ = float(_STAGE_SECONDS.get(stage, 300.0))
        frac = min(elapsed / typ, 0.95) if running else 0.0
        mins, secs = divmod(int(elapsed), 60)

        head = T(f"阶段: {stage} · {msg}", f"Stage: {stage} · {msg}")
        if paused:
            st.warning(head + T(" · ⏸ 研究循环已暂停 (ml_tb_paused)",
                                " · loop paused (ml_tb_paused)"))
        elif running:
            st.success(head)
        else:
            st.info(head)
        st.progress(frac, text=T(
            f"当前实验 {stage}: 已进行 {mins}分{secs:02d}秒 / 预计约 {typ / 60:.0f} 分钟"
            f"（{frac * 100:.1f}%）",
            f"Current run {stage}: {mins}m{secs:02d}s elapsed / ~{typ / 60:.0f}min"
            f" expected ({frac * 100:.1f}%)"))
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
            if auto.get("message"):
                st.caption(auto["message"])
            if auto.get("last_error"):
                st.caption(T(f"最近一次异常: {auto['last_error']}（循环会自动重试）",
                             f"Last error: {auto['last_error']} (auto retry)"))

    _live_progress()
    auto = _load("ml_tb_auto.json") or {}

    champ = _load("ml_tb_champion.json") or {}
    champ_file = champ.get("file") if champ else ""
    names = _result_names()
    latest = names[0] if names else ""

    if champ_file:
        # 冠军模式: 页面主指标永远展示“已保留模型”, 差的新实验只作为对比信息
        res_name = champ_file
        res = _load(res_name) or {}
        if not res:
            res_name = latest or res_name
            res = _load(res_name) or {}
        sim = res.get("sim_gated") or res.get("sim") or {}
        # 2026-12-09 修正: 不再用冠军的 daily_mean_ret 覆盖当前 sim ——
        # 旧实现导致「日均收益(扣费)」取冠军(旧数据)而「零成本」取当前运行,
        # 出现扣费 > 零成本的假象。扣费/零成本/目标/距目标四项均改为同源当前 sim。
        # issue #7 任务4: 口径分离 —— alpha 冠军(选股口径)与收益最优(扣费口径)分两张卡,
        # 不再用「收益更高且回撤更低才替换」的错误文案（冠军实际按 alpha_score 排序）
        cA, cB = st.columns(2)
        with cA:
            st.markdown(T("**🏆 alpha 冠军（选股口径）**", "**🏆 Alpha champion (selection)**"))
            st.caption(T(
                f"{champ.get('label') or '-'} · {res_name} · "
                f"{champ.get('saved_at') or _mtime(res_name)} · "
                f"alpha_score {champ.get('alpha_score', '-')} · "
                f"Top5超额 {_pct(champ.get('top5_excess_mean'), 3)} · "
                f"IC_IR {champ.get('alpha_ic_ir', '-')}\n"
                f"按 alpha_score 排序，与扣费后收益无关",
                f"{champ.get('label') or '-'} · {res_name} · "
                f"{champ.get('saved_at') or _mtime(res_name)} · "
                f"alpha_score {champ.get('alpha_score', '-')} · "
                f"Top5 excess {_pct(champ.get('top5_excess_mean'), 3)} · "
                f"IC_IR {champ.get('alpha_ic_ir', '-')}\n"
                f"Ranked by alpha_score, not net return"))
        with cB:
            bm = (auto or {}).get("best") or {}
            st.markdown(T("**💰 收益最优模型（扣费口径）**", "**💰 Best net-return model**"))
            # 口径守卫(2026-12-16): best 行来自旧成本/成交口径时 (cost/fill_mode
            # 与当前冠军结果不一致) 展示只会误导 —— 跨口径的 41% 不是当前模型
            # 可达的水平。口径一致才展示数字; 否则隐藏, 新口径实验产生新纪录后
            # 自动恢复, 无需人工清档。
            comparable = bool(
                bm and res
                and (str(bm.get("cost")) if bm.get("cost") is not None else "-")
                == (str(res.get("cost")) if res.get("cost") is not None else "-")
                and (bm.get("fill_mode") or "-") == (sim.get("fill_mode") or "-"))
            if comparable:
                st.caption(T(
                    f"{bm.get('label') or '-'} · 年化 {_pct(bm.get('annual_return'))} · "
                    f"回撤 {_pct(bm.get('max_drawdown'))} · "
                    f"日均 {_pct(bm.get('daily_mean_ret'), 3)}/日",
                    f"{bm.get('label') or '-'} · annual {_pct(bm.get('annual_return'))} · "
                    f"DD {_pct(bm.get('max_drawdown'))} · "
                    f"daily {_pct(bm.get('daily_mean_ret'), 3)}/day"))
            else:
                st.caption(T(
                    "历史收益最优记录因成本/成交口径变更已隐藏（跨口径不可比），"
                    "待新口径实验产生新纪录后自动恢复",
                    "Historical best-return record hidden after cost/fill-mode "
                    "change (not comparable); returns automatically once a new "
                    "record is produced under the current regime"))
        if latest and latest != res_name:
            lres = _load(latest) or {}
            lsim = lres.get("sim_gated") or lres.get("sim") or {}
            if lsim:
                st.caption(T(
                    f"本轮最新实验: {latest} · {_mtime(latest)} · "
                    f"日均 {_pct(lsim.get('daily_mean_ret'), 3)} · "
                    f"回撤 {_pct(lsim.get('max_drawdown'))}（未超越冠军即丢弃）",
                    f"Latest experiment: {latest} · {_mtime(latest)} · "
                    f"daily {_pct(lsim.get('daily_mean_ret'), 3)} · "
                    f"DD {_pct(lsim.get('max_drawdown'))} (discarded if not better)"))
    else:
        res_name = latest or "ml_tb_result.json"
        res = _load(res_name) or {}
        if names and not _has_sim(res):
            # 最新训练已完成但 sim 还没跑完: 回退到最近一次完整回测, 避免整屏 "-" 像卡死
            done = [n for n in names if _has_sim(_load(n) or {})]
            if done:
                st.info(T(
                    f"最新训练 {res_name}（{_mtime(res_name)}）已完成，组合模拟尚未结束；"
                    f"下方先显示最近一次完整回测 {done[0]}（{_mtime(done[0])}）。",
                    f"Latest run {res_name} ({_mtime(res_name)}) finished training, "
                    f"simulation still pending; showing the last completed result "
                    f"{done[0]} ({_mtime(done[0])})."))
                res_name = done[0]
                res = _load(res_name) or {}
            else:
                st.info(T("最新训练已完成，正在跑组合模拟，结果出来后本页自动更新。",
                          "Training finished, simulation running. This page updates when done."))
        sim = res.get("sim_gated") or res.get("sim") or {}
        if res:
            st.caption(T(f"结果文件: {res_name} · {_mtime(res_name)}",
                         f"Result file: {res_name} · {_mtime(res_name)}"))
    split = res.get("split", {})
    if split:
        _ph = split.get("phase") or "holdout"
        st.caption(T(f"[{_ph}] 训练截止 {split.get('train_end')} / 回测起点 {split.get('test_start')}",
                     f"[{_ph}] train end {split.get('train_end')} / OOS start {split.get('test_start')}"))
    # 成交口径提示: barrier=理想障碍价成交(乐观), close=触发日收盘成交(保守, 当前生产默认)
    _fm = sim.get("fill_mode")
    if _fm:
        _fm_txt = {"barrier": "障碍价成交（理想化口径，收益偏乐观）",
                   "close": "触发日收盘成交（保守口径，当前生产默认）",
                   "next_open": "次日开盘成交（最保守口径）"}.get(_fm, _fm)
        st.caption(T(f"成交口径: {_fm_txt}",
                     f"Fill assumption: {_fm}"))

    if not res:
        st.warning(T("暂无训练结果。请先在容器内运行：",
                     "No result yet. Run inside the container:"))
        st.code("docker exec -it tommyquant python -m research.zt_ml_tb all", language="bash")
        return
    if not sim:
        st.warning(T("该结果还没有组合回测（sim）数据，请等待自动循环跑完或手动执行 sim。",
                     "No simulation attached yet; wait for the auto loop or run sim."))
        return

    # 用户要求: 13 个指标不再用三行大卡片, 压成一行紧凑 KPI 条（窄屏自动换行）
    tgt = float(sim.get("target_daily", 0.01) or 0.01)
    dly = sim.get("daily_mean_ret")
    kpis = [
        (T("年化", "Annual"), _pct(sim.get("annual_return"))),
        (T("基准", "Bench"), _pct(sim.get("benchmark_annual"))),
        (T("超额", "Excess"), _pct(sim.get("excess_annual"))),
        (T("回撤", "MaxDD"), _pct(sim.get("max_drawdown"))),
        (T("胜率", "Win"), _pct(sim.get("win_rate"), 1)),
        (T("夏普", "Sharpe"), f"{sim.get('sharpe', '-')}"),
        (T("盈亏比", "Payoff"), f"{sim.get('payoff', '-')}"),
        (T("笔数", "Trades"), f"{sim.get('trades', '-')}"),
        (T("均持日", "Hold"), f"{sim.get('avg_hold', '-')}"),
        (T("日均扣费", "Net"), _pct(dly, 3)),
        (T("日均零成本", "Gross"), _pct(sim.get("gross_daily_mean_ret"), 3)),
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
        eq_name = sim.get("equity_file") or "ml_tb_equity_gated.csv"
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
            st.plotly_chart(fig, use_container_width=True)
        else:
            st.info(T("尚未生成净值曲线（先运行 sim）。", "Equity not generated yet."))

    with tab2:
        per_year = sim.get("per_year") or {}
        if per_year:
            rows = [{"年份" if zh else "Year": y,
                     "收益" if zh else "Return": v.get("ret"),
                     "最大回撤" if zh else "MaxDD": v.get("mdd")}
                    for y, v in per_year.items()]
            st.dataframe(pd.DataFrame(rows), use_container_width=True, hide_index=True)
        years = res.get("years") or {}
        if not years:
            roll = _load("ml_tb_roll.json") or {}
            years = {b.get("block"): b for b in roll.get("blocks", [])}
        if years:
            rows = [{"期" if zh else "Period": k,
                     "IC": v.get("ic"), "Top5": v.get("top5"),
                     "全市场" if zh else "Universe": v.get("univ"),
                     "Top5涨停率" if zh else "Top5 limit": v.get("top5_limit"),
                     "全市场涨停率" if zh else "Univ limit": v.get("univ_limit")}
                    for k, v in years.items()]
            st.dataframe(pd.DataFrame(rows), use_container_width=True, hide_index=True)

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
                         use_container_width=True, hide_index=True)
            if "reason" in v.columns and len(v):
                st.caption(T("按离场原因汇总", "Summary by exit reason"))
                grp = v.groupby("reason").agg(
                    笔数=("ret", "size"), 平均收益=("ret", "mean"),
                    总盈亏=("pnl", "sum")).reset_index()
                grp["平均收益"] = grp["平均收益"].map(lambda x: f"{x * 100:+.2f}%")
                grp["总盈亏"] = grp["总盈亏"].map(lambda x: f"{x:,.0f}")
                st.dataframe(_cn(grp), use_container_width=True, hide_index=True)

    with tab7:
        # issue #8: 买卖双向流水（每行带 side）, 数据来自结果 JSON 的 sim.flows
        flows = sim.get("flows") or []
        if not flows:
            st.info(T("该结果早于流水功能上线，重跑 sim 后可见买卖双向流水。",
                      "Result predates flow logging; rerun sim to populate flows."))
        else:
            fd = pd.DataFrame(flows)
            nb = int((fd["side"] == "buy").sum())
            ns = int((fd["side"] == "sell").sum())
            fee_sum = float(pd.to_numeric(fd.get("fee"), errors="coerce").fillna(0).sum())
            mm = st.columns(4)
            mm[0].metric(T("买入笔数", "Buys"), nb)
            mm[1].metric(T("卖出笔数", "Sells"), ns)
            mm[2].metric(T("配平差额", "Imbalance"), nb - ns)
            mm[3].metric(T("总手续费(元)", "Total fees"), f"{fee_sum:,.0f}")
            opt_all, opt_buy, opt_sell = (T("全部", "All"), T("买入", "Buy"), T("卖出", "Sell"))
            sel_s = st.selectbox(T("方向筛选", "Side filter"), [opt_all, opt_buy, opt_sell])
            v = fd if sel_s == opt_all else fd[fd["side"] == ("buy" if sel_s == opt_buy else "sell")]
            cols = [c for c in ("date", "side", "sym", "price", "shares", "notional",
                                "fee", "cash_after", "hold", "hold_days", "reason",
                                "pnl", "ret", "exit_px", "entry_px", "entry_date",
                                "score") if c in v.columns]
            v = v.sort_values(["date", "sym", "side"])[cols]
            if zh:  # 方向取值也一并中文化, 表头由 _cn 统一映射
                v = v.assign(side=v["side"].map({"buy": "买入", "sell": "卖出"}))
            st.dataframe(_cn(v), use_container_width=True, hide_index=True)

    with tab4:
        overall = res.get("overall") or {}
        if overall:
            st.json(overall)
        imp = res.get("importance") or []
        if not imp:
            imp = (_load("ml_tb_roll.json") or {}).get("importance") or []
        if imp:
            d = pd.DataFrame(imp)
            st.bar_chart(d.set_index("name")["gain"], height=320)
        ev = res.get("event_study") or []
        if ev:
            st.caption(T("单因子区分「未来 5 日出现涨停」的能力（全样本抽样）",
                         "Single-factor AUC for a limit-up within next 5 days"))
            st.dataframe(pd.DataFrame(ev), use_container_width=True, hide_index=True)

    with tab5:
        cvres = _load("ml_cv_result.json") or {}
        folds = cvres.get("folds") or []
        summ = cvres.get("summary") or {}
        st.caption(T("训练集内部 Purged 滚动 K 折（时序版交叉验证, 不偷看后 25%）",
                     "Purged walk-forward CV inside train split (no peeking at OOS 25%)"))
        if not folds:
            st.info(T("尚未生成。运行下方命令后刷新：", "Not generated yet. Run:"))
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
            st.dataframe(pd.DataFrame(rows), use_container_width=True, hide_index=True)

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
        st.markdown(T("**一键重跑（构建→75/25训练→组合模拟）**",
                      "**Full rerun (build → 75/25 train → sim)**"))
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
