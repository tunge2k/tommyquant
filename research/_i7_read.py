# -*- coding: utf-8 -*-
"""读取容器 fill_assumption_diag.json."""
import sys
sys.path.insert(0, "deploy_libs")
from nas_conf import NAS_HOST, NAS_PORT, NAS_USER, NAS_PASSWORD
import paramiko

ssh = paramiko.SSHClient()
ssh.set_missing_host_key_policy(paramiko.AutoAddPolicy())
ssh.connect(NAS_HOST, NAS_PORT, NAS_USER, NAS_PASSWORD)
_, o, e = ssh.exec_command(
    "docker exec tommyquant cat /app/data/zt_research/fill_assumption_diag.json",
    timeout=60)
print(o.read().decode("utf-8", "replace"))
ssh.close()
