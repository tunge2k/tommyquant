# -*- coding: utf-8 -*-
"""ladder 参数在 holdout 段的独立验证 (问题1 收尾)。

原则:
  - 参数已在 val 段选定 (arm0.05/slope0.2/base-0.03), holdout 段只跑一次, 不调参
  - 对照组: fixed+rotate0 / fixed+rotate1 (当前生产口径) + ladder+rotate0/1 (新参数)
  - holdout OOS: ml_tb_oos_w10_u20_d10_triple_v2.parquet (2021-08-27 ~ 2026-11-20, 2855808 行)
  - 与 val 段零重叠 (已核对交集行数=0), 是干净的样本外

不改任何生产代码 (config.py 默认值已单独提交)。
"""
import json
import os
import sys
import tempfile
import time

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import nas_conf
import paramiko

D = "/app/data/zt_research"
OOS = f"{D}/ml_tb_oos_w10_u20_d10_triple_v2.parquet"

# holdout 段的模型元信息: best_iter=167, train_end=2021-08-11 (与 val 段模型独立)
ENV = (
    "ZT_ML_TAG=w10_u20_d10_triple_v2 ZT_ML_WINDOW=10 ZT_ML_UP=0.2 ZT_ML_DN=0.1 "
    "ZT_ML_LABEL=triple ZT_ML_FEATSET=v2 ZT_ML_COST=0.002 ZT_ML_FILL_MODE=barrier "
    f"ZT_DB_PATH={D}/zt_research.db"
)

# 固定 4 组, 不做网格搜索
GRID = {
    "exit_mode": ["fixed", "ladder"],
    "rotate": [0, 1],
    "topn": [3],
    "minhold": [5],
    "buffer": [2],
    "gate": [0.0],
    "ladder_arm": [0.05],
    "ladder_slope": [0.2],
    "ladder_base": [-0.03],
}

NAS = dict(host=nas_conf.NAS_HOST, port=nas_conf.NAS_PORT,
           user=nas_conf.NAS_USER, password=nas_conf.NAS_PASSWORD)
ssh = paramiko.SSHClient()
ssh.set_missing_host_key_policy(paramiko.AutoAddPolicy())
ssh.connect(NAS["host"], port=NAS["port"], username=NAS["user"],
            password=NAS["password"], timeout=20)
sftp = ssh.open_sftp()


def run(cmd, timeout=120):
    _, o, e = ssh.exec_command(cmd, timeout=timeout)
    return o.read().decode("utf-8", "ignore") + e.read().decode("utf-8", "ignore")


def put_local(path, remote):
    tmp = f"/tmp/_up_{os.path.basename(path)}"
    sftp.put(path, tmp)
    out = run(f"docker cp {tmp} tommyquant:{remote} && rm -f {tmp}", timeout=120).strip()
    print(f"  {'✅' if not out else '⚠'} 上传 {remote} {out}")


def write_grid(name, obj):
    tmp_local = os.path.join(tempfile.gettempdir(), name)
    with open(tmp_local, "w", encoding="utf-8") as f:
        json.dump(obj, f, ensure_ascii=False, indent=1)
    put_local(tmp_local, f"{D}/{name}")
    os.remove(tmp_local)
    chk = run("docker exec tommyquant python -c "
              "\"import json;d=json.load(open('%s/%s'));print(len(d),list(d.keys()))\""
              % (D, name), timeout=60).strip()
    if "[" not in chk:
        raise SystemExit(f"写入失败 {name}: {chk}")
    print(f"  ✅ 写入 {D}/{name} → {chk}")


def sweep(grid_name, out_csv, log_name):
    cmd = (f"docker exec -d tommyquant bash -lc \"cd /app && "
           f"env {ENV} python -X utf8 -m research.zt_ml_tb sweep "
           f"--grid {D}/{grid_name} --oos {OOS} --out {D}/{out_csv} "
           f"> {D}/{log_name} 2>&1\"")
    print(f"  ▶ 后台 sweep → {out_csv}")
    print("   ", run(cmd, timeout=60).strip() or "(已启动)")


def wait_done(log_name, timeout_s=14400):
    t0 = time.time()
    while time.time() - t0 < timeout_s:
        log = run(f"docker exec tommyquant cat {D}/{log_name}", timeout=60)
        if "[sweep] 完成" in log or "Traceback" in log:
            print(log)
            return True
        tail = [ln for ln in log.splitlines() if ln.strip()][-2:]
        print(f"   [{int(time.time() - t0):>4}s] {tail[-1] if tail else '(等待中)'}")
        time.sleep(30)
    print(f"  ⚠ 超时 {timeout_s}s")
    return False


if __name__ == "__main__":
    print("=== 1) 写网格 (4 组固定, 不调参) ===")
    write_grid("holdout_grid_4.json", GRID)

    print("\n=== 2) holdout 段 sweep (2021-08-27 ~ 2026-11-20) ===")
    sweep("holdout_grid_4.json", "holdout_ladder_4.csv", "holdout_ladder_4.log")
    wait_done("holdout_ladder_4.log")

    ssh.close()
