# TASK · data_store.py 拆分

## 输入/输出契约

输入：`data_store.py`（3060 行，git HEAD 版本 `_orig_ds.py` 留档核对）。
输出：`db.py` / `etf_store.py` / `downloaders.py` / `feat_cache.py` + 重写后的
`data_store.py`（核心段 + 动态 `__getattr__` 兼容垫片）。

## 任务清单（按序）

| # | 任务 | 验证 |
|---|---|---|
| 1 | db.py：连接/建表（SCHEMA_SQL_* 外置）/setting/宏观 | py_compile + 函数清点 |
| 2 | etf_store.py：ETF 存储 + gm_* 域 | 同上 |
| 3 | downloaders.py：四种下载器 + find_bar_holes + 批量加载 | 同上 |
| 4 | feat_cache.py：flock 单飞整段迁移 | 逐行 diff 核对 |
| 5 | data_store.py 重写：核心段 + 垫片 | 125 函数清点零缺失 |
| 6 | 跨模块引用改 lazy import（_gm_source/_ds/invalidate_stats） | py_compile |
| 7 | 测试补丁目标改 owning module（db/downloaders） | 全量测试 |
| 8 | 全量 unittest + py_compile + 抽查导入方 | 476 测试全绿 |
| 9 | 6A 文档 + commit + push + deploy_update.py | 双同步 |

## 依赖图

db ← etf_store ← downloaders ← data_store；db ← feat_cache ← data_store。
新模块对 data_store 仅函数内 lazy import。

## 约束

- 行为不变红线：SQL/口径/默认值/flock 分支不动；版本号不升。
- 36 个导入方零改动（垫片保证）。
- 临时核对文件 `_orig_ds.py` 交付前删除。
