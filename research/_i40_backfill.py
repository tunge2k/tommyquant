# -*- coding: utf-8 -*-
"""issue #40: 数据链路回填总执行器 (NAS 容器 nohup 后台跑)

顺序执行, 每步独立 try/except, 失败不阻断后续步骤 (最后汇总退出码):
  1. is_st          : zt_backfill.backfill_is_st (研究库)
  2. goodwill       : data_manager.backfill_fundamental_goodwill (生产库, Tushare)
  3. valuation      : data_manager.backfill_fundamental_valuation (研究库→生产库)
  4. daily_bar share: data_manager.backfill_daily_bar_share (研究库→生产库)
  5. toplist        : 清 zt_day_progress('toplist') 重拉 (reason 字段)
  6. etf nav        : data_manager.backfill_etf_nav(max_symbols=0)
  7. audit          : research._i40_audit.main() 输出最终非空率

用法 (容器内):
  nohup python -X utf8 research/_i40_backfill.py > /app/data/zt_research/i40_backfill.log 2>&1 &
"""
from __future__ import annotations

import sys
import time
import traceback

sys.path.insert(0, "/app")

STEPS = []


def step(name):
    def deco(fn):
        STEPS.append((name, fn))
        return fn
    return deco


@step("is_st")
def _is_st():
    import zt_backfill as zb
    zb.backfill_is_st()


@step("goodwill")
def _goodwill():
    import data_manager as dm
    out = dm.backfill_fundamental_goodwill(progress_cb=_cb("goodwill"))
    print(f"goodwill: {out}", flush=True)


@step("valuation")
def _valuation():
    import data_manager as dm
    out = dm.backfill_fundamental_valuation()
    print(f"valuation: {out}", flush=True)


@step("daily_bar_share")
def _share():
    import data_manager as dm
    out = dm.backfill_daily_bar_share()
    print(f"daily_bar_share: rows_os={out['rows_os']}", flush=True)
    for y, v in out["coverage_by_year"].items():
        print(f"  {y}: rows={v['rows']} os={v['os']:.2%} turn={v['turn']:.2%}",
              flush=True)


@step("toplist")
def _toplist():
    import zt_backfill as zb
    conn = zb.get_conn()
    conn.execute("DELETE FROM zt_day_progress WHERE dataset='toplist'")
    conn.commit()
    conn.close()
    print("toplist: 已清断点, 重拉 (reason 字段)", flush=True)
    zb.backfill_toplist()


@step("etf_nav")
def _nav():
    import data_manager as dm
    out = dm.backfill_etf_nav(max_symbols=0, progress_cb=_cb("etf_nav"))
    print(f"etf_nav: {out}", flush=True)


@step("crosscheck")
def _crosscheck():
    """AkShare 独立源对拍: 爱尔眼科 300015 2026Q3 goodwill_ratio ≈42.76%
    (issue #40 评论验收 2); 偏差 >2pct 视为口径不一致, 抛错。"""
    import sqlite3
    c = sqlite3.connect("file:/app/data/stock.db?mode=ro", uri=True)
    row = c.execute(
        "SELECT goodwill, goodwill_ratio, report_date FROM fundamental "
        "WHERE symbol='sz300015' AND report_date="
        "(SELECT MAX(report_date) FROM fundamental WHERE symbol='sz300015')"
    ).fetchone()
    c.close()
    import akshare as ak
    df = ak.stock_balance_sheet_by_report_em(symbol="SZ300015")
    r = df.iloc[0]                      # 最新报告期
    gw = float(r["GOODWILL"])
    eq = float(r["TOTAL_PARENT_EQUITY"])
    ratio = gw / eq * 100 if eq > 0 else None
    print(f"crosscheck sz300015: 库内={row} akshare最新={r['REPORT_DATE'][:10]} "
          f"goodwill={gw:.0f} ratio={ratio:.2f}%", flush=True)
    if row is None or row[1] is None:
        raise RuntimeError("库内 sz300015 商誉仍为 NULL")
    if abs(row[1] - ratio) > 2.0:
        raise RuntimeError(f"商誉交叉验证偏差过大: 库内 {row[1]} vs AkShare {ratio:.2f}")


@step("audit")
def _audit():
    import importlib.util
    spec = importlib.util.spec_from_file_location(
        "i40audit", "/app/research/_i40_audit.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    mod.main()


def _cb(name):
    def cb(i, n, *msg):
        print(f"[{name}] {i}/{n} {' '.join(str(m) for m in msg)}", flush=True)
    return cb


def main():
    t0 = time.time()
    failed = []
    for name, fn in STEPS:
        print(f"===== [{name}] 开始 {time.strftime('%H:%M:%S')} =====", flush=True)
        try:
            fn()
        except SystemExit as e:
            # audit 步骤用退出码表达达标与否
            if name == "audit" and int(e.code or 0) == 0:
                print(f"===== [{name}] 完成 (达标) =====", flush=True)
                continue
            failed.append(name)
            traceback.print_exc()
        except Exception:
            failed.append(name)
            traceback.print_exc()
            print(f"===== [{name}] 失败, 继续 =====", flush=True)
    print(f"===== 全部步骤结束, 耗时 {(time.time() - t0) / 60:.1f} 分钟, "
          f"失败: {failed or '无'} =====", flush=True)
    sys.exit(0 if not failed else 2)


if __name__ == "__main__":
    main()
