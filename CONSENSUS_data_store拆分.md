# CONSENSUS · data_store.py 拆分

## 共识方案

1. **四模块 + 垫片**：db.py / etf_store.py / downloaders.py / feat_cache.py；
   `data_store.py` 降级为兼容垫片（re-export），36 个导入方零改动。
2. **依赖方向（无环）**：
   - db.py：无项目依赖
   - etf_store.py → db（invalidate_stats 等少量函数内 lazy import data_store）
   - downloaders.py → db（upsert_bars 等函数内 lazy import data_store）
   - feat_cache.py → db/etf_store（data_store 相关函数内 lazy import）
   - data_store（垫片+核心）→ 顶层 import 四个新模块
3. **建表段外置**：init_db 内 450 行建表 SQL 提取为模块级 `SCHEMA_SQL` 常量，init_db 保持幂等（CREATE IF NOT EXISTS + ALTER 兼容段原样）。
4. **行为不变**：flock 单飞、TTL 缓存、容错分支逐行迁移；不动 SQL/口径/默认值；
   `BACKTEST_LOGIC_VERSION`/`_BT_MIG_VER` 不升。
5. **进程级缓存对象随迁**：`_STATS_CACHE`/`_FP_CACHE`/`_FP_CHANGE` 留 data_store；
   `_ETF_CACHE` 迁 etf_store；`_feat_memo` 迁 feat_cache；`_DL_ERR` 迁 downloaders。
6. **私有名 re-export**：`_feat_memo`、`_to_etf_symbol` 等垫片显式 re-export，
   streamlit_app.py:60/2105 注释引用与 tests 断言不破。

## 风险与对策

| 风险 | 对策 |
|---|---|
| 循环导入 | 新模块对 data_store 只用函数内 lazy import（项目既有惯例） |
| 垫片漏 re-export 导致 AttributeError | 迁移后跑全量测试 + `git grep` 核对公开名清单 |
| 建表段外置后老库兼容丢失 | SCHEMA_SQL 逐字保留 + ALTER 兼容段原样迁移 |
| flock 行为漂移 | `_rebuild_feat` 整段搬运，diff 逐行核对 |

## 不做的事

- 不改 data_manager 接入逻辑、不改数据源文件、不修顺手发现的 bug（记 TODO）。
