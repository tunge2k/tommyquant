# -*- coding: utf-8 -*-
"""issue #21: 数据集体量实测（容器内跑）"""
import glob
import os

import pandas as pd

files = sorted(glob.glob("/app/data/zt_research/ml_tb_dataset*.parquet"),
               key=os.path.getmtime)
print("dataset files:", len(files))
for f in files[-3:]:
    df = pd.read_parquet(f)
    print(os.path.basename(f), df.shape,
          "mem_MB", round(df.memory_usage(deep=True).sum() / 2**20, 1),
          "float64", int((df.dtypes == "float64").sum()),
          "float32", int((df.dtypes == "float32").sum()))
# 磁盘
st = os.statvfs("/app/data/zt_research")
print("disk_free_GB", round(st.f_bavail * st.f_frsize / 2**30, 1))
