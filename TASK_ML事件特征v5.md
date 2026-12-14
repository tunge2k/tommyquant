# TASK · ML事件特征v5（issue #12）

审批记录：用户 2026-12-14 指令「读取 issue #12 并执行」= 审批通过（issue 本身即
分析方交付的规格，硬约束段无「禁止/不要/不得」条目；验收标准 6 条逐条对照）。

| # | 任务 | 输入 | 输出 | 验收 | 依赖 | 状态 |
|---|---|---|---|---|---|---|
| T1 | 前置检查 TUSHARE_TOKEN 四接口权限 | nas_conf + paramiko | forecast_vip/express/suspend_d/top_list 各试调一次 | 全 OK 或明确降级方案 | - | ✅ 四接口 OK（forecast_vip rows=4 等） |
| T2 | zt_backfill.py 权限预检 + DB_PATH 兼容 | zt_backfill.py | check_ann_permissions / backfill_ann 返回行数 / _default_db() | 无权限不写 0 行 | T1 | ✅ |
| T3 | update_worker.py ann 分支 + after_close 步骤 | update_worker.py | run_task ds="ann"；盘后「事件数据」步 | 单测覆盖触发/失败路径 | T2 | ✅ |
| T4 | data_manager.py 策略声明 + ensure_for_strategy | data_manager.py | 「涨停事件研究」依赖 + _ensure_ann_events | 单测 cached/触发 | T2 | ✅ |
| T5 | build.py 事件表合并（PIT） | build.py | _read_event_tables/_ffill_spread/_merge_events_v5 + v5 分支 + 覆盖率打印 | 前视守护单测 | T2 | ✅ |
| T6 | features.py + config.py v5 特征 | features.py, config.py | _add_v5_features；FEATURES_V5/EXTRA | 清单与基线快照单测 | T5 | ✅ |
| T7 | 测试 + py_compile + 全量 | tests/test_event_features.py | 14 项单测 | 全过 + 全量 OK | T3~T6 | ✅ 14 项 OK；全量 551 OK |
| T8 | 文档 + commit/push/deploy + 容器验收 | 三件套 + _commit_msg.txt | 容器 v5 build 冒烟 + issue 回报 | 验收 1/3/4 逐条 | T7 | ✅ 完成（三次排障后干净重补; express yoy 补东财源; v5 冒烟 11 列无全空, parquet 落盘） |

## 数据层实查结论（T4 首次全量的处理）

- zt_day_progress 显示全量补数**已完成**（toplist 5330 天至 2026-12-14、
  forecast/express 67 期至 2026Q3、suspend 17 年），四表行数：
  toplist 490383 / forecast 110467 / express 27318 / suspend 80803。
  推断为分析方此前已触发（本任务不再重复全量，日常增量走盘后步骤）。
- 本任务启动的容器内全量尝试失败：`/app/zt_backfill.py` 不存在 ——
  该文件此前从未在部署清单中，本任务补部署。
- 数据质量修正：trade_date/ann_date 以 `"20261204.0"` 浮点字符串入库，
  `_norm8()` 兼容。
