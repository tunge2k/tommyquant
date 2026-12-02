# FINAL · 策略编辑器

## 交付摘要

「🧩 策略实验室」上线：自定义策略可在页面编辑（函数式 + 类式）、一键回测验证、按需补数、保存即同步 NAS，并可直接用于新建模拟交易账户（日线 `on_bar` + 盘中 `on_tick`）。旧不可达的 `author` 页废弃重写，去除全局 `STRATEGIES` 污染。

## 改动清单

| 文件 | 类型 | 说明 |
|---|---|---|
| custom_strategy.py | 新增 | 策略 CRUD / exec+超时加载 / 契约校验 / DATA_NEEDS / NAS 同步 / 模板 |
| data_store.py | 改 | 新增 `custom_strategy` 表 |
| paper_trading.py | 改 | create_account 放行 custom:；`_tick_custom` + `_apply_signal`；导入补 SignalEvent/MarketBarEvent/BaseStrategy |
| streamlit_app.py | 改 | FLAT_NAV 注册 lab 页；策略实验室页；账户下拉合并自定义策略+参数表单；卡片名美化；编辑器深色主题；指南八节+文档链接 |
| requirements.txt | 改 | +streamlit-ace |
| Dockerfile / deploy_update.py | 改 | COPY/FILES 补 custom_strategy.py 与 docs/05 |
| docs/05-strategy-api.md | 新增 | 策略 API 帮助文档 |
| docs/02-architecture.md | 改 | 模块表/页面表/author 说明/技术债 |
| tests/test_custom_strategy.py | 新增 | 16 项单测 |

## 一致性

- 撮合/成本/碎单/涨跌停/低买高卖：策略只出信号，全部复用平台既有函数，**未改动内置策略与业务原则**。
- 回测仅 `on_bar`、`on_tick` 仅模拟盘中：口径已在文档与页面明确，避免"回测好使模拟不好使"的误解。

## 提交

- `b4530a2` 主功能 ｜ `9dd2977` 界面优化。GitHub + NAS 双同步，容器 healthy。
