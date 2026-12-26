# -*- coding: utf-8 -*-
"""issue #42 Step 2: fundamental_ext L1 增量 A/B 驱动（NAS 容器内执行）。

链路:
  1) build --stage=all   FEATSET=v6i42 + FUND_EXT=g2,g1, TAG=i42
     （独立底座 ml_tb_feat_v6i42.parquet + 窄标签 ml_tb_lbl_i42.parquet,
       不触碰冠军 v1/v2 底座与默认标签）
  2) 四臂 train(walk-forward 2014-2025 OOS) + sim(gated/ungated):
     base(无 ext) / a(+g2) / b(+g1) / c(+g2,g1)
     共同口径: WINDOW=10 UP=0.20 DN=0.10 LABEL=triple（冠军 w10_u20_d10_triple_v2）
判据与纪律见 research/_i42_ab_report.md（预注册）。全程只写 i42_* 新文件。
"""
import json
import os
import subprocess
import sys
import time

RD = "/app/data/zt_research"
LBL = f"{RD}/ml_tb_lbl_i42.parquet"

COMMON_ENV = {
    "ZT_ML_FEATSET": "v6i42",
    "ZT_ML_WINDOW": "10",
    "ZT_ML_UP": "0.20",
    "ZT_ML_DN": "0.10",
    "ZT_ML_LABEL": "triple",
    "PYTHONPATH": "/app",
    "PYTHONUNBUFFERED": "1",
}
ARMS = [
    ("base", None),   # 基线: v1+v6 现有财务特征
    ("a", "g2"),      # 基线 + 盈利质量组
    ("b", "g1"),      # 基线 + 单季精选组
    ("c", "g2,g1"),   # 基线 + 全部 5 字段
]


def run(step, extra_env, cmd):
    e = dict(os.environ)
    e.update(COMMON_ENV)
    e.update({k: v for k, v in extra_env.items() if v is not None})
    print(f"\n===== [{step}] env:+{extra_env} cmd:{' '.join(cmd)}",
          flush=True)
    t0 = time.time()
    r = subprocess.run(cmd, cwd="/app", env=e)
    print(f"===== [{step}] exit={r.returncode} "
          f"({time.time() - t0:.0f}s)", flush=True)
    return r.returncode


manifest = {"started_at": time.strftime("%F %T"), "stages": []}

# ---- 1) 底座 + 窄标签（一次性）----
rc = run("build_i42",
         {"ZT_ML_FUND_EXT": "g2,g1", "ZT_ML_TAG": "i42"},
         [sys.executable, "-m", "research.zt_ml_tb", "build", "--stage=all"])
manifest["stages"].append({"stage": "build_i42", "exit": rc})
if rc != 0:
    manifest["finished_at"] = time.strftime("%F %T")
    manifest["abort"] = "build failed"
    with open(f"{RD}/i42_ab_manifest.json", "w", encoding="utf-8") as f:
        json.dump(manifest, f, ensure_ascii=False, indent=1)
    sys.exit(1)

if not os.path.exists(LBL):
    manifest["stages"].append({"stage": "lbl_check", "exit": 1,
                               "note": f"missing {LBL}"})
    sys.exit(1)
print(f"窄标签就绪: {LBL} ({os.path.getsize(LBL) / 1e6:.0f} MB)", flush=True)

# ---- 2) 四臂 train + sim ----
for name, fund_ext in ARMS:
    tag = f"i42_{name}"
    rc_t = run(f"train_{tag}",
               {"ZT_ML_FUND_EXT": fund_ext, "ZT_ML_TAG": tag,
                "ZT_ML_LBL": LBL},
               [sys.executable, "-m", "research.zt_ml_tb", "train"])
    manifest["stages"].append({"stage": f"train_{tag}", "exit": rc_t})
    if rc_t != 0:
        manifest["stages"].append({"stage": f"sim_{tag}", "exit": -1,
                                   "note": "skipped (train failed)"})
        continue
    rc_s = run(f"sim_{tag}",
               {"ZT_ML_FUND_EXT": fund_ext, "ZT_ML_TAG": tag,
                "ZT_ML_LBL": LBL},
               [sys.executable, "-m", "research.zt_ml_tb", "sim"])
    manifest["stages"].append({"stage": f"sim_{tag}", "exit": rc_s})

manifest["finished_at"] = time.strftime("%F %T")
with open(f"{RD}/i42_ab_manifest.json", "w", encoding="utf-8") as f:
    json.dump(manifest, f, ensure_ascii=False, indent=1)
print("\ni42 A/B 完成:", json.dumps(manifest, ensure_ascii=False), flush=True)
