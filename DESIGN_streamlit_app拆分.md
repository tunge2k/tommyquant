# DESIGN_streamlit_app拆分

> 6A 阶段 2（Architect）· 生成时间：2026-12-11

## 1. 目标结构

```
streamlit_app.py        薄壳入口：imports + 副作用初始化 + 侧边栏 + 路由
ui/
  __init__.py           re-export 全部公共名（pages 包 from ui import *）
  i18n.py               I18N / t / lang / page_label / hero / FLAT_NAV / *_PAGES
  theme.py              fmt_money / market_colors / paint_colors / inject_css()
  constants.py          策略常量 / DEFAULTS / DEFAULT_START_* / FILL_REASON_LABELS / ROBUST_SCAN_PARAMS / _APPLY_KEYS / bt settings 存取
  data.py               get_feat_data / require_data / request_strategy_data / get_cost_params / get_limit_rules / _bt_params / load_or_run_backtest / _goto / DATA_FINGERPRINT
  charts.py             _metric_panel / _chart_equity / _chart_drawdown / _chart_daily / _bench_* / _em_secid / _fmt_px / _pc
  widgets.py            _render_top_nav / _render_robust_panel / _class_strategy_from_state / _make_segment_runner / _scan_values / _auto_height / 4 块 HTML 模板 / ETF 校验渲染
pages/
  __init__.py
  home.py news.py backtest.py picks.py portfolio.py ml.py lab.py settings.py data.py help.py
  每个模块 def render(): …（原页面块逐行搬运）
tests/test_market_cap_rebalance.py   两处源码断言改为扫描 streamlit_app.py + ui/ + pages/
deploy_update.py / Dockerfile         FILES 与 COPY 增加 ui/ pages/ 全部文件
```

## 2. 分层与依赖

```
pages/*.py ──from ui import *──► ui/*（纯函数 + 常量，无页面依赖）
     │                            ui/theme.inject_css() 由入口调用一次
     └──► data_store / news_fetcher / backtest_engine / …（既有模块，不动）
streamlit_app.py ──► ui, pages；保留 doh_patch / init_db / feat watcher / set_page_config / sidebar
```

依赖无环：ui 不 import pages；pages 不互相 import；入口只 import 两边。

## 3. 接口契约

- `pages.<name>.render()` 无参数，共享名经 `from ui import *` + 模块级 import（st / pd / np / go / data_store / news_fetcher / perf_report / bbs / rb / STRATEGIES / get_today_picks / serialize_result / run_backtest_auto / world_map_countries …）。
- `ui/__init__.py` 用 `__all__` 显式 re-export（含下划线名，pages 需要）。
- session_state 键名、widget key、缓存键（`_bt_sig`）全部原样搬运，字面量零变更。

## 4. 数据流（不变）

侧边栏 radio → `st.session_state["page"]` → 入口 if/elif → `pages.<page>.render()` → require_data/load_or_run_backtest → 渲染。与拆分前完全一致。

## 5. 异常策略

- 页面块内原有 try/except 原样保留，不新增吞异常。
- `ui` 包模块顶层不执行 st 调用（inject_css 由入口显式调用），避免 import 顺序副作用。

## 6. 风险与对策

| 风险 | 对策 |
|---|---|
| 搬运中误改字面量 | 用脚本按行号区间机械切片，diff 逐块核对 |
| 漏搬某个模块级名字 | AST 依赖清单比对（见 ALIGNMENT §3.1 流程） |
| 容器跑旧代码 | deploy FILES + Dockerfile 同步补文件清单 |
| 回测结果漂移 | 拆分前后各跑全量测试 + 抽 ETF策略 spot check 数值一致 |
