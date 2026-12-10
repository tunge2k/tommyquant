# -*- coding: utf-8 -*-
"""轮询 i8_val.log 直到 I8_ALL_DONE 或超时(~60分钟)."""
import sys, time
sys.path.insert(0, "deploy_libs")
from nas_conf import NAS_HOST, NAS_PORT, NAS_USER, NAS_PASSWORD
import paramiko

for i in range(40):
    ssh = paramiko.SSHClient()
    ssh.set_missing_host_key_policy(paramiko.AutoAddPolicy())
    ssh.connect(NAS_HOST, NAS_PORT, NAS_USER, NAS_PASSWORD)
    _, o, _ = ssh.exec_command(
        "docker exec tommyquant sh -c 'grep -h \"I8_.*DONE\" /app/data/zt_research/i8_val.log; "
        "tail -2 /app/data/zt_research/i8_val.log; df -h / | tail -1'", timeout=60)
    out = o.read().decode("utf-8", "replace")
    ssh.close()
    print(f"--- poll {i} ---\n{out}", flush=True)
    if "I8_ALL_DONE" in out:
        break
    time.sleep(90)
