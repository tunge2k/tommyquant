# -*- coding: utf-8 -*-
import sys, time
sys.path.insert(0, "deploy_libs")
from nas_conf import NAS_HOST, NAS_PORT, NAS_USER, NAS_PASSWORD
import paramiko

for i in range(28):
    ssh = paramiko.SSHClient()
    ssh.set_missing_host_key_policy(paramiko.AutoAddPolicy())
    ssh.connect(NAS_HOST, NAS_PORT, NAS_USER, NAS_PASSWORD)
    _, o, _ = ssh.exec_command(
        "docker exec tommyquant sh -c 'tail -8 /app/data/zt_research/ladder_cmp.log; "
        "echo ---PIDS; ls /proc | grep -c \"^[0-9]\"'", timeout=60)
    out = o.read().decode("utf-8", "replace")
    ssh.close()
    print(f"--- poll {i} ---\n{out}", flush=True)
    if "LADDER_DONE" in out or "Traceback" in out:
        break
    time.sleep(60)
