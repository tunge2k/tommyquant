# -*- coding: utf-8 -*-
"""涨停事件统计报告（阶段 3）

输入: events_features.parquet / controls_features.parquet（NAS 研究目录）
产出: 涨停事件统计报告.html + stats_summary.json

核心决策门: 量价特征单特征 AUC ≥ 0.65 → 进入阶段 4 ML 建模
"""
from __future__ import annotations

import json
import os

import numpy as np
import pandas as pd
from sklearn.metrics import roc_auc_score

OUT_DIR = os.path.dirname(os.path.abspath(__file__))

LABELS = {
    "mom5": "5日动量", "mom10": "10日动量", "mom20": "20日动量", "mom60": "60日动量",
    "vol20": "20日波动率", "vol60": "60日波动率",
    "turn5": "5日均换手", "turn20": "20日均换手", "turn_ratio": "换手放大倍数",
    "volume_ratio": "量比(20日)", "amp20": "20日平均振幅",
    "ma5_dev": "对MA5偏离", "ma10_dev": "对MA10偏离", "ma20_dev": "对MA20偏离",
    "ma60_dev": "对MA60偏离", "high60_dist": "距60日高点", "low60_dist": "距60日低点",
    "up_days20": "20日阳线占比", "limit20": "近20日涨停次数", "limit60": "近60日涨停次数",
    "ret1_lag": "前一日涨幅", "env_up": "前一日涨停家数", "env_max_streak": "前一日最高连板",
    "env_up_ma5": "涨停家数5日均值", "env_up_ratio": "情绪/20日均值",
    "streak": "连板高度", "log_circ_mv": "流通市值(log)", "is_st": "ST标记",
    "is_early": "早期样本", "pct_chg": "当日涨幅", "turnover": "当日换手",
    "amount": "当日成交额", "volume": "当日成交量", "amp": "当日振幅",
    "ret1": "当日涨幅(复算)", "is_limit": "当日涨停",
}


def label(name):
    base = name[4:] if name.startswith("pre_") else name
    prefix = "涨停前·" if name.startswith("pre_") else ""
    return prefix + LABELS.get(base, base)


FEATURES = [
    "pre_mom5", "pre_mom10", "pre_mom20", "pre_mom60",
    "pre_vol20", "pre_vol60", "pre_turn5", "pre_turn20", "pre_turn_ratio",
    "pre_volume_ratio", "pre_amp20", "pre_ma5_dev", "pre_ma10_dev",
    "pre_ma20_dev", "pre_ma60_dev", "pre_high60_dist", "low60_dist",
    "pre_up_days20", "pre_limit20", "pre_limit60", "pre_ret1_lag",
    "env_up", "env_max_streak", "env_up_ma5", "env_up_ratio",
    "mom5", "mom20", "turn_ratio", "volume_ratio", "ma20_dev", "high60_dist",
    "limit20", "log_circ_mv",
]


def univariate(ev, ct, cols):
    rows = []
    y = np.r_[np.ones(len(ev)), np.zeros(len(ct))]
    for col in cols:
        if col not in ev.columns or col not in ct.columns:
            continue
        a = pd.to_numeric(ev[col], errors="coerce")
        b = pd.to_numeric(ct[col], errors="coerce")
        m = a.notna().to_numpy(), b.notna().to_numpy()
        if m[0].sum() < 1000 or m[1].sum() < 1000:
            continue
        x = np.r_[a[m[0]], b[m[1]]]
        yy = np.r_[np.ones(m[0].sum()), np.zeros(m[1].sum())]
        auc = roc_auc_score(yy, x)
        ma, mb = a[m[0]].mean(), b[m[1]].mean()
        sa, sb = a[m[0]].std(), b[m[1]].std()
        smd = (ma - mb) / np.sqrt((sa ** 2 + sb ** 2) / 2) if sa and sb else np.nan
        rows.append({"feature": col, "label": label(col), "auc": auc,
                     "auc_power": max(auc, 1 - auc), "smd": smd,
                     "event_mean": ma, "control_mean": mb,
                     "scope": ("事前(T-1)" if col.startswith("pre_")
                               else "环境(前一日)" if col.startswith("env_")
                               else "当日收盘")})
    return pd.DataFrame(rows).sort_values("auc_power", ascending=False)


def period_auc(ev, ct, col):
    out = {}
    for name, lo, hi in [("1997-2005", "1997", "2005"), ("2006-2010", "2006", "2010"),
                         ("2011-2015", "2011", "2015"), ("2016-2020", "2016", "2020"),
                         ("2021-2026", "2021", "2026")]:
        a = ev[(ev.date >= lo) & (ev.date <= hi + "-12-31")][col].dropna()
        b = ct[(ct.date >= lo) & (ct.date <= hi + "-12-31")][col].dropna()
        if len(a) < 500 or len(b) < 500:
            out[name] = None
            continue
        auc = roc_auc_score(np.r_[np.ones(len(a)), np.zeros(len(b))], np.r_[a, b])
        out[name] = round(float(max(auc, 1 - auc)), 4)
    return out


def fmt(v, nd=3):
    if v is None or (isinstance(v, float) and np.isnan(v)):
        return "-"
    return f"{v:.{nd}f}"


def table(df, cols, headers):
    h = "".join(f"<th>{c}</th>" for c in headers)
    rows = []
    for _, r in df.iterrows():
        tds = "".join(f"<td>{r[c] if isinstance(r[c], str) else fmt(r[c])}</td>" for c in cols)
        rows.append(f"<tr>{tds}</tr>")
    return f"<table><thead><tr>{h}</tr></thead><tbody>{''.join(rows)}</tbody></table>"


def main():
    ev = pd.read_parquet(f"{OUT_DIR}/events_features.parquet")
    ct = pd.read_parquet(f"{OUT_DIR}/controls_features.parquet")
    ev["date"] = ev["date"].astype(str)
    ct["date"] = ct["date"].astype(str)

    uni = univariate(ev, ct, FEATURES)
    # 决策门只用"事前(T-1)"与"环境(前一日)"口径, 排除当日涨停自身信息
    clean = uni[uni["scope"] != "当日收盘"]
    max_auc = float(clean["auc_power"].max())
    max_all = float(uni["auc_power"].max())
    gate = "PASS" if max_auc >= 0.65 else "FAIL"

    top = uni.head(20).copy()
    top["direction"] = np.where(top["smd"] > 0, "涨停前更高", "涨停前更低")
    top["auc_fmt"] = top["auc"].round(3)
    top["periods"] = [period_auc(ev, ct, f) for f in top["feature"]]
    keep = ["label", "auc_fmt", "smd", "event_mean", "control_mean", "direction", "scope"]
    top["label"] = top["label"] + "  [" + top["feature"] + "]"
    top["smd"] = top["smd"].round(3)

    # 分年代稳定性（事前口径前 8 个特征）
    per_rows = []
    for _, r in clean.head(8).iterrows():
        row = {"label": r["label"] + "  [" + r["feature"] + "]"}
        row.update(period_auc(ev, ct, r["feature"]))
        per_rows.append(row)
    per_df = pd.DataFrame(per_rows)

    # 首板 vs 连板
    sb = ev[ev["streak"] == 1]
    lb = ev[ev["streak"] >= 2]
    cmp_rows = []
    for col in ["pre_mom5", "pre_turn5", "pre_turn20", "pre_limit20", "pre_vol20",
                "pre_ma20_dev", "pre_high60_dist", "log_circ_mv"]:
        cmp_rows.append({"label": label(col), "first": sb[col].mean(),
                         "multi": lb[col].mean()})
    cmp_df = pd.DataFrame(cmp_rows)

    # 一字板 vs 可交易
    o1 = ev[ev["is_one_price"] == 1]
    o0 = ev[ev["is_one_price"] == 0]
    op_rows = [{"label": label(c), "one_price": o1[c].mean(), "normal": o0[c].mean()}
               for c in ["pre_mom20", "pre_turn20", "pre_vol20", "limit20", "log_circ_mv"]]
    op_df = pd.DataFrame(op_rows)

    # 情绪周期: 按前一日涨停家数分 5 档，统计当日事件占比
    ev2 = ev.copy()
    ev2["env_q"] = pd.qcut(ev2["env_up"].rank(method="first"), 5,
                           labels=["极冷", "偏冷", "中性", "偏热", "极热"])
    emo = ev2.groupby("env_q", observed=True).agg(
        样本数=("symbol", "size"), 后续连板率=("streak", lambda s: (s >= 2).mean()),
        一字板率=("is_one_price", "mean"), 可交易率=("is_tradable", "mean")).reset_index()
    emo.columns = ["情绪档位", "样本数", "连板延续率", "一字板率", "可交易率"]

    # 决策门口径已在上方计算
    summary = {
        "events": int(len(ev)), "controls": int(len(ct)),
        "date_range": [ev.date.min(), ev.date.max()],
        "max_single_feature_auc": round(max_auc, 4),
        "max_feature_auc_incl_tday": round(max_all, 4),
        "gate": gate,
        "top_features": clean.head(10)[["label", "auc_power", "smd"]].round(4).to_dict("records"),
        "one_price_rate": round(float(ev.is_one_price.mean()), 4),
        "tradable_rate": round(float(ev.is_tradable.mean()), 4),
        "star_share": round(float((ev.board == "star").mean()), 4),
    }
    with open(f"{OUT_DIR}/stats_summary.json", "w", encoding="utf-8") as f:
        json.dump(summary, f, ensure_ascii=False, indent=2)

    html = f"""<!DOCTYPE html><html lang="zh-CN"><head><meta charset="utf-8">
<title>涨停事件统计报告</title>
<style>
body{{font-family:-apple-system,"Microsoft YaHei",sans-serif;background:#f6f7f9;color:#1f2328;
margin:0;padding:32px;line-height:1.6}}
h1{{font-size:26px;margin:0 0 6px}} h2{{font-size:19px;margin:34px 0 10px;border-left:4px solid #d64541;padding-left:10px}}
.sub{{color:#6b7280;font-size:13px}} table{{border-collapse:collapse;width:100%;background:#fff;
box-shadow:0 1px 2px rgba(0,0,0,.06);font-size:13px;margin:8px 0 4px}}
th{{background:#eef1f5;text-align:left;padding:8px 10px;font-weight:600}}
td{{padding:7px 10px;border-top:1px solid #eceff3}}
tr:nth-child(even) td{{background:#fafbfc}}
.card{{background:#fff;border-radius:8px;padding:16px 18px;box-shadow:0 1px 3px rgba(0,0,0,.07);margin:10px 0}}
.kpi{{display:flex;gap:14px;flex-wrap:wrap}}
.kpi div{{flex:1;min-width:150px;background:#fff;border-radius:8px;padding:14px 16px;box-shadow:0 1px 3px rgba(0,0,0,.07)}}
.kpi b{{display:block;font-size:22px;color:#c0392b}}
.pass{{color:#0a7d33;font-weight:700}} .fail{{color:#c0392b;font-weight:700}}
.note{{color:#6b7280;font-size:12px}}
</style></head><body>
<h1>涨停事件统计报告</h1>
<div class="sub">样本 {summary['events']:,} 个涨停事件（{summary['date_range'][0]} ~ {summary['date_range'][1]}），
对照组 {summary['controls']:,} 个未涨停交易日 · 沪深主板 + 科创板（剔除创业板/北交所）</div>

<h2>一、决策门判定</h2>
<div class="card">事前口径（涨停前 T-1 及市场环境，不含当日涨停信息）最佳单特征 AUC =
<b>{max_auc:.3f}</b>，门槛 0.65 → <span class="{'pass' if gate=='PASS' else 'fail'}">{gate}</span>
<div class="note">作为参照，若把"当日收盘"特征（含涨停当日涨幅/涨停次数）也算入，最高 AUC 为
{max_all:.3f}；但这些特征在 T 日收盘后才可知，只能用于"预测次日"，不能用于"解释涨停前发生了什么"。
决策门采用事前口径，避免自证循环。</div></div>

<h2>二、样本概览</h2>
<div class="kpi">
<div>涨停事件<b>{summary['events']:,}</b>1997-2026，含退市股</div>
<div>一字板占比<b>{summary['one_price_rate']:.1%}</b>开盘即封死，不可买入</div>
<div>可交易占比<b>{summary['tradable_rate']:.1%}</b>开盘未封死</div>
<div>科创板占比<b>{summary['star_share']:.1%}</b>20% 涨跌幅口径</div>
</div>

<h2>三、单特征区分度排名（Top 20）</h2>
{table(top, keep, ["特征", "AUC", "标准化均值差 SMD", "涨停事件均值", "对照组均值", "方向", "口径"])}
<div class="note">“涨停前·”前缀窗口截至 T-1 日（不含涨停当日），是可用于事前预判的口径；
“当日收盘”口径含 T 日涨停信息，仅用于预测次日；“环境”为前一交易日市场情绪。</div>

<h2>四、分年代稳定性（Top 8 特征 AUC）</h2>
{table(per_df, ["label"] + [c for c in per_df.columns if c != "label"],
       ["特征"] + [c for c in per_df.columns if c != "label"])}
<div class="note">各年代 AUC 若长期稳定在 0.5 以上，说明特征不依赖单一行情；波动过大需在阶段 4 分年代验证。</div>

<h2>五、首板 vs 连板</h2>
{table(cmp_df, ["label", "first", "multi"], ["涨停前指标", "首板(1板)均值", "连板(≥2板)均值"])}

<h2>六、一字板 vs 普通涨停</h2>
{table(op_df, ["label", "one_price", "normal"], ["指标", "一字板均值", "非一字均值"])}

<h2>七、市场情绪（前一日涨停家数分档）</h2>
{table(emo, ["情绪档位", "样本数", "连板延续率", "一字板率", "可交易率"],
       ["情绪档位", "涨停事件数", "次日仍在连板比例", "一字板率", "可交易率"])}
<div class="note">该表用于阶段 4 环境特征：情绪档位会显著改变涨停的形态与可交易性。</div>

<h2>八、方法与红线</h2>
<div class="card">
<ul>
<li>涨停判定复用交易所规则（主板 10%、科创板 20%、主板 ST 2026-07-06 前 5%），官方涨跌停价优先；</li>
<li>事件阈值 0.0051 元，一字板=开高低收四价合一；不可成交=开盘价即涨停价；</li>
<li>对照组为未涨停交易日的 1% 随机抽样，同口径特征，AUC 用 Mann-Whitney（秩）估计；</li>
<li>前视偏差控制：涨停前特征一律截至 T-1；“当日”特征仅用于 T 日收盘后决策；</li>
<li>幸存者偏差控制：日线含 1990 年以来全部退市股；</li>
<li>数据源 Tushare Pro + 生产库交叉验证（收盘价误差 0 条超 0.2%）。</li>
</ul></div>
</body></html>"""
    path = f"{OUT_DIR}/涨停事件统计报告.html"
    with open(path, "w", encoding="utf-8") as f:
        f.write(html)
    print("报告已生成:", path)
    print(json.dumps(summary, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
