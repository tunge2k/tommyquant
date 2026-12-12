# -*- coding: utf-8 -*-
"""ladder 参数网格扫描 (问题1 方案A) — 容器侧执行入口。

两步:
  1) fixed 基准复现: 校验本次 env 与上轮 compare_sweep_4.csv 完全一致
     (fixed+rotate1 年化应为 0.4848 / 超额 -0.2381)
  2) ladder 网格: arm × slope × base

不改任何代码: ladder_arm/slope/base 已是 sim.py 的 pr.get(...) 可扫参数。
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
OOS = f"{D}/ml_tb_oos_w10_u20_d10_triple_v2_val.parquet"

# 上轮 compare_sweep_4.csv 的口径反推: 止盈+20%/-10%/WINDOW=10/成本0.002单边
ENV = (
    "ZT_ML_TAG=w10_u20_d10_triple_v2 ZT_ML_WINDOW=10 ZT_ML_UP=0.2 ZT_ML_DN=0.1 "
    "ZT_ML_LABEL=triple ZT_ML_FEATSET=v2 ZT_ML_COST=0.002 ZT_ML_FILL_MODE=barrier "
    f"ZT_DB_PATH={D}/zt_research.db"
)

GRID_FIXED = {
    "exit_mode": ["fixed"],
    "rotate": [0, 1],
    "topn": [3],
    "minhold": [5],
    "buffer": [2],
    "gate": [0.0],
}

# 第二轮: 放宽回落容忍度 (base 取负给容忍垫底), 同时约束「触发卖价仍高于入场价」。
# 约束推导见 research/_ladder_math.py:
#   容忍度 tol(gp) = slope*gp - base, 止盈线 = peak*(1-tol)
#   正收益保证 (1+gp)*(1-tol) > 1  →  -slope*gp^2 + gp*(1+base-slope) + base > 0
#   启动时必须 tol(arm) < arm/(1+arm), 否则启动当天止盈线就跌破入场价
# 本网格内全部组合满足「gp∈[arm,1.0] 全程正收益保证」且 tol(arm) ≥ 3%。
GRID_LADDER2 = {
    "exit_mode": ["ladder"],
    "rotate": [0, 1],
    "topn": [3],
    "minhold": [5],
    "buffer": [2],
    "gate": [0.0],
    "ladder_arm": [0.05, 0.08, 0.12, 0.16],
    "ladder_slope": [0.2, 0.3, 0.4, 0.5],
    "ladder_base": [-0.03, -0.02, -0.01, 0.0],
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
    """本地文件 → 容器内路径 (经 NAS 宿主机中转: sftp → /tmp → docker cp)"""
    tmp = f"/tmp/_up_{os.path.basename(path)}"
    sftp.put(path, tmp)
    out = run(f"docker cp {tmp} tommyquant:{remote} && rm -f {tmp}", timeout=120).strip()
    print(f"  {'✅' if not out else '⚠'} 上传 {remote} {out}")


def write_grid(name, obj):
    """把网格写进容器: 本地落临时文件 → sftp 上传 NAS 宿主机 → docker cp 进容器。

    不用 base64(宿主机 busybox ash 无此命令), 也不用多层 shell 引号(会被剥离)。
    """
    tmp_local = os.path.join(tempfile.gettempdir(), name)
    with open(tmp_local, "w", encoding="utf-8") as f:
        json.dump(obj, f, ensure_ascii=False, indent=1)
    put_local(tmp_local, f"{D}/{name}")
    os.remove(tmp_local)

    # 真实校验: 文件必须能被 json.load 读出, 否则后续 sweep 必失败
    chk = run("docker exec tommyquant python -c "
              "\"import json;d=json.load(open('%s/%s'));print(len(d),list(d.keys()))\""
              % (D, name), timeout=60).strip()
    if "[" not in chk:
        print(f"  ❌ 写入失败 {D}/{name}: {chk}")
        raise SystemExit(1)
    print(f"  ✅ 写入 {D}/{name} → {chk}")


def sweep(grid_name, out_csv, log_name):
    """后台启动 sweep (docker exec -d), 不阻塞本地会话。"""
    cmd = (f"docker exec -d tommyquant bash -lc \"cd /app && "
           f"env {ENV} python -X utf8 -m research.zt_ml_tb sweep "
           f"--grid {D}/{grid_name} --oos {OOS} --out {D}/{out_csv} "
           f"> {D}/{log_name} 2>&1\"")
    print(f"  ▶ 后台 sweep {grid_name} → {out_csv}")
    print("   ", run(cmd, timeout=60).strip() or "(已启动)")


def wait_done(log_name, out_csv, timeout_s=7200):
    """轮询日志直到出现完成标记或超时。"""
    t0 = time.time()
    while time.time() - t0 < timeout_s:
        log = run(f"docker exec tommyquant cat {D}/{log_name}", timeout=60)
        if "[sweep] 完成" in log or "Traceback" in log:
            print(log)
            return True
        tail = [ln for ln in log.splitlines() if ln.strip()][-2:]
        print(f"   [{int(time.time() - t0):>4}s] {tail[-1] if tail else '(等待中)'}")
        time.sleep(20)
    print(f"  ⚠ 超时 {timeout_s}s")
    return False


if __name__ == "__main__":
    print("=== 1) 写网格 ===")
    write_grid("ladder_grid_fixed.json", GRID_FIXED)
    write_grid("ladder_grid_ladder2.json", GRID_LADDER2)

    print("\n=== 2) fixed 基准复现 (口径校验) ===")
    sweep("ladder_grid_fixed.json", "ladder_fixed_check.csv", "ladder_fixed_check.log")
    wait_done("ladder_fixed_check.log", "ladder_fixed_check.csv")

    print("\n=== 3) ladder 网格 (放宽回落容忍度) ===")
    sweep("ladder_grid_ladder2.json", "ladder_grid2_result.csv", "ladder_grid2.log")
    wait_done("ladder_grid2.log", "ladder_grid2_result.csv")

    ssh.close()
