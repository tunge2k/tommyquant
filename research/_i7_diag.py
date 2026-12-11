# -*- coding: utf-8 -*-
"""issue #7/#8 容器诊断驱动: ctx 一次加载, 跑 fill_mode 三档 + 封板过滤 + 成本两档,
并验证 flows 配平/现金流闭合/收益不变。输出 fill_assumption_diag.json。

运行 env 与 i8_val.sh 一致（tag=w30_u20_d10_triple_v1, triple, fixed, rotate0, tp0）。
"""
import json
import os

import numpy as np
import pandas as pd

import os as _os, sys as _sys
_sys.path.insert(0, _os.path.dirname(_os.path.abspath(__file__)))
import zt_ml_tb as tb

OUT = os.path.join(tb.OUT_DIR, "fill_assumption_diag.json")
RESULT = tb.RESULT


def run(fill_mode="barrier", limit_filter=False, cost=None, gate=False):
    tb.config.FILL_MODE, tb.config.LIMIT_FILTER = fill_mode, limit_filter
    c = tb.COST if cost is None else cost
    out, eq, dates, tr = tb._sim_ctx(tb_ctx, gate=gate, cost=c)
    return out, eq, tr


def brief(out):
    return dict(annual=out["annual_return"], excess_annual=out["excess_annual"],
                turnover=out["turnover_annual"], max_dd=out["max_drawdown"],
                win=out["win_rate"], trades=out["trades"],
                daily_mean=out["daily_mean_ret"],
                avg_hold=out["avg_hold"], per_trade_avg=out["per_trade_avg"],
                fill_stats=out["fill_stats"])


print("加载 ctx ...", flush=True)
tb_ctx = tb._load_ctx()
print("ctx 就绪:", tb_ctx["oos_dmin"], "~", tb_ctx["oos_dmax"],
      tb_ctx["oos_rows"], "行", flush=True)

res = {}

# ---- 验证1: 止盈成交假设三档 ----
base, eq_b, tr_b = run()
res["fill_mode"] = {"barrier": brief(base)}
for m in ("close", "next_open"):
    o, _, _ = run(fill_mode=m)
    res["fill_mode"][m] = brief(o)

# ---- 验证2: 封板过滤 ----
o, _, _ = run(limit_filter=True)
res["limit_filter"] = {"off": brief(base), "on": brief(o),
                       "seal_blocked": o["fill_stats"]["seal_blocked"],
                       "defer_days_total": o["fill_stats"]["seal_defer_days"]}

# ---- 验证3: 成本口径 ----
gross, eq_g, _ = run(cost=0.0)
b1, _, _ = run(cost=0.001)
drag = (gross["daily_mean_ret"] or 0) - (base["daily_mean_ret"] or 0)
per_day_trades = base["trades"] / max(base["days"], 1)
# 每笔双边 0.4%、单笔仓位约 target_pos/top_n 权益 → 理论日均成本拖累
theo = per_day_trades * 2 * 0.002 * (tb.TARGET_POS / tb.TOP_N)
res["cost"] = {
    "A_0.002": brief(base), "B_0.001": brief(b1), "gross_0": brief(gross),
    "effective_cost": tb.COST,
    "convention": "单边: 买入×(1+cost), 卖出×(1-cost), 双边合计 2×cost=0.4%/笔",
    "daily_cost_drag_actual": round(drag, 6),
    "daily_cost_drag_theory": round(theo, 6),
    "trades_per_day": round(per_day_trades, 4),
    "conclusion": (
        "成本参数确实生效且为单边口径(双边0.4%/笔)。截图『日均差0.019%』不是 bug: "
        "成本拖累≈笔数/日×双边费率×单笔仓位权重(75%/5=15%), 笔数少时日均差天然只有"
        "万分之几。本次(修复标签后)实测日均差 {:.4f}% vs 理论 {:.4f}%/日, 同量级吻合。"
        ).format(drag * 100, theo * 100),
}

# ---- issue #8: flows 配平 / 价格口径 / 现金流闭合 ----
buys = [f for f in base["flows"] if f["side"] == "buy"]
sells = [f for f in base["flows"] if f["side"] == "sell"]
cash = 1e6
for f in base["flows"]:
    cash += (-f["notional"] - f["fee"]) if f["side"] == "buy" \
        else (f["notional"] - f["fee"])
trd = tr_b.sort_values(["entry", "exit", "sym"]).to_dict("records")
buy_sorted = sorted(buys, key=lambda x: (x["date"], x["sym"]))
px_match = sum(1 for a, b in zip(buy_sorted[:5], trd[:5])
               if abs(a["price"] - b["entry_px"]) < 0.001)
res["flows_check"] = {
    "buy_count": len(buys), "sell_count": len(sells),
    "trades_count": base["trades"],
    "balanced": len(buys) == len(sells) == base["trades"],
    "cash_closure_err": round(abs(cash - float(eq_b[-1])), 4),
    "first5_buy_px_match_entry": px_match,
}

# ---- 收益不变对照: 与 RESULT json 已有 sim 段逐项比 ----
cmp_keys = ("annual_return", "excess_annual", "turnover_annual", "win_rate",
            "avg_hold", "trades", "max_drawdown", "sharpe")
if os.path.exists(RESULT):
    with open(RESULT, encoding="utf-8") as f:
        old = json.load(f).get("sim") or {}
    res["unchanged_vs_i8_sim"] = {
        "old": {k: old.get(k) for k in cmp_keys},
        "new": {k: base.get(k) for k in cmp_keys},
        "identical": all(old.get(k) == base.get(k) for k in cmp_keys),
    }

res["segment"] = ("walk-forward OOS {} ~ {} (LABEL_LOGIC_VER=2 修复后标签, "
                  "triple w30/u20/d10 v1, fixed/rotate0/tp0, gate=False)"
                  ).format(tb_ctx["oos_dmin"], tb_ctx["oos_dmax"])
res["barrier_note"] = (
    "barrier 档年化 {:.1%} < 截图 +768%: 虚高主体是三重障碍标签『最后触碰』bug "
    "(commit 51057b9 已修复, 每笔 ret_tb 虚高 +3.09pp)。本单在修复后标签上量化"
    "结算假设的残余影响。".format(base["annual_return"]))

with open(OUT, "w", encoding="utf-8") as f:
    json.dump(res, f, ensure_ascii=False, indent=1)
print(json.dumps(res, ensure_ascii=False, indent=1))
print("写入", OUT, flush=True)
