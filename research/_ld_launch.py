# -*- coding: utf-8 -*-
import sys
sys.path.insert(0, "deploy_libs")
from nas_conf import NAS_HOST, NAS_PORT, NAS_USER, NAS_PASSWORD
import paramiko

ssh = paramiko.SSHClient()
ssh.set_missing_host_key_policy(paramiko.AutoAddPolicy())
ssh.connect(NAS_HOST, NAS_PORT, NAS_USER, NAS_PASSWORD)
sftp = ssh.open_sftp()
sftp.put("_ladder_cmp.py", "/tmp/_ladder_cmp.py")
sftp.close()
cmds = [
    "docker cp /tmp/_ladder_cmp.py tommyquant:/app/_ladder_cmp.py",
    "docker exec tommyquant sed -i 's/\\r$//' /app/_ladder_cmp.py",
    "docker exec -d tommyquant sh -c 'cd /app && python -X utf8 _ladder_cmp.py "
    "> /app/data/zt_research/ladder_cmp.log 2>&1'",
    "docker exec tommyquant sh -c 'sleep 3; ps aux | grep _ladder_cmp | grep -v grep | head -2'",
]
for c in cmds:
    _, o, e = ssh.exec_command(c, timeout=120)
    print(o.read().decode("utf-8", "replace"))
ssh.close()
