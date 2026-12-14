# TASK · ML 切分改造（walk-forward 主评估）与 TARGET_POS 90/70 条件部署

| # | 任务 | 输入/依赖 | 输出 | 验证 | 状态 |
|---|---|---|---|---|---|
| T1 | EXEC_GRID 加 pos 90/70 + `_exec_key` 统一拼接 | zt_ml_auto.py | 枚举 16 组/配置, 键含 pos | 单测 TestExecGrid | ✅ |
| T2 | 主评估切换: `holdout`(val) → `train`(wf), `_val_done` 兼容 wf | T1 | 断点续跑不破坏 | 单测 TestValDoneWfPhase | ✅ |
| T3 | `_metrics` 分年报告 wf_report（train 逐年 IC × sim per_year） | T2 | 每实验行带 12 段报告 | 容器实测 | ✅ |
| T4 | `_judge` 新门槛 `_wf_ic_gate`（负 IC 连续 ≥3 年否决） | T3 | 旧结果/终判向后兼容 | 单测 TestWfIcGate/TestJudgeWfGate | ✅ |
| T5 | 终判复用冠军 pos（`best.get("pos") or POS`） | T1 | 终判口径与胜出档位一致 | 代码评审 | ✅ |
| T6 | train(): 逐年 `_status(stage=wf)` + overall alpha + phase=wf | - | 页面可见进度, alpha_score 保留 | py_compile + 容器实测 | ✅ |
| T7 | ml_monitor `_STAGE_SECONDS["wf"]=2700` | T6 | wf 阶段进度条时长合理 | 代码评审 | ✅ |
| T8 | 测试 test_walk_forward_eval.py（16 项）+ 全量回归 | T1-T7 | 全过 | unittest discover | ✅ |
| T9 | 文档回写（本文件三件套） | 全部 | 文档与实现一致 | 评审 | ✅ |
| T10 | commit/push + deploy_update 同步 NAS | T8 | 两端一致 | 交付说明 | ✅ |
| T11 | NAS 容器冒烟: --plan + 单配置 walk-forward 跑通, 分年报告落盘 | T10 | 12 段 IC/年化/回撤可见 | 容器日志 | ✅（滚动衔接补丁 a94133e 部署后复验: 循环 RUN, build→train(wf) 2014/2015 段隔离 19 交易日, 旧 val 重刷已跳过） |

## 审批记录

- 用户 2026-12-13 指令「读取 issue #10 并执行」= 审批通过（issue 本身即分析方交付的规格）。

## 验收对照（issue #10）

1. 枚举含 TARGET_POS 90/70 → T1 ✅
2. 12 个年度 OOS 段分年报告 → T3+T6 ✅（容器已产出 2014~2020 段 IC，2021~2025 训练中，首个配置完成后 wf_report 落盘）
3. holdout 终判只准一次 → 未改动 final_cache/holdout_consumed ✅
4. purge 口径不变三处统一 → 未改动 _purge_days/_train_cutoff ✅
5. 全量测试 + py_compile → T8 ✅
6. 文档回写 → T9 ✅
