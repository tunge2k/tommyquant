# TASK · ML 链路瘦身与自动晋升

依赖顺序执行；每项完成即跑测试回写。

| # | 任务 | 输入 | 输出 | 约束 | 验证 |
|---|---|---|---|---|---|
| T1 | `ml_limit_up.py` 批量特征 | 现有 `prepare` + V1~V4 特征定义 | `prepare_batch(feat, codes)`：单只时间序列 + 截面 rank/z-score + 市场情绪 | 无前视（全部后向窗口）；截面按 date 分组；feat 缺列剔除该组 | 单测：mock feat，截面 rank 与手算一致 |
| T2 | `prod_export.py` 晋升桥 | 冠军 tag + 数据集 + 冠军配置 | `models/ml_first_board.txt` + meta（features/params/best_iter/circ_offset） | 按契约全特征重训 → gain<0.5% 剔除 → tmp+rename 原子替换；失败保留旧模型 | 单测：产物可 `Scorer` 加载；num_feature 一致 |
| T3 | `zt_ml_auto.py` 自动晋升 | `_judge` PASS 钩子 | 终判 PASS → 调 `prod_export` + 日志「冠军 X 上线」 | 无人工步骤；数据集缺失则跳过告警 | 单测：mock judge PASS 触发导出 |
| T4 | 删 `zt_ml.py train()` | — | `build/env/fit` 保留可用 | 最小删除，不动其他函数 | `py -3.13 zt_ml.py --help` 等价冒烟 + 全量测试 |
| T5 | cron 滚动重训（NAS） | 容器 entrypoint 守护 | 每月 1 号 `prod_export --champ <当前冠军>` | 容器侧手动触发一次验证；日志落 `data/zt_research/` | ✅ 容器 --dry 跑通: 63→22 特征, triple 回归口径 |
| T6 | 文档与交付 | — | ALIGNMENT/DESIGN/TASK 回写；commit/push/deploy_update | 全量测试 + py_compile | ✅ 519 测试通过; GitHub + NAS 已同步 |

## 风险

- T1 截面特征首次引入 Scorer，`score()` 签名不变（feat, date, codes），缓存键改为按 (feat, date) 批量失效。
- V4 依赖 amount 列：容器 feat 实际列待 T1 核实，缺则剔除并记录。
- 冠军为回归口径 → 生产模型回归口径（页面只排序，无冲突）。
