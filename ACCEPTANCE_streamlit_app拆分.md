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

> 2026-12-11 更新：页面目录 `pages/` 已改名为 `views/`（见下方「拆分后回归修复」）。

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

## 拆分后回归修复（2026-12-11）

拆分把单文件切成 20+ 模块，暴露出 7 类只在运行期才炸的回归。修复分两批：

### 第一批（commit b27b131 / f310462）

| 现象 | 根因 | 修复 |
|---|---|---|
| `ModuleNotFoundError: No module named 'db'` | Dockerfile 逐文件 COPY 漏了 `db.py`/`etf_store.py`/`downloaders.py`/`feat_cache.py`/`etf_adjust.py` | 补 COPY 行 + deploy_update.py FILES 白名单 |
| `/data` 等五页白屏 | `pages/` 被 Streamlit 当原生 multipage 目录自动发现，页面模块只定义 `render()` 未调用 | 目录改名 `views/`，同步 Dockerfile / deploy / streamlit_app |
| `NameError: name 'lang' is not defined` | ui/theme.py 拆分后漏 import | 补 `from ui.i18n import lang` |
| `NameError: name 'json' is not defined` | ui/constants.py、ui/data.py 漏 import | 补 `import json` |
| 全部 7 页 `KeyError: initial_capital` | 模块级 `st.session_state` 初始化只跑首跑（Streamlit 每进程只 import 一次），新会话 session_state 为空 | 改 `_init_session_defaults()` / `_load_bt_settings_once()`，由主脚本每次运行调用 |

### 第二批（commit 4c3fe5f）

| 现象 | 根因 | 修复 |
|---|---|---|
| 首页 `KeyError: 'cagr'`（整页崩） | `calc_performance()` 在曲线点数 < 2 时返回 `{}`，首页用 `p['cagr']` 直接下标 | 全部改 `p.get(key, 0)` 兜底 |
| 数据页 `UnboundLocalError: t` | `for t in active_tasks` 让 `t` 成为 `render()` 局部变量，遮蔽 i18n 的 `t()` | 循环变量改名 `_task` |
| 回测页 `NameError: name 'np' is not defined` | ui/widgets.py 拆分后漏 `import numpy as np` | 补 import |
| 首页 `NameError: deserialize_result` | ui/data.py 拆分后漏 backtest_engine 导入 | 补 `STRATEGIES/serialize_result/deserialize_result/MarketCapStrategy` |
| 数据页 `NameError: MAIN_PAGES` | ui/data.py、ui/widgets.py 漏 ui.i18n 导入 | 补 `MAIN_PAGES/STRATEGY_SUBPAGES/MORE_SUBPAGES` |
| 数据页 `UnboundLocalError: t`（拆分残留） | data_store.py `__dir__` 函数内残留一段无主死代码 | 删除死代码 |
| charts / train / downloaders / etf_store 导入缺失 | 各模块拆分时漏 import | 逐个补齐（`price_limits` / `MIN_HOLD` / `CSV_DIR` / `time`） |

### 验证

| 验证项 | 方式 | 结果 |
|---|---|---|
| 全页面无异常 | 本地 `streamlit.testing.v1.AppTest` 渲染 10 页（radio 驱动真切页） | ALL_PASS |
| 无未定义名 | symtable 作用域链静态扫描（`from pkg import *` 按 `__all__` 展开） | 无 |
| 全量测试 | `py -3.13 -m unittest discover -s tests` | Ran 478 tests, OK |
| 容器内渲染 | 容器内跑同一套 AppTest | ALL_PASS |
| 浏览器终验 | 浏览器点完 10 个导航项 + 切英文 | 10/10 PASS，无异常框 |

> 注：早期版本用 `at.session_state["page"]` 切页会被 radio widget state 覆盖，
> 实际没切页（各页元素数相同 = 假通过）。已改为 `at.sidebar.radio[0].set_value(label)`。

## 附：研究循环空转修复（commit b53e834）

拆分把 `zt_ml_tb.py` 移进 `research/zt_ml_tb/` 包，但 `zt_ml_auto._run()` 仍按旧路径
执行 `python /app/zt_ml_tb.py` → 容器报 `No such file or directory` 并每 5 秒重试。
自 16:47 拆分部署起循环一直空转，未产出任何新实验。改为 `python -m research.zt_ml_tb`
后恢复：容器日志已出现 `holdout` 训练行（326 万训练行 / 80 万回测行）。
