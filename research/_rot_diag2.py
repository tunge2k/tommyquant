# -*- coding: utf-8 -*-
"""rotate 逐年深挖 (问题2): 定位 rotate1 在 2022 年大幅落后的具体来源。

思路:
  - 按年切片重跑 (复用一次加载的 ctx, 不重复读盘)
  - 输出每年的 rot0/rot1 年化、离场结构、以及 rot1「排名换出」的最差几笔明细
只读诊断, 不改生产代码。
"""
import json
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import nas_conf
import paramiko

D = "/app/data/zt_research"

SCRIPT = r'''
import json, sys
import numpy as np
import pandas as pd
sys.path.insert(0, "/app")
import research.zt_ml_tb as tb
from research.zt_ml_tb import config

OOS = sys.argv[1]
OUT = sys.argv[2]

# 原始数据集与 OOS 各读一次, 按年切片时用原始列 (不能传 ctx["df"]:
# 它已 merge 过 oos, 再进 _load_ctx 会二次 merge 丢 score 列)
ds = pd.read_parquet(config.DATA_PARQ)
oosdf = pd.read_parquet(OOS)
print("dataset", len(ds), "oos", len(oosdf), flush=True)

years = sorted(set(oosdf["date"].str[:4]))
res = {}
for y in years:
    d1 = f"{y}-12-31"
    oos_y = oosdf[oosdf["date"] <= d1]
    if len(oos_y) < 10000:
        continue
    df_y = ds[ds["date"].isin(oos_y["date"].unique())]
    entry = {}
    for rot in (False, True):
        c = tb._load_ctx(data=df_y, oos=oos_y)
        out, eq, dts, tr = tb._sim_ctx(c, gate=False, cost=0.002,
                                       params={"exit_mode": "fixed", "rotate": rot,
                                               "topn": 3, "minhold": 5, "buffer": 2,
                                               "gate": 0.0})
        key = "rot1" if rot else "rot0"
        entry[key] = dict(annual=out["annual_return"], excess=out["excess_annual"],
                          bmk=out["benchmark_annual"], mdd=out["max_drawdown"],
                          sharpe=out["sharpe"], turnover=out["turnover_annual"],
                          trades=out["trades"], win_rate=out["win_rate"],
                          avg_hold=out["avg_hold"], per_trade_avg=out["per_trade_avg"],
                          exit_breakdown=out["exit_breakdown"])
        if rot and len(tr):
            ex = tr[tr["reason"] == "排名换出"].copy()
            ex = ex.sort_values("ret")
            entry["rot1"]["rank_exit_worst"] = [
                dict(sym=str(r.sym), entry=str(r.entry), exit=str(r.exit),
                     ret=round(float(r.ret), 4), hold=round(float(r.hold), 1),
                     pnl=round(float(r.pnl), 0))
                for r in ex.head(8).itertuples()]
            entry["rot1"]["rank_exit_best"] = [
                dict(sym=str(r.sym), entry=str(r.entry), exit=str(r.exit),
                     ret=round(float(r.ret), 4), hold=round(float(r.hold), 1),
                     pnl=round(float(r.pnl), 0))
                for r in ex.tail(5).itertuples()]
            entry["rot1"]["rank_exit_ret_q"] = [
                round(float(q), 4) for q in ex["ret"].quantile([.1, .25, .5, .75, .9])]
    if "rot1" in entry and "rot0" in entry:
        entry["diff_annual"] = entry["rot1"]["annual"] - entry["rot0"]["annual"]
    res[y] = entry
    print(y, "rot0=", entry.get("rot0", {}).get("annual"),
          "rot1=", entry.get("rot1", {}).get("annual"), flush=True)

json.dump(res, open(OUT, "w"), ensure_ascii=False)
print("[diag2] 完成")
'''

NAS = dict(host=nas_conf.NAS_HOST, port=nas_conf.NAS_PORT,
           user=nas_conf.NAS_USER, password=nas_conf.NAS_PASSWORD)
ssh = paramiko.SSHClient()
ssh.set_missing_host_key_policy(paramiko.AutoAddPolicy())
ssh.connect(NAS["host"], port=NAS["port"], username=NAS["user"],
            password=NAS["password"], timeout=20)
sftp = ssh.open_sftp()


def run(cmd, timeout=180):
    _, o, e = ssh.exec_command(cmd, timeout=timeout)
    return o.read().decode("utf-8", "ignore") + e.read().decode("utf-8", "ignore")


def put_local(path, remote):
    tmp = f"/tmp/_up_{os.path.basename(path)}"
    sftp.put(path, tmp)
    out = run(f"docker cp {tmp} tommyquant:{remote} && rm -f {tmp}", timeout=120).strip()
    print(f"  {'✅' if not out else '⚠'} 上传 {remote} {out}")


JOBS = [
    ("holdout", f"{D}/ml_tb_oos_w10_u20_d10_triple_v2.parquet", f"{D}/rot_diag2_holdout.json"),
    ("val", f"{D}/ml_tb_oos_w10_u20_d10_triple_v2_val.parquet", f"{D}/rot_diag2_val.json"),
]

if __name__ == "__main__":
    print("=== 1) 上传诊断脚本 ===")
    tmp_local = os.path.join(os.path.dirname(os.path.abspath(__file__)),
                             "_rot_diag2_run.py")
    with open(tmp_local, "w", encoding="utf-8") as f:
        f.write(SCRIPT)
    put_local(tmp_local, "/app/research/_rot_diag2_run.py")

    print("\n=== 2) 启动逐年深挖 (后台) ===")
    env = ("ZT_ML_TAG=w10_u20_d10_triple_v2 ZT_ML_WINDOW=10 ZT_ML_UP=0.2 ZT_ML_DN=0.1 "
           "ZT_ML_LABEL=triple ZT_ML_FEATSET=v2 ZT_ML_COST=0.002 ZT_ML_FILL_MODE=barrier "
           f"ZT_DB_PATH={D}/zt_research.db")
    for tag, oos, outj in JOBS:
        log = f"{D}/rot_diag2_{tag}.log"
        cmd = (f"docker exec -d tommyquant bash -lc \"cd /app && "
               f"env {env} python -X utf8 -m research._rot_diag2_run {oos} {outj} "
               f"> {log} 2>&1\"")
        run(cmd, timeout=60)
        print(f"  ▶ {tag} 已启动 → {outj}")

    print("\n=== 3) 拉取结果 ===")
    import time
    for tag, oos, outj in JOBS:
        log = f"{D}/rot_diag2_{tag}.log"
        ok = False
        for _ in range(400):
            txt = run(f"docker exec tommyquant cat {log}", timeout=60)
            if "[diag2] 完成" in txt or "Traceback" in txt:
                print(f"\n--- {tag} ---\n{txt[-3000:]}")
                ok = True
                break
            time.sleep(15)
        if not ok:
            print(f"  ⚠ {tag} 超时")
            continue
        tmp = f"/tmp/_dl_rot2_{tag}.json"
        run(f"docker cp tommyquant:{outj} {tmp}")
        sftp.get(tmp, os.path.join(os.path.dirname(os.path.abspath(__file__)),
                                   f"rot_diag2_{tag}.json"))
        run(f"rm -f {tmp}")
        print(f"  ✅ 拉取 rot_diag2_{tag}.json")

    ssh.close()
