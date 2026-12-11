# -*- coding: utf-8 -*-
"""上传并后台启动 w30_u20_d10_triple_v1 修复后 val 验证链: build->train->sim."""
import sys
sys.path.insert(0, "deploy_libs")
from nas_conf import NAS_HOST, NAS_PORT, NAS_USER, NAS_PASSWORD
import paramiko

SH = """#!/bin/sh
cd /app
export ZT_ML_TAG=w30_u20_d10_triple_v1 ZT_ML_WINDOW=30 ZT_ML_UP=0.2 ZT_ML_DN=0.1
export ZT_ML_LABEL=triple ZT_ML_FEATSET=v1 ZT_ML_PHASE=val
export ZT_ML_EXIT=fixed ZT_ML_ROTATE=0 ZT_ML_TP=0 PYTHONIOENCODING=utf-8
echo "I8_BUILD_START $(date)"
python -X utf8 -m research.zt_ml_tb build
echo "I8_BUILD_DONE rc=$?"
python -X utf8 -m research.zt_ml_tb train
echo "I8_TRAIN_DONE rc=$?"
python -X utf8 -m research.zt_ml_tb sim
echo "I8_SIM_DONE rc=$?"
echo "I8_ALL_DONE $(date)"
"""

ssh = paramiko.SSHClient()
ssh.set_missing_host_key_policy(paramiko.AutoAddPolicy())
ssh.connect(NAS_HOST, NAS_PORT, NAS_USER, NAS_PASSWORD)
sftp = ssh.open_sftp()
with sftp.open("/tmp/i8_val.sh", "w") as f:
    f.write(SH)
sftp.close()

def run(cmd):
    _, o, e = ssh.exec_command(cmd, timeout=120)
    return (o.read().decode("utf-8", "replace") + e.read().decode("utf-8", "replace")).strip()

print(run("docker cp /tmp/i8_val.sh tommyquant:/app/data/zt_research/i8_val.sh && rm -f /tmp/i8_val.sh"))
print(run("docker exec tommyquant sh -c 'sed -i \"s/\\r$//\" /app/data/zt_research/i8_val.sh'"))
print(run("docker exec tommyquant sh -c 'cd /app && nohup sh /app/data/zt_research/i8_val.sh > /app/data/zt_research/i8_val.log 2>&1 &' ; echo STARTED"))
print(run("sleep 3; head -3 /dev/null; docker exec tommyquant sh -c 'tail -3 /app/data/zt_research/i8_val.log'"))
ssh.close()
