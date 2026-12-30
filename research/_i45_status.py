# -*- coding: utf-8 -*-
"""issue #45: 查看研究循环当前 status 文件要点（只读）"""
import glob
import json
import os

fs = sorted(glob.glob("/app/data/zt_research/ml_tb_status*.json"),
            key=os.path.getmtime)
if not fs:
    print("no status file")
else:
    with open(fs[-1], encoding="utf-8") as f:
        s = json.load(f)
    print(os.path.basename(fs[-1]),
          "| stage=", s.get("stage"),
          "| running=", s.get("running"),
          "| progress=", s.get("progress"),
          "| msg=", s.get("message"),
          "| upd=", s.get("updated_at"))
