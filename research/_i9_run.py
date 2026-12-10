# -*- coding: utf-8 -*-
"""上传 _i9_sim.py 到容器并后台运行 sim 重跑+闭合验证."""
import sys
sys.path.insert(0, "deploy_libs")
from nas_conf import NAS_HOST, NAS_PORT, NAS_USER, NAS_PASSWORD
import paramiko

SH = """#!/bin/sh
cd /app
export ZT_ML_TAG=w30_u20_d10_triple_v1 ZT_ML_WINDOW=30 ZT_ML_UP=0.2 ZT_ML_DN=0.1
export ZT_ML_LABEL=triple ZT_ML_FEATSET=v1 ZT_ML_EXIT=fixed ZT_ML_ROTATE=0 ZT_ML_TP=0
export ZT_ML_PHASE=val
python _i9_sim.py > /app/data/zt_research/i9_sim.log 2>&1
echo "I9_DONE rc=$? $(date)" >> /app/data/zt_research/i9_sim.log
"""
with open("_i9_sim.sh", "w", encoding="utf-8", newline="\n") as f:
    f.write(SH)

ssh = paramiko.SSHClient()
ssh.set_missing_host_key_policy(paramiko.AutoAddPolicy())
ssh.connect(NAS_HOST, NAS_PORT, NAS_USER, NAS_PASSWORD)
sftp = ssh.open_sftp()
for fn in ("_i9_sim.py", "_i9_sim.sh"):
    sftp.put(fn, f"/tmp/{fn}")
sftp.close()


def run(cmd, timeout=120):
    _, o, e = ssh.exec_command(cmd, timeout=timeout)
    print(f"$ {cmd}\n{o.read().decode('utf-8','replace')}"
          f"{e.read().decode('utf-8','replace')}", flush=True)


run("docker cp /tmp/_i9_sim.py tommyquant:/app/_i9_sim.py && "
    "docker cp /tmp/_i9_sim.sh tommyquant:/app/_i9_sim.sh && "
    "docker exec tommyquant sed -i 's/\\r$//' /app/_i9_sim.sh")
run("docker exec -d tommyquant sh -c 'sh /app/_i9_sim.sh'")
ssh.close()
print("started")
