# -*- coding: utf-8 -*-
"""issue #34 P0 验收: 真实打分链路上最新交易日的关键特征缺失率。

走 ml_limit_up.Scorer.prepare_batch (与线上选股同一路径), 标的全市场股票,
统计 turn5/turn20/turn_ratio/turn5_ratio/log_circ_mv 在最新日的 NaN 占比,
并输出对齐统计 (last_align) 与研究库对齐可用性。
"""
from __future__ import annotations

import json
import sqlite3
import sys
import time

import numpy as np
import pandas as pd

sys.path.insert(0, "/app")
import ml_limit_up as mlu  # noqa: E402

STOCK_DB = "/app/data/stock.db"
FIELDS = ("turn5", "turn20", "turn_ratio", "turn5_ratio", "log_circ_mv")
OUT = "/app/data/zt_research/i34_nan_probe.json"


def main() -> None:
    s = sqlite3.connect(f"file:{STOCK_DB}?mode=ro", uri=True, timeout=300)
    last = s.execute("SELECT MAX(date) FROM daily_bar").fetchone()[0]
    dates = [r[0] for r in s.execute(
        "SELECT DISTINCT date FROM daily_bar WHERE date<=? ORDER BY date DESC LIMIT 300",
        (last,))]
    start = dates[-1]
    print(f"区间 {start}~{last}, 最新日 {last}", flush=True)
    df = pd.read_sql(
        "SELECT symbol, date, open, high, low, close, volume, amount, turnover, "
        "outstanding_share FROM daily_bar WHERE date>=? AND asset_type='stock' "
        "ORDER BY symbol, date", s, params=[start])
    s.close()
    print(f"载入 {len(df)} 行 / {df['symbol'].nunique()} 只", flush=True)
    df["date"] = pd.to_datetime(df["date"])
    df["turnover_pct"] = pd.to_numeric(df["turnover"], errors="coerce") * 100
    df["cap_yi"] = (pd.to_numeric(df["close"], errors="coerce")
                    * pd.to_numeric(df["outstanding_share"], errors="coerce") / 1e8)
    df["pct"] = df.groupby("symbol")["close"].pct_change() * 100
    for w in (5, 10, 20, 60):
        df[f"ma{w}"] = df.groupby("symbol")["close"].transform(
            lambda x, w=w: x.rolling(w).mean())
    df["limit_up"] = (df["pct"] >= 9.5).astype(int)
    feat = {k: v.reset_index(drop=True) for k, v in df.groupby("symbol")}
    codes = list(feat)
    print(f"feat 就绪 {len(codes)} 只", flush=True)

    t0 = time.time()
    sc = mlu.load()
    batch = sc.prepare_batch(feat, codes)
    print(f"prepare_batch 耗时 {time.time() - t0:.1f}s, 标的 {len(batch or {})}", flush=True)
    d = np.datetime64(pd.Timestamp(last).to_datetime64(), "ns")
    rows = [np.asarray(v[1])[-1] for v in (batch or {}).values()
            if len(v[0]) and v[0][-1] == d]
    X = (pd.DataFrame(np.vstack(rows), columns=list(sc.features))
         if rows else None)
    print(f"最新日样本 {len(X) if X is not None else 0} 只", flush=True)
    res = {"latest_date": last, "codes": len(codes), "align": sc.last_align,
           "changed_features": list(getattr(sc, "changed", []) or [])}
    rates = {}
    if X is not None and len(X):
        for f in FIELDS:
            if f in X.columns:
                rates[f] = float(pd.to_numeric(X[f], errors="coerce").isna().mean())
    res["nan_rate"] = rates
    res["nan_rate_max"] = max(rates.values()) if rates else None
    res["ok"] = bool(rates) and max(rates.values()) <= 0.01
    res["checked_at"] = time.strftime("%Y-%m-%d %H:%M:%S")
    with open(OUT, "w", encoding="utf-8") as f:
        json.dump(res, f, ensure_ascii=False, indent=1)
    print(json.dumps(res, ensure_ascii=False, indent=1), flush=True)


if __name__ == "__main__":
    main()