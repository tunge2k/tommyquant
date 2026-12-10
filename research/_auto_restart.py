# -*- coding: utf-8 -*-
"""清旧记录(归档作废冠军+auto状态)并重启 ML 循环."""
import sys
sys.path.insert(0, "deploy_libs")
from nas_conf import NAS_HOST, NAS_PORT, NAS_USER, NAS_PASSWORD
import paramiko

ssh = paramiko.SSHClient()
ssh.set_missing_host_key_policy(paramiko.AutoAddPolicy())
ssh.connect(NAS_HOST, NAS_PORT, NAS_USER, NAS_PASSWORD)


def run(cmd, timeout=120):
    _, o, e = ssh.exec_command(cmd, timeout=timeout)
    print(f"$ {cmd}\n{o.read().decode('utf-8','replace')}"
          f"{e.read().decode('utf-8','replace')}", flush=True)


# 1) 归档旧记录（bug 标签下的 passed 判定与冠军, 全部作废）
run("docker exec tommyquant sh -c '"
    "cd /app/data/zt_research; "
    "for f in ml_tb_auto.json ml_tb_champion.json; do "
    "[ -f $f ] && mv $f $f.bak_buglabels_20261209 && echo archived:$f; done; "
    "rm -f ml_tb_auto.pid; ls -la | grep -E \"auto|champ\"'")

# 2) 重启循环（nohup 后台, 日志追加 ml_auto.log）
run("docker exec -d tommyquant sh -c "
    "'cd /app && nohup python zt_ml_auto.py >> /app/data/zt_research/ml_auto.log 2>&1 &'")

# 3) 验证启动
run("sleep 20; docker exec tommyquant sh -c '"
    "ps aux | grep zt_ml_auto | grep -v grep | head -2; echo ---; "
    "tail -5 /app/data/zt_research/ml_auto.log; echo ---; "
    "head -c 300 /app/data/zt_research/ml_tb_auto.json 2>/dev/null'")
ssh.close()
