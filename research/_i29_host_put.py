# -*- coding: utf-8 -*-
"""issue #29 临时工具: 上传本地文件到 NAS 宿主机 /tmp/（不经 docker cp）。
用法: py -3.13 -X utf8 research/_i29_host_put.py <本地文件> [<远端文件名>]
"""
import os
import sys

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)
sys.path.insert(0, os.path.join(ROOT, "deploy_libs"))
sys.path.insert(0, os.path.join(ROOT, "deploy_libs", "scp-0.16.2"))
import paramiko  # noqa: E402

try:
    import nas_conf
    NAS = dict(host=nas_conf.NAS_HOST, port=nas_conf.NAS_PORT,
               user=nas_conf.NAS_USER, password=nas_conf.NAS_PASSWORD)
except ImportError:
    NAS = dict(host=os.environ["NAS_HOST"], port=int(os.environ.get("NAS_PORT", 22)),
               user=os.environ.get("NAS_USER", "root"),
               password=os.environ["NAS_PASSWORD"])

local = sys.argv[1]
remote_name = sys.argv[2] if len(sys.argv) > 2 else os.path.basename(local)

ssh = paramiko.SSHClient()
ssh.set_missing_host_key_policy(paramiko.AutoAddPolicy())
ssh.connect(NAS["host"], port=NAS["port"], username=NAS["user"],
            password=NAS["password"], timeout=15)
try:
    sftp = ssh.open_sftp()
    sftp.put(local, f"/tmp/{remote_name}")
    sftp.close()
    print(f"UPLOADED: {local} -> host:/tmp/{remote_name}")
finally:
    ssh.close()
