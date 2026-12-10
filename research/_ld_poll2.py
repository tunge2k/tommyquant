# -*- coding: utf-8 -*-
import sys
sys.path.insert(0, "deploy_libs")
from nas_conf import NAS_HOST, NAS_PORT, NAS_USER, NAS_PASSWORD
import paramiko

ssh = paramiko.SSHClient()
ssh.set_missing_host_key_policy(paramiko.AutoAddPolicy())
ssh.connect(NAS_HOST, NAS_PORT, NAS_USER, NAS_PASSWORD)
_, o, _ = ssh.exec_command(
    "docker exec tommyquant sh -c 'wc -l /app/data/zt_research/ladder_cmp.log; "
    "cat /app/data/zt_research/ladder_cmp.log; echo ===; "
    "ls -la /app/data/zt_research/ladder_cmp.json 2>/dev/null; echo ===; "
    "docker_ok=1; ps aux | grep python | grep -v grep'", timeout=60)
print(o.read().decode("utf-8", "replace"))
_, o, _ = ssh.exec_command("docker inspect tommyquant --format '{{.State.Status}} OOM={{.State.OOMKilled}}'", timeout=60)
print("container:", o.read().decode("utf-8", "replace"))
ssh.close()
