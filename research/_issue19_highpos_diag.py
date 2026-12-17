# -*- coding: utf-8 -*-
"""issue #19 阶段二诊断: 成交样本 vs 全样本的高位度分布（零策略改动, 只读分析）。

目的: 量化「模型选出的成交票是否集中在 pos60/ret_20 高位」, 为 ZT_ML_POS_CAP
过滤阈值（默认 ret_20>0.40 / pos60>0.90）提供依据。

用法（NAS 容器内, 数据集已重建后）:
    ZT_DB_PATH=/app/data/zt_research/zt_research.db \
    ZT_ML_TAG=<数据集tag> \
    py -3.13 -X utf8 -m research._issue19_highpos_diag [trades.csv 路径]

输入:
- 数据集 parquet（DATA_PARQ, 含 pos60/ret_20 特征列, 全样本）
- 成交明细 CSV（ml_tb trades, 列: date/sym/... 与数据集 date/symbol 对齐）
输出（stdout JSON 风格摘要）:
- 全样本与成交样本的 pos60 / ret_20 / 距60日高点(drawdown_from_hi60) 分位数
- 成交样本中 pos60>0.90 / ret_20>40（百分数口径）的占比（= POS_CAP 默认阈值的理论剔除面）
"""
import json
import os
import sys

import numpy as np
import pandas as pd

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from research.zt_ml_tb import config  # noqa: E402


def _quant(s):
    s = pd.to_numeric(s, errors="coerce").dropna()
    if not len(s):
        return None
    return dict(n=int(len(s)), p25=round(float(s.quantile(0.25)), 4),
                p50=round(float(s.quantile(0.50)), 4),
                p75=round(float(s.quantile(0.75)), 4),
                p90=round(float(s.quantile(0.90)), 4),
                mean=round(float(s.mean()), 4))


def main(trades_path=None):
    data = pd.read_parquet(config.DATA_PARQ)
    need = {"pos60", "ret_20"}
    miss = need - set(data.columns)
    if miss:
        raise SystemExit(f"数据集缺特征列 {miss}: 需含 pos60/ret_20 的完整数据集")
    # 距 60 日高点: 数据集无现成列时用 close 滚动近似（同 pos60 定义域）
    if "hi60" not in data.columns:
        data = data.sort_values(["symbol", "date"])
        hi60 = data.groupby("symbol")["close"].transform(
            lambda s: s.rolling(60, min_periods=20).max())
        data["dd_hi60"] = data["close"] / hi60 - 1.0
    else:
        data["dd_hi60"] = data["close"] / data["hi60"] - 1.0

    tp = trades_path or os.environ.get("ZT_ML_TRADES")
    if not tp or not os.path.exists(tp):
        print(json.dumps(dict(
            note="未找到成交 CSV（传路径或设 ZT_ML_TRADES）, 只输出全样本分布",
            all=_dist(data)), ensure_ascii=False, indent=1))
        return
    tr = pd.read_csv(tp)
    key_l = [c for c in ("sym", "symbol") if c in tr.columns]
    if not key_l:
        raise SystemExit("trades CSV 无 sym/symbol 列")
    tr = tr.rename(columns={key_l[0]: "symbol"})
    # trades 的日期列是进场日 entry（sim 输出格式）, 兼容 date 命名
    date_l = [c for c in ("entry", "date") if c in tr.columns]
    if not date_l:
        raise SystemExit("trades CSV 无 entry/date 列")
    tr = tr.rename(columns={date_l[0]: "date"})
    tr["entry_date"] = tr["date"]
    hit = tr.merge(data[["date", "symbol", "pos60", "ret_20", "dd_hi60"]],
                   on=["date", "symbol"], how="left")
    # 成交行的特征取进场日（entry_date）更贴切: 数据集自带 entry_date 列, 直接用
    ed = data[["entry_date", "symbol", "pos60", "ret_20", "dd_hi60"]]
    hit2 = tr.merge(ed, on=["entry_date", "symbol"], how="left",
                    suffixes=("", "_e"))
    for c in ("pos60", "ret_20", "dd_hi60"):
        if c + "_e" in hit2.columns:
            hit2[c] = hit2[c + "_e"].fillna(hit2[c])
            hit2 = hit2.drop(columns=[c + "_e"])
    out = dict(all=_dist(data), traded=_dist(hit2),
               trades_rows=int(len(hit2)),
               matched_entry=int(hit2["pos60"].notna().sum()))
    p60 = pd.to_numeric(hit2["pos60"], errors="coerce")
    r20 = pd.to_numeric(hit2["ret_20"], errors="coerce")
    out["pos_cap_theory"] = dict(
        pos60_gt_090=round(float((p60 > 0.90).mean()), 4) if p60.notna().any() else None,
        # ret_20 为百分数(40 = 涨 40%), pos60 为 0~1 分位
        ret20_gt_40pct=round(float((r20 > 40.0).mean()), 4) if r20.notna().any() else None,
        either=round(float(((p60 > 0.90) | (r20 > 40.0)).mean()), 4)
        if p60.notna().any() else None)
    print(json.dumps(out, ensure_ascii=False, indent=1))


def _dist(df):
    return {c: _quant(df[c]) for c in ("pos60", "ret_20", "dd_hi60")}


if __name__ == "__main__":
    main(sys.argv[1] if len(sys.argv) > 1 else None)
