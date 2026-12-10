# -*- coding: utf-8 -*-
import sys
sys.path.insert(0, "deploy_libs")
from nas_conf import NAS_HOST, NAS_PORT, NAS_USER, NAS_PASSWORD
import paramiko

ssh = paramiko.SSHClient()
ssh.set_missing_host_key_policy(paramiko.AutoAddPolicy())
ssh.connect(NAS_HOST, NAS_PORT, NAS_USER, NAS_PASSWORD)
_, o, _ = ssh.exec_command(
    "docker exec tommyquant sh -c 'tail -6 /app/data/zt_research/i9_sim.log'", timeout=60)
print(o.read().decode("utf-8", "replace"))
ssh.close()
