# TASK_streamlit_app拆分

> 6A 阶段 3（Atomize）· 依赖顺序自上而下，每项可独立验证
> 输入：`ALIGNMENT_streamlit_app拆分.md` / `CONSENSUS_streamlit_app拆分.md` / `DESIGN_streamlit_app拆分.md`
> 生成时间：2026-12-11 · 状态：待阶段 4 审批

## 任务清单

| # | 任务 | 输入 | 输出 | 约束 | 依赖 | 验证 |
|---|---|---|---|---|---|---|
| **T1** | 建 `ui/` 包骨架 | 设计 §1 | `ui/__init__.py`（__all__ 显式 re-export，含下划线名）、`ui/i18n.py`、`ui/theme.py` | i18n = 原 164-298 行；theme = fmt_money/涨跌色 + CSS 原文搬入 `inject_css()`；不改字面量 | — | `py_compile` 通过；`from ui import t, fmt_money, inject_css` 成功 |
| **T2** | `ui/constants.py` | 原 101-163、1714-2049 行 | 策略常量、`_parse_series/_parse_codes`、`CLOSE_TIME_DISPLAY`、`FILL_REASON_LABELS`、`DEFAULT_START_*`、`DEFAULTS`、`BT_PARAM_DEFAULTS`、`_bt_settings_snapshot/_load/_persist/_restore_bt_settings`、`_settings_from_params`、`_restore_cost_settings`、`_APPLY_KEYS` | session_state 读写键名零变更；纯搬运 | T1 | py_compile；`FILL_REASON_LABELS` 内容与 git HEAD 逐字 diff 为空 |
| **T3** | `ui/data.py` | 原 2097-2446 行 | `DATA_FINGERPRINT`、`get_feat_data`、`require_data`、`request_strategy_data`、`get_cost_params`、`get_limit_rules`、`_cost_str`、`_bt_params`、`_bt_sig`、`_run_backtest_params`、`_bt_result_from_rec`、`load_or_run_backtest`、`_goto`、`run_backtest_auto`+fastbt 导入 | 指纹计算时机不变（模块级）；函数体逐字搬运 | T1 | py_compile；`load_or_run_backtest` 签名与 HEAD 一致 |
| **T4** | `ui/charts.py` | 原 3832-4062 行 | `_em_secid`、`_fmt_px`、`_pc`、`_benchmark_align`、`_bench_extra`、`_metric_panel`、`_chart_equity/drawdown/daily` | 逐字搬运 | T1 | py_compile |
| **T5** | `ui/widgets.py` | 原 2447-2548、2573-3831、4063-4322 行 | ETF 校验渲染、`_render_top_nav`、4 块 HTML 模板、`_auto_height`、`_class_strategy_from_state`、`_make_segment_runner`、`_scan_values`、`_render_robust_panel`、`ROBUST_SCAN_PARAMS` | 逐字搬运；sibling 直连导入避免环 | T1,T2,T3,T4 | py_compile；HTML 常量与 HEAD 逐字 diff 为空 |
| **T6** | `pages/` 10 个页面模块 | 原 4323-7110 行按页切分 | `pages/{home,news,backtest,picks,portfolio,ml,lab,settings,data,help}.py`，各暴露 `render()` | 页面块逐字搬运，仅加 import 头；需要 session 参数的页在 render() 顶部补原 2077-2086 读法；widget key 零变更 | T1-T5 | py_compile；每页块与 HEAD 对应行段 diff 仅 import 头 |
| **T7** | `streamlit_app.py` 收敛薄壳 | T1-T6 | 保留：导入、`data_store.init_db()`、feat watcher、`set_page_config`+lang 初始化、`inject_css()`、侧边栏、路由 if/elif、末尾 `_persist_bt_settings()` | set_page_config 仍是首个 st 调用；路由语义不变 | T1-T6 | py_compile；行数 < 250 |
| **T8** | 测试适配 | T2 | `tests/test_market_cap_rebalance.py` 两处源码断言改读 `ui/constants.py` | 断言语义不变（仍校验界面键名/原因映射存在） | T2 | 全量测试 476 项全绿 |
| **T9** | 部署清单同步 | T1-T7 | `deploy_update.py FILES` 加 `ui/*.py`、`pages/*.py`；`Dockerfile` COPY 同 | 不漏文件，否则容器跑旧代码 | T7 | FILES 覆盖 `git ls-files ui pages` 全部文件 |
| **T10** | 全量回归 + spot check | T8 | 本地 `unittest discover -s tests` 全绿；抽 ETF策略回测数值与拆分前一致 | 不升 BACKTEST_LOGIC_VERSION | T8 | 测试报告；spot check 数值记录 |
| **T11** | 交付双同步 | T10 | git commit -F _commit_msg.txt + push + `deploy_update.py` | GitHub 与 NAS 同时更新 | T10 | git log；部署输出成功 |
| **T12** | 文档收尾 | 全部 | `ACCEPTANCE_streamlit_app拆分.md`、`FINAL_streamlit_app拆分.md` | 记录行数变化、测试结果、spot check | T11 | 产物齐全 |

## 依赖图

```
T1 ──► T2 ──► T3 ──► T4 ──► T5 ──► T6 ──► T7 ──► T8 ──► T10 ──► T11 ──► T12
                                   ▲                        │
                                   └────────────────────────┘
T9 ──────────────────────────────────────────────►（T7 后即可做，与 T8 并行）
```

## 风险点

- 页面块内局部 import（data_manager/custom_strategy/ml_monitor/htbr_source/streamlit_ace 等）保持原位，不上提。
- `st.session_state` 跨页共享键（page/bt_*_choice/lab_code 等）零更名。
- CSS 原文搬入 theme.py 时保持转义原样（f-string 双花括号）。
