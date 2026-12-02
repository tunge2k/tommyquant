# ACCEPTANCE · 策略编辑器

> 6A 阶段 6 评估。任务：恢复并升级策略编辑功能（策略实验室），支持类式策略 + 盘中 on_tick + 接入模拟交易 + 按需补数 + 帮助文档。
> 日期：2026-12-02 ｜ 结论：**全部验收项通过，已双端交付**

## 验收对照（CONSENSUS 第 4 节 / ALIGNMENT 第 4 节）

| # | 验收标准 | 结果 | 证据 |
|---|---|---|---|
| 1 | 类式策略可编辑保存，重启不丢 | ✅ | `custom_strategy` 表 + CRUD；test_save_list_get_delete |
| 2 | 验证回测对语法/运行/超时给可读报错，平台不崩 | ✅ | validate 报行号；exec/回调线程超时；test_validate |
| 3 | 新建账户可选自定义策略，worker 日线推进成交 | ✅ | create_account 放行 custom:；_tick_custom + _apply_signal |
| 4 | 改代码下次推进用新代码 + 版本；删除在用拦截 | ✅ | version+1、_load_cache 按 (name,version)；test_delete_blocked_by_account |
| 5 | 回测缓存改代码必重算 | ✅ | 入口用编辑器当前代码，code_sha1 提供指纹 |
| 6 | 帮助文档覆盖契约+因子+DATA_NEEDS+示例 | ✅ | docs/05-strategy-api.md + 页面八节速查 |
| 7 | R5 按需补数：声明→报缺口→排队→无源报错 | ✅ | check_data_needs/report_to_tasks/_normalize_needs 白名单；test_needs_and_tasks |
| 8 | 全量测试 + 新增单测；GitHub+NAS 双同步 | ✅ | 315 通过；commit b4530a2/9dd2977 push；NAS healthy |

## 追加优化（用户 2026-12-02 反馈）

- 编辑器 `theme` 由浅色 `tomorrow`（白底、与深色页突兀）改深色 `tomorrow_night`，加字号/软换行；
- 页面「策略编写指南」扩为八节速查（契约/因子全表/SignalEvent/持仓历史/DATA_NEEDS/回测边界/禁止事项/报错速查）；
- 引用文档改为 GitHub 可点击链接。

## 质量门

- 需求全实现：✅ ｜ 测试全通过：✅（315）｜ 文档与实现一致：✅ ｜ 无带错推进：✅
- 技术债：子进程级隔离、tick 级回测、参数寻优支持自定义策略 —— 见 TODO。
