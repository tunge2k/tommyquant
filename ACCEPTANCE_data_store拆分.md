# ACCEPTANCE · data_store.py 拆分

## 交付物

| 文件 | 行数 | 职责 |
|---|---|---|
| `db.py` | 593 | 连接/建表（SCHEMA_SQL_CORE/ETF/PAPER 外置）/setting/宏观 |
| `etf_store.py` | 763 | ETF 存储全套 + gm_* 域（分红事件/折算告警/复权因子） |
| `downloaders.py` | 640 | 四种下载器（akshare 个股/ETF、TickPlus、通达信包、掘金）+ find_bar_holes + 批量加载 |
| `feat_cache.py` | 186 | 因子缓存：磁盘 + 进程 memo + **flock 单飞（`_rebuild_feat` 整段迁移，逐行一致）** |
| `data_store.py` | 914 | 核心段（日线读写/指纹/回测结果/运行记录/新闻/覆盖索引/财务/实时/任务队列）+ 动态 `__getattr__` 兼容垫片 |

原 3060 行 → 核心 914 行 + 四模块；**125 个函数清点零缺失**（仅新增 `_ds` 辅助）。

## 顺带修复（安全审查低危项，2026-12-11 总管协调）

1. `load_bars` SQL 参数化：`WHERE symbol=?` + params（data_store.py:121-126）
2. `_norm_day` 非法日期抛 ValueError（downloaders.py:38-48，None/空串原样放行）
3. `download_one` 代码格式校验 `^[0-9]{6}$`，非法跳过（downloaders.py:91-98）

## 验证结果

- `py -3.13 -m unittest discover -s tests` → **Ran 478 tests, OK**（基线 476 OK）
- `py -3.13 -m py_compile` 五个模块全部通过
- 垫片surface抽查：150 个公开名全部可解析；`db.DB_PATH` 打补丁后 `data_store.DB_PATH`
  动态可见（测试兼容语义保持）
- `data_store._feat_memo` / `_to_etf_symbol` 等私有名经垫片可达（streamlit_app 注释引用不破）

## 兼容性

- 36 个导入方零改动：`import data_store` / `from data_store import X` 全部继续解析
- 测试补丁目标迁移至 owning module（db/downloaders），11 个测试文件同步更新
- 行为不变红线：SQL/口径/默认值/flock 分支/版本号均未动

## 遗留

- 无。`_orig_ds.py` 临时核对文件已删除。
