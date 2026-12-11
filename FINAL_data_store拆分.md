# FINAL · data_store.py 拆分

## 结论

拆分完成并交付：3060 行单文件 → db.py / etf_store.py / downloaders.py / feat_cache.py
四模块 + data_store.py 核心段（914 行）与动态 `__getattr__` 兼容垫片。
478 项测试全绿（基线 476），125 个函数零缺失，行为不变红线守住
（SQL/口径/默认值/flock 单飞/版本号均未动）。

## 关键设计决策

1. **垫片用动态 `__getattr__` 而非静态 re-export**：静态 import 会让
   `mock.patch(submodule.X)` 的补丁对 `data_store.X` 不可见（首轮测试 54 红即此因）。
   动态转发使属性访问始终读到实现模块的真实绑定，测试兼容语义与拆分前一致。
2. **跨模块引用全部 lazy import**（`_ds()` 辅助 / 函数内 import），与项目既有惯例
   一致，依赖图无环：db ← etf_store ← downloaders ← data_store；db ← feat_cache。
3. **建表段外置为 SCHEMA_SQL_CORE/ETF/PAPER**，init_db 幂等与 ALTER 兼容段原样保留。

## 顺带交付（安全审查低危项）

load_bars SQL 参数化、_norm_day 非法日期 ValueError、download_one 代码格式校验。

## 交付同步

- commit（中文 message 走 _commit_msg.txt）→ push origin main
- `py -3.13 -X utf8 deploy_update.py` 全量同步 NAS 容器
- GitHub 与 NAS 双同步完成

## TODO

- 无遗留。后续若新增 data_store 导入方，垫片自动兼容，无需再动。
