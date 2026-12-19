# -*- coding: utf-8 -*-
"""issue #24 Step 0: 12 主 gain 因子「对训练 target 的 IC」vs「对 ret_tb 的 IC」符号一致率。

只读分析: 逐臂加载数据集 parquet 必要列(降 float32 控内存), 抽样交易日做逐日
横截面 Spearman IC(NaN 逐列剔除, 目标列不参与自相关), 统计符号一致因子数。
不改任何生产代码/产物。
"""
import numpy as np
import pandas as pd
import pyarrow.parquet as pq

D = "/app/data/zt_research"
FACTORS = ["amp20", "amp5", "vol60", "turn", "turn5", "low60_dist",
           "ret_120", "ret_250", "ma60_slope", "log_cap", "high60_dist",
           "amount_ratio5"]
LABEL_NET_RET = 0.05
SAMPLE_DAYS = 1200
MIN_ROWS = 30


def arm_target(df, tag):
    """按臂复刻 train 侧 target 语义(仅用于 IC 符号判定, 不影响训练)。"""
    if tag in ("i24_a0", "i24_a1"):          # demean(label_ret)
        return df["label_ret"] - df.groupby("date")["label_ret"].transform("mean")
    if tag == "i24_a2":                       # ret5_net_close: cl_ret>=0.05 二值
        return (df["cl_ret"] >= LABEL_NET_RET).astype("float64")
    if tag == "i24_a3":                       # triple + cs_rank
        g = df.groupby("date")["label_ret"]
        return (g.rank(pct=True) - 0.5).where(g.transform("size") >= MIN_ROWS)
    raise ValueError(tag)


def batch_ic(df, cols, tgt):
    """逐日横截面 Spearman IC → {col: ic_mean}。NaN 逐列成对剔除。"""
    cols = [c for c in cols if c != tgt]
    acc = {c: [] for c in cols}
    for _, d in df.groupby("date", sort=False):
        if len(d) < MIN_ROWS:
            continue
        ry = d[tgt].rank().to_numpy()
        ok_y = ~np.isnan(ry)
        if ok_y.sum() < MIN_ROWS:
            continue
        for c in cols:
            rx = d[c].rank().to_numpy()
            m = (~np.isnan(rx)) & ok_y
            if m.sum() < MIN_ROWS:
                continue
            x, y = rx[m], ry[m]
            if x.std() == 0 or y.std() == 0:
                continue
            acc[c].append(float(np.corrcoef(x, y)[0, 1]))
    return {c: (float(np.mean(v)) if v else np.nan) for c, v in acc.items()}


for tag in ("i24_a0", "i24_a1", "i24_a2", "i24_a3"):
    p = f"{D}/ml_tb_dataset_{tag}.parquet"
    try:
        have = set(pq.ParquetFile(p).schema_arrow.names)
    except Exception as e:
        print(f"### {tag}: 数据集不可读 {e}", flush=True)
        continue
    cols = [c for c in ["date", "label_ret", "ret_tb", "cl_ret"] + FACTORS if c in have]
    df = pd.read_parquet(p, columns=cols)
    for c in df.columns:
        if c != "date":
            df[c] = df[c].astype("float32")
    days = np.sort(df["date"].unique())
    step = max(1, len(days) // SAMPLE_DAYS)
    keep = days[::step][:SAMPLE_DAYS]
    kset = set(keep.tolist())
    df = df[df["date"].isin(kset)].copy()
    df["date"] = df["date"].astype("str")
    df["_tgt"] = arm_target(df, tag).astype("float64")
    feats = [c for c in FACTORS if c in df.columns]
    ic_tgt = batch_ic(df, feats, "_tgt")
    ic_tb = batch_ic(df, feats + ["label_ret"], "ret_tb")
    ic_t2b = batch_ic(df, ["_tgt"], "ret_tb")["_tgt"]
    rows = []
    for f in feats:
        a, b = ic_tgt[f], ic_tb[f]
        same = (not np.isnan(a) and not np.isnan(b) and a != 0 and b != 0
                and np.sign(a) == np.sign(b))
        rows.append((f, a, b, same))
    n_same = sum(1 for r in rows if r[3])
    print(f"### {tag} 抽样日={len(keep)} 行={len(df)} "
          f"符号一致={n_same}/{len(rows)} "
          f"[label_ret→ret_tb 日IC]={ic_tb.get('label_ret'):+.4f} "
          f"[target→ret_tb 日IC]={ic_t2b:+.4f} "
          f"target_nan={int(df['_tgt'].isna().sum())} "
          f"cl_ret_in={'cl_ret' in df.columns}", flush=True)
    for f, a, b, same in rows:
        print(f"   {f:<15} ic_tgt={a:+.4f} ic_tb={b:+.4f} same={same}")
    print(f"   [非空率] log_cap={float(df['log_cap'].notna().mean()):.4f} "
          f"ret_250={float(df['ret_250'].notna().mean()):.4f}", flush=True)
    print(flush=True)
    del df
