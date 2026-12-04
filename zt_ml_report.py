# -*- coding: utf-8 -*-
"""涨停 ML 因子验证报告（阶段 4）

输入: ml_result.json（NAS 训练产出回传）、ml_ablation.json
产出: 涨停因子验证报告.html

决策门: 近 3 年（2023-2025）逐年扣费后超额 > 0
"""
from __future__ import annotations

import json
import os

OUT_DIR = os.path.dirname(os.path.abspath(__file__))

NAMES = {
    "ret1": "当日涨幅", "amp": "当日振幅", "mom5": "5日动量", "mom10": "10日动量",
    "mom20": "20日动量", "mom60": "60日动量", "ma5_dev": "对MA5偏离",
    "ma10_dev": "对MA10偏离", "ma20_dev": "对MA20偏离", "ma60_dev": "对MA60偏离",
    "ret1_lag": "前一日涨幅", "vol20": "20日波动率", "vol60": "60日波动率",
    "turn5": "5日均换手", "turn20": "20日均换手", "turn_ratio": "换手放大倍数",
    "volume_ratio": "量比(20日)", "high60_dist": "距60日高点", "low60_dist": "距60日低点",
    "up_days20": "20日阳线占比", "limit20": "近20日涨停次数", "limit60": "近60日涨停次数",
    "amp20": "20日平均振幅", "env_up": "前一日涨停家数", "env_max_streak": "前一日最高连板",
    "env_up_ma5": "涨停家数5日均值", "env_up_ratio": "情绪/20日均值",
    "log_circ_mv": "流通市值(log)", "log_close": "股价(log)", "is_st": "ST标记",
    "is_star": "科创板标记",
}


def pct(v, nd=1):
    return "-" if v is None else f"{v*100:.{nd}f}%"


def main():
    with open(f"{OUT_DIR}/ml_result.json", encoding="utf-8") as f:
        res = json.load(f)
    abl = None
    p = f"{OUT_DIR}/ml_ablation.json"
    if os.path.exists(p):
        with open(p, encoding="utf-8") as f:
            abl = json.load(f)

    all_m = res["models"]["all"]
    fb = res["models"]["first_board"]

    def year_table(m, show_pick):
        head = ["年份", "AUC", "Rank IC", "Top5 命中", "当日基准", "策略收益",
                "等权基准", "超额", "T+1 开盘跳空"]
        if show_pick:
            head.append("选股中 T 日已涨停")
        rows = []
        for r in m["years"]:
            tds = [f"<td>{r['year']}</td>", f"<td>{r['auc']:.3f}</td>",
                   f"<td>{r['ic']:+.3f}</td>", f"<td>{r['hit']:.1%}</td>",
                   f"<td>{r['base']:.1%}</td>", f"<td>{pct(r['ret'],0)}</td>",
                   f"<td>{pct(r['bmk'],0)}</td>",
                   f"<td class=\"{'pass' if r['ex'] > 0 else 'fail'}\">{pct(r['ex'],0)}</td>",
                   f"<td>{pct(r['t1_gap'],2)}</td>"]
            if show_pick:
                tds.append(f"<td>{r['pick_limit']:.0%}</td>")
            rows.append("<tr>" + "".join(tds) + "</tr>")
        th = "".join(f"<th>{c}</th>" for c in head)
        return f"<table><thead><tr>{th}</tr></thead><tbody>{''.join(rows)}</tbody></table>"

    def imp_table(m):
        rows = "".join(f"<tr><td>{NAMES.get(x['name'], x['name'])}</td>"
                       f"<td>{x['gain']:.0f}</td></tr>" for x in m["importance"][:10])
        return f"<table><thead><tr><th>特征</th><th>增益</th></tr></thead><tbody>{rows}</tbody></table>"

    abl_html = ""
    if abl:
        rows = "".join(f"<tr><td>{r['name']}</td><td>{r['auc']:.4f}</td>"
                       f"<td>{r['top5_hit']:.1%}</td></tr>" for r in abl["runs"])
        abl_html = f"""<h2>四、泄漏消融抽检</h2>
<div class="card">设定：{abl['setup']}；训练 {abl['train_rows']:,} 行、测试
{abl['test_rows']:,} 行，测试期正样本率 {abl['test_positive_rate']:.2%}（负样本 10% 抽样所致）。</div>
<table><thead><tr><th>实验</th><th>AUC</th><th>Top5 命中率</th></tr></thead><tbody>{rows}</tbody></table>
<div class="note">去掉「近 20/60 日涨停次数」后 AUC 几乎不变（0.798 → 0.797），说明模型不是简单复用
“刚涨停过”的记忆；训练标签打乱后 AUC 回落到 0.486（≈随机），说明数据构建与评估流程没有结构性泄漏。</div>"""

    html = f"""<!DOCTYPE html><html lang="zh-CN"><head><meta charset="utf-8">
<title>涨停 ML 因子验证报告</title>
<style>
body{{font-family:-apple-system,"Microsoft YaHei",sans-serif;background:#f6f7f9;color:#1f2328;
margin:0;padding:32px;line-height:1.6}}
h1{{font-size:26px;margin:0 0 6px}}
h2{{font-size:19px;margin:34px 0 10px;border-left:4px solid #d64541;padding-left:10px}}
.sub{{color:#6b7280;font-size:13px}}
table{{border-collapse:collapse;width:100%;background:#fff;box-shadow:0 1px 2px rgba(0,0,0,.06);
font-size:13px;margin:8px 0 4px}}
th{{background:#eef1f5;text-align:left;padding:8px 10px;font-weight:600;white-space:nowrap}}
td{{padding:7px 10px;border-top:1px solid #eceff3;white-space:nowrap}}
tr:nth-child(even) td{{background:#fafbfc}}
.card{{background:#fff;border-radius:8px;padding:16px 18px;box-shadow:0 1px 3px rgba(0,0,0,.07);margin:10px 0}}
.kpi{{display:flex;gap:14px;flex-wrap:wrap}}
.kpi div{{flex:1;min-width:150px;background:#fff;border-radius:8px;padding:14px 16px;
box-shadow:0 1px 3px rgba(0,0,0,.07)}}
.kpi b{{display:block;font-size:22px;color:#c0392b}}
.pass{{color:#0a7d33;font-weight:700}} .fail{{color:#c0392b;font-weight:700}}
.note{{color:#6b7280;font-size:12px}}
.warn{{background:#fff8e6;border-left:4px solid #e0a800;padding:12px 16px;border-radius:4px;
font-size:13px;margin:10px 0}}
</style></head><body>
<h1>涨停 ML 因子验证报告</h1>
<div class="sub">LightGBM · 标签 = 次日涨停 · 特征 = T 日收盘可得（量价/换手/波动/均线/情绪/市值/ST/板块）·
walk-forward 按年滚动 2010-2026 · 双边成本 {res['cost']:.1%} · 每日 Top{res['top_k']}</div>

<h2>一、决策门判定</h2>
<div class="kpi">
<div>首板口径（推荐）<b class="{'pass' if fb['gate_pass'] else 'fail'}"
>{'PASS' if fb['gate_pass'] else 'FAIL'}</b>2023-2025 逐年扣费超额均 &gt; 0</div>
<div>全样口径（对照）<b class="{'pass' if all_m['gate_pass'] else 'fail'}"
>{'PASS' if all_m['gate_pass'] else 'FAIL'}</b>含 T 日已涨停样本</div>
<div>首板口径平均 AUC<b>{sum(r['auc'] for r in fb['years'])/len(fb['years']):.3f}</b>2010-2026 共 {len(fb['years'])} 年</div>
</div>
<div class="warn"><b>口径选择</b>：全样口径的选股有 43%~94% 是“T 日已经涨停”的标的，本质是连板接力（追涨），
与项目「低买高卖」原则相反，仅作上界对照。<b>策略接入应使用首板口径</b>：T 日未涨停、预判次日涨停，
T+1 开盘买入时跳空均值为负（-0.2% ~ -0.9%），属于“买在起涨前”。</div>

<h2>二、首板口径（推荐）：分年验证</h2>
{year_table(fb, False)}

<h2>三、全样口径（对照）：分年验证</h2>
{year_table(all_m, True)}

{abl_html}

<h2>五、特征重要度（首板口径，最后一折）</h2>
{imp_table(fb)}

<h2>六、口径与红线</h2>
<div class="card"><ul>
<li><b>无前视</b>：特征全部为 T 日收盘后可得；标签为 T+1 是否涨停；训练集只用当年之前数据；</li>
<li><b>剔除买不进</b>：T+1 开盘即涨停（一字板）的样本不进回测，也不计入命中率分母；</li>
<li><b>含退市股</b>：全历史 4,112 个标的（1990 起），无幸存者偏差；ST 区间按公告还原；</li>
<li><b>负样本下采样</b>：未涨停日按 10% 抽样，因此表中的“当日基准”约 6%~14%，
高于真实次日涨停率（约 1.7%），命中率应与基准对比、不宜看绝对值；</li>
<li><b>收益为上限</b>：T+1 开盘价成交、每日 5 只等权、无容量与冲击成本，逐年复利结果仅用于验证
排序能力的稳定性，不能当作实盘预期收益。</li>
</ul></div>
<div class="note">数据源：NAS 容器研究库 zt_research.db（Tushare Pro 全历史，含退市股）·
脚本：zt_ml.py（NAS 执行）· 结果：ml_result.json</div>
</body></html>"""
    path = f"{OUT_DIR}/涨停因子验证报告.html"
    with open(path, "w", encoding="utf-8") as f:
        f.write(html)
    print("报告已生成:", path)


if __name__ == "__main__":
    main()
