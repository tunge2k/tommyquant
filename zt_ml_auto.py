# -*- coding: utf-8 -*-
"""ML 自动研究循环: 未达标就继续调参/重训, 达标才放行生产

目标（用户口径）: 扣除成本后, 平均每个交易日账户收益 >= ZT_ML_TARGET_DAILY（默认 1%）。

流程:
  1) 逐个标签配置（up/dn/window）确保数据集存在, 缺失或 --rebuild 时先 build;
  2) 只用训练段内部的 val 段（默认 65%~75%）训练/评估, 完全不碰最后 25% 留出;
  3) 枚举执行参数（gate / top_n / min_hold / rank_buffer）, 子进程跑组合模拟;
  4) 保留规则: 新配置「日均收益更高且回撤更低」才替换当前最优, 否则记录后继续;
  5) val 达标 -> 用最优配置跑一次 75/25 终判（只判一次）-> 通过则标记可进生产;
  6) 最大轮数保护, 全部实验写入 ml_tb_auto.json, 容器页面可实时查看。

用法（容器内）:
  python zt_ml_auto.py            # 自动循环
  python zt_ml_auto.py --plan     # 只打印实验计划, 不执行
  python zt_ml_auto.py --rebuild  # 强制重建数据集
"""
from __future__ import annotations

import json
import os
import subprocess
import sys
import time

HERE = os.path.dirname(os.path.abspath(__file__))
DB = os.environ.get("ZT_DB_PATH") or "/app/data/zt_research/zt_research.db"
OUT_DIR = os.path.dirname(DB)
AUTO_LOG = os.path.join(OUT_DIR, "ml_tb_auto.json")
CHAMPION = os.path.join(OUT_DIR, "ml_tb_champion.json")   # 当前保留的冠军模型
AUTO_STDOUT = os.path.join(OUT_DIR, "ml_auto.log")
TARGET_DAILY = float(os.environ.get("ZT_ML_TARGET_DAILY", "0.01"))
MAX_ROUNDS = int(os.environ.get("ZT_ML_AUTO_ROUNDS", "30"))
POS = float(os.environ.get("ZT_ML_POS", "0.75"))
VAL_RATIO = float(os.environ.get("ZT_ML_VAL_RATIO", "0.10"))

# 标签配置（换标签 = 重建数据集; 默认先试两组, 都不行再扩展）
LABELS = [
    dict(window=5, up=0.10, dn=0.06),
    dict(window=5, up=0.08, dn=0.05),
]
_env_labels = os.environ.get("ZT_ML_AUTO_LABELS")
if _env_labels:
    LABELS = json.loads(_env_labels)

# 执行参数网格（复用同一份模型, 只重跑组合模拟, 成本低）
EXEC_GRID = [
    dict(gate=g, topn=n, minhold=h, buffer=2)
    for g in (0.90, 0.0)
    for n in (3, 5)
    for h in (3, 5)
]


def _tag(label: dict) -> str:
    return (f"w{int(label['window'])}_u{int(round(label['up'] * 100))}"
            f"_d{int(round(label['dn'] * 100))}")


def _dataset_ok(label: dict) -> bool:
    """数据集与标签参数一致才复用（build 会写 sidecar meta）"""
    data = os.path.join(OUT_DIR, f"ml_tb_dataset_{_tag(label)}.parquet")
    meta = data.replace(".parquet", ".meta.json")
    if not (os.path.exists(data) and os.path.exists(meta)):
        return False
    try:
        with open(meta, encoding="utf-8") as f:
            m = json.load(f)
        return (int(m.get("window", -1)) == label["window"]
                and abs(float(m.get("up", -1)) - label["up"]) < 1e-9
                and abs(float(m.get("dn", -1)) - label["dn"]) < 1e-9
                and m.get("label") == os.environ.get("ZT_ML_LABEL", "cont"))
    except Exception:
        return False


def _untagged_dataset(label: dict) -> str:
    """无 tag 数据集若与标签参数一致则直接复用, 省一次重建

    优先读数据集 sidecar meta（build 时写入）; 老数据集没有 meta 时退回 status.mode。
    """
    data = os.path.join(OUT_DIR, "ml_tb_dataset.parquet")
    if not os.path.exists(data):
        return ""
    meta = data.replace(".parquet", ".meta.json")
    if os.path.exists(meta):
        try:
            with open(meta, encoding="utf-8") as f:
                m = json.load(f)
            if (int(m.get("window", -1)) == label["window"]
                    and abs(float(m.get("up", -1)) - label["up"]) < 1e-9
                    and abs(float(m.get("dn", -1)) - label["dn"]) < 1e-9
                    and m.get("label") == os.environ.get("ZT_ML_LABEL", "cont")):
                return data
        except Exception:
            pass
    try:
        with open(os.path.join(OUT_DIR, "ml_tb_status.json"), encoding="utf-8") as f:
            mode = json.load(f).get("mode") or {}
        ok = (int(mode.get("window", -1)) == label["window"]
              and abs(float(mode.get("up", -1)) - label["up"]) < 1e-9
              and abs(float(mode.get("dn", -1)) - label["dn"]) < 1e-9
              and mode.get("label") == os.environ.get("ZT_ML_LABEL", "cont"))
        return data if ok else ""
    except Exception:
        return ""


def _val_done(tag: str, data_path: str) -> bool:
    """上次已在 val 段训练完（结果晚于数据集）则跳过重训, 便于中断后续跑"""
    p = os.path.join(OUT_DIR, f"ml_tb_result_{tag}.json")
    if not (os.path.exists(p) and data_path and os.path.exists(data_path)):
        return False
    res = _read(tag)
    if res.get("phase") != "val" or not res.get("split"):
        return False
    return os.path.getmtime(p) >= os.path.getmtime(data_path)


def _env_for(label: dict, **extra) -> dict:
    env = dict(
        ZT_ML_TAG=_tag(label),
        ZT_ML_WINDOW=str(label["window"]),
        ZT_ML_UP=str(label["up"]),
        ZT_ML_DN=str(label["dn"]),
        ZT_ML_LABEL=os.environ.get("ZT_ML_LABEL", "cont"),
        PYTHONIOENCODING="utf-8",
    )
    env.update({k: str(v) for k, v in extra.items()})
    return env


def _save(log: dict):
    log["updated_at"] = time.strftime("%Y-%m-%d %H:%M:%S")
    os.makedirs(OUT_DIR, exist_ok=True)
    tmp = AUTO_LOG + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(log, f, ensure_ascii=False, indent=1)
    os.replace(tmp, AUTO_LOG)


def _run(args: list, env_extra: dict) -> int:
    """子进程执行 zt_ml_tb.py, 输出追加到 ml_auto.log（容器页面可看）"""
    env = dict(os.environ)
    env.update({k: str(v) for k, v in env_extra.items()})
    cmd = [sys.executable, "-X", "utf8", os.path.join(HERE, "zt_ml_tb.py")] + args
    with open(AUTO_STDOUT, "a", encoding="utf-8") as f:
        f.write(f"\n[{time.strftime('%Y-%m-%d %H:%M:%S')}] {' '.join(cmd)}\n")
        f.flush()
        p = subprocess.run(cmd, cwd=HERE, env=env, stdout=f, stderr=subprocess.STDOUT)
    return p.returncode


def _read(tag: str) -> dict:
    path = os.path.join(OUT_DIR, f"ml_tb_result_{tag}.json")
    if not os.path.exists(path):
        return {}
    try:
        with open(path, encoding="utf-8") as f:
            return json.load(f)
    except Exception:
        return {}


def _pick(res: dict) -> dict:
    return res.get("sim_gated") or res.get("sim") or {}


def _fmt_daily(v) -> str:
    try:
        return f"{float(v) * 100:+.3f}%/日"
    except (TypeError, ValueError):
        return "-"


def _annual_equiv(m: dict):
    """统一成年化口径: 有日均收益则按复利折算, 否则用年化字段（旧结果）"""
    d = m.get("daily_mean_ret")
    if d is not None:
        try:
            return float((1.0 + float(d)) ** 252 - 1.0)
        except (TypeError, ValueError):
            pass
    a = m.get("annual_return")
    return float(a) if a is not None else None


def _champ_from(m: dict, file: str, label: str = "") -> dict:
    return dict(file=file, label=m.get("tag") or label, phase="holdout",
                annual_return=m.get("annual_return"),
                annual_equiv=_annual_equiv(m),
                daily_mean_ret=m.get("daily_mean_ret"),
                max_drawdown=m.get("max_drawdown"),
                win_rate=m.get("win_rate"), trades=m.get("trades"),
                turnover_annual=m.get("turnover_annual"),
                equity_file=m.get("equity_file"), trades_file=m.get("trades_file"),
                saved_at=time.strftime("%Y-%m-%d %H:%M:%S"))


def _save_champion(champ: dict):
    tmp = CHAMPION + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(champ, f, ensure_ascii=False, indent=1)
    os.replace(tmp, CHAMPION)


def _load_champion() -> dict:
    """读取冠军; 首次运行时从历史完整回测里挑最优（收益高、回撤浅）"""
    if os.path.exists(CHAMPION):
        try:
            with open(CHAMPION, encoding="utf-8") as f:
                return json.load(f)
        except Exception:
            pass
    best = None
    try:
        names = [n for n in os.listdir(OUT_DIR)
                 if n.startswith("ml_tb_result") and n.endswith(".json")]
    except OSError:
        return {}
    for n in names:
        path = os.path.join(OUT_DIR, n)
        try:
            with open(path, encoding="utf-8") as f:
                r = json.load(f)
        except Exception:
            continue
        if r.get("phase") == "val":          # val 段只用于调参, 不能当冠军
            continue
        m = _pick(r)
        if not m or m.get("trades") is None:
            continue
        ann, dd = _annual_equiv(m), m.get("max_drawdown")
        if ann is None or dd is None:
            continue
        if best is None or (ann, dd) > (best["annual_equiv"], best["max_drawdown"]):
            best = _champ_from(m, n)
    if best:
        _save_champion(best)
    return best or {}


def main(plan_only: bool = False, rebuild: bool = False):
    if plan_only:
        print(f"目标: 日均净收益 >= {TARGET_DAILY * 100:.2f}%")
        print(f"最大实验轮数: {MAX_ROUNDS}, 目标仓位 {POS * 100:.0f}%, "
              f"val 段占比 {VAL_RATIO * 100:.0f}%")
        for lb in LABELS:
            print(f"\n标签 {_tag(lb)}: up {lb['up']:.0%} / dn {lb['dn']:.0%} / "
                  f"窗口 {lb['window']} 日")
            for i, cfg in enumerate(EXEC_GRID, 1):
                print(f"  E{i:02d} gate={cfg['gate']:.2f} top{cfg['topn']} "
                      f"minhold={cfg['minhold']} buffer={cfg['buffer']}")
        print(f"\n共 {len(LABELS) * len(EXEC_GRID)} 组（受最大轮数 {MAX_ROUNDS} 限制）")
        return

    t0 = time.time()
    champ = _load_champion()
    log = dict(status="running", target_daily=TARGET_DAILY, max_rounds=MAX_ROUNDS,
               plan=dict(labels=[_tag(x) for x in LABELS], exec_grid=EXEC_GRID),
               experiments=[], best=None, champion=champ or None,
               final=None, production_ready=False)
    _save(log)
    if champ:
        print(f"[champion] 保留 {champ.get('file')} · 年化 "
              f"{champ.get('annual_return', 0):+.2%} · 回撤 "
              f"{champ.get('max_drawdown', 0):+.2%}", flush=True)
    rounds = 0
    best = None

    for lb in LABELS:
        tag = _tag(lb)
        label_env = _env_for(lb, ZT_ML_PHASE="val", ZT_ML_VAL_RATIO=VAL_RATIO)

        tagged_ok = _dataset_ok(lb)
        reuse = "" if (rebuild or tagged_ok) else _untagged_dataset(lb)
        if rebuild or not (tagged_ok or reuse):
            print(f"[build] {tag}", flush=True)
            log["status"] = f"build {tag}"
            _save(log)
            if _run(["build"], label_env) != 0:
                print(f"构建失败: {tag}", flush=True)
                continue
        elif reuse:
            label_env["ZT_ML_DATA"] = reuse
            print(f"[reuse] {tag} ← ml_tb_dataset.parquet", flush=True)

        data_path = (reuse or os.path.join(OUT_DIR, f"ml_tb_dataset_{tag}.parquet"))
        if _val_done(tag, data_path):
            print(f"[skip] {tag} val 训练已完成, 直接复用", flush=True)
        else:
            print(f"[val] {tag} 训练/验证", flush=True)
            log["status"] = f"val train {tag}"
            _save(log)
            if _run(["holdout"], label_env) != 0:
                print(f"训练失败: {tag}", flush=True)
                continue

        for cfg in EXEC_GRID:
            rounds += 1
            if rounds > MAX_ROUNDS:
                print(f"达到最大轮数 {MAX_ROUNDS}, 停止", flush=True)
                break
            sim_env = dict(label_env)
            sim_env.update(
                ZT_ML_TOPN=cfg["topn"], ZT_ML_GATE=cfg["gate"],
                ZT_ML_MINHOLD=cfg["minhold"], ZT_ML_BUFFER=cfg["buffer"],
                ZT_ML_POS=POS)
            name = (f"{tag} gate={cfg['gate']:.2f} top{cfg['topn']} "
                    f"hold{cfg['minhold']} buf{cfg['buffer']}")
            print(f"[{rounds}] {name}", flush=True)
            log["status"] = f"exp {rounds}: {name}"
            log["round"] = rounds
            _save(log)
            if _run(["sim"], sim_env) != 0:
                continue
            m = _pick(_read(tag))
            daily = m.get("daily_mean_ret")
            dd = m.get("max_drawdown")
            row = dict(round=rounds, label=tag, data=reuse, **cfg,
                       daily_mean_ret=daily,
                       max_drawdown=dd,
                       annual_return=m.get("annual_return"),
                       win_rate=m.get("win_rate"), trades=m.get("trades"),
                       turnover_annual=m.get("turnover_annual"))
            # 保留规则: 日均收益更高且回撤更低
            keep = (daily is not None and dd is not None
                    and (best is None
                         or (daily > best["daily_mean_ret"]
                             and dd > best["max_drawdown"])))
            row["kept"] = bool(keep)
            if keep:
                best = dict(row)
                log["best"] = best
                print(f"    ✓ 保留: {_fmt_daily(daily)}, 回撤 {dd:.2%}", flush=True)
            else:
                print(f"    · 不保留: {_fmt_daily(daily)}, 回撤 {dd:.2%}", flush=True)
            log["experiments"].append(row)
            _save(log)

        if best and best["daily_mean_ret"] >= TARGET_DAILY:
            break

    if not best or best["daily_mean_ret"] < TARGET_DAILY:
        log["status"] = "failed"
        log["message"] = (f"{rounds} 轮实验后仍未达标（最优 {_fmt_daily(best['daily_mean_ret']) if best else '-'}"
                          f" < {TARGET_DAILY * 100:.2f}%/日）, 需扩展标签/特征后再跑")
        _save(log)
        print("\n" + log["message"], flush=True)
        print(f"用时 {(time.time() - t0) / 60:.1f} 分钟", flush=True)
        return

    # ---- 终判: 只对 val 最优配置跑一次 75/25, 之后不再用留出段调参 ----
    tag = best["label"]
    lb = next(x for x in LABELS if _tag(x) == tag)
    print(f"\n[final] 75/25 终判: {best}", flush=True)
    log["status"] = "final judge"
    _save(log)
    final_env = _env_for(lb, ZT_ML_PHASE="holdout")
    if best.get("data"):
        final_env["ZT_ML_DATA"] = best["data"]
    if _run(["holdout"], final_env) != 0:
        log["status"] = "failed"
        log["message"] = "终判训练失败"
        _save(log)
        return
    final_env.update(
        ZT_ML_TOPN=best["topn"], ZT_ML_GATE=best["gate"],
        ZT_ML_MINHOLD=best["minhold"], ZT_ML_BUFFER=best["buffer"],
        ZT_ML_POS=POS)
    if _run(["sim"], final_env) != 0:
        log["status"] = "failed"
        log["message"] = "终判模拟失败"
        _save(log)
        return
    fin = _pick(_read(tag))
    fin_ann, fin_dd = _annual_equiv(fin), fin.get("max_drawdown")
    beats = bool(fin_ann is not None and fin_dd is not None
                 and (not champ
                      or (fin_ann > champ["annual_equiv"]
                          and fin_dd > champ["max_drawdown"])))
    if beats:
        champ = _champ_from(fin, f"ml_tb_result_{tag}.json", label=tag)
        _save_champion(champ)
        log["champion"] = champ
        print(f"[champion] 新冠军 {tag}: 年化 {champ['annual_return']:+.2%} · "
              f"回撤 {champ['max_drawdown']:+.2%}", flush=True)
    else:
        print(f"[discard] 终判未超越现冠军, 已丢弃 "
              f"(现冠军 {champ.get('file') if champ else '-'})", flush=True)
    log["final"] = dict(daily_mean_ret=fin.get("daily_mean_ret"),
                        max_drawdown=fin.get("max_drawdown"),
                        annual_return=fin.get("annual_return"),
                        annual_equiv=fin_ann,
                        win_rate=fin.get("win_rate"), trades=fin.get("trades"),
                        turnover_annual=fin.get("turnover_annual"),
                        equity_file=fin.get("equity_file"),
                        trades_file=fin.get("trades_file"),
                        is_champion=beats)
    passed = (fin.get("daily_mean_ret") or -1) >= TARGET_DAILY
    log["production_ready"] = bool(passed and beats)
    log["status"] = "passed" if passed else "failed"
    log["message"] = (f"终判 {'通过' if passed else '未通过'}: "
                      f"{_fmt_daily(fin.get('daily_mean_ret'))} "
                      f"(目标 {TARGET_DAILY * 100:.2f}%/日); "
                      f"{'已替换冠军' if beats else '未超越现冠军，已丢弃'}")
    _save(log)
    print("\n" + log["message"], flush=True)
    if passed:
        print("可进入生产循环（每 6 个月用最新数据重训保鲜）", flush=True)
    print(f"用时 {(time.time() - t0) / 60:.1f} 分钟", flush=True)


if __name__ == "__main__":
    main(plan_only="--plan" in sys.argv, rebuild="--rebuild" in sys.argv)
