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
| T9 | issue #13 收尾（改动一：判断调用接入） | zt_ml_auto.py, tests/test_event_features.py | main() 启动前 `_ensure_data()` → `ensure_for_strategy("涨停事件研究", [], start, end)` | 调用点存在 + 接线测试 + 判断先于循环 | T8 | ✅ 23 项事件测试全过 |

## issue #13 收尾记录（T9, 2026-12-14）

- 改动二（dtype 修复）、改动三（v5 冒烟 + 临时脚本清理）已随 issue #12 完成
  （commit 6f90370 等），本任务只做改动一。
- 改动一接线方案：`zt_ml_auto.main()` 拿锁并通过 early-return 检查后、
  配置循环（特征构建）之前调用 `_ensure_data()`：
  - `ensure_for_strategy("涨停事件研究", symbols=[], start, end)` —— ann 分支
    按 zt_backfill.DB_PATH（随 ZT_DB_PATH 落研究库）四表空判补数；
  - symbols 传 `[]`：研究行情由 zt_backfill 在研究库自建自维护（zt_daily_bar），
    data_store 的 daily_bar 检查固定指向生产 stock.db（db.py 路径不受
    ZT_DB_PATH 影响），传全量研究符号会误触生产库全市场下载；
  - 容错：失败只 log warning（`log["ensure"]` 界面可见），不阻塞研究循环；
  - 与 update_worker 盘后增量为并列路径，不互替。
- 新增测试 3 项（TestAutoEnsureWiring）：调用参数/失败不阻塞/判断先于 while 循环。

## 数据层实查结论（T4 首次全量的处理）

- zt_day_progress 显示全量补数**已完成**（toplist 5330 天至 2026-12-14、
  forecast/express 67 期至 2026Q3、suspend 17 年），四表行数：
  toplist 490383 / forecast 110467 / express 27318 / suspend 80803。
  推断为分析方此前已触发（本任务不再重复全量，日常增量走盘后步骤）。
- 本任务启动的容器内全量尝试失败：`/app/zt_backfill.py` 不存在 ——
  该文件此前从未在部署清单中，本任务补部署。
- 数据质量修正：trade_date/ann_date 以 `"20261204.0"` 浮点字符串入库，
  `_norm8()` 兼容。
