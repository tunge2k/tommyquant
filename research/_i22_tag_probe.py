# -*- coding: utf-8 -*-
"""issue #22 T3 准备: 盘点容器历史 tag 产物完整性与 LABEL_LOGIC_VER"""
import glob
import json
import os
import time

d = "/app/data/zt_research"
print("disk_free_GB:", round(__import__('shutil').disk_usage(d).free / 2**30, 2))
rows = []
for m in glob.glob(os.path.join(d, "ml_tb_meta_*.json")):
    tag = os.path.basename(m)[len("ml_tb_meta_"):-len(".json")]
    try:
        meta = json.load(open(m, encoding="utf-8"))
    except Exception as e:
        rows.append((tag, "meta_err", str(e)[:40]))
        continue
    ver = meta.get("label_logic_ver") or meta.get("logic_ver") or meta.get("LABEL_LOGIC_VER")
    dp = os.path.join(d, f"ml_tb_dataset_{tag}.parquet")
    rows.append((
        tag,
        f"ver={ver}",
        f"ds={'Y' if os.path.exists(dp) else 'N'}",
        f"oos={'Y' if os.path.exists(os.path.join(d, f'ml_tb_oos_{tag}.parquet')) else 'N'}",
        f"res={'Y' if os.path.exists(os.path.join(d, f'ml_tb_result_{tag}.json')) else 'N'}",
        f"trades={'Y' if os.path.exists(os.path.join(d, f'ml_tb_trades_{tag}.csv')) else 'N'}",
        time.strftime("%m-%d", time.localtime(os.path.getmtime(m))),
    ))
for r in sorted(rows, key=lambda x: str(x[-1])):
    print(" | ".join(str(c) for c in r))
