# -*- coding: utf-8 -*-
"""issue #42 纪律快照: A/B 前后各跑一次, 核验硬护栏未被触碰（只读）。"""
import glob
import hashlib
import json
import os

RD = "/app/data/zt_research"
out = {}

auto_p = f"{RD}/ml_tb_auto.json"
with open(auto_p, encoding="utf-8") as f:
    auto = json.load(f)
out["holdout_consumed"] = auto.get("holdout_consumed")
out["final"] = auto.get("final")
out["n_experiments"] = len(auto.get("experiments") or [])
out["auto_keys"] = sorted(auto.keys())
exp_hash = hashlib.md5(json.dumps(auto.get("experiments") or [],
                                  sort_keys=True, default=str).encode()
                       ).hexdigest()
out["experiments_md5"] = exp_hash

# ml_tb_paused 状态文件
for pat in ("ml_tb_paused*", "*paused*"):
    hits = glob.glob(f"{RD}/{pat}")
    for h in hits:
        try:
            with open(h, encoding="utf-8") as f:
                out[f"paused:{os.path.basename(h)}"] = f.read()[:200]
        except Exception:
            out[f"paused:{os.path.basename(h)}"] = "<binary?>"
if not any(k.startswith("paused:") for k in out):
    out["paused"] = "no paused file found"

# ml_tb_result* 清单（数量 + md5）
res = sorted(glob.glob(f"{RD}/ml_tb_result*.json"))
out["n_result_files"] = len(res)
out["results_md5"] = hashlib.md5("|".join(res).encode()).hexdigest()

# 核心常量快照
from research.zt_ml_tb import config  # noqa: E402
out["cfg"] = {k: getattr(config, k) for k in
              ("COST", "LABEL_LOGIC_VER", "CV_PURGE", "TOP_N", "MIN_HOLD",
               "RANK_BUFFER", "TARGET_POS", "PHASE", "FEATSET", "FUND_EXT",
               "FEATURE_SUBSET", "TAG", "WINDOW")}

print(json.dumps(out, ensure_ascii=False, indent=1, default=str))
