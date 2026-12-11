"""回测结果图表与指标面板 (拆分自 streamlit_app.py)"""
import streamlit as st
import pandas as pd
import plotly.graph_objects as go
import price_limits   # 拆分后本模块独立可导入, 必须显式引入

def _em_secid(code) -> str:
    """代码 → 东方财富 secid (沪 1. / 深与北 0.), 与东财网页数据源一致

    A股市场代码前缀:
      沪市(1.): 6xxxxx(主板) / 9xxxxx(B股) / 5xxxxx(ETF·基金, 含510/511/512/513/515/518/56/588)
      深市(0.): 0xxxxx(主板) / 3xxxxx(创业板) / 1xxxxx(ETF·LOF, 含15/16/18) / 2xxxxx(B股)
      北市(0.): 4xxxxx / 8xxxxx
    """
    c = str(code).strip().lower()
    if "." in c:
        return c
    if c.startswith("sh"):
        return "1." + c[2:]
    if c.startswith(("sz", "bj")):
        return "0." + c[2:]
    if c.startswith(("6", "9", "5")):        # 5xxxxx = 沪市 ETF/基金
        return "1." + c
    return "0." + c


def _fmt_px(v, code) -> str:
    """价格格式化: ETF 场内基金保留 3 位小数 (行业惯例, 如 1.928), 股票 2 位"""
    if v is None or (isinstance(v, float) and (v != v)):
        return "-"
    try:
        fv = float(v)
    except (TypeError, ValueError):
        return str(v)
    if price_limits.is_etf(str(code)):
        return f"{fv:,.3f}"
    return f"{fv:,.2f}"


# ==================== 回测结果展示 (参考掘金量化: 左图右指标 + 双 Tab) ====================

def _pc(v):
    """涨红跌绿 (赛博朋克去艳化)"""
    if v is None:
        return "#8b95b5"
    return "#ff4d6d" if v > 0 else ("#3ddc84" if v < 0 else "#8b95b5")


def _benchmark_align(curve):
    """策略净值 与 沪深300 对齐, 统一以起始日 = 100"""
    import data_manager
    c = curve[["date", "value"]].copy()
    c["date"] = pd.to_datetime(c["date"])
    c["strat"] = c["value"] / float(c["value"].iloc[0]) * 100
    try:
        bm = data_manager.get_benchmark_curve()
    except Exception:
        bm = None
    if bm is None or len(bm) == 0:
        return c, None
    b = bm.copy()
    b["date"] = pd.to_datetime(b["date"])
    m = c.merge(b[["date", "close"]], on="date", how="left")
    m["close"] = m["close"].ffill().bfill()
    if pd.isna(m["close"].iloc[0]) or float(m["close"].iloc[0]) == 0:
        return c, None
    m["bench"] = m["close"] / float(m["close"].iloc[0]) * 100
    return m, b


def _bench_extra(m):
    """基准相关指标: 基准收益/年化/波动/回撤/Beta/信息比率"""
    out = {}
    if m is None or "bench" not in getattr(m, "columns", []):
        return out
    if len(m) < 5:
        return out
    rs = m["strat"].pct_change().dropna().reset_index(drop=True)
    rb = m["bench"].pct_change().dropna().reset_index(drop=True)
    n = int(min(len(rs), len(rb)))
    if n < 5:
        return out
    rs, rb = rs.iloc[:n], rb.iloc[:n]
    last = float(m["bench"].iloc[-1]) / 100
    years = max(n / 252.0, 1e-6)
    out["bench_return"] = (last - 1) * 100
    out["bench_cagr"] = (last ** (1 / years) - 1) * 100
    var_b = rb.var()
    if var_b and var_b > 0:
        out["beta"] = float(rs.cov(rb) / var_b)
    diff = rs - rb
    sd = diff.std()
    out["ir"] = float(diff.mean() / sd * (252 ** 0.5)) if sd and sd > 0 else None
    out["vol"] = float(rs.std() * (252 ** 0.5) * 100)
    bn = m["bench"] / 100
    out["bench_mdd"] = float((bn / bn.cummax() - 1).min() * 100)
    return out


def _metric_panel(p, e):
    """掘金风格指标面板 (22 项, 单栏紧凑)"""
    def _m(v):
        return "-" if v is None else f"{float(v):,.2f}"

    def _p(v):
        return "-" if v is None else f"{float(v):+.2f}%"

    init_v = float(p.get("initial_capital", 0) or 0)
    final_v = float(p.get("final_value", 0) or 0)
    pnl = final_v - init_v
    ret = p.get("total_return")
    cagr = p.get("cagr")
    bench_ret = e.get("bench_return")
    beta = e.get("beta")
    alpha = None
    treynor = None
    if beta is not None and e.get("bench_cagr") is not None and cagr is not None:
        alpha = cagr - beta * e["bench_cagr"]
    if beta not in (None, 0) and cagr is not None:
        treynor = cagr / beta
    excess = None if (ret is None or bench_ret is None) else ret - bench_ret

    # 赛博朋克暗色面板: 深空黑底 + 霓虹青数值 + 次要文字提亮
    rows = [
        ("期初资产", _m(init_v), "#f5f8ff"),
        ("期末资金", _m(final_v), "#f5f8ff"),
        ("累计盈亏", _m(pnl), _pc(pnl)),
        ("累计手续费", _m(p.get("total_cost", 0)), "#c0cbe8"),
        ("基准收益率", _p(bench_ret), _pc(bench_ret)),
        ("策略收益率", _p(ret), _pc(ret)),
        ("年化收益率", _p(cagr), _pc(cagr)),
        ("超额收益率", _p(excess), _pc(excess)),
        ("最大回撤", _p(p.get("max_drawdown")), "#3ddc84"),
        ("基准最大回撤", _p(e.get("bench_mdd")), "#3ddc84"),
        ("胜率", "-" if p.get("win_rate") is None else f"{float(p['win_rate']):.2f}%", "#f5f8ff"),
        ("盈亏比", "-" if not p.get("profit_factor") else f"{float(p['profit_factor']):.2f}", "#f5f8ff"),
        ("夏普比率", "-" if p.get("sharpe") is None else f"{float(p['sharpe']):.2f}", "#f5f8ff"),
        ("索提诺比率", "-" if p.get("sortino") is None else f"{float(p['sortino']):.2f}", "#f5f8ff"),
        ("卡玛比率", "-" if p.get("calmar") is None else f"{float(p['calmar']):.2f}", "#f5f8ff"),
        ("收益波动率", _p(e.get("vol")), "#f5f8ff"),
        ("贝塔 Beta", "-" if beta is None else f"{beta:.2f}", "#f5f8ff"),
        ("阿尔法 Alpha", _p(alpha), _pc(alpha)),
        ("信息比率", "-" if e.get("ir") is None else f"{e['ir']:.2f}", "#f5f8ff"),
        ("特雷诺比率", _p(treynor), _pc(treynor)),
        ("交易天数", f"{int(p.get('days', 0) or 0)}", "#f5f8ff"),
        ("成交笔数", f"{int(p.get('trades_count', 0) or 0)}", "#f5f8ff"),
    ]
    html = "".join(
        '<div style="display:flex;justify-content:space-between;align-items:baseline;'
        'padding:5px 4px;border-bottom:1px solid rgba(0,229,255,0.10);font-size:12.5px;'
        'font-family:Inter,-apple-system,"PingFang SC","Microsoft YaHei",sans-serif">'
        f'<span style="color:#c0cbe8;font-weight:500">{k}</span>'
        f'<span style="font-weight:600;color:{c};font-variant-numeric:tabular-nums;'
        f'letter-spacing:-0.005em">{v}</span></div>'
        for k, v, c in rows)
    st.markdown(
        '<div style="background:linear-gradient(135deg,#141430 0%,#0a0a1f 100%);'
        'border:1px solid rgba(0,229,255,0.22);border-radius:12px;'
        'padding:10px 14px;box-shadow:0 0 10px rgba(0,229,255,0.06)">' + html + '</div>',
        unsafe_allow_html=True)


def _chart_equity(m):
    fig = go.Figure()
    fig.add_trace(go.Scatter(x=m["date"], y=m["strat"], name="策略收益",
                             line=dict(width=2.8, color="#00e5ff")))
    if "bench" in m.columns:
        fig.add_trace(go.Scatter(x=m["date"], y=m["bench"], name="沪深300",
                                 line=dict(width=1.7, color="#ffb020")))
        fig.add_trace(go.Scatter(x=m["date"], y=m["strat"] - m["bench"], name="超额收益",
                                 line=dict(width=1.4, color="#a78bfa", dash="dot")))
    fig.update_layout(
        height=260, margin=dict(l=10, r=10, t=30, b=10),
        paper_bgcolor="#141430", plot_bgcolor="#141430",
        yaxis_title=dict(text="累计收益 (起点=100)", font=dict(size=11, color="#c0cbe8")),
        font=dict(family="Inter,-apple-system,'PingFang SC','Microsoft YaHei',sans-serif",
                  size=11, color="#f5f8ff"),
        hovermode="x unified",
        hoverlabel=dict(bgcolor="#1a1f2e", font_size=12, font_family="Inter,-apple-system,'PingFang SC','Microsoft YaHei',sans-serif"),
        legend=dict(orientation="h", y=1.18, x=0, font=dict(size=11, color="#c0cbe8")),
        xaxis=dict(showgrid=False, showline=True, linecolor="rgba(0,229,255,0.22)",
                   tickfont=dict(size=10, color="#c0cbe8")),
        yaxis=dict(showgrid=True, gridcolor="rgba(0,229,255,0.08)", showline=False, zeroline=False,
                   tickfont=dict(size=10, color="#c0cbe8")),
    )
    st.plotly_chart(fig, use_container_width=True, config={"scrollZoom": True})


def _chart_drawdown(m):
    fig = go.Figure()
    ds = (m["strat"] / m["strat"].cummax() - 1) * 100
    fig.add_trace(go.Scatter(x=m["date"], y=ds, name="策略回撤",
                             line=dict(width=2.0, color="#ff4d6d"),
                             fill="tozeroy", fillcolor="rgba(255,77,109,0.12)"))
    if "bench" in m.columns:
        db = (m["bench"] / m["bench"].cummax() - 1) * 100
        fig.add_trace(go.Scatter(x=m["date"], y=db, name="沪深300回撤",
                                 line=dict(width=1.5, color="#ffb020")))
    fig.update_layout(
        height=200, margin=dict(l=10, r=10, t=30, b=10),
        paper_bgcolor="#141430", plot_bgcolor="#141430",
        yaxis_title=dict(text="回撤 %", font=dict(size=11, color="#c0cbe8")),
        font=dict(family="Inter,-apple-system,'PingFang SC','Microsoft YaHei',sans-serif",
                  size=11, color="#f5f8ff"),
        hovermode="x unified",
        hoverlabel=dict(bgcolor="#1a1f2e", font_size=12, font_family="Inter,-apple-system,'PingFang SC','Microsoft YaHei',sans-serif"),
        legend=dict(orientation="h", y=1.22, x=0, font=dict(size=11, color="#c0cbe8")),
        xaxis=dict(showgrid=False, showline=True, linecolor="rgba(0,229,255,0.22)",
                   tickfont=dict(size=10, color="#c0cbe8")),
        yaxis=dict(showgrid=True, gridcolor="rgba(0,229,255,0.08)", showline=False, zeroline=False,
                   tickfont=dict(size=10, color="#c0cbe8"), tickformat=".1f"),
    )
    st.plotly_chart(fig, use_container_width=True, config={"scrollZoom": True})


def _chart_daily(m):
    rs = m["strat"].pct_change() * 100
    fig = go.Figure()
    fig.add_trace(go.Bar(x=m["date"], y=rs, name="策略日收益",
                         marker_color=["#ff4d6d" if v > 0 else "#3ddc84" for v in rs.fillna(0)],
                         marker_line_width=0))
    if "bench" in m.columns:
        rb = m["bench"].pct_change() * 100
        fig.add_trace(go.Scatter(x=m["date"], y=rb, name="沪深300日收益",
                                 line=dict(width=1.5, color="#ffb020")))
    fig.update_layout(
        height=200, margin=dict(l=10, r=10, t=30, b=10),
        paper_bgcolor="#141430", plot_bgcolor="#141430",
        yaxis_title=dict(text="日收益 %", font=dict(size=11, color="#c0cbe8")),
        font=dict(family="Inter,-apple-system,'PingFang SC','Microsoft YaHei',sans-serif",
                  size=11, color="#f5f8ff"),
        hovermode="x unified",
        hoverlabel=dict(bgcolor="#1a1f2e", font_size=12, font_family="Inter,-apple-system,'PingFang SC','Microsoft YaHei',sans-serif"),
        bargap=0.15,
        legend=dict(orientation="h", y=1.22, x=0, font=dict(size=11, color="#c0cbe8")),
        xaxis=dict(showgrid=False, showline=True, linecolor="rgba(0,229,255,0.22)",
                   tickfont=dict(size=10, color="#c0cbe8")),
        yaxis=dict(showgrid=True, gridcolor="#f1f5f9", showline=False, zeroline=True,
                   zerolinecolor="#e8ecf1", zerolinewidth=1,
                   tickfont=dict(size=10, color="#94a3b8"), tickformat=".1f"),
    )
    st.plotly_chart(fig, use_container_width=True, config={"scrollZoom": True})


# ==================== 参数稳健性 / 滚动样本外 ====================

