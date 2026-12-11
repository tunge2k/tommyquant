# ALIGNMENT · data_store.py 拆分

## 需求澄清

现状：`data_store.py` 3060 行 / 121KB，单文件混杂五类职责：
1. DB 基础（连接/建表/setting/宏观）
2. 日线读写与统计（bars/指纹/回测结果/运行记录/新闻/覆盖索引/财务/实时/任务队列）
3. ETF 存储（etf_* 全套：名称/指数估值/分红/份额/两融/资金流/增强因子）
4. 四种下载器（akshare 个股、akshare ETF、TickPlus、通达信盘后包、掘金 gRPC）
5. 因子缓存（feat_cache.pkl：进程 memo + 磁盘缓存 + flock 单飞）

问题定位（报告 §2/§7-#4）：职责混杂导致改动风险扩散——例如改 ETF 存储要通读 3000 行；feat 缓存的 flock 单飞机制（data_store.py:2454 `_rebuild_feat`）与下载器、ETF 存取混在一起，审查困难。

## 目标拆分（四个新模块）

| 模块 | 职责 | 迁出内容（行段） |
|---|---|---|
| `db.py` | 连接/建表/setting/宏观 | get_conn/init_db/get_setting/set_setting/get_all_settings/macro_* + init_db 建表段外置为 `SCHEMA_SQL` |
| `etf_store.py` | ETF 存储 | get_etf_codes/etf_stats/sync_etf_names/etf_name_map/etf_index_*/sync_etf_dividends/etf_dividend_map/upsert_etf_*/etf_share_*/etf_ext_stats/_has_year/has_etf_*/load_etf_factor_maps/_apply_official_* |
| `downloaders.py` | 四种下载器 | download_one/download_etf_one/_ak_stock_daily/_note_dl_error/_tickplus_token/tickplus_update_daily/_gm_source/gm_update_bars/_filter_missing_bars/gm_update_daily/_gm_target_symbols/_tdx_*/tdx_update_daily/download_batch/_norm_day/get_main_board_codes |
| `feat_cache.py` | 因子缓存 | FEAT_CACHE_* / _feat_memo / feat_cache_matches/_load_feat_disk/_write_feat_meta/_rebuild_feat/memo_fingerprint/load_feat_cached |

## 留在 data_store.py 的部分

日线读写（upsert_bars/upsert_bars_batch/load_bars/list_symbols/last_coverage_date/db_stats/log_download）、
指纹（data_fingerprint/fingerprint_age/invalidate_stats）、回测结果缓存（backtest_cache/backtest_result/best_backtest/param_restore_log）、
运行记录（save_run/save_picks/get_recent_picks/save_news/get_news_detail）、
覆盖索引（coverage_*）、区间查询（get_bar_range/get_latest_closes/get_all_bar_ranges/get_all_coverage/latest_bar_map）、
财务（upsert_fundamentals/load_fundamentals/fundamental_stats/cleanup_fundamentals/update_valuation/upsert_dividends/load_dividend_years）、
实时（save_realtime/cleanup_realtime/load_realtime_latest）、任务队列（task_*）。

## 兼容性约束（硬门控）

- **36 个导入方零改动**：全部现有 `import data_store` / `from data_store import X` 必须继续可用。
  方案：`data_store.py` 保留为**兼容垫片（shim）**——从新模块 re-export 全部公开名，
  垫片内不再有业务逻辑，仅 import + re-export。旧代码与新代码都走同一入口。
- `data_store._feat_memo` 被 streamlit_app.py:60/2105 注释引用、tests 引用 `_to_etf_symbol`：
  垫片必须 re-export 下划线私有名（`_feat_memo`、`_to_etf_symbol` 等），保证属性访问不破。
- **行为不变红线**：feat 缓存 flock 单飞（`_rebuild_feat` 的 flock 锁/等锁期间读盘命中/
  失败降级）逐行迁移，不改任何分支；`_STATS_CACHE`/`_FP_CACHE`/`_ETF_CACHE` 等进程级缓存对象一并迁移。
- 拆分是纯结构重构：**不改任何 SQL、不改任何口径、不改任何默认值**，
  `BACKTEST_LOGIC_VERSION` / `_BT_MIG_VER` 不动。

## 边界

- 不动 `data_manager.py` 的接入逻辑（那是任务 #4/#6 的范围）。
- 不动 `gm_source.py`/`htbr_source.py` 等数据源文件本身。
- 不合并、不删减功能；不趁机修 bug（发现的问题记 TODO）。

## 验收口径

1. `py -3.13 -m unittest discover -s tests` 全绿（基线先记录）。
2. `py -3.13 -m py_compile` 全部新模块 + 垫片。
3. 抽查 36 个导入方中的代表（data_manager/update_worker/streamlit_app/paper_trading/engine/*）import 成功且属性可用。
4. `git grep "from data_store import\|import data_store"` 数量不减少（垫片保兼容）。
5. 双同步 GitHub + NAS。
