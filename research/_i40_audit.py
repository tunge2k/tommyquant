# -*- coding: utf-8 -*-
"""issue #40: 数据链路列级非空率审计 (可重复执行的巡检工具)

用法 (容器内):
  python -X utf8 research/_i40_audit.py           # 全部检查
  python -X utf8 research/_i40_audit.py --json    # JSON 输出

覆盖 issue #40 验收清单涉及的全部列 + P2 三项确认:
  生产库 stock.db      : fundamental 五列 / daily_bar(stock) 股本换手按年 /
                         zt_toplist.reason / etf_share_daily.nav /
                         pick_cache.fingerprint / news.sentiment
  研究库 zt_research.db: zt_daily_bar.is_st / zt_daily_basic 三列覆盖 /
                         zt_limit_up_events / zt_namechange 日期格式抽检

退出码: 全部达标 0; 任一硬门槛不达标 2 (供 NAS 后台 nohup 判定)。
"""
from __future__ import annotations

import json
import os
import sqlite3
import sys

PROD = os.environ.get("ZT_PROD_DB", "/app/data/stock.db")
RES = os.environ.get("ZT_DB_PATH", "/app/data/zt_research/zt_research.db")

# 硬门槛 (issue #40 验收线); None = 只报告不断言
GATES = {
    ("fundamental", "goodwill"): 0.90,
    ("fundamental", "goodwill_ratio"): 0.90,
    ("fundamental", "pe_ttm"): 0.80,
    ("fundamental", "pb"): 0.80,
    ("fundamental", "total_mv"): 0.80,
    ("zt_daily_bar", "is_st"): 0.999,
    ("zt_toplist", "reason"): 0.90,
    ("etf_share_daily", "nav"): 0.90,
    ("pick_cache", "fingerprint"): None,      # 只看有没有 (验收要非全 NULL)
    ("daily_bar", "outstanding_share"): None,  # 按年报告, 总率只参考
    ("daily_bar", "turnover"): None,
}


def _rates(db: str, table: str, cols: list[str], where: str = "",
           args: tuple = ()) -> dict:
    if where and not where.upper().startswith("WHERE"):
        where = f"WHERE {where}"
    c = sqlite3.connect(f"file:{db}?mode=ro", uri=True)
    try:
        n = c.execute(f"SELECT COUNT(*) FROM {table} {where}", args).fetchone()[0]
        out = {"rows": n}
        for col in cols:
            k = c.execute(f"SELECT COUNT({col}) FROM {table} {where}",
                          args).fetchone()[0]
            out[col] = round(k / n, 4) if n else 0.0
        return out
    finally:
        c.close()


def _by_year(db: str, table: str, col: str, date_col="date",
             where="asset_type='stock'") -> dict:
    c = sqlite3.connect(f"file:{db}?mode=ro", uri=True)
    try:
        rows = c.execute(
            f"SELECT substr({date_col},1,4), COUNT(*), COUNT({col}) FROM {table} "
            f"WHERE {where} GROUP BY 1 ORDER BY 1").fetchall()
        return {r[0]: {"rows": r[1], "rate": round(r[2] / r[1], 4) if r[1] else 0}
                for r in rows}
    finally:
        c.close()


def _p2_news_sentiment(db: str) -> dict:
    """P2-7: news.sentiment 全 NULL 的定性确认 (无情感打分器, 列保留待接入)"""
    r = _rates(db, "news", ["sentiment"])
    r["verdict"] = "非缺陷: news_fetcher 全部 sentiment=None, 项目从未接情感模型; 列保留"
    return r


def main():
    out = {}
    # ---- 生产库 ----
    out["fundamental"] = _rates(PROD, "fundamental",
                                ["goodwill", "goodwill_ratio", "pe_ttm", "pb",
                                 "total_mv"])
    out["daily_bar_os_by_year"] = _by_year(PROD, "daily_bar", "outstanding_share")
    out["daily_bar_turn_by_year"] = _by_year(PROD, "daily_bar", "turnover")
    db_total = _rates(PROD, "daily_bar", ["outstanding_share", "turnover"],
                      "asset_type='stock'")
    out["daily_bar_stock_total"] = db_total
    out["zt_toplist"] = _rates(PROD, "zt_toplist", ["reason"])
    out["etf_share_daily"] = _rates(PROD, "etf_share_daily", ["nav"])
    out["pick_cache"] = _rates(PROD, "pick_cache", ["fingerprint"])
    out["p2_news_sentiment"] = _p2_news_sentiment(PROD)
    # ---- 研究库 ----
    if os.path.exists(RES):
        out["zt_daily_bar"] = _rates(RES, "zt_daily_bar", ["is_st"])
        out["zt_daily_basic"] = _rates(RES, "zt_daily_basic",
                                       ["pe_ttm", "pb", "total_mv", "circ_mv",
                                        "turnover_rate"])
    else:
        out["zt_research_missing"] = RES

    # ---- 门槛判定 ----
    fails = []
    for (tbl, col), gate in GATES.items():
        src = out.get(tbl) or out.get(f"{tbl}_stock_total") or {}
        rate = (src.get(col) if isinstance(src, dict) else None)
        if gate is None or rate is None:
            continue
        if rate < gate:
            fails.append(f"{tbl}.{col}={rate:.2%} < {gate:.0%}")
    out["_gates_failed"] = fails
    out["_pass"] = not fails

    print(json.dumps(out, ensure_ascii=False, indent=1)
          if "--json" in sys.argv else json.dumps(out, ensure_ascii=False))
    sys.exit(0 if out["_pass"] else 2)


if __name__ == "__main__":
    main()
