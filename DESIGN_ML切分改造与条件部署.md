# DESIGN · ML 切分改造（walk-forward 主评估）与 TARGET_POS 90/70 条件部署

## 架构（改动前 → 改动后）

```
改动前（主评估 = 75/25 单一切分）:
  build → holdout(PHASE=val)  [训练 0~65% → 打分 65%~75%]
        → sim×8（EXEC_GRID: gate×topn×minhold×tp, POS 固定 0.75）
        → _judge（超额≥3% · IC>0 · 回撤≥−28% · [CV 折 IC 一致, 弱口径]）

改动后（主评估 = walk-forward 12 个年度 OOS 段）:
  build → train()             [扩展窗口: 训练 [2005,T] → 测试 [T 年], T=2014..2025]
        → sim×16（EXEC_GRID: gate×topn×minhold×tp×pos(90/70)）
        → _judge（超额≥3% · IC>0 · 回撤≥−28% · 12 段 IC 方向一致 [不得连续两年以上为负]）
终判不变: _final_judge → holdout(PHASE=holdout, 后 25%) 只准一次 → holdout_consumed
```

## 关键设计

| 点 | 设计 | 位置 |
|---|---|---|
| walk-forward 主评估 | 复用现有 `train()`（FIRST_TEST_YEAR=2014 逐年扩展, `_train_cutoff` 保 WINDOW 隔离），从辅助评估升级为主评估；命令由 `holdout`(val) 换成 `train` | zt_ml_auto.py 主循环 |
| 分年报告 | `_metrics.wf_report = train() 逐年 IC × sim per_year 分年收益/回撤`（sim 的 per_year 按权益曲线自然年切分，已有实现） | zt_ml_auto.py |
| IC 一致性门槛 | `_wf_ic_gate`: 允许个别年份为负，负 IC 连续 ≥3 年则否决；只对带 wf_report 的主评估生效，旧结果/终判不受影响 | zt_ml_auto.py |
| TARGET_POS 两档 | EXEC_GRID 增加 pos∈(0.90, 0.70)；sim_env `ZT_ML_POS=cfg["pos"]`；执行参数键 `_exec_key` 统一拼接（含 pos），tried 去重两处共用 | zt_ml_auto.py |
| 终判 pos 复用 | `ZT_ML_POS = best.get("pos") or POS`——冠军在哪个档位胜出，终判就按哪个档位验证 | zt_ml_auto.py `_final_judge` |
| 断点续跑 | `train()` 结果写 `phase="wf"`；`_val_done` 接受 wf（mtime 晚于数据集）与旧 val，holdout 结果不算主评估完成 | zt_ml_auto.py |
| 滚动衔接 | 旧 val 配置直接跳过（`res0.phase not in ("wf",)` → skip）：避免 180 配置 × 16 键的过时 val 重刷淹没 wf 评估；历史行保留，新评估只在 wf 口径上进行 | zt_ml_auto.py 主循环 |
| 状态回写 | `train()` 逐年 `_status(stage="wf")`，进度条可见；`ml_monitor._STAGE_SECONDS["wf"]=2700` | train.py / ml_monitor.py |
| overall alpha 指标 | `train()` 补 overall=`_alpha_metrics`(全跨度 OOS ∷ ret_tb 轻量 merge)，保住 alpha_score 冠军排序键 | train.py |

## 数据流与不变量

- OOS 打分 parquet 由 `train()` 写出（2014~2025 全跨度）→ `sim` 按打分日期自动跑全跨度组合回测。
- purge 三处统一：`holdout()` 与 `roll()` 经 `_purge_days()=max(CV_PURGE, WINDOW)`；`train()` 走 `_train_cutoff`（隔离 ≥ WINDOW−1 交易日），口径不变。
- holdout 消耗机制：`final_cache` / `holdout_consumed` / `selected_on` 校验全部未动。
- EXEC_GRID 从 8 组/配置 → 16 组/配置（tp 默认 0 即 1 档），模型每配置训练一次、sim 复用。

## 异常策略

- walk-forward 单年样本不足（<200k 训练或 <5k 测试行）：沿用 train() 跳过逻辑，年报缺口如实呈现。
- 新代码失败不影响已跑完实验：旧结果 JSON（无 wf_report/phase=wf）兼容读取。
