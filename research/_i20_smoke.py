# -*- coding: utf-8 -*-
"""issue #20 任务4 冒烟: 真实 Key 跑 ths_finance 各接口, 输出字段样本报告

报告不含 Key (仅 ths_source.mask_key 脱敏形态)。
运行: py -3.13 -X utf8 research\\_i20_smoke.py
产物: research\\_i20_smoke_report.md
"""
import io
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import ths_source as ts
import ths_finance as tf

DATE = "2026-12-17"
OUT = os.path.join(os.path.dirname(os.path.abspath(__file__)), "_i20_smoke_report.md")


def main():
    key = tf.resolve_api_key()
    if not key:
        print("未配置 HITHINK_FINANCE_API_KEY / THS_API_KEY, 冒烟跳过", file=sys.stderr)
        sys.exit(2)

    p = tf.ThsFinanceProvider()
    lines = [
        "# issue #20 ths_finance 冒烟报告",
        "",
        f"- 运行时间: {__import__('datetime').datetime.now():%Y-%m-%d %H:%M:%S}",
        f"- Key 状态: {ts.mask_key(key)} (脱敏, 明文不落盘)",
        f"- 查询交易日: {DATE}",
        "",
    ]

    # 1) 涨停池
    rows = p.limit_up_pool(DATE)
    lines.append(f"## 1. 涨停池 limit_up_pool: {len(rows)} 条")
    if rows:
        cols = ["symbol", "name", "limit_up_time", "limit_up_reason", "board_cnt",
                "board_text", "seal_money", "max_seal_money", "is_st", "is_new",
                "last_price", "pct", "data_ts"]
        lines.append("")
        lines.append("| " + " | ".join(cols) + " |")
        lines.append("|" + "---|" * len(cols))
        for r in rows[:10]:
            lines.append("| " + " | ".join(str(r.get(c)) for c in cols) + " |")
        # 字段全集
        keys = sorted(rows[0].keys())
        lines.append(f"\n归一化字段全集: {', '.join(keys)}")
    lines.append("")

    # 2) 涨停强度统计
    st = p.limit_up_statistics(DATE)
    lines.append("## 2. 涨停强度 limit_up_statistics")
    lines.append("")
    lines.append("```json")
    import json
    lines.append(json.dumps(st, ensure_ascii=False, indent=2)[:2000])
    lines.append("```")
    lines.append("")

    # 3) 连板天梯 (近30日, 拍平取样本)
    lad = p.limit_up_ladder()
    lines.append(f"## 3. 连板天梯 limit_up_ladder: 拍平 {len(lad)} 行")
    for r in lad[:5]:
        lines.append(f"- {r}")
    lines.append("")

    # 4) 跌停池 / 炸板池 条数
    dn = p.limit_down_pool(DATE)
    bk = p.limit_break_pool(DATE)
    lines.append(f"## 4. 跌停池 {len(dn)} 条 / 炸板池 {len(bk)} 条")
    for r in (dn[:2] + bk[:2]):
        lines.append(f"- {r.get('trade_date')} {r.get('symbol')} {r.get('name')} "
                     f"open_times={r.get('open_times')} last={r.get('last_price')}")
    lines.append("")

    # 5) 长历史K线 (不受一年限制)
    bars = p.daily_bars(["sh600519"], "2024-01-01", "2024-12-31")
    df = bars.get("sh600519")
    lines.append("## 5. 历史K线 daily_bars (贵州茅台 2024, 前复权)")
    lines.append("")
    lines.append(f"- 返回行数: {0 if df is None else len(df)}, "
                 f"列: {[] if df is None else list(df.columns)}")
    if df is not None and len(df):
        lines.append(f"- 首行: {df.iloc[0].to_dict()}")
        lines.append(f"- 末行: {df.iloc[-1].to_dict()}")
    lines.append("")

    # 6) 非交易日过滤验证
    sat = p.limit_up_pool("2026-12-19")   # 周六
    lines.append(f"## 6. 非交易日 (2026-12-19 周六) 涨停池: {len(sat)} 条 "
                 f"(应为 0, 日历已过滤不发请求)")

    with io.open(OUT, "w", encoding="utf-8") as f:
        f.write("\n".join(lines) + "\n")
    print(f"报告已写入 {OUT}")
    # Key 泄露自检
    body = "\n".join(lines)
    if key and key in body:
        print("!!! 报告中出现明文 Key, 已中止", file=sys.stderr)
        os.remove(OUT)
        sys.exit(3)


if __name__ == "__main__":
    main()
