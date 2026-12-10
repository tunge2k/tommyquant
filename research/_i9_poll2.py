# -*- coding: utf-8 -*-
"""轮询 i9_sim.log 直到 I9_DONE."""
import sys, time
sys.path.insert(0, "deploy_libs")
from nas_conf import NAS_HOST, NAS_PORT, NAS_USER, NAS_PASSWORD
import paramiko

for i in range(25):
    ssh = paramiko.SSHClient()
    ssh.set_missing_host_key_policy(paramiko.AutoAddPolicy())
    ssh.connect(NAS_HOST, NAS_PORT, NAS_USER, NAS_PASSWORD)
    _, o, _ = ssh.exec_command(
        "docker exec tommyquant sh -c 'tail -5 /app/data/zt_research/i9_sim.log'",
        timeout=60)
    out = o.read().decode("utf-8", "replace")
    ssh.close()
    print(f"--- poll {i} ---\n{out}", flush=True)
    if "I9_DONE" in out:
        break
    time.sleep(60)
