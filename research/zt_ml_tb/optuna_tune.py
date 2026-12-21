# -*- coding: utf-8 -*-
"""issue #37 P1: val 段模型超参搜索（Optuna, 独立实验臂, 默认关闭）。

定位纠偏（issue #37 原文）: 不在「终判未达标 → 返回特征与标签」环节选超参,
而是在固定标签配置下的 val / walk-forward 段搜模型超参; 选出的最优配置再由
调用方决定是否单独进终判。用留出段收益反复挑超参等于拿测试集调参。

只动 ``train._lgb_params()`` 的 6 个键; objective/metric/max_bin/seed/
force_row_wise/deterministic 与末 8% 早停一律钉死。目标函数由调用方注入
（zt_ml_auto 用 alpha_score 并记录 max_drawdown）, 禁止 AUC / 最高年化 / holdout。

依赖: optuna 为纯 Python 包; 未安装时 ``available()`` 返回 False, 调用方打印
提示后跳过, 不报错、不阻塞训练。安装须在训练窗口之外 ``pip install optuna``,
不改 Dockerfile、不重建镜像（issue #37 硬约束）。
"""
from __future__ import annotations

from .config import OPTUNA_MAX_TRIALS, OPTUNA_SEED

# 搜索空间（对齐 issue #37 表格与 train._lgb_params 的现有键名/现值）
SPACE = {
    "num_leaves": ("int", 15, 63),            # 现值 63
    "min_data_in_leaf": ("int", 400, 1600),   # 现值 800
    "feature_fraction": ("float", 0.5, 0.9),  # 现值 0.8
    "bagging_fraction": ("float", 0.5, 0.9),  # 现值 0.8
    "lambda_l2": ("float", 1.0, 30.0),        # 现值 10.0
    "learning_rate": ("float", 0.01, 0.05),   # 现值 0.03
}

INVALID_SCORE = -9e9        # trial 失败/无分数时的占位分（与排序哨兵值一致）


def available() -> bool:
    """optuna 是否可导入（未安装 → 调用方优雅跳过）"""
    import importlib.util
    return importlib.util.find_spec("optuna") is not None


def clip_trials(n) -> int:
    """预算上限: n_trials ≤ OPTUNA_MAX_TRIALS(50); 非正数/非法视为关闭"""
    try:
        v = int(n)
    except (TypeError, ValueError):
        return 0
    return max(0, min(v, int(OPTUNA_MAX_TRIALS)))


def suggest(trial) -> dict:
    """按 SPACE 采样一组模型超参（int/float 由声明决定）"""
    out = {}
    for key, (kind, lo, hi) in SPACE.items():
        out[key] = (trial.suggest_int(key, lo, hi) if kind == "int"
                    else trial.suggest_float(key, lo, hi))
    return out


def search(n_trials, score_fn, logger=print) -> dict:
    """TPE(seed=42) 搜索 n_trials 次, 返回汇总（不在此落盘, 由调用方负责）。

    score_fn(params) 返回标量分数; 返回 None 或抛异常 → 该 trial 记 INVALID_SCORE,
    不中断搜索。返回 dict(trials / best_params / best_score / skipped)。
    """
    n = clip_trials(n_trials)
    out = dict(trials=[], best_params=None, best_score=None, skipped=None)
    if n <= 0:
        return out
    if not available():
        out["skipped"] = "optuna 未安装"
        logger("[optuna] 未安装 optuna, 跳过超参搜索（主循环不受影响）")
        return out
    import optuna
    optuna.logging.set_verbosity(optuna.logging.WARNING)

    def _objective(trial):
        params = suggest(trial)
        try:
            score = score_fn(params)
        except Exception as e:            # 单 trial 失败不拖垮整个搜索
            logger(f"[optuna] trial {trial.number + 1} 失败: {e}")
            score = None
        s = float(score) if score is not None else INVALID_SCORE
        out["trials"].append(dict(number=trial.number + 1, params=params,
                                  score=(None if score is None else s)))
        return s

    study = optuna.create_study(
        direction="maximize",
        sampler=optuna.samplers.TPESampler(seed=OPTUNA_SEED))
    study.optimize(_objective, n_trials=n)
    scored = [t for t in out["trials"] if t["score"] is not None]
    if scored:
        best = max(scored, key=lambda t: t["score"])
        out["best_params"] = best["params"]
        out["best_score"] = best["score"]
    return out
