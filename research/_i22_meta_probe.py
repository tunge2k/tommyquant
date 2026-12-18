# -*- coding: utf-8 -*-
"""issue #22: 确认 T3 候选 tag 的 meta 版本口径"""
import glob
import json
import os

for f in sorted(glob.glob("/app/data/zt_research/ml_tb_meta_*.json")):
    tag = os.path.basename(f)[11:-5]
    if tag not in ("w10_u20_d10_triple_v2", "w10t2_posbucket", "w20_u10_d6_cont_v3"):
        continue
    m = json.load(open(f, encoding="utf-8"))
    keys = {k: m[k] for k in m if any(s in k.lower() for s in
            ("ver", "label", "window", "up", "dn", "feat", "rows", "date"))}
    print(tag, "->", keys)
