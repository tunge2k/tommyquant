# -*- coding: utf-8 -*-
"""容器侧: 冠军 OOS 上对比 fixed(barrier) vs ladder(移动止盈) 结算口径."""
import json
import os

os.environ.update({
    "ZT_ML_TAG": "w30_u20_d10_triple_v1",
    "ZT_ML_WINDOW": "30", "ZT_ML_UP": "0.2", "ZT_ML_DN": "0.1",
    "ZT_ML_LABEL": "triple", "ZT_ML_FEATSET": "v1",
    "ZT_ML_ROTATE": "0", "ZT_ML_TP": "0", "ZT_ML_PHASE": "val",
})
import os as _os, sys as _sys
_sys.path.insert(0, _os.path.dirname(_os.path.abspath(__file__)))
import zt_ml_tb as tb  # noqa: E402

ctx = tb._load_ctx()
KEYS = ("annual_return", "benchmark_annual", "excess_annual", "max_drawdown",
        "win_rate", "sharpe", "payoff", "trades", "daily_mean_ret",
        "gross_daily_mean_ret", "per_year", "exit_breakdown")
res = {}
for name, mode in (("fixed_barrier", "fixed"), ("ladder", "ladder")):
    out, eq, dts, tr = tb._sim_ctx(ctx, gate=False, cost=tb.COST,
                                   params={"exit_mode": mode})
    res[name] = {k: out.get(k) for k in KEYS}
    res[name]["start"], res[name]["end"] = dts[0], dts[-1]
    print(name, "annual=", res[name]["annual_return"],
          "excess=", res[name]["excess_annual"],
          "mdd=", res[name]["max_drawdown"],
          "trades=", res[name]["trades"], flush=True)
# ladder 零成本档: 分离成本拖累
out, eq, dts, tr = tb._sim_ctx(ctx, gate=False, cost=0.0,
                               params={"exit_mode": "ladder"})
res["ladder_gross"] = {k: out.get(k) for k in KEYS}
print("ladder_gross annual=", res["ladder_gross"]["annual_return"], flush=True)

with open("/app/data/zt_research/ladder_cmp.json", "w", encoding="utf-8") as f:
    json.dump(res, f, ensure_ascii=False, indent=1)
print("LADDER_DONE", flush=True)
