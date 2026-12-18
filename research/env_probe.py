# -*- coding: utf-8 -*-
"""研究侧运行环境探测（issue #22 T1）

多配置并行前探测 CPU / 内存 / 负载 / 磁盘, 按 issue #21 评估报告 §3 的公式
推导 (n_workers, threads_per_worker), 替换原先散落的硬编码 num_threads=8、
n_jobs=-1、workers≤8。

设计纪律:
  - probe / plan / lgb_threads 任何情况都不抛异常——探测失败逐级回退到安全
    默认值, 不允许因环境检测中断研究链路;
  - 全部阈值常量集中在本文件顶部（5S「魔法数字集中管理」纪律）;
  - 容器场景以 cgroup 配额为准（/sys/fs/cgroup/cpu.max、memory.max）,
    不裸读宿主机 os.cpu_count();
  - 覆盖入口: ZT_ML_NJOBS 钉死 n_workers、ZT_ML_THREADS 钉死 threads
    （复现实验用）; ZT_ML_AUTO_ENV=0 关闭探测, 回退旧行为（n_workers=1、
    threads=8, 等效改造前的硬编码）。
"""
from __future__ import annotations

import os
import shutil

# ---- 阈值常量集中（issue #21 §3 公式参数, 改动只在这里）----
RESERVE_MIN_GB = 8.0            # 系统 + 研究循环共存的最小内存保留
RESERVE_RATIO = 0.10            # 保留 = max(RESERVE_MIN_GB, RESERVE_RATIO×MemTotal)
MEM_PER_WORKER_GB = 4.5         # 单 worker 内存峰值（数据集≈2.9GB + LightGBM 开销）
MIN_WORKERS = 1                 # 并行度下限
MAX_WORKERS = 16                # 并行度上限（防御异常探测值）
MIN_THREADS = 2                 # 每 worker 至少 2 线程（P_cpu=cores//2 与之对应）
MAX_THREADS = 8                 # LightGBM hist 8 线程后收益递减（带宽受限）
LOAD_HIGH_RATIO = 0.75          # load1/cores 超过此值 → 并行度减半
LOAD_HALF_FACTOR = 0.5          # 高负载折减系数
LEGACY_WORKERS = 1              # ZT_ML_AUTO_ENV=0 回退: 旧串行行为
LEGACY_THREADS = 8              # ZT_ML_AUTO_ENV=0 回退: 旧硬编码 num_threads=8
DEF_CORES = 2                   # 探测彻底失败时的保守核数默认
DEF_MEM_AVAIL_GB = 16.0         # 探测失败时假设的可用内存
DEF_MEM_TOTAL_GB = 32.0         # 探测失败时假设的总内存
DEF_DISK_FREE_GB = 999.0        # 磁盘探测失败 → 视为充足, 不阻塞（与旧行为一致）
DEF_LOAD_PER_CORE = 0.5         # 无法探测负载时保守假设 load1 = 0.5×cores
                                # （低于 LOAD_HIGH_RATIO, 不触发减半; Windows 无
                                # getloadavg 且 psutil 缺失时走此分支）
CGROUP_CPU_MAX = "/sys/fs/cgroup/cpu.max"        # cgroup v2 CPU 配额
CGROUP_MEM_MAX = "/sys/fs/cgroup/memory.max"     # cgroup v2 内存上限
GB = 1024 ** 3


def _read_text(path: str) -> str:
    """读小文件, 任何失败返回空串（容器外/权限不足都属正常情况）"""
    try:
        with open(path, encoding="utf-8") as f:
            return f.read().strip()
    except OSError:
        return ""


def _parse_cpu_max(text: str):
    """解析 cgroup v2 cpu.max（"<quota> <period>" 或 "max <period>"）。
    返回配额折算核数; "max"/缺文件/格式异常返回 None（走后续回退）"""
    parts = text.split()
    if len(parts) < 2 or parts[0] == "max":
        return None
    try:
        quota, period = float(parts[0]), float(parts[1])
    except ValueError:
        return None
    if quota <= 0 or period <= 0:
        return None
    return max(1, int(quota // period))


def _parse_mem_max(text: str):
    """解析 cgroup v2 memory.max（字节数或 "max"）。返回 GB; 不可用返回 None"""
    text = text.strip()
    if not text or text == "max":
        return None
    try:
        v = float(text)
    except ValueError:
        return None
    return v / GB if v > 0 else None


def _cores_logical() -> int:
    """逻辑核: cgroup cpu.max 配额优先 → sched_getaffinity → os.cpu_count → 默认"""
    n = _parse_cpu_max(_read_text(CGROUP_CPU_MAX))
    if n:
        return n
    try:
        n = len(os.sched_getaffinity(0))
        if n > 0:
            return n
    except (OSError, AttributeError, ValueError):
        pass
    return os.cpu_count() or DEF_CORES


def _cores_physical(cores_logical: int) -> int:
    """物理核: psutil.cpu_count(logical=False); 探测失败按逻辑核×0.5 折算
    （issue #21 §3 降级规则）"""
    try:
        import psutil
        n = psutil.cpu_count(logical=False)
        if n:
            return int(n)
    except Exception:
        pass
    return max(1, int(cores_logical * 0.5))


def _meminfo_proc():
    """/proc/meminfo → (MemAvailable GB, MemTotal GB); 非 Linux/解析失败 (None, None)"""
    text = _read_text("/proc/meminfo")
    if not text:
        return None, None
    avail = total = None
    for line in text.splitlines():
        if line.startswith("MemAvailable:"):
            avail = _mem_kb(line)
        elif line.startswith("MemTotal:"):
            total = _mem_kb(line)
    return avail, total


def _mem_kb(line: str):
    """meminfo 单行（"MemTotal:  99000000 kB"）→ GB"""
    parts = line.split()
    if len(parts) < 2:
        return None
    try:
        return float(parts[1]) * 1024.0 / GB
    except ValueError:
        return None


def _mem():
    """(mem_avail_gb, mem_total_gb): /proc/meminfo → cgroup memory.max 封顶
    （与 MemAvailable 取小）→ psutil → 保守默认。任何一步失败继续回退。"""
    avail, total = _meminfo_proc()
    cg = _parse_mem_max(_read_text(CGROUP_MEM_MAX))
    if cg is not None:
        # 容器内存配额: 总内存取 min; 可用内存与配额取小（不超卖容器限额）
        total = cg if total is None else min(total, cg)
        avail = cg if avail is None else min(avail, cg)
    if avail is None or total is None:
        try:
            import psutil
            vm = psutil.virtual_memory()
            if total is None:
                total = vm.total / GB
            if avail is None:
                avail = vm.available / GB
        except Exception:
            pass
    if total is None:
        total = DEF_MEM_TOTAL_GB
    if avail is None:
        avail = min(DEF_MEM_AVAIL_GB, total)
    return round(avail, 2), round(total, 2)


def _load1(cores: int) -> float:
    """1 分钟负载: os.getloadavg（Linux/macOS）→ psutil.cpu_percent 折算
    （Windows 无 getloadavg）→ 保守默认 0.5×cores（psutil 也缺失时）。"""
    try:
        return float(os.getloadavg()[0])
    except (OSError, AttributeError, IndexError):
        pass
    try:
        import psutil
        return psutil.cpu_percent(interval=0.2) / 100.0 * cores
    except Exception:
        pass
    return DEF_LOAD_PER_CORE * cores


def _disk_free(disk_path: str = None) -> float:
    """研究产物目录所在磁盘剩余 GB; 探测失败返回大默认值（不阻塞, 与旧行为一致）"""
    p = disk_path or os.path.dirname(
        os.environ.get("ZT_DB_PATH") or "/app/data/zt_research/zt_research.db")
    try:
        return round(shutil.disk_usage(p).free / GB, 2)
    except OSError:
        return DEF_DISK_FREE_GB


def probe(disk_path: str = None) -> dict:
    """环境快照: cores_logical / cores_physical / mem_avail_gb / mem_total_gb /
    load1 / disk_free_gb。任何子探测失败都回退安全默认, 本函数不抛异常。"""
    try:
        cores = _cores_logical()
        avail, total = _mem()
        return dict(cores_logical=cores,
                    cores_physical=_cores_physical(cores),
                    mem_avail_gb=avail, mem_total_gb=total,
                    load1=round(_load1(cores), 2),
                    disk_free_gb=_disk_free(disk_path))
    except Exception:
        # 兜底: 理论上到不了这里（子函数各自吞异常）, 出现即全默认值
        return dict(cores_logical=DEF_CORES, cores_physical=DEF_CORES,
                    mem_avail_gb=DEF_MEM_AVAIL_GB, mem_total_gb=DEF_MEM_TOTAL_GB,
                    load1=DEF_LOAD_PER_CORE * DEF_CORES,
                    disk_free_gb=DEF_DISK_FREE_GB)


def _env_int(name: str) -> int:
    """读整数环境变量, 非法/缺失返回 0（视为未设置）"""
    try:
        return int(os.environ.get(name, "") or 0)
    except ValueError:
        return 0


def plan(mem_per_worker_gb: float = MEM_PER_WORKER_GB, want_n: int = 4,
         prof: dict = None) -> tuple:
    """按 issue #21 §3 公式给出 (n_workers, threads_per_worker)。

    reserve = max(RESERVE_MIN_GB, RESERVE_RATIO×MemTotal)
    P_mem   = ⌊(Avail − reserve) / mem_per_worker_gb⌋（≤0 取 1）
    P_cpu   = ⌊cores / 2⌋（至少 1）
    load1/cores > LOAD_HIGH_RATIO → 并行度 ×LOAD_HALF_FACTOR 取整
    n_workers = clamp(min(P_mem, P_cpu)×load_factor, MIN_WORKERS, want_n)
    threads   = clamp(⌊cores / n_workers⌋, MIN_THREADS, MAX_THREADS)
    覆盖: ZT_ML_NJOBS / ZT_ML_THREADS 钉死; ZT_ML_AUTO_ENV=0 → (1, 8) 旧行为。
    prof 可注入探测快照（单测用）。本函数不抛异常。"""
    pin_n = _env_int("ZT_ML_NJOBS")
    pin_t = _env_int("ZT_ML_THREADS")
    if os.environ.get("ZT_ML_AUTO_ENV", "1") == "0":
        return max(MIN_WORKERS, pin_n or LEGACY_WORKERS), pin_t or LEGACY_THREADS
    try:
        p = prof if prof else probe()
        cores = max(1, int(p.get("cores_logical") or DEF_CORES))
        reserve = max(RESERVE_MIN_GB, RESERVE_RATIO * float(p["mem_total_gb"]))
        p_mem = int((float(p["mem_avail_gb"]) - reserve) // float(mem_per_worker_gb))
        p_mem = max(1, p_mem)
        p_cpu = max(1, cores // 2)
        lf = (LOAD_HALF_FACTOR
              if float(p.get("load1", 0.0)) / cores > LOAD_HIGH_RATIO else 1.0)
        n = int(min(p_mem, p_cpu) * lf)
        n = max(MIN_WORKERS, min(max(1, int(want_n)), n))
        threads = min(MAX_THREADS, max(MIN_THREADS, cores // max(1, n)))
        if pin_n:
            n = max(MIN_WORKERS, pin_n)
        if pin_t:
            threads = pin_t
        return n, threads
    except Exception:
        return MIN_WORKERS, pin_t or LEGACY_THREADS


def lgb_threads() -> int:
    """单进程 LightGBM num_threads: 按 plan(mem_per_worker_gb, want_n=1) 的
    threads（单 worker 吃满 ≤MAX_THREADS 线程）。ZT_ML_THREADS 钉死、
    ZT_ML_AUTO_ENV=0 回退 8 均生效。替换 train/sim/zt_ml 里 7 处硬编码。"""
    return plan(MEM_PER_WORKER_GB, 1)[1]
