# -*- coding: utf-8 -*-
"""issue #34 P0-3: 特征一致性校验 —— 打分链路 vs 训练源(研究库) 逐日对比。

抽样 200 只 × 最近 20 个交易日, 对比 ml_limit_up.compute_series 产出的
turn5/turn20/turn_ratio/turn5_ratio/turn_z20/log_circ_mv 与研究库
(zt_daily_bar.turn / zt_daily_basic.circ_mv, 即训练同源字段) 的直算值。
相对误差阈值 1e-6; 报告落 /app/data/zt_research/i34_consistency.json。

用法 (容器内): python -X utf8 research/i34_consistency.py [n_sym=200] [n_day=20]
"""
from __future__ import annotations

import json
import os
import sqlite3
import sys
import time

import numpy as np
import pandas as pd

sys.path.insert(0, "/app")
import ml_limit_up as mlu  # noqa: E402

STOCK_DB = os.environ.get("STOCK_DB") or "/app/data/stock.db"
ZT_DB = os.environ.get("ZT_DB_PATH") or "/app/data/zt_research/zt_research.db"
OUT = "/app/data/zt_research/i34_consistency.json"
FIELDS = ("turn5", "turn20", "turn_ratio", "turn5_ratio", "turn_z20")
TOL = 1e-6


def _expect(turn: pd.Series) -> dict:
    """按训练源定义直算 (与 research/zt_ml_tb/build.py 同式)"""
    t20 = turn.rolling(20, min_periods=5).mean()
    t5 = turn.rolling(5, min_periods=2).mean()
    return {"turn5": t5, "turn20": t20,
            "turn_ratio": turn / t20.replace(0, np.nan),
            "turn5_ratio": t5 / t20.replace(0, np.nan),
            "turn_z20": (turn - t20) / turn.rolling(20, min_periods=5)
            .std().replace(0, np.nan)}


def main() -> None:
    n_sym = int(sys.argv[1]) if len(sys.argv) > 1 else 200
    n_day = int(sys.argv[2]) if len(sys.argv) > 2 else 20
    s = sqlite3.connect(f"file:{STOCK_DB}?mode=ro", uri=True, timeout=120)
    z = sqlite3.connect(f"file:{ZT_DB}?mode=ro", uri=True, timeout=120)
    last = s.execute("SELECT MAX(date) FROM daily_bar").fetchone()[0]
    rmax = z.execute("SELECT MAX(date) FROM zt_daily_basic WHERE circ_mv>0").fetchone()[0]
    # 校验窗口截止到研究库最新日: 训练同源字段只覆盖到这里;
    # 之后(研究库滞后区间)由 volume/流通股本 还原, 用重叠期偏差单独量化。
    cut = min(str(last), str(rmax))
    start = s.execute("SELECT DISTINCT date FROM daily_bar WHERE date<=? "
                      "ORDER BY date DESC LIMIT 300", (last,)).fetchall()[-1][0]

    syms = [r[0] for r in s.execute(
        "SELECT symbol FROM daily_bar WHERE date=? AND asset_type='stock' "
        "ORDER BY symbol", (last,))]
    if len(syms) > n_sym:
        rng = np.random.default_rng(34)
        syms = list(rng.choice(syms, size=n_sym, replace=False))
    mkt = mlu.research_market_map(start, cut)
    print(f"校验标的 {len(syms)} 只, 区间 {start}~{cut} (研究库最新 {rmax}), "
          f"对齐 {len(mkt)} 只", flush=True)

    recs = []
    overlap: list = []
    for i, sym in enumerate(syms, 1):
        b = pd.read_sql(
            "SELECT date, open, high, low, close, volume, amount, turnover, "
            "outstanding_share FROM daily_bar WHERE symbol=? AND date>=? "
            "ORDER BY date", s, params=[sym, start])
        if len(b) < 70:
            continue
        b["date"] = pd.to_datetime(b["date"])
        b = b[b["date"] <= pd.Timestamp(cut)].reset_index(drop=True)
        if len(b) < 70:
            continue
        b["turnover_pct"] = pd.to_numeric(b["turnover"], errors="coerce") * 100
        b["cap_yi"] = (pd.to_numeric(b["close"], errors="coerce")
                       * pd.to_numeric(b["outstanding_share"], errors="coerce") / 1e8)
        b["pct"] = b["close"].pct_change() * 100
        for w in (5, 10, 20, 60):
            b[f"ma{w}"] = b["close"].rolling(w).mean()
        b["limit_up"] = (b["pct"] >= 9.5).astype(int)
        raw_tp = b["turnover_pct"].copy()
        b, st = mlu.align_market_cols(sym, b, mkt)
        # 重叠期偏差: 生产库原有换手 (volume/股本还原前) vs 研究库 turn
        ov = pd.DataFrame({"a": raw_tp, "b": pd.to_numeric(b["turnover_pct"],
                                                           errors="coerce")})
        ov = ov[(ov["b"] > 0)]
        if len(ov) > 5:
            ov_rel = ((ov["a"] - ov["b"]).abs() / ov["b"])
            overlap.append({"sym": sym, "med": float(ov_rel.median()),
                            "p90": float(ov_rel.quantile(0.9)),
                            "n": int(len(ov))})
        # 只保留研究库有值的交易日, 使期望值与打分输入落在同一批日期上
        exp_src0 = mkt.get(sym)
        if exp_src0 is None:
            continue
        e0 = exp_src0.set_index("date")
        idx0 = pd.to_datetime(b["date"]).dt.strftime("%Y-%m-%d")
        t0 = pd.to_numeric(e0["turn"], errors="coerce").reindex(idx0)
        keep = t0.notna().to_numpy()
        if keep.sum() < 70:
            continue
        b = b[keep].reset_index(drop=True)
        got = mlu.compute_series(b, float(np.log(1e4)))
        if got is None:
            continue
        o, dts = got
        # 期望值: 研究库 turn (训练源) 直算
        exp_src = mkt.get(sym)
        if exp_src is None:
            continue
        e = exp_src.set_index("date")
        idx = pd.to_datetime(b["date"]).dt.strftime("%Y-%m-%d")
        turn = pd.to_numeric(e["turn"], errors="coerce").reindex(idx)
        if turn.notna().sum() < 40:
            continue
        exp = _expect(turn.reset_index(drop=True))
        tail = slice(max(0, len(b) - n_day), len(b))
        for name in FIELDS:
            a = pd.to_numeric(o[name], errors="coerce").reset_index(drop=True)[tail]
            x = exp[name][tail]
            # 两侧统一重置索引, 否则 0..19 与 280..299 按标签对齐会全部变成 NaN
            a = a.reset_index(drop=True)
            x = x.reset_index(drop=True)
            m = a.notna() & x.notna()
            if not m.any():
                continue
            rel = ((a[m] - x[m]).abs() / x[m].abs().replace(0, np.nan))
            recs.append({"field": name, "rel_med": float(rel.median()),
                         "rel_max": float(np.nan_to_num(rel).max()),
                         "n": int(m.sum())})
        # log_circ_mv: 打分 = log(cap_yi)+log(1e4); 训练 = log(circ_mv 万元)
        cap = pd.to_numeric(e["circ_mv"], errors="coerce").reindex(idx).reset_index(drop=True)
        lc = pd.to_numeric(o["log_circ_mv"], errors="coerce").reset_index(drop=True)
        m = cap.notna() & lc.notna() & (cap > 0)
        if m.any():
            diff = (lc[m] - np.log(cap[m]))
            recs.append({"field": "log_circ_mv", "rel_med": 0.0,
                         "rel_max": float(diff.abs().max()),
                         "abs_mean": float(diff.abs().mean()),
                         "abs_max": float(diff.abs().max()), "n": int(m.sum())})
        if i % 50 == 0:
            print(f"  [{i}/{len(syms)}] 累计样本块 {len(recs)}", flush=True)
    s.close()
    z.close()

    df = pd.DataFrame(recs)
    summary = {}
    for f, sub in df.groupby("field"):
        key = "abs_max" if f == "log_circ_mv" else "rel_max"
        summary[f] = {"rel_med_max": float(sub["rel_med"].max()),
                      "rel_max": float(sub["rel_max"].max()),
                      "abs_mean": float(sub["abs_mean"].mean()) if "abs_mean" in sub else None,
                      "abs_max": float(sub["abs_max"].max()) if "abs_max" in sub else None,
                      "samples": int(sub["n"].sum()),
                      "passed": bool(sub[key].max() <= (1e-6 if f != "log_circ_mv" else 1e-4))}
    ok = all(v["passed"] for v in summary.values()) and bool(summary)
    ov = pd.DataFrame(overlap)
    ov_sum = ({"symbols": int(len(ov)),
               "rel_med_median": float(ov["med"].median()),
               "rel_med_p90": float(ov["med"].quantile(0.9)),
               "rel_p90_median": float(ov["p90"].median())} if len(ov) else {})
    report = {"checked_at": time.strftime("%Y-%m-%d %H:%M:%S"),
              "symbols": len(syms), "days": n_day, "range": [start, cut],
              "research_latest": str(rmax),
              "lag_days_to_stock": str(last),
              "tolerance": {"rel": TOL, "log_circ_mv_abs": 1e-4},
              "overlap_check": ov_sum,
              "fallback_note": "研究库滞后区间(>research_latest)由 volume/流通股本 还原, "
                               "自 i34_repair_turnover.json 的 before/after 覆盖率量化",
              "fields": summary, "passed": ok}
    with open(OUT, "w", encoding="utf-8") as f:
        json.dump(report, f, ensure_ascii=False, indent=1)
    print(json.dumps(summary, ensure_ascii=False, indent=1), flush=True)
    print(f"一致性校验: {'通过' if ok else '未通过'} → {OUT}", flush=True)


if __name__ == "__main__":
    main()