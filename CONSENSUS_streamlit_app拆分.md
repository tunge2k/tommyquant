# CONSENSUS_streamlit_app拆分

> 6A 阶段 1 产物 · 生成时间：2026-12-11

## 共识要点

1. **目标**：`streamlit_app.py` 7111 行 → 薄壳入口（~200 行）+ `ui/` 包 + `pages/` 包，机械搬运，零逻辑变更。
2. **ui/ 包**：
   - `ui/i18n.py`：I18N 字典、`t()`、`lang()`、`page_label()`、`hero()`、页面常量表（FLAT_NAV/MAIN_PAGES/…）
   - `ui/theme.py`：主 CSS、涨跌色覆盖（`market_colors`/`paint_colors`/`fmt_money`/`_hex_rgb`）
   - `ui/charts.py`：`_metric_panel`、`_chart_equity`、`_chart_drawdown`、`_chart_daily`、`_benchmark_align`、`_bench_extra`、`_em_secid`、`_fmt_px`、`_pc`
   - `ui/widgets.py`：`_render_top_nav`、`_render_etf_rebalance_validation`、`_render_etf_grid_validation`、`_auto_height`、`_render_robust_panel`、`_class_strategy_from_state`、`_make_segment_runner`、`_scan_values`、HTML 模板常量（`_MARKET_CARDS_HTML` 等 4 块）
   - `ui/constants.py`：STRATEGY_NAMES/VISIBLE_STRATEGIES/CLASS_STRATEGIES/DASH_STRATEGIES/SWEEP_TUNABLES/CLOSE_TIME_DISPLAY/FILL_REASON_LABELS/ROBUST_SCAN_PARAMS/DEFAULTS/_APPLY_KEYS/DEFAULT_START_*
3. **pages/ 包**：10 个模块（home/news/backtest/picks/portfolio/ml/lab/settings/data/help），每个暴露 `render(ctx)`；ctx 为轻量命名空间（st、t、lang、数据加载函数、策略常量），避免循环导入。
4. **入口收敛**：`streamlit_app.py` 保留 doh_patch、init_db、feat watcher、set_page_config、侧边栏、路由 `if/elif page == ...: pages.xxx.render(ctx)`。
5. **测试兼容**：两处源码字面量断言——`FILL_REASON_LABELS` 与参数键字面量随 `ui/constants.py` 迁移；测试改为读 `ui/constants.py`（最小改动，语义不变）。
6. **部署同步**：`deploy_update.py FILES` 与 `Dockerfile` COPY 增加 `ui/`、`pages/` 全部文件。
7. **风控**：不升 BACKTEST_LOGIC_VERSION；拆分前后各跑一次全量测试 + 抽 1 策略 spot check 回测逐位一致。
