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
# fundamental 用 fundamental_pl = 2016 起且已上市 (剔除上市前无行情的报告期),
# 全表口径 (含招股书早期季报) 只作参考: 上市前没有成交价, pe/pb/total_mv 无解。
GATES = {
    ("fundamental_pl", "goodwill"): 0.90,
    ("fundamental_pl", "goodwill_ratio"): 0.90,
    ("fundamental_pl", "pe_ttm"): 0.80,
    ("fundamental_pl", "pb"): 0.80,
    ("fundamental_pl", "total_mv"): 0.80,
    ("zt_daily_bar", "is_st"): 0.999,
    ("zt_toplist", "reason"): 0.95,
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
    if where and not where.upper().startswith("WHERE"):
        where = f"WHERE {where}"
    c = sqlite3.connect(f"file:{db}?mode=ro", uri=True)
    try:
        rows = c.execute(
            f"SELECT substr({date_col},1,4), COUNT(*), COUNT({col}) FROM {table} "
            f"{where} GROUP BY 1 ORDER BY 1").fetchall()
        return {r[0]: {"rows": r[1], "rate": round(r[2] / r[1], 4) if r[1] else 0}
                for r in rows}
    finally:
        c.close()


def _is_st_consistency(res_db: str) -> dict:
    """is_st 与 zt_limit_up_events.is_st 交叉一致率 (issue #40 评论验收 3)

    注: 两表的日期列都叫 date (zt_limit_up_events 没有 trade_date 列),
    早期版本误写 b.trade_date 直接 OperationalError。
    """
    c = sqlite3.connect(f"file:{res_db}?mode=ro", uri=True)
    try:
        n = c.execute(
            "SELECT COUNT(*) FROM zt_daily_bar a JOIN zt_limit_up_events b "
            "ON a.symbol=b.symbol AND a.date=b.date "
            "WHERE a.is_st IS NOT NULL AND b.is_st IS NOT NULL").fetchone()[0]
        agree = c.execute(
            "SELECT COUNT(*) FROM zt_daily_bar a JOIN zt_limit_up_events b "
            "ON a.symbol=b.symbol AND a.date=b.date "
            "WHERE a.is_st=b.is_st AND a.is_st IS NOT NULL "
            "AND b.is_st IS NOT NULL").fetchone()[0]
        return {"joined": n, "agree": agree,
                "rate": round(agree / n, 4) if n else None}
    finally:
        c.close()


def _fund_post_listing(db: str, start: str = "20160101") -> dict:
    """fundamental 五列 2016 起「有行情可得」区间非空率 (issue #40 评论验收 2)

    分母剔除上市前报告期: 上市前无成交价, pe/pb/total_mv 物理上不存在
    (实测 sz301575 2025-09 上市, 2016H1–2025H1 共 30 期只有财务数据),
    计入分母会把「无行情」误判成「补数失败」。
    """
    c = sqlite3.connect(f"file:{db}?mode=ro", uri=True)
    try:
        cols = ("COUNT(*)", "COUNT(goodwill)", "COUNT(goodwill_ratio)",
                "COUNT(pe_ttm)", "COUNT(pb)", "COUNT(total_mv)")
        has_bar = c.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='daily_bar'"
        ).fetchone()
        if has_bar:
            row = c.execute(
                f"WITH fst AS (SELECT symbol, "
                f"MIN(substr(replace(date,'-',''),1,8)) fd FROM daily_bar "
                f"WHERE asset_type='stock' GROUP BY symbol) "
                f"SELECT {', '.join(cols)} FROM fundamental f "
                f"JOIN fst ON fst.symbol=f.symbol "
                f"WHERE f.report_date >= ? AND f.report_date >= fst.fd",
                (start,)).fetchone()
        else:
            row = c.execute(
                f"SELECT {', '.join(cols)} FROM fundamental "
                f"WHERE report_date >= ?", (start,)).fetchone()
        n = row[0] or 0
        out = {"rows": n}
        for i, col in enumerate(("goodwill", "goodwill_ratio", "pe_ttm", "pb",
                                 "total_mv")):
            out[col] = round(row[i + 1] / n, 4) if n else 0.0
        return out
    finally:
        c.close()


def _consumer_check(db: str) -> dict:
    """商誉消费点剔除口径预演 (issue #40 评论验收 4, 只读不写):
    strategies/fast_backtest 均为 goodwill_ratio>30 剔除, NULL 放行 ——
    回填后统计「将被剔除」与「NULL 放行」的 (symbol, 报告期) 数量。"""
    c = sqlite3.connect(f"file:{db}?mode=ro", uri=True)
    try:
        hi = c.execute(
            "SELECT COUNT(*) FROM fundamental WHERE goodwill_ratio > 30"
        ).fetchone()[0]
        null_n = c.execute(
            "SELECT COUNT(*) FROM fundamental WHERE goodwill_ratio IS NULL"
        ).fetchone()[0]
        total = c.execute("SELECT COUNT(*) FROM fundamental").fetchone()[0]
        return {"total": total, "excluded_gt30": hi, "null_passed": null_n}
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
    # 门槛口径: 2016 起且已上市 (见 _fund_post_listing 注释)
    out["fundamental_pl"] = _fund_post_listing(PROD)
    out["daily_bar_os_by_year"] = _by_year(PROD, "daily_bar", "outstanding_share")
    out["daily_bar_turn_by_year"] = _by_year(PROD, "daily_bar", "turnover")
    # 商誉/估值按年覆盖 2016 起 (issue #40 评论验收 2)
    out["goodwill_by_year"] = _by_year(PROD, "fundamental", "goodwill",
                                       "report_date", "report_date >= '20160101'")
    out["goodwill_ratio_by_year"] = _by_year(
        PROD, "fundamental", "goodwill_ratio", "report_date",
        "report_date >= '20160101'")
    out["pe_by_year"] = _by_year(PROD, "fundamental", "pe_ttm",
                                 "report_date", "report_date >= '20160101'")
    out["pb_by_year"] = _by_year(PROD, "fundamental", "pb",
                                 "report_date", "report_date >= '20160101'")
    out["total_mv_by_year"] = _by_year(PROD, "fundamental", "total_mv",
                                       "report_date", "report_date >= '20160101'")
    db_total = _rates(PROD, "daily_bar", ["outstanding_share", "turnover"],
                      "asset_type='stock'")
    out["daily_bar_stock_total"] = db_total
    out["p2_news_sentiment"] = _p2_news_sentiment(PROD)
    out["consumer_goodwill_check"] = _consumer_check(PROD)
    out["etf_share_daily"] = _rates(PROD, "etf_share_daily", ["nav"])
    out["pick_cache"] = _rates(PROD, "pick_cache", ["fingerprint"])
    # ---- 研究库 ----
    if os.path.exists(RES):
        out["zt_daily_bar"] = _rates(RES, "zt_daily_bar", ["is_st"])
        # zt_toplist 是研究库表 (原审计误查生产库致 no such table)
        out["zt_toplist"] = _rates(RES, "zt_toplist", ["reason"])
        out["is_st_consistency"] = _is_st_consistency(RES)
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
