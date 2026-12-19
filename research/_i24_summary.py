# -*- coding: utf-8 -*-
"""issue #24 Step 0 四臂结果汇总（只读）: 提取对照指标 + 冠军 md5 复核。"""
import json

D = "/app/data/zt_research"
TAGS = ("i24_a0", "i24_a1", "i24_a2", "i24_a3")


def flat(obj, prefix="", depth=0):
    """把 result json 压平成标量列表, 便于逐臂对照。"""
    out = []
    for k, v in obj.items():
        key = f"{prefix}.{k}" if prefix else k
        if isinstance(v, dict) and depth < 3:
            out.extend(flat(v, key, depth + 1))
        elif isinstance(v, list):
            out.append((key, f"<list len={len(v)}>"))
        else:
            out.append((key, v))
    return out


for t in TAGS:
    try:
        d = json.load(open(f"{D}/ml_tb_result_{t}.json", encoding="utf-8"))
    except Exception as e:
        print(f"### {t}: MISSING ({e})")
        continue
    print(f"### {t} keys={sorted(d.keys())}")
    for k, v in flat(d):
        if any(s in k.lower() for s in ("ic", "excess", "annual", "dsr", "pbo", "mono",
                                         "max_dd", "days", "mode", "featset", "label",
                                         "target", "turnover", "pos_ratio", "tag",
                                         "cost", "ver", "window", "up", "dn", "n_test")):
            print(f"  {k} = {v}")
    yr = d.get("yearly") or (d.get("summary") or {}).get("yearly")
    if isinstance(yr, list):
        print("  yearly rows:", len(yr))
        for row in yr:
            if isinstance(row, dict):
                print("   ", json.dumps(row, ensure_ascii=False)[:220])
    print()

print("=== md5 after ===")
try:
    print(open(f"{D}/i24_md5_after.txt", encoding="utf-8").read())
except Exception as e:
    print("after-missing:", e)
    print(open(f"{D}/i24_md5_before.txt", encoding="utf-8").read())
