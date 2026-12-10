# -*- coding: utf-8 -*-
"""上传 _i7_diag.py + 包装 sh 到容器并后台启动诊断链."""
import sys
sys.path.insert(0, "deploy_libs")
from nas_conf import NAS_HOST, NAS_PORT, NAS_USER, NAS_PASSWORD
import paramiko

SH = """#!/bin/sh
cd /app
export ZT_ML_TAG=w30_u20_d10_triple_v1 ZT_ML_WINDOW=30 ZT_ML_UP=0.2 ZT_ML_DN=0.1
export ZT_ML_LABEL=triple ZT_ML_FEATSET=v1 ZT_ML_EXIT=fixed ZT_ML_ROTATE=0 ZT_ML_TP=0
export ZT_ML_PHASE=val
echo "I7_DIAG_START $(date)" > /app/data/zt_research/i7_diag.log
python _i7_diag.py >> /app/data/zt_research/i7_diag.log 2>&1
echo "I7_DIAG_DONE rc=$? $(date)" >> /app/data/zt_research/i7_diag.log
"""
with open("_i7_diag.sh", "w", encoding="utf-8", newline="\n") as f:
    f.write(SH)

ssh = paramiko.SSHClient()
ssh.set_missing_host_key_policy(paramiko.AutoAddPolicy())
ssh.connect(NAS_HOST, NAS_PORT, NAS_USER, NAS_PASSWORD)
sftp = ssh.open_sftp()
for fn in ("_i7_diag.py", "_i7_diag.sh"):
    sftp.put(fn, f"/tmp/{fn}")
sftp.close()


def run(cmd, timeout=120):
    _, o, e = ssh.exec_command(cmd, timeout=timeout)
    out = o.read().decode("utf-8", "replace")
    err = e.read().decode("utf-8", "replace")
    print(f"$ {cmd}\n{out}{err}", flush=True)


run("docker cp /tmp/_i7_diag.py tommyquant:/app/_i7_diag.py && "
    "docker cp /tmp/_i7_diag.sh tommyquant:/app/_i7_diag.sh && "
    "docker exec tommyquant sed -i 's/\\r$//' /app/_i7_diag.sh /app/_i7_diag.py")
run("docker exec -d tommyquant sh -c 'sh /app/_i7_diag.sh'")
run("sleep 5; tail -3 /dev/null; docker exec tommyquant cat /app/data/zt_research/i7_diag.log")
ssh.close()
print("started")
