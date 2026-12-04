# -*- coding: utf-8 -*-
"""查看 NAS 容器内涨停研究库的补拉进度与日志尾。

用法: py -3.13 -X utf8 zt_nas_status.py
依赖项目根目录 nas_conf.py (NAS 连接配置)。
"""
import base64
import sys

sys.path.insert(0, "deploy_libs")
import paramiko  # noqa: E402
import nas_conf  # noqa: E402

REMOTE_DIR = "/volume1/docker/limit-up-hunter/data/zt_research"

ssh = paramiko.SSHClient()
ssh.set_missing_host_key_policy(paramiko.AutoAddPolicy())
ssh.connect(nas_conf.NAS_HOST, port=getattr(nas_conf, "NAS_PORT", 22),
            username=nas_conf.NAS_USER, password=nas_conf.NAS_PASSWORD, timeout=15)


def run(cmd, timeout=60):
    _, out, err = ssh.exec_command(cmd, timeout=timeout)
    return (out.read().decode(errors="replace") + err.read().decode(errors="replace")).strip()


PY = """
import sqlite3, os
p = '/app/data/zt_research/zt_research.db'
c = sqlite3.connect(p, timeout=10)
for r in c.execute('select dataset,count(*),max(day),max(updated_at) '
                   'from zt_day_progress group by dataset order by dataset'):
    print('  %-10s %5d  最新 %s  更新于 %s' % r)
print('  库大小: %.0f MB' % (os.path.getsize(p) / 1048576))
"""

print("== NAS 研究库进度 ==")
b64 = base64.b64encode(PY.encode()).decode()
print(run(f"docker exec tommyquant python -c \"import base64;exec(base64.b64decode('{b64}'))\""))
print("== 日志尾 ==")
print(run("docker exec tommyquant sh -c 'tail -6 /app/data/zt_research/backfill.log'"))
print("== 磁盘 ==")
print(run("df -h /volume1 | tail -1"))
ssh.close()
