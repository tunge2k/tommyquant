# ALIGNMENT · ML 切分改造（walk-forward 主评估）与 TARGET_POS 90/70 条件部署

来源: GitHub issue #10（2026-12-13）。用户指令「读取 issue #10 并执行」即审批通过。
说明: issue 标题无 `[执行]` 前缀，但正文含完整验收标准且用户点名执行，按执行单处理。

## 需求复述

1. **改动一**：主评估从 `TRAIN_RATIO=0.75` 单一切分改为扩展窗口 walk-forward——
   训练 [2005-01, T] → 测试年度窗口，T 从 2014 逐年滚到 2025，共 12 个年度 OOS 段；
   产出分年报告（IC/年化/回撤）。
2. **改动二**：`TARGET_POS` 从固定 75% 改为 90/70 两档条件部署，进枚举维度让数据说话。
3. 不变量：holdout 终判「只准用一次」（`holdout_consumed` 机制不变）；
   purge 口径不变（`_purge_days() = max(CV_PURGE, WINDOW)`）。

## 边界与假设

- 标签方案研究、降换手、移动止损、数据前推到 1990s：不在本次范围（issue「不在本次范围」段）。
- 早停保持 `_lgb_train_valid`（训练段尾部 8% 只选 best_iteration），不动。
- `TRAIN_RATIO` 保留：仍作为 holdout 终判（75/25）的划分参数；`roll`/`cv` 命令沿用。
- walk-forward 单配置成本上升（12 次训练 vs 1 次），接受——长任务在 NAS 容器跑。
- 新门槛只作用于 walk-forward 主评估（wf_report 存在时）；终判与旧结果向后兼容。

## 验收标准（照抄 issue #10）

1. `zt_ml_auto.py` 枚举维度包含 TARGET_POS 90/70
2. walk-forward 主评估产出 12 个年度 OOS 段的 IC/年化/回撤，分年报告
3. holdout 终判逻辑保持「只准用一次」（`holdout_consumed` 清单机制不变）
4. purge 口径不变：`_purge_days() = max(CV_PURGE, WINDOW)`，三处统一
5. 全量测试通过 + py_compile
6. ALIGNMENT/DESIGN/TASK 文档回写
