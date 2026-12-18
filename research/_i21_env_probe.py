# -*- coding: utf-8 -*-
"""issue #21 环境探测样本: 容器内核数/内存/负载/依赖实测"""
import os
import sys

print("logical_cpus:", os.cpu_count())
try:
    print("sched_affinity:", len(os.sched_getaffinity(0)))
except AttributeError:
    print("sched_affinity: n/a (Windows)")

for p in ("/proc/meminfo", "/proc/loadavg"):
    try:
        with open(p) as f:
            txt = f.read()
        if p.endswith("meminfo"):
            keep = [l for l in txt.splitlines() if l.startswith(("MemTotal", "MemAvailable"))]
            print("meminfo:", "; ".join(keep))
        else:
            print("loadavg:", txt.strip())
    except OSError:
        print(p, ": n/a")

for lim in ("/sys/fs/cgroup/memory.max", "/sys/fs/cgroup/memory/memory.limit_in_bytes"):
    try:
        print("cgroup_mem_limit:", open(lim).read().strip())
        break
    except OSError:
        pass

for mod in ("psutil", "pyarrow", "joblib", "lightgbm", "sklearn", "pandas"):
    try:
        m = __import__(mod)
        print(f"pkg {mod}: {getattr(m, '__version__', '?')}")
    except ImportError:
        print(f"pkg {mod}: MISSING")

try:
    import psutil
    print("psutil vm:", round(psutil.virtual_memory().available / 2**20), "MB avail /",
          round(psutil.virtual_memory().total / 2**20), "MB total")
    print("cpu_percent(0.5s):", psutil.cpu_percent(interval=0.5))
except ImportError:
    pass
