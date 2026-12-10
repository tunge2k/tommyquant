# -*- coding: utf-8 -*-
"""读取容器 i8 验证结果 json 的 sim 汇总 (docker exec cat + 本地解析)."""
import sys, json
sys.path.insert(0, "deploy_libs")
from nas_conf import NAS_HOST, NAS_PORT, NAS_USER, NAS_PASSWORD
import paramiko

ssh = paramiko.SSHClient()
ssh.set_missing_host_key_policy(paramiko.AutoAddPolicy())
ssh.connect(NAS_HOST, NAS_PORT, NAS_USER, NAS_PASSWORD)
_, o, e = ssh.exec_command(
    "docker exec tommyquant cat /app/data/zt_research/ml_tb_result_w30_u20_d10_triple_v1.json",
    timeout=60)
d = json.loads(o.read().decode("utf-8", "replace"))
ssh.close()
for key in ("sim_gated", "sim", "phase", "val"):
    if key in d:
        s = d[key]
        if isinstance(s, dict):
            keep = {k: v for k, v in s.items() if k not in ("exit_breakdown", "yearly")}
            print(f"== {key} ==")
            print(json.dumps(keep, ensure_ascii=False, indent=1))
            if "exit_breakdown" in s:
                print("exit_breakdown:", json.dumps(s["exit_breakdown"], ensure_ascii=False))
print("top keys:", list(d.keys()))
