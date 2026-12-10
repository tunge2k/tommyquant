# -*- coding: utf-8 -*-
"""轮询 i7_cash.log 直到 I7_CASH_DONE."""
import sys, time
sys.path.insert(0, "deploy_libs")
from nas_conf import NAS_HOST, NAS_PORT, NAS_USER, NAS_PASSWORD
import paramiko

for i in range(20):
    ssh = paramiko.SSHClient()
    ssh.set_missing_host_key_policy(paramiko.AutoAddPolicy())
    ssh.connect(NAS_HOST, NAS_PORT, NAS_USER, NAS_PASSWORD)
    _, o, _ = ssh.exec_command(
        "docker exec tommyquant cat /app/data/zt_research/i7_cash.log", timeout=60)
    out = o.read().decode("utf-8", "replace")
    ssh.close()
    if "I7_CASH_DONE" in out:
        print(out)
        break
    time.sleep(60)
else:
    print("TIMEOUT\n" + out)
