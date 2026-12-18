# -*- coding: utf-8 -*-
"""issue #22 T3: 串行 vs 并行一致性验收（临时工具, 容器内 nohup 跑）

选 2 个历史 tag（不同数据集, 均 LABEL_LOGIC_VER=4 口径）:
  A = w20_u9_d6_cont_v3   (数据集 ml_tb_dataset_w20_cont_v3.parquet)
  B = w10_u20_d10_triple_v2 (数据集 ml_tb_dataset_w10_u20_d10_triple_v2.parquet)

每配置一条步骤链 train → sim（同一 EXEC 配置）。
  Run1 串行: A链 → B链 顺序执行
  Run2 并行: A链 ∥ B链 同时执行
两轮 ZT_ML_THREADS 钉死同值（R4: 线程数不同导致的 LightGBM 浮点漂移不算并行 bug,
必须固定）。输出 tag 用 t3a/t3b 隔离, 不污染历史产物; Run1 产物先快照再对比。

三项全等断言: OOS parquet 文件 sha256 全等（bit 级）、result json 关键字段全等
（剔除耗时类字段）、trades csv 逐字节全等。另记录磁盘余量与耗时/加速比。
"""
import hashlib
import json
import os
import shutil
import subprocess
import sys
import time

OUT = "/app/data/zt_research"
SNAP = os.path.join(OUT, "_i22_t3_snap")
THREADS = "7"          # 两轮钉死同值（R4）
HERE = "/app"

CHAINS = {
    "t3a": dict(ZT_ML_TAG="t3a", ZT_ML_WINDOW="20", ZT_ML_UP="0.09",
                ZT_ML_DN="0.06", ZT_ML_LABEL="cont", ZT_ML_FEATSET="v3",
                ZT_ML_DATA=f"{OUT}/ml_tb_dataset_w20_cont_v3.parquet"),
    "t3b": dict(ZT_ML_TAG="t3b", ZT_ML_WINDOW="10", ZT_ML_UP="0.2",
                ZT_ML_DN="0.1", ZT_ML_LABEL="triple", ZT_ML_FEATSET="v2",
                ZT_ML_DATA=f"{OUT}/ml_tb_dataset_w10_u20_d10_triple_v2.parquet"),
}
SIM_EXTRA = dict(ZT_ML_TOPN="3", ZT_ML_GATE="0.9", ZT_ML_MINHOLD="3",
                 ZT_ML_BUFFER="2", ZT_ML_POS="0.90", ZT_ML_EXIT="fixed",
                 ZT_ML_ROTATE="0", ZT_ML_TP="0", ZT_ML_FILL_MODE="barrier",
                 ZT_ML_LIMIT_FILTER="0")

# result json 中随运行时间变化的字段, 不参与全等断言
VOLATILE = {"elapsed_s", "train_elapsed_s", "sim_elapsed_s", "updated_at",
            "finished_at", "wall_s", "ts", "saved_at"}


def log(msg):
    print(f"[{time.strftime('%H:%M:%S')}] {msg}", flush=True)


def env_for(tag_key, step):
    # 两轮所有步骤统一注入同一环境（含 SIM_EXTRA）: train 会把 top_n 等字段写进
    # result json, 若两轮 env 不一致会造成与并行无关的字段差异（首轮 FAIL 教训）
    env = dict(os.environ)
    env.update(CHAINS[tag_key])
    env.update(SIM_EXTRA)
    env["ZT_ML_THREADS"] = THREADS
    env["PYTHONIOENCODING"] = "utf-8"
    return env


def run_step(tag_key, step):
    cmd = [sys.executable, "-X", "utf8", "-m", "research.zt_ml_tb", step]
    t0 = time.time()
    p = subprocess.run(cmd, cwd=HERE, env=env_for(tag_key, step))
    dt = time.time() - t0
    log(f"{tag_key}/{step} rc={p.returncode} 用时 {dt/60:.1f}min")
    if p.returncode != 0:
        raise SystemExit(f"步骤失败: {tag_key}/{step}")
    return dt


def artifacts(tag_key):
    return [f"{OUT}/ml_tb_oos_{tag_key}.parquet",
            f"{OUT}/ml_tb_result_{tag_key}.json",
            f"{OUT}/ml_tb_trades_{tag_key}.csv"]


def sha256(path):
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for blk in iter(lambda: f.read(1 << 20), b""):
            h.update(blk)
    return h.hexdigest()


def snapshot(tag_key, dst):
    for p in artifacts(tag_key):
        shutil.copy2(p, os.path.join(dst, os.path.basename(p)))


def json_key_diff(a_path, b_path):
    with open(a_path, encoding="utf-8") as f:
        ja = json.load(f)
    with open(b_path, encoding="utf-8") as f:
        jb = json.load(f)
    diff = []

    def walk(x, y, path):
        if isinstance(x, dict):
            for k in sorted(set(x) | set(y or {})):
                if k in VOLATILE:
                    continue
                walk(x.get(k), (y or {}).get(k), f"{path}.{k}")
        elif isinstance(x, list):
            if len(x) != len(y or []):
                diff.append(f"{path}: 长度 {len(x)} vs {len(y or [])}")
            else:
                for i, (xi, yi) in enumerate(zip(x, y)):
                    walk(xi, yi, f"{path}[{i}]")
        elif x != y:
            diff.append(f"{path}: {x!r} vs {y!r}")
    walk(ja, jb, "")
    return diff


def main():
    os.makedirs(SNAP, exist_ok=True)
    free0 = shutil.disk_usage(OUT).free / 1024 ** 3
    log(f"开始 T3 对跑 · threads={THREADS} · 磁盘余量 {free0:.2f}GB")

    log("== Run1 串行: t3a链 → t3b链 ==")
    t0 = time.time()
    for k in ("t3a", "t3b"):
        run_step(k, "train")
        run_step(k, "sim")
    ser_s = time.time() - t0
    for k in ("t3a", "t3b"):
        snapshot(k, SNAP)
    log(f"串行总用时 {ser_s/60:.1f}min, 产物已快照")

    log("== Run2 并行: t3a链 ∥ t3b链 ==")
    t0 = time.time()
    procs = {}
    for k in ("t3a", "t3b"):
        # 链内 train→sim 串行（&&），链间并行；env 含 SIM_EXTRA 对 train 无害
        script = (f"{sys.executable} -X utf8 -m research.zt_ml_tb train && "
                  f"{sys.executable} -X utf8 -m research.zt_ml_tb sim")
        procs[k] = subprocess.Popen(["bash", "-lc", script], cwd=HERE,
                                    env=env_for(k, "sim"))
    rcs = {k: p.wait() for k, p in procs.items()}
    par_s = time.time() - t0
    log(f"并行总用时 {par_s/60:.1f}min rc={rcs} 加速比 {ser_s/max(par_s,1e-9):.2f}×")
    if any(v != 0 for v in rcs.values()):
        raise SystemExit("并行轮有链失败")

    log("== 三项全等断言 ==")
    ok = True
    for k in ("t3a", "t3b"):
        for p in artifacts(k):
            snap_p = os.path.join(SNAP, os.path.basename(p))
            if p.endswith(".json"):
                d = json_key_diff(snap_p, p)
                r = "全等" if not d else f"差异 {len(d)} 项: {d[:5]}"
                ok = ok and not d
            else:
                h1, h2 = sha256(snap_p), sha256(p)
                r = "sha256 全等" if h1 == h2 else f"sha256 不等 {h1[:12]} vs {h2[:12]}"
                ok = ok and h1 == h2
            log(f"  {os.path.basename(p)}: {r}")
    free1 = shutil.disk_usage(OUT).free / 1024 ** 3
    log(f"磁盘余量 {free0:.2f}GB → {free1:.2f}GB")
    log(f"T3 结论: {'三项全等 PASS' if ok else 'FAIL'} · 串行 {ser_s/60:.1f}min vs "
        f"并行 {par_s/60:.1f}min · 加速 {ser_s/max(par_s,1e-9):.2f}×")
    with open(f"{OUT}/_i22_t3_result.json", "w", encoding="utf-8") as f:
        json.dump(dict(pass_=ok, serial_min=ser_s / 60, parallel_min=par_s / 60,
                       speedup=ser_s / max(par_s, 1e-9), threads=THREADS,
                       disk_free_before=free0, disk_free_after=free1), f,
                  ensure_ascii=False, indent=1)


if __name__ == "__main__":
    main()
