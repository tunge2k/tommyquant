# DESIGN · data_store.py 拆分

## 模块边界与接口契约

```
db.py            get_conn() init_db() get_setting() set_setting() get_all_settings()
                 macro_upsert() macro_history() macro_latest()
                 常量: BASE_DIR DATA_DIR DB_PATH CSV_DIR SCHEMA_SQL
etf_store.py     get_etf_codes() etf_stats() sync_etf_names() etf_name_map()
                 upsert_etf_index_map() etf_index_map_all() upsert_etf_index_val()
                 etf_index_val_maps() etf_index_val_stats() sync_etf_dividends()
                 etf_dividend_map() upsert_etf_meta() etf_meta_map()
                 upsert_etf_quote_ext/capital/margin/share_daily/market_flow/valuation()
                 etf_share_max_date/dates/symbols() etf_ext_stats()
                 has_etf_quote_year/capital_year() load_etf_factor_maps()
                 _to_etf_symbol() _ETF_CACHE
downloaders.py   download_one() download_etf_one() download_batch()
                 tickplus_update_daily() tdx_update_daily() gm_update_bars()
                 gm_update_daily() gm_update_dividends() gm_update_adj_factors()
                 gm_split_check() gm_split_alert_list() find_bar_holes()
                 _norm_day() _ak_stock_daily() _note_dl_error() _DL_ERR
feat_cache.py    load_feat_cached() memo_fingerprint() feat_cache_matches()
                 _rebuild_feat()（flock 单飞原样）_feat_memo _feat_memo_lock _feat_memo_event
data_store.py    垫片: from db/etf_store/downloaders/feat_cache import * + 核心段
                 （bars 读写/指纹/回测结果/运行记录/新闻/覆盖索引/财务/实时/任务队列）
```

## 依赖图（无环）

db ← etf_store ← downloaders ← data_store(垫片+核心)
db ← feat_cache ← data_store

新模块对 data_store 的反向依赖仅在函数体内 `import data_store`（lazy），与项目既有惯例一致。

## 数据流

不变。拆分只改变「函数住哪个文件」，不改变调用关系；垫片保证 `data_store.X` 与
`from data_store import X` 两类导入全部继续解析。

## 异常策略

不变。各函数的 try/except、sqlite3.OperationalError 容错、降级分支逐字迁移。

## 迁移顺序

1. db.py（建表段外置 SCHEMA_SQL）
2. etf_store.py（依赖 db）
3. downloaders.py（依赖 db + lazy data_store）
4. feat_cache.py（依赖 db + lazy data_store/etf_store/backtest_engine）
5. data_store.py 重写为垫片 + 核心段
6. 全量测试 + py_compile + 抽查导入方
