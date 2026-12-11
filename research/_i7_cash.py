# -*- coding: utf-8 -*-
"""调试 flows 现金流闭合: 定位第一笔 cash_after 偏差."""
import json
import numpy as np
import pandas as pd
import os as _os, sys as _sys
_sys.path.insert(0, _os.path.dirname(_os.path.abspath(__file__)))
import zt_ml_tb as tb

ctx = tb._load_ctx()
out, eq, dates, tr = tb._sim_ctx(ctx, gate=False, cost=tb.COST)
flows = out["flows"]
buys = [f for f in flows if f["side"] == "buy"]
sells = [f for f in flows if f["side"] == "sell"]
print("buy/sell/trades:", len(buys), len(sells), out["trades"])
print("eq[-1]:", float(eq[-1]), " last cash_after:", flows[-1]["cash_after"])

# 增量重放, 找第一笔偏差
cash = 1e6
bad = 0
for i, f in enumerate(flows):
    if f["side"] == "buy":
        cash -= f["notional"] + f["fee"]
    else:
        cash += f["notional"] - f["fee"]
    if abs(cash - f["cash_after"]) > 0.01:
        bad += 1
        if bad <= 3:
            print(f"#{i} {f['side']} {f['sym']} {f['date']} "
                  f"replay={cash:.2f} recorded={f['cash_after']:.2f} "
                  f"diff={cash - f['cash_after']:.2f}")
print("total mismatch rows:", bad, " final diff:",
      cash - float(eq[-1]))

# 价格口径: 按 (sym, entry) 对齐
tmap = {(t["sym"], t["entry"]): t["entry_px"] for t in tr.to_dict("records")}
mism = sum(1 for b in buys if abs(b["price"] - tmap.get((b["sym"], b["date"]), -9)) > 0.001)
print("buy price vs entry_px mismatches:", mism, "/", len(buys))
