# -*- coding: utf-8 -*-
"""一次性回补 A 股个股日线历史 (幂等, 只写缺失日期)

背景: 生产库个股日线最早只到 2024-01-02, 而 plan_bars 把「首根K线」当上市日,
导致更早的历史永远进不了下载计划。本脚本绕过 plan_bars, 直接按标的+区间调用
掘金精确补数 (gm_update_bars 内部只写库内缺失的交易日, 已有行不动)。

用法 (容器内):
    python -X utf8 backfill_stock_history.py [start] [end] [batch]

    start 默认 2016-01-01 (与 ETF 10 年对标窗口对齐)
    end   默认今天
    batch 默认 32

日志: /app/data/backfill_stock.log
状态: /app/data/backfill_stock_status.json
"""
from __future__ import annotations

import json
import os
import shutil
import sys
import time

import data_store as ds

START = sys.argv[1] if len(sys.argv) > 1 else "2016-01-01"
END = sys.argv[2] if len(sys.argv) > 2 else time.strftime("%Y-%m-%d")
BATCH = int(sys.argv[3]) if len(sys.argv) > 3 else 32
LOG = "/app/data/backfill_stock.log"
STATUS = "/app/data/backfill_stock_status.json"
MIN_FREE = 3 * 1024 ** 3      # 剩余空间低于 3G 自动停止, 防止写满容器


def log(msg: str) -> None:
    line = time.strftime("%Y-%m-%d %H:%M:%S ") + msg
    print(line, flush=True)
    with open(LOG, "a", encoding="utf-8") as f:
        f.write(line + "\n")


def status(**kw) -> None:
    """进度落盘, 便于外部查看 (stage/done/total/rows/updated_at)"""
    kw["updated_at"] = time.strftime("%Y-%m-%d %H:%M:%S")
    with open(STATUS, "w", encoding="utf-8") as f:
        json.dump(kw, f, ensure_ascii=False, indent=1)


def main() -> None:
    conn = ds.get_conn()
    syms = [r[0] for r in conn.execute(
        "SELECT DISTINCT symbol FROM daily_bar WHERE asset_type='stock' ORDER BY symbol")]
    conn.close()
    log(f"开始回补个股: {len(syms)} 只, {START} ~ {END}, batch={BATCH}")
    status(stage="running", done=0, total=len(syms), rows=0, start=START, end=END)

    total_rows = 0
    done = 0
    failed: list[str] = []
    for i in range(0, len(syms), BATCH):
        free = shutil.disk_usage("/app/data").free
        if free < MIN_FREE:
            log(f"磁盘剩余 {free / 1024 ** 3:.1f}G < 3G, 停止")
            status(stage="aborted_disk", done=done, total=len(syms), rows=total_rows)
            return
        batch = syms[i:i + BATCH]
        try:
            got = ds.gm_update_bars(batch, "stock", START, END)
        except Exception as e:                     # 单批失败不影响后续批次
            log(f"批次 {i}-{i + len(batch)} 失败: {e}")
            got = {}
        miss = [s for s in batch if s not in got]
        if miss:
            # 掘金无返回 = 未上市/已退市/接口异常, 记录后由下次运行重试
            failed.extend(miss)
        total_rows += sum(got.values())
        done += len(batch)
        if (i // BATCH) % 5 == 0:
            log(f"进度 {done}/{len(syms)}  新增 {total_rows} 行  失败累计 {len(failed)}")
            status(stage="running", done=done, total=len(syms),
                   rows=total_rows, failed=len(failed))
        time.sleep(0.2)

    log(f"完成: {done} 只, 新增 {total_rows} 行, 无数据返回 {len(failed)} 只")
    status(stage="done", done=done, total=len(syms), rows=total_rows,
           failed=len(failed), failed_sample=failed[:50])


if __name__ == "__main__":
    main()
