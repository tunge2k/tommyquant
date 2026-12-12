# -*- coding: utf-8 -*-
"""rotate 开关的逐年诊断 (问题2): fixed+rotate0 vs fixed+rotate1。

目的: val 段(2019-2021 单边上涨) rotate1 明显更好, holdout 段(2021-2026 震荡下跌)
反而 rotate0 更好 —— 需按年定位「rotate 在哪段失效」, 判断是否值得开。

只读诊断: 不改任何生产代码, 只调 sim._sim_ctx 拿逐年/离场结构。
两段各自独立跑: val 段与 holdout 段用各自 OOS 与各自模型(不同 train_end)。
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
sys.path.insert(0, "/app")
import research.zt_ml_tb as tb

OOS = sys.argv[1]
OUT = sys.argv[2]
ctx = tb._load_ctx(oos=OOS)
res = {}
for rot in (False, True):
    out, eq, dts, tr = tb._sim_ctx(ctx, gate=False, cost=0.002,
                                   params={"exit_mode": "fixed", "rotate": rot,
                                           "topn": 3, "minhold": 5, "buffer": 2,
                                           "gate": 0.0})
    key = "rot1" if rot else "rot0"
    res[key] = dict(annual=out["annual_return"], excess=out["excess_annual"],
                    bmk=out["benchmark_annual"], mdd=out["max_drawdown"],
                    sharpe=out["sharpe"], turnover=out["turnover_annual"],
                    trades=out["trades"], win_rate=out["win_rate"],
                    per_year=out["per_year"], exit_breakdown=out["exit_breakdown"],
                    avg_hold=out["avg_hold"], per_trade_avg=out["per_trade_avg"],
                    start=dts[0], end=dts[-1])
    print(key, "annual=", res[key]["annual"], "excess=", res[key]["excess"], flush=True)
json.dump(res, open(OUT, "w"), ensure_ascii=False)
print("[diag] 完成")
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
    ("val", f"{D}/ml_tb_oos_w10_u20_d10_triple_v2_val.parquet", f"{D}/rot_diag_val.json"),
    ("holdout", f"{D}/ml_tb_oos_w10_u20_d10_triple_v2.parquet", f"{D}/rot_diag_holdout.json"),
]

if __name__ == "__main__":
    print("=== 1) 上传诊断脚本 ===")
    tmp_local = os.path.join(os.path.dirname(os.path.abspath(__file__)),
                             "_rot_diag_run.py")
    with open(tmp_local, "w", encoding="utf-8") as f:
        f.write(SCRIPT)
    put_local(tmp_local, "/app/research/_rot_diag_run.py")

    print("\n=== 2) 启动两段诊断 (后台) ===")
    env = ("ZT_ML_TAG=w10_u20_d10_triple_v2 ZT_ML_WINDOW=10 ZT_ML_UP=0.2 ZT_ML_DN=0.1 "
           "ZT_ML_LABEL=triple ZT_ML_FEATSET=v2 ZT_ML_COST=0.002 ZT_ML_FILL_MODE=barrier "
           f"ZT_DB_PATH={D}/zt_research.db")
    for tag, oos, outj in JOBS:
        log = f"{D}/rot_diag_{tag}.log"
        cmd = (f"docker exec -d tommyquant bash -lc \"cd /app && "
               f"env {env} python -X utf8 -m research._rot_diag_run {oos} {outj} "
               f"> {log} 2>&1\"")
        run(cmd, timeout=60)
        print(f"  ▶ {tag} 诊断已启动 → {outj}")

    print("\n=== 3) 拉取结果 ===")
    import time
    for tag, oos, outj in JOBS:
        log = f"{D}/rot_diag_{tag}.log"
        for _ in range(200):
            txt = run(f"docker exec tommyquant cat {log}", timeout=60)
            if "[diag] 完成" in txt or "Traceback" in txt:
                print(f"\n--- {tag} ---\n{txt}")
                break
            time.sleep(15)
        else:
            print(f"  ⚠ {tag} 超时")
        # 拉 json
        tmp = f"/tmp/_dl_rot_{tag}.json"
        run(f"docker cp tommyquant:{outj} {tmp}")
        sftp.get(tmp, os.path.join(os.path.dirname(os.path.abspath(__file__)),
                                   f"rot_diag_{tag}.json"))
        run(f"rm -f {tmp}")
        print(f"  ✅ 拉取 rot_diag_{tag}.json")

    ssh.close()
