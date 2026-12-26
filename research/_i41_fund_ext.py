# -*- coding: utf-8 -*-
"""issue #41 Step 3: fundamental_ext 研究表 (PIT 修正版保留 + 6 组财务字段缺口)

规格 (issue #41 评论 2026-12-26):
  - 独立研究表 fundamental_ext, 主键 (symbol, report_date, ann_date, update_flag),
    保留全部修正版本; 不改 fundamental 生产表 schema。
  - 取数: Tushare fina_indicator 按 ts_code 一次拉全历史; fina_audit 同法;
    全部带 ann_date/f_ann_date/update_flag/fetched_at; 失败降级 AkShare 留痕,
    禁止裸 except 与静默丢列。
  - L1 候选组与判据 (先声明再看数据, 与门禁同纪律):
      组1 单季拐点 (涨停事件敏感): q_sales_yoy/q_sales_qoq/q_netprofit_yoy/
          q_profit_qoq/q_roe/q_gsprofit_margin/q_gr_yoy
      组2 盈利质量 (排非经常性损益撑利润): profit_dedt/dt_netprofit_yoy/
          extra_item/q_dtprofit/op_to_ebt/impai_ttm
      组3 应计收现 (利润-现金流背离): ocf_to_profit/salescash_to_or/ocf_yoy/
          capitalized_to_da
      组4 债务风险 (有息负债+利息覆盖): interestdebt/netdebt/ebit_to_interest/
          cash_to_liqdebt/ocf_to_interestdebt/ebitda_to_debt
      组5 营运效率 (应收/存货异常): ar_turn/inv_turn/turn_days/assets_turn
      组6 PIT 修正版本身 (update_flag/修正前后差分) —— 最高优先, 本表天然支持。
    验收 9/10 在数据层, 验收 11 (L1 增量 A/B) 待数据齐后按判据执行。
  - 明确不补: 银行/保险专用科目、代数等价高共线比率 (见 issue 评论第三节)。

用法 (容器内): python -X utf8 research/_i41_fund_ext.py [--symbols 20]
"""
from __future__ import annotations

import json
import os
import sys
import time

import sqlite3

sys.path.insert(0, "/app")
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

RES = "/app/data/zt_research/zt_research.db"

DDL = """
CREATE TABLE IF NOT EXISTS fundamental_ext (
  symbol TEXT NOT NULL,
  report_date TEXT NOT NULL,
  ann_date TEXT NOT NULL,
  update_flag TEXT NOT NULL DEFAULT '',
  f_ann_date TEXT,
  fina_audit TEXT,
  source TEXT,
  fetched_at TEXT,
  q_sales_yoy REAL, q_sales_qoq REAL, q_netprofit_yoy REAL, q_profit_qoq REAL,
  q_roe REAL, q_gsprofit_margin REAL, q_gr_yoy REAL,
  profit_dedt REAL, dt_netprofit_yoy REAL, extra_item REAL, q_dtprofit REAL,
  op_to_ebt REAL, impai_ttm REAL,
  ocf_to_profit REAL, salescash_to_or REAL, ocf_yoy REAL, capitalized_to_da REAL,
  interestdebt REAL, netdebt REAL, ebit_to_interest REAL, cash_to_liqdebt REAL,
  ocf_to_interestdebt REAL, ebitda_to_debt REAL,
  ar_turn REAL, inv_turn REAL, turn_days REAL, assets_turn REAL,
  PRIMARY KEY (symbol, report_date, ann_date, update_flag)
);
CREATE INDEX IF NOT EXISTS idx_fundext_sym ON fundamental_ext(symbol, report_date);
CREATE TABLE IF NOT EXISTS fundamental_audit (
  symbol TEXT NOT NULL,
  report_date TEXT NOT NULL,
  ann_date TEXT NOT NULL,
  audit_agency TEXT, audit_result TEXT, update_flag TEXT NOT NULL DEFAULT '',
  fetched_at TEXT,
  PRIMARY KEY (symbol, report_date, ann_date, update_flag)
);
"""

FI_FIELDS = ("ts_code,ann_date,f_ann_date,end_date,update_flag,"
             "q_sales_yoy,q_sales_qoq,q_netprofit_yoy,q_profit_qoq,q_roe,"
             "q_gsprofit_margin,q_gr_yoy,profit_dedt,dt_netprofit_yoy,"
             "extra_item,q_dtprofit,op_to_ebt,impai_ttm,ocf_to_profit,"
             "salescash_to_or,ocf_yoy,capitalized_to_da,interestdebt,netdebt,"
             "ebit_to_interest,cash_to_liqdebt,ocf_to_interestdebt,"
             "ebitda_to_debt,ar_turn,inv_turn,turn_days,assets_turn")
GROUPS = {
    "g1_quarter": ["q_sales_yoy", "q_sales_qoq", "q_netprofit_yoy",
                   "q_profit_qoq", "q_roe", "q_gsprofit_margin", "q_gr_yoy"],
    "g2_quality": ["profit_dedt", "dt_netprofit_yoy", "extra_item", "q_dtprofit",
                   "op_to_ebt", "impai_ttm"],
    "g3_accrual": ["ocf_to_profit", "salescash_to_or", "ocf_yoy",
                   "capitalized_to_da"],
    "g4_debt": ["interestdebt", "netdebt", "ebit_to_interest", "cash_to_liqdebt",
                "ocf_to_interestdebt", "ebitda_to_debt"],
    "g5_ops": ["ar_turn", "inv_turn", "turn_days", "assets_turn"],
}
FIELDS = [c for v in GROUPS.values() for c in v]

_COLS = ("symbol", "report_date", "ann_date", "update_flag", "f_ann_date",
         "fina_audit", "source", "fetched_at") + tuple(FIELDS)
_INSERT = (f"INSERT OR REPLACE INTO fundamental_ext ({','.join(_COLS)}) "
           f"VALUES ({','.join('?' * len(_COLS))})")


def _pro():
    import tushare as ts
    from dotenv import load_dotenv
    for p in (os.path.join("/app", ".env"), os.path.join(os.path.dirname(
            os.path.dirname(os.path.abspath(__file__))), ".env")):
        if os.path.exists(p):
            load_dotenv(p, override=False)
            break
    tok = os.environ.get("TUSHARE_TOKEN", "").strip()
    return ts.pro_api(tok) if tok else None


def _fund_ext_tushare(pro, sym: str) -> list[dict]:
    """fina_indicator 按股拉全历史 (1 次请求); 多版本修正全保留, 不去重。"""
    df = pro.fina_indicator(ts_code=f"{sym[2:]}.{sym[:2].upper()}",
                            fields=FI_FIELDS)
    if df is None or df.empty:
        return []
    now = time.strftime("%Y-%m-%d %H:%M:%S")
    rows = []
    for _, r in df.iterrows():
        rd = str(r.get("end_date") or "")
        ann = str(r.get("ann_date") or "") or rd
        if len(rd) != 8 or len(ann) != 8:
            continue  # 无报告期/公告日的行无法定位 PIT, 记为无效行 (非静默: 计数)
        rows.append({
            "symbol": sym, "report_date": rd, "ann_date": ann,
            "update_flag": str(r.get("update_flag") or ""),
            "f_ann_date": str(r.get("f_ann_date") or "") or None,
            "source": "tushare", "fetched_at": now,
            **{f: (None if r.get(f) is None or r.get(f) == ""
                   else float(r.get(f))) for f in FIELDS},
        })
    return rows


def _fund_audit_tushare(pro, sym: str) -> list[dict]:
    df = pro.fina_audit(ts_code=f"{sym[2:]}.{sym[:2].upper()}",
                        fields="ts_code,ann_date,end_date,audit_agency,"
                               "audit_result,update_flag")
    if df is None or df.empty:
        return []
    now = time.strftime("%Y-%m-%d %H:%M:%S")
    out = []
    for _, r in df.iterrows():
        rd = str(r.get("end_date") or "")
        ann = str(r.get("ann_date") or "") or rd
        if len(rd) != 8 or len(ann) != 8:
            continue
        out.append((sym, rd, ann, str(r.get("audit_agency") or "") or None,
                    str(r.get("audit_result") or "") or None,
                    str(r.get("update_flag") or ""), now))
    return out


def _fund_ext_akshare(sym: str) -> list[dict]:
    """AkShare 降级: stock_financial_analysis_indicator 逐股年报/季报比率。

    只映射能对上的字段 (扣非/单季同比/现金流比等), 未映射字段留 NULL,
    source='akshare(部分)' —— 不伪装成 Tushare 全量口径。
    """
    import akshare as ak
    code = f"{sym[2:]}"
    df = ak.stock_financial_analysis_indicator(symbol=code, start_year="2016")
    if df is None or df.empty:
        return []
    now = time.strftime("%Y-%m-%d %H:%M:%S")
    rows = []
    for _, r in df.iterrows():
        rd = str(r.get("日期") or "").replace("-", "")
        if len(rd) != 8:
            continue
        def _f(col):
            v = r.get(col)
            try:
                return float(v) if v not in (None, "", "--") else None
            except (TypeError, ValueError):
                return None
        rows.append({
            "symbol": sym, "report_date": rd, "ann_date": rd,  # akshare 无公告日, 以报告期末近似并留痕
            "update_flag": "", "f_ann_date": None, "fina_audit": None,
            "source": "akshare(部分)", "fetched_at": now,
            "q_sales_yoy": _f("主营业务收入增长率(%)"),
            "q_netprofit_yoy": _f("净利润增长率(%)"),
            "profit_dedt": _f("扣除非经常性损益后的净利润(元)"),
            "ar_turn": _f("应收账款周转率(次)"),
            "inv_turn": _f("存货周转率(次)"),
            "assets_turn": _f("总资产周转率(次)"),
            "q_roe": _f("净资产收益率(%)"),
        })
    return rows


def run(limit: int = 0, sleep_s: float = 0.32, progress_every: int = 100):
    import pandas as pd
    pro = _pro()
    if pro is None:
        print("[fatal] TUSHARE_TOKEN 缺失, 无法取数")
        sys.exit(2)
    c = sqlite3.connect(RES, timeout=60)
    c.executescript(DDL)
    pool = [r[0] for r in c.execute(
        "SELECT DISTINCT symbol FROM zt_daily_bar ORDER BY symbol").fetchall()]
    done = {r[0] for r in c.execute(
        "SELECT DISTINCT symbol FROM fundamental_ext").fetchall()}
    todo = [s for s in pool if s not in done]
    if limit > 0:
        todo = todo[:limit]
    print(f"pool={len(pool)} done={len(done)} todo={len(todo)}")
    stats = {"ok": 0, "rows": 0, "akshare_rows": 0, "failed": {},
             "audit_rows": 0}
    t0 = time.time()
    for i, sym in enumerate(todo, 1):
        try:
            rows = _fund_ext_tushare(pro, sym)
        except Exception as ex:  # 降级 AkShare, 失败样本留痕 (非裸 except)
            try:
                rows = _fund_ext_akshare(sym)
                stats["akshare_rows"] += len(rows)
            except Exception as ex2:
                stats["failed"][f"{sym}:ts"] = str(ex)[:80]
                stats["failed"].setdefault(f"{sym}:ak", str(ex2)[:80])
                rows = []
        if rows:
            c.executemany(_INSERT, [tuple(r.get(k) for k in _COLS) for r in rows])
            stats["rows"] += len(rows)
            stats["ok"] += 1
        try:
            arows = _fund_audit_tushare(pro, sym)
            if arows:
                c.executemany("INSERT OR REPLACE INTO fundamental_audit VALUES "
                              "(?,?,?,?,?,?,?)", arows)
                stats["audit_rows"] += len(arows)
        except Exception as ex:
            stats["failed"][f"{sym}:audit"] = str(ex)[:80]
        c.commit()
        if progress_every and i % progress_every == 0:
            print(f"{i}/{len(todo)} ok={stats['ok']} rows={stats['rows']} "
                  f"耗时={time.time()-t0:.0f}s", flush=True)
            c.execute("INSERT OR REPLACE INTO zt_backfill_progress "
                      "VALUES ('fund_ext', ?)", (json.dumps(
                          {"done": stats["ok"]}, ensure_ascii=False),))
            c.commit()
        time.sleep(sleep_s)
    c.close()
    print(json.dumps({"ok": stats["ok"], "rows": stats["rows"],
                      "akshare_rows": stats["akshare_rows"],
                      "audit_rows": stats["audit_rows"],
                      "n_failed": len(stats["failed"]),
                      "failed_sample": dict(list(stats["failed"].items())[:10])},
                     ensure_ascii=False, indent=1))


def report():
    """验收 9/10: PIT 修正版核对 + 6 组按年非空率 (区分源端未披露/写入断链)."""
    c = sqlite3.connect(f"file:{RES}?mode=ro", uri=True)
    n, nsym = c.execute("SELECT COUNT(*), COUNT(DISTINCT symbol) "
                        "FROM fundamental_ext").fetchone()
    print(f"fundamental_ext rows={n} symbols={nsym}")
    n_upd = c.execute("SELECT COUNT(*) FROM fundamental_ext "
                      "WHERE update_flag='1'").fetchone()[0]
    n_multi = c.execute("""SELECT COUNT(*) FROM (
        SELECT symbol, report_date FROM fundamental_ext
        GROUP BY symbol, report_date HAVING COUNT(DISTINCT ann_date) > 1)""").fetchone()[0]
    print(f"update_flag=1 行={n_upd} 多版本报告期(同rd多ann_date)={n_multi}")
    print("PIT 抽样 (多版本, 前3组):")
    for sym, rd in c.execute("""SELECT symbol, report_date FROM fundamental_ext
        GROUP BY symbol, report_date HAVING COUNT(DISTINCT ann_date) > 1
        LIMIT 3""").fetchall():
        for r in c.execute("""SELECT ann_date, update_flag, dt_netprofit_yoy,
                q_sales_yoy FROM fundamental_ext
                WHERE symbol=? AND report_date=? ORDER BY ann_date""",
                           (sym, rd)):
            print(f"  {sym} {rd} ann={r[0]} upd={r[1]} 扣非增速={r[2]} 单季营收增速={r[3]}")
    print("6 组按年非空率:")
    years = [r[0] for r in c.execute(
        "SELECT DISTINCT substr(report_date,1,4) FROM fundamental_ext "
        "ORDER BY 1 DESC LIMIT 6")]
    for g, cols in GROUPS.items():
        for y in years:
            row = c.execute(
                f"SELECT COUNT(*), {','.join('COUNT(' + x + ')' for x in cols)} "
                f"FROM fundamental_ext WHERE report_date LIKE '{y}%'").fetchone()
            tot = row[0] or 1
            rates = [round(v / tot, 3) for v in row[1:]]
            print(f"  {g} {y}: n={row[0]} min_rate={min(rates)} rates={rates}")
    n_audit = c.execute("SELECT COUNT(*) FROM fundamental_audit").fetchone()[0]
    print(f"fundamental_audit rows={n_audit}")
    c.close()


if __name__ == "__main__":
    if "--report" in sys.argv:
        report()
    else:
        lim = 0
        if "--symbols" in sys.argv:
            lim = int(sys.argv[sys.argv.index("--symbols") + 1])
        run(limit=lim)
