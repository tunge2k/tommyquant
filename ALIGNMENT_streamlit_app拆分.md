# ALIGNMENT_streamlit_app拆分

> 6A 阶段 1（Align）· 生成时间：2026-12-11 · 状态：待阶段 4 审批

## 1. 需求来源

架构师代码考古（任务 #1）结论：`streamlit_app.py` 7111 行 / 365KB 单文件，10 个页面 `if/elif` 平铺（backtest 页 964 行、data 页 433 行超可维护上限）。总管派发任务 #3：拆分为多页应用，纯机械操作，476 项测试兜底。

## 2. 范围边界

**做：**
- CSS / i18n / 涨跌色 / 货币格式化 → `ui/` 包
- 10 个页面块（home/news/backtest/picks/portfolio/ml/lab/settings/data/help）→ `pages/*.py`
- 共享渲染器（`_metric_panel` / `_chart_*` / `_render_top_nav` / `_render_robust_panel` / ETF 校验等）→ `ui/` 包
- `streamlit_app.py` 收敛为「引导 + 侧边栏 + 路由」薄壳

**不做：**
- 不改任何业务逻辑、策略口径、回测结果（不升 `BACKTEST_LOGIC_VERSION`）
- 不改 UI 交互行为（widget key、session_state 键名全部保持不变）
- 不动 `engine/`、`data_store.py`、`backtest_engine.py` 等后端模块
- 不升级为 Streamlit 原生多页（`st.navigation`）——保持现有 `session_state["page"]` 路由机制，避免行为漂移

## 3. 关键约束（影响验收口径）

1. **测试静态断言兼容**：`tests/test_market_cap_rebalance.py` 两处直接读 `streamlit_app.py` 源码——
   - `test_ui_keys_match_smallcap_rotation_signature`：断言 `"require_ma20"` 等键名字面量在 src 中；
   - `test_ui_reason_labels_cover_engine_codes`：断言 `"mc_new_entry":` 等字面量在 src 中。
   → 拆分后这两个断言必须仍全绿：方案为 `streamlit_app.py` 薄壳 re-export 常量，或同步改测试读 `ui/` 文件。二选一，阶段 2 定。
2. **部署链路**：`deploy_update.py` 的 `FILES` 清单与 `Dockerfile` COPY 指令需同步加 `ui/`、`pages/` 文件，否则 NAS 容器跑旧代码。
3. **模块级副作用顺序**：`streamlit_app.py` 顶部有 `doh_patch.install()`、`data_store.init_db()`、`@st.cache_resource` 的 feat watcher 启动、`st.set_page_config`——这些必须留在入口文件且保持顺序（set_page_config 必须首个 st 调用）。
4. **session_state 键名不变**：页面块内所有 `st.session_state` 键是跨页面共享状态，拆分不得改名/改层级。
5. **A股可视化惯例**：涨红跌绿（`market_colors` 随语言切换）、¥ 格式化（`fmt_money`）随 CSS/格式化函数一起进 `ui/`，行为不变。

## 4. 假设

- 拆分后 `streamlit_app.py` 仍作为唯一入口（`streamlit run streamlit_app.py`），`pages/*.py` 为普通模块被 import（非 Streamlit 原生 pages 目录语义）。
- 「Streamlit 多页应用」理解为文件级多页模块化，不引入 `st.navigation`/`st.Page` 路由重构（属行为变更，超出纯机械拆分范围）。

## 5. 验收口径

- `py -3.13 -m unittest discover -s tests` 476 项全绿（基线已确认：Ran 476 tests, OK）。
- `py -3.13 -m py_compile` 全部改动文件通过。
- 拆分前后回测结果逐位一致（抽 1-2 个策略 spot check）。
- GitHub push + `deploy_update.py` 双同步成功，容器内页面可打开、路由正常。
