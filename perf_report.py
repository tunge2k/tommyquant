# -*- coding: utf-8 -*-
"""绩效报告 —— 基于 QuantStats 生成 HTML tearsheet

QuantStats 官方包 (0.0.64) 锁定 numpy<2.0, 在 Python 3.13 上无法安装;
这里使用其 numpy2 兼容分支 quantstats-lumi, 模块名与 API 保持一致。
"""
import os
import re

import pandas as pd


# QuantStats 报告为英文, 无语言参数。系统语言为中文时, 仅替换标签之间的可见文本
# (不触碰属性/脚本), 使绩效表格与页面标题与界面语言一致。
_ZH = {
    # 表头 / 分区
    "Strategy": "策略",
    "Benchmark": "基准",
    "Returns": "收益",
    "Key Performance Metrics": "核心绩效指标",
    "Performance Metrics": "绩效指标",
    "EOY Returns": "年度收益",
    "Worst 10 Drawdowns": "最差 10 次回撤",
    # 区间与基础
    "Start Period": "起始日期",
    "End Period": "结束日期",
    "Risk-Free Rate %": "无风险利率 %",
    "Time in Market %": "在场时间 %",
    # 收益
    "Total Return": "累计收益",
    "CAGR% (Annual Return)": "年化收益率 (CAGR)%",
    "MTD %": "本月 %",
    "3M %": "近3月 %",
    "6M %": "近6月 %",
    "YTD %": "年初至今 %",
    "1Y %": "近1年 %",
    "3Y (ann.) %": "近3年年化 %",
    "5Y (ann.) %": "近5年年化 %",
    "10Y (ann.) %": "近10年年化 %",
    "All-time (ann.) %": "全周期年化 %",
    # 风险调整收益
    "Sharpe": "夏普比率",
    "Prob. Sharpe Ratio %": "盈利夏普概率 %",
    "Smart Sharpe": "稳健夏普",
    "Sortino": "索提诺比率",
    "Smart Sortino": "稳健索提诺",
    "Sortino/√2": "索提诺/√2",
    "Smart Sortino/√2": "稳健索提诺/√2",
    "Omega": "欧米伽比率",
    "Calmar": "卡玛比率",
    "Information Ratio": "信息比率",
    "Treynor Ratio": "特雷诺比率",
    "R^2": "R²",
    "Correlation": "相关系数",
    "Corr to Benchmark": "与基准相关性",
    "Alpha": "阿尔法",
    "Beta": "贝塔",
    # 回撤与波动
    "Max Drawdown %": "最大回撤 %",
    "Longest DD Days": "最长回撤天数",
    "Avg. Drawdown Days": "平均回撤天数",
    "Time Underwater (Days)": "水下时间 (天)",
    "Time to Recovery (Days)": "恢复时间 (天)",
    "Recovery Factor": "恢复因子",
    "Serenity Index": "平静指数",
    "Ulcer Index": "溃疡指数",
    "RoMaD": "回撤回报比 (RoMaD)",
    "Volatility (ann.) %": "年化波动率 %",
    "Skew": "偏度",
    "Kurtosis": "峰度",
    # 尾部/分布
    "Daily Value-at-Risk %": "日度 VaR %",
    "Expected Shortfall (cVaR) %": "预期尾部损失 (cVaR) %",
    "5th Percentile Tail Loss %": "5% 分位尾部损失 %",
    "Tail Ratio": "尾部比率",
    "Outlier Win Ratio": "异常盈利比",
    "Outlier Loss Ratio": "异常亏损比",
    # 期望值 / 凯利
    "Expected Daily %": "预期日收益 %",
    "Expected Monthly %": "预期月收益 %",
    "Expected Yearly %": "预期年收益 %",
    "Kelly Criterion %": "凯利准则 %",
    "Risk of Ruin %": "破产风险 %",
    "Annualized Return on Risk Capital %": "风险资本年化收益 %",
    # 胜率 / 盈亏
    "Win Days %": "盈利天数占比 %",
    "Win Days": "盈利天数",
    "Loss Days": "亏损天数",
    "Win Month %": "盈利月占比 %",
    "Win Quarter %": "盈利季占比 %",
    "Win Year %": "盈利年占比 %",
    "Percent Positive Months": "正收益月份占比",
    "Avg. Up Month %": "平均上涨月 %",
    "Avg. Down Month %": "平均下跌月 %",
    "Best Day %": "最佳单日 %",
    "Best Month %": "最佳单月 %",
    "Best Year %": "最佳年度 %",
    "Worst Day %": "最差单日 %",
    "Worst Year %": "最差年度 %",
    "Worst 1-Month Return %": "最差1月收益 %",
    "Worst 3-Month Return %": "最差3月收益 %",
    "Max Consecutive Wins": "最大连胜次数",
    "Max Consecutive Losses": "最大连亏次数",
    "Gain/Pain Ratio": "盈亏比",
    "Gain/Pain (1M)": "盈亏比 (1月)",
    "Payoff Ratio": "回报比",
    "Profit Factor": "盈利因子",
    "Common Sense Ratio": "常识比率",
    "CPC Index": "CPC 指数",
}


def _localize_html_zh(path: str) -> None:
    """把报告 HTML 中标签之间的英文文本节点替换为中文 (属性/脚本保持不变)"""
    with open(path, encoding="utf-8") as f:
        html = f.read()

    def repl(mo):
        inner = mo.group(1)
        key = inner.strip()
        val = _ZH.get(key)
        if not val:
            return mo.group(0)
        lead = inner[:len(inner) - len(inner.lstrip())]
        trail = inner[len(inner.rstrip()):]
        return f">{lead}{val}{trail}<"

    html = re.sub(r">([^<>]+)<", repl, html)
    with open(path, "w", encoding="utf-8") as f:
        f.write(html)


def _import_qs():
    """量化绩效库: 官方包模块名为 quantstats, lumi 分支为 quantstats_lumi"""
    try:
        import quantstats as qs
        return qs
    except ImportError:
        import quantstats_lumi as qs
        return qs


def available() -> bool:
    """QuantStats 是否可用 (镜像未安装时界面降级提示)"""
    try:
        _import_qs()
        return True
    except Exception:
        return False


def build_tearsheet(m: pd.DataFrame, out_path: str,
                    title: str = "托米量化 · 策略绩效报告",
                    lang: str = "zh") -> tuple[bool, str]:
    """生成 HTML 绩效报告

    m: 含 date / strat(净值, 起点=100) / bench(可选) 的 DataFrame
    lang: 界面语言 zh/en; zh 时把报告标签本地化为中文
    返回 (是否成功, 路径或错误信息)
    """
    if m is None or len(m) < 30:
        return False, "净值曲线太短，至少需要 30 个交易日"
    if "strat" not in getattr(m, "columns", []):
        return False, "缺少净值列，无法生成报告"

    try:
        import matplotlib
        matplotlib.use("Agg")          # 容器内无显示设备
        import matplotlib.pyplot as plt
        plt.rcParams["font.sans-serif"] = ["DejaVu Sans"]
        plt.rcParams["axes.unicode_minus"] = False
        qs = _import_qs()
    except Exception as exc:
        return False, f"QuantStats 不可用: {exc}"

    df = m[["date", "strat"] + (["bench"] if "bench" in m.columns else [])].copy()
    df["date"] = pd.to_datetime(df["date"])
    df = df.drop_duplicates("date").set_index("date").sort_index()
    rets = df["strat"].pct_change().dropna()
    if len(rets) < 30:
        return False, "有效收益率样本不足 30 个交易日"

    bm = None
    if "bench" in df.columns and df["bench"].notna().sum() > 30:
        bm = df["bench"].pct_change().dropna()

    os.makedirs(os.path.dirname(out_path) or ".", exist_ok=True)
    try:
        qs.reports.html(rets, benchmark=bm, output=out_path, title=title,
                        download_filename=os.path.basename(out_path))
    except Exception as exc:
        return False, f"生成失败: {exc}"

    if not os.path.exists(out_path):
        return False, "生成失败: 未产生输出文件"
    if lang == "zh":
        try:
            _localize_html_zh(out_path)
        except Exception:
            pass  # 本地化失败不影响报告可用性
    return True, out_path
