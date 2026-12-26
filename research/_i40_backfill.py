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
    # refresh_ratio: 历史轮次按 4 位小数落库, 与 AkShare 对拍相对误差可能 >1e-6,
    # 验收要求 <1e-6, 故对全量标的按全精度重算一次 ratio
    out = dm.backfill_fundamental_goodwill(progress_cb=_cb("goodwill"),
                                           refresh_ratio=True)
    print(f"goodwill: {out}", flush=True)
    _print_src_table("goodwill", out.get("stats") or {})


@step("valuation")
def _valuation():
    import data_manager as dm
    out = dm.backfill_fundamental_valuation(progress_cb=_cb("valuation"))
    print(f"valuation: {out}", flush=True)
    _print_src_table("valuation", out.get("stats") or {})


@step("daily_bar_share")
def _share():
    import data_manager as dm
    out = dm.backfill_daily_bar_share()
    print(f"daily_bar_share: rows_os={out['rows_os']} "
          f"database is locked 重试={out.get('lock_retries', 0)}", flush=True)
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
    """AkShare 独立源对拍商誉 (issue #40 评论验收 2)

    口径: goodwill_ratio = 商誉 / 归母净资产 × 100, AkShare 侧用
    stock_balance_sheet_by_report_em 的 GOODWILL / TOTAL_PARENT_EQUITY
    (PARENT_EQUITY_BALANCE 实测恒 0, 禁用); 取两者都有的最近报告期,
    相对误差必须 < 1e-6, 且至少 3 只标的通过。
    """
    import math
    import sqlite3

    import akshare as ak
    checks = [("sz300015", "SZ300015", "爱尔眼科"),
              ("sh600690", "SH600690", "海尔智家"),
              ("sz002352", "SZ002352", "顺丰控股"),
              ("sz000333", "SZ000333", "美的集团")]
    c = sqlite3.connect("file:/app/data/stock.db?mode=ro", uri=True)
    ok, bad = 0, []
    try:
        for sym, ak_sym, name in checks:
            db = {r[0]: r[1] for r in c.execute(
                "SELECT report_date, goodwill_ratio FROM fundamental "
                "WHERE symbol=? AND goodwill_ratio IS NOT NULL", (sym,))}
            try:
                df = ak.stock_balance_sheet_by_report_em(symbol=ak_sym)
            except Exception as e:
                bad.append(f"{sym} AkShare 取数失败: {type(e).__name__}: {e}")
                continue
            ak_map = {}
            for _, r in df.iterrows():
                rd = str(r.get("REPORT_DATE") or "")[:10].replace("-", "")
                gw, eq = r.get("GOODWILL"), r.get("TOTAL_PARENT_EQUITY")
                if len(rd) != 8 or gw is None or eq is None:
                    continue
                gw, eq = float(gw), float(eq)
                if math.isnan(gw) or math.isnan(eq) or eq <= 0:
                    continue
                ak_map[rd] = gw / eq * 100
            common = sorted(set(db) & set(ak_map))
            if not common:
                bad.append(f"{sym} 无共同报告期 (库内 {len(db)} / AkShare "
                           f"{len(ak_map)})")
                continue
            rd = common[-1]
            rel = (abs(db[rd] - ak_map[rd]) / abs(ak_map[rd])
                   if ak_map[rd] else 1.0)
            print(f"crosscheck {sym}({name}) {rd}: 库内={db[rd]:.8f} "
                  f"AkShare={ak_map[rd]:.8f} 相对误差={rel:.2e}", flush=True)
            if rel < 1e-6:
                ok += 1
            else:
                bad.append(f"{sym} {rd} 相对误差 {rel:.2e} ≥ 1e-6 "
                           f"(库内 {db[rd]:.8f} vs AkShare {ak_map[rd]:.8f})")
    finally:
        c.close()
    if ok < 3 or bad:
        raise RuntimeError(f"商誉交叉验证未达标: 通过 {ok} 只; 问题 {bad}")
    print(f"crosscheck: {ok} 只标的相对误差均 <1e-6", flush=True)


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


def _print_src_table(name: str, stats: dict):
    """每源成功/失败/降级次数 + 锁冲突次数汇总 (issue #40 评论验收 3)"""
    if not stats:
        return
    seg = []
    for src in ("A", "B", "C"):
        v = stats.get(src)
        if isinstance(v, dict):
            seg.append(f"{src}: cells={v.get('cells', 0)} fail={v.get('fail', 0)}")
    if "a_ok" in stats or "b_ok" in stats:
        seg.append(f"A: ok={stats.get('a_ok', 0)} fail={stats.get('a_fail', 0)}")
        seg.append(f"B: ok={stats.get('b_ok', 0)} fail={stats.get('b_fail', 0)}")
        seg.append(f"格子={stats.get('cells', 0)} "
                   f"无商誉={stats.get('no_goodwill', 0)} "
                   f"分母无效={stats.get('no_equity', 0)} "
                   f"ts映射={stats.get('ts_map', 0)}")
    seg.append(f"database is locked 重试={stats.get('locked', 0)}")
    seg.append(f"失败明细={stats.get('fail_n', 0)} 条")
    print(f"[{name}] 每源统计: " + " | ".join(seg), flush=True)
    for f in (stats.get("fail_samples") or [])[:5]:
        print(f"   失败样本: {f}", flush=True)


def main():
    t0 = time.time()
    failed = []
    # 可选步骤过滤: python _i40_backfill.py goodwill valuation ...
    want = set(sys.argv[1:])
    steps = [(n, f) for n, f in STEPS if not want or n in want]
    print(f"执行步骤: {[n for n, _ in steps]}", flush=True)
    for name, fn in steps:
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
