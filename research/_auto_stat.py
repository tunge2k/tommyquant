# -*- coding: utf-8 -*-
import sys
sys.path.insert(0, "deploy_libs")
from nas_conf import NAS_HOST, NAS_PORT, NAS_USER, NAS_PASSWORD
import paramiko

ssh = paramiko.SSHClient()
ssh.set_missing_host_key_policy(paramiko.AutoAddPolicy())
ssh.connect(NAS_HOST, NAS_PORT, NAS_USER, NAS_PASSWORD)
cmd = ("docker exec tommyquant sh -c '"
       "cat /app/data/zt_research/ml_tb_auto.json 2>/dev/null | head -c 1200; echo ---; "
       "head -c 400 /app/data/zt_research/ml_tb_status.json 2>/dev/null; echo ---; "
       "pgrep -af zt_ml_auto | head -3'")
_, o, e = ssh.exec_command(cmd, timeout=60)
print(o.read().decode("utf-8", "replace"))
print(e.read().decode("utf-8", "replace"))
ssh.close()
