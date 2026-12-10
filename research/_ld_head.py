# -*- coding: utf-8 -*-
import sys
sys.path.insert(0, "deploy_libs")
from nas_conf import NAS_HOST, NAS_PORT, NAS_USER, NAS_PASSWORD
import paramiko

ssh = paramiko.SSHClient()
ssh.set_missing_host_key_policy(paramiko.AutoAddPolicy())
ssh.connect(NAS_HOST, NAS_PORT, NAS_USER, NAS_PASSWORD)
_, o, _ = ssh.exec_command(
    "docker exec tommyquant sh -c 'sed -n 1,90p /app/_i7_diag.py'")
print(o.read().decode("utf-8", "replace"))
ssh.close()
