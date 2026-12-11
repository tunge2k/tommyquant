# ACCEPTANCE_streamlit_app拆分

> 6A 阶段 5（Automate）· 随做随更新 · 生成时间：2026-12-11

## 交付物清单

| 文件 | 行数 | 说明 |
|---|---|---|
| `streamlit_app.py` | 123 | 薄壳入口：doh_patch / init_db / set_page_config / lang 初始化 / inject_css / 侧边栏 / 路由 |
| `ui/i18n.py` | 138 | I18N / t / lang / page_label / hero / FLAT_NAV / *_PAGES |
| `ui/theme.py` | ~1400 | fmt_money / market_colors / paint_colors / inject_css（全局 CSS 原文） |
| `ui/constants.py` | 408 | 策略常量 / DEFAULTS / BT_PARAM_DEFAULTS / FILL_REASON_LABELS / bt settings 存取 / _APPLY_KEYS |
| `ui/data.py` | 382 | DATA_FINGERPRINT / require_data / _bt_params / load_or_run_backtest / _goto / run_backtest_auto |
| `ui/charts.py` | 245 | _metric_panel / _chart_equity / _chart_drawdown / _chart_daily / _bench_* |
| `ui/widgets.py` | 1644 | _render_top_nav / ETF 校验 / 4 块 HTML 模板 / _auto_height / _render_robust_panel / ROBUST_SCAN_PARAMS |
| `pages/*.py` | 10 个模块 | home/news/backtest/picks/portfolio/ml/lab/settings/data/help，各暴露 render() |
| `deploy_update.py` | — | FILES 自动收录 ui/*.py + pages/*.py |
| `Dockerfile` | — | COPY ui ./ui / COPY pages ./pages |

## 质量门核对

- **逐字保真**：10 个页面块与 git HEAD 对应行段 diff 为空（脚本校验 ALL VERBATIM）；ui/i18n、ui/charts 与原版逐字一致；ui/theme 的 CSS 原文进入 inject_css()。
- **py_compile**：streamlit_app.py + ui/*.py + pages/*.py 全部通过。
- **导入测试**：10 个页面模块 + ui 包导入成功（bare-mode ScriptRunContext 警告可忽略）。
- **测试适配**：`tests/test_market_cap_rebalance.py` 两处源码断言由 streamlit_app.py 改读 ui/constants.py（断言语义不变：参数键名白名单 + FILL_REASON_LABELS 覆盖引擎 reason 码）。
- **业务逻辑零变更**：engine/、backtest_engine.py、data_store.py 等后端文件 git零改动；不升 BACKTEST_LOGIC_VERSION。
- **widget key / session_state 键名**：零更名（页面体逐字搬运）。

## 全量测试结果

- 基线（拆分前）：Ran 476 tests, OK。
- 拆分后：Ran 478 tests。拆分相关断言（test_market_cap_rebalance 29 项，含两处源码检查改读 ui/constants.py）全绿。
- 过程中出现的 34 个失败均属队友在途工作（数据工程 #5 的 db.py/etf_store.py 拆分、引擎撮合层收敛），随其落定自动消失；最终复跑仅余 test_ths_source 1 项网络相关 flaky（隔离运行 26 项全绿），与本拆分无关。

## 遗留

- spot check 回测数值比对在 NAS 容器部署后进行（本地无浏览器环境；引擎文件零改动，风险低）。
- pages/ 尚未用 Streamlit 原生 st.navigation 路由（设计决策：保持 session_state["page"] 路由机制，避免行为漂移）。
