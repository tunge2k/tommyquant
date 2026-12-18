# -*- coding: utf-8 -*-
"""生产模型晋升桥 (prod_export)

研究循环终判 PASS 的冠军 → 按生产特征契约重训 → 低权重剔除 → 原子替换
models/ml_first_board.txt + _meta.json。今日选股打分器下次加载即用新模型。

契约 = PROD_FEATURES ∩ 冠军数据集实际列 (训练与打分同源, 全部来自同一份
日线 bar; 冠军数据集自带 mv_rank/turn_rank/env_* 截面列, 与 Scorer 口径一致)。

用法:
  python prod_export.py                # 用 ml_tb_champion.json 的当前冠军
  python prod_export.py --champ <tag>  # 指定冠军 tag
"""
from __future__ import annotations

import argparse
import json
import os
import shutil
import sys
import time

import numpy as np
import pandas as pd

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, BASE_DIR)

import ml_limit_up as mlu
from zt_ml_auto import CHAMPION, OUT_DIR, _data_tag, _lb_from_tag  # 研究循环的冠军与产物目录
from research.env_probe import lgb_threads

# issue #22 T1: LightGBM 线程数自适应, 替代 n_jobs=-1（吃满全部核心）
_LGB_JOBS = lgb_threads()

MODEL_DIR = os.path.join(BASE_DIR, "models")
MODEL_PATH = os.path.join(MODEL_DIR, "ml_first_board.txt")
META_PATH = os.path.join(MODEL_DIR, "ml_first_board_meta.json")
BAK_PATH = os.path.join(MODEL_DIR, "ml_first_board.bak.txt")

GAIN_MIN = 0.005          # gain 占总增益 < 0.5% 的因子剔除
EARLY_STOP = 500


def _load_champion() -> dict:
    if not os.path.exists(CHAMPION):
        raise FileNotFoundError(f"冠军文件不存在: {CHAMPION}; 研究循环尚未产出冠军")
    with open(CHAMPION, encoding="utf-8") as f:
        champ = json.load(f)
    if champ.get("selected_on") != "val" and champ.get("phase") != "val":
        raise ValueError("冠军来源不合规 (selected_on!=val), 拒绝晋升")
    return champ


def _dataset_of(champ: dict) -> str:
    """冠军数据集路径: 用 _lb_from_tag + _data_tag 构造 parquet 文件名"""
    lb = _lb_from_tag(champ.get("label", ""))
    tag = _data_tag(lb)
    path = os.path.join(OUT_DIR, f"ml_tb_dataset_{tag}.parquet")
    if not os.path.exists(path):
        raise FileNotFoundError(f"冠军数据集不存在: {path}")
    return path


def _label_col(label_mode: str, df: pd.DataFrame) -> str:
    """根据标签口径选数据集列: cont→max_ret, triple→label_ret, binary→max_ret 阈值化"""
    if label_mode == "cont" and "max_ret" in df.columns:
        return "max_ret"
    if label_mode == "triple" and "label_ret" in df.columns:
        return "label_ret"
    # 兜底: 有 max_ret 用 max_ret, 有 label_ret 用 label_ret
    for c in ("max_ret", "label_ret"):
        if c in df.columns:
            return c
    raise ValueError(f"数据集无标签列 (max_ret/label_ret), 可用列: {list(df.columns)[:10]}")


def _train(df: pd.DataFrame, features: list, label_mode: str,
           label_col: str) -> tuple:
    """按契约特征训练; 返回 (booster, gain 字典)。"""
    import lightgbm as lgb
    X = df[features].astype("float32").to_numpy()
    y_raw = df[label_col].to_numpy()
    if label_mode == "binary":
        y = (y_raw > 0).astype(int)
    else:
        y = y_raw
    if label_mode == "binary":
        model = lgb.LGBMClassifier(n_estimators=EARLY_STOP, learning_rate=0.03,
                                  num_leaves=31, subsample=0.8,
                                  colsample_bytree=0.8, random_state=42,
                                  n_jobs=_LGB_JOBS)
    else:
        model = lgb.LGBMRegressor(n_estimators=EARLY_STOP, learning_rate=0.03,
                                 num_leaves=31, subsample=0.8,
                                 colsample_bytree=0.8, random_state=42,
                                 n_jobs=_LGB_JOBS)
    model.fit(X, y)
    booster = model.booster_
    gain = booster.feature_importance(importance_type="gain")
    return booster, dict(zip(features, gain))


def _prune(gain: dict, features: list) -> list:
    """剔除 gain 占比 < GAIN_MIN 的因子 (用户口径: 权重太低剔除, 控制计算量)"""
    total = sum(gain.values()) or 1.0
    kept = [f for f in features if gain.get(f, 0.0) / total >= GAIN_MIN]
    return kept or features


def export(champ: dict | None = None, dry: bool = False) -> dict:
    """晋升主流程: 冠军 → 契约重训 → 剔除 → 原子替换。返回摘要 dict。"""
    champ = champ or _load_champion()
    ds = _dataset_of(champ)
    df = pd.read_parquet(ds)
    # 从冠军 tag 解析标签口径: w20_u10_d6_cont_v2 → label="cont"
    lb = _lb_from_tag(champ.get("label", ""))
    label_mode = lb.get("label", "cont")
    featset = champ.get("featset", lb.get("featset", "v1"))
    label_col = _label_col(label_mode, df)

    # 契约 = PROD_FEATURES ∩ 数据集实际列
    features = [f for f in mlu.PROD_FEATURES if f in df.columns]
    dropped = [f for f in mlu.PROD_FEATURES if f not in df.columns]
    if not features:
        raise ValueError("冠军数据集无任何契约特征, 拒绝晋升")

    booster, gain = _train(df, features, label_mode, label_col)
    features2 = _prune(gain, features)
    if len(features2) < len(features):
        # 剔除后重训一次, 保证模型与最终特征列表一致
        booster, gain = _train(df, features2, label_mode, label_col)
    pruned = [f for f in features if f not in features2]

    summary = {
        "champ_tag": champ.get("label"), "dataset": os.path.basename(ds),
        "label_mode": label_mode, "featset": featset,
        "features_in": len(features), "features_kept": len(features2),
        "pruned": pruned, "dropped_unavailable": dropped,
        "gain_top5": sorted(gain, key=gain.get, reverse=True)[:5],
        "saved_at": time.strftime("%Y-%m-%d %H:%M:%S"),
    }
    if dry:
        return summary

    # 原子替换: 先写 tmp, 校验后 rename; 旧模型备份轮转
    booster.save_model(MODEL_PATH + ".new")
    meta = dict(features=features2,
                params={"label_mode": label_mode, "featset": featset,
                        "champ_tag": champ.get("label"),
                        "circ_log_offset": float(np.log(1e4))},
                best_iteration=int(booster.current_iteration()),
                n_train=int(len(df)), source_dataset=os.path.basename(ds),
                champion={"selected_on": champ.get("selected_on"),
                           "annual_equiv": champ.get("annual_equiv"),
                           "excess_annual": champ.get("excess_annual")})
    with open(META_PATH + ".new", "w", encoding="utf-8") as f:
        json.dump(meta, f, ensure_ascii=False, indent=1)

    # 校验新模型特征数与 meta 一致, 再原子换名
    import lightgbm as lgb
    chk = lgb.Booster(model_file=MODEL_PATH + ".new")
    if chk.num_feature() != len(features2):
        os.remove(MODEL_PATH + ".new")
        os.remove(META_PATH + ".new")
        raise ValueError("新模型特征数与 meta 不一致, 已回滚")
    if os.path.exists(MODEL_PATH):
        shutil.copy2(MODEL_PATH, BAK_PATH)
    os.replace(MODEL_PATH + ".new", MODEL_PATH)
    os.replace(META_PATH + ".new", META_PATH)

    summary["exported"] = True
    print(f"[prod_export] 冠军 {champ.get('label')} 上线: "
          f"特征 {len(features2)}/{len(features)} "
          f"(剔除 {len(pruned)}, 不可用 {len(dropped)}); "
          f"标签口径 {label_mode}", flush=True)
    return summary


def main(argv=None):
    ap = argparse.ArgumentParser(description="冠军 → 生产模型晋升桥")
    ap.add_argument("--champ", default=None, help="冠军 tag (默认读 champion.json)")
    ap.add_argument("--dry", action="store_true", help="只演练不落盘")
    args = ap.parse_args(argv)

    champ = None
    if args.champ:
        champ = {"label": args.champ, "selected_on": "val", "phase": "val",
                 "featset": "v1", "file": f"ml_tb_dataset_{args.champ}.parquet"}
    try:
        s = export(champ=champ, dry=args.dry)
        if not args.dry:
            log_path = os.path.join(OUT_DIR, "prod_export_log.jsonl")
            with open(log_path, "a", encoding="utf-8") as f:
                f.write(json.dumps(s, ensure_ascii=False) + "\n")
        print(json.dumps(s, ensure_ascii=False, indent=1))
        return 0
    except Exception as e:
        print(f"[prod_export] 晋升失败, 生产模型保持不变: {e}", flush=True)
        return 1


if __name__ == "__main__":
    sys.exit(main())
