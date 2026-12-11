# -*- coding: utf-8 -*-
"""容器修复验证 + 进程状态 + 磁盘."""
import sys
sys.path.insert(0, "deploy_libs")
from nas_conf import NAS_HOST, NAS_PORT, NAS_USER, NAS_PASSWORD
import paramiko

ssh = paramiko.SSHClient()
ssh.set_missing_host_key_policy(paramiko.AutoAddPolicy())
ssh.connect(NAS_HOST, NAS_PORT, NAS_USER, NAS_PASSWORD)

def run(cmd):
    _, o, e = ssh.exec_command(cmd, timeout=60)
    return (o.read().decode("utf-8", "replace") + e.read().decode("utf-8", "replace")).strip()

print("up_first 修复:", run("docker exec tommyquant sh -c 'grep -c up_first /app/research/zt_ml_tb/__init__.py'"))
print("logic_ver(tb):", run("docker exec tommyquant sh -c 'grep -c LABEL_LOGIC_VER /app/research/zt_ml_tb/__init__.py'"))
print("logic_ver(auto):", run("docker exec tommyquant sh -c 'grep -c logic_ver /app/zt_ml_auto.py'"))
print("\n== zt_ml 进程 ==")
print(run("""docker exec tommyquant python -X utf8 -c "
import glob
for p in glob.glob('/proc/[0-9]*'):
    try: c=open(p+'/cmdline','rb').read().decode('utf-8','replace').replace(chr(0),' ')
    except Exception: continue
    if 'zt_ml' in c and 'glob' not in c: print(p.split('/')[-1], c.strip()[:120])
" """))
print("\n磁盘:", run("docker exec tommyquant df -h / | tail -1"))
print("triple 数据集:", run("docker exec tommyquant sh -c 'ls -l /app/data/zt_research/ml_tb_dataset_w30_u20_d10_triple_v1.parquet* 2>/dev/null'"))
ssh.close()
