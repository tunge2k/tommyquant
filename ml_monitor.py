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


def _latest_result_name() -> str:
    """取最近一次训练结果文件 (按 mtime), 兼容带 tag 后缀的实验结果"""
    best, best_t = "ml_tb_result.json", -1.0
    try:
        for n in os.listdir(_research_dir()):
            if n.startswith("ml_tb_result") and n.endswith(".json"):
                t = os.path.getmtime(os.path.join(_research_dir(), n))
                if t > best_t:
                    best, best_t = n, t
    except OSError:
        pass
    return best


def _pct(v, nd=2):
    try:
        return f"{float(v) * 100:.{nd}f}%"
    except (TypeError, ValueError):
        return "-"


def render(lang: str = "zh"):
    zh = lang == "zh"

    def T(a, b):
        return a if zh else b

    st.title(T("🧪 ML 训练监控", "🧪 ML Training Monitor"))
    st.caption(T("前 75% 时间训练 · 后 25% 回测 · 三重障碍 +5%/−3%/5 日 · 主板非 ST",
                 "75% train / 25% OOS · triple barrier +5%/−3%/5d · main-board non-ST"))

    if st.button(T("🔄 刷新状态", "🔄 Refresh")):
        st.rerun()

    status = _load("ml_tb_status.json") or {}
    running = bool(status.get("running"))
    stage = status.get("stage", "-")
    progress = int(status.get("progress", 0) or 0)
    msg = status.get("message", "")
    upd = status.get("updated_at", "-")
    text = f"{T('阶段', 'stage')}: {stage} · {msg} · {upd}"
    if running:
        st.success(text)
    else:
        st.info(text)
    st.progress(min(max(progress, 0), 100) / 100, text=f"{progress}%")

    res_name = _latest_result_name()
    res = _load(res_name) or {}
    sim = res.get("sim_gated") or res.get("sim") or {}
    split = res.get("split", {})
    if res:
        _mt = datetime.fromtimestamp(
            os.path.getmtime(os.path.join(_research_dir(), res_name))).strftime("%m-%d %H:%M")
        st.caption(T(f"结果文件: {res_name} · {_mt}", f"Result file: {res_name} · {_mt}"))
    if split:
        st.caption(T(f"训练截止 {split.get('train_end')} / 回测起点 {split.get('test_start')}",
                     f"train end {split.get('train_end')} / OOS start {split.get('test_start')}"))

    if not res:
        st.warning(T("暂无训练结果。请先在容器内运行：",
                     "No result yet. Run inside the container:"))
        st.code("docker exec -it tommyquant python /app/zt_ml_tb.py all", language="bash")
        return

    c = st.columns(5)
    c[0].metric(T("年化收益", "Annual"), _pct(sim.get("annual_return")))
    c[1].metric(T("基准年化", "Benchmark"), _pct(sim.get("benchmark_annual")))
    c[2].metric(T("超额年化", "Excess"), _pct(sim.get("excess_annual")))
    c[3].metric(T("最大回撤", "Max DD"), _pct(sim.get("max_drawdown")))
    c[4].metric(T("胜率", "Win rate"), _pct(sim.get("win_rate"), 1))

    c2 = st.columns(4)
    c2[0].metric(T("夏普", "Sharpe"), f"{sim.get('sharpe', '-')}")
    c2[1].metric(T("盈亏比", "Payoff"), f"{sim.get('payoff', '-')}")
    c2[2].metric(T("交易笔数", "Trades"), f"{sim.get('trades', '-')}")
    c2[3].metric(T("平均持有(日)", "Avg hold"), f"{sim.get('avg_hold', '-')}")

    tab1, tab2, tab3, tab4, tab5 = st.tabs([
        T("净值曲线", "Equity"),
        T("分年表现", "By year"),
        T("因子与诊断", "Factors"),
        T("交叉验证", "CV"),
        T("运行说明", "How to run"),
    ])

    with tab1:
        eq_name = sim.get("equity_file") or "ml_tb_equity_gated.csv"
        eq = _load(eq_name)
        if eq is not None and {"date", "equity"}.issubset(eq.columns):
            import plotly.graph_objects as go
            fig = go.Figure(go.Scatter(x=eq["date"], y=eq["equity"],
                                       mode="lines", name=T("策略", "Strategy")))
            fig.update_layout(height=340, margin=dict(l=10, r=10, t=20, b=10),
                              yaxis_title=T("净值", "Equity"), xaxis_title="")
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

    with tab4:
        cvres = _load("ml_cv_result.json") or {}
        folds = cvres.get("folds") or []
        summ = cvres.get("summary") or {}
        st.caption(T("训练集内部 Purged 滚动 K 折（时序版交叉验证, 不偷看后 25%）",
                     "Purged walk-forward CV inside train split (no peeking at OOS 25%)"))
        if not folds:
            st.info(T("尚未生成。运行下方命令后刷新：", "Not generated yet. Run:"))
            st.code("docker exec -it tommyquant python /app/zt_ml_tb.py cv", language="bash")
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

    with tab5:
        st.markdown(T("**一键重跑（构建→75/25训练→组合模拟）**",
                      "**Full rerun (build → 75/25 train → sim)**"))
        st.code("docker exec -it tommyquant python /app/zt_ml_tb.py all", language="bash")
        st.markdown(T("**Purged 滚动 K 折（训练集内部调参/稳健性）**",
                      "**Purged walk-forward CV (inside train split)**"))
        st.code("docker exec -it tommyquant python /app/zt_ml_tb.py cv", language="bash")
        st.markdown(T("**滚动重训（每 6 个月用最新数据重训一段）**",
                      "**Rolling retrain (6-month blocks)**"))
        st.code("docker exec -it tommyquant python /app/zt_ml_tb.py roll", language="bash")
        st.markdown(T("**后台运行并写入日志**", "**Run in background**"))
        st.code("docker exec -d tommyquant sh -c 'cd /app && python zt_ml_tb.py all "
                "> /app/data/zt_research/ml_tb.log 2>&1'", language="bash")
