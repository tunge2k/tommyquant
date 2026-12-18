## 背景：两个第三方项目评估的结论（2026-12-18）

对两个项目做了实测评估，结论是**不引入 QuantDinger，但同花顺官方数据服务值得作为 Tushare 的补充源接入**。本 issue 只做评估中可借鉴部分的落地，**不涉及 issue #19 的阶段二 POS_CAP / 阶段三标签变体 A/B，也不删 `ml_tb_paused`、不动默认冠军**——那两项仍按既定约定冻结，等分析方/用户另行指令。

评估全文（本地工作区）：
- `D:/Users/Tommy/.workbuddy/2026-12-09-21-05-07/QuantDinger_评估.md`
- `D:/Users/Tommy/.workbuddy/2026-12-09-21-05-07/同花顺Financial-API_评估.md`

两个第三方项目：
- QuantDinger：https://github.com/OpenByteInc/QuantDinger
- 同花顺 Financial-API：https://github.com/Hithink-Tech-Org/Financial-API

## 一、已实测的事实（用户提供 Key，13:50 真实调用）

| 接口 | 实测 | 判定 |
|---|---|---|
| 涨停池 `limit-up-pool` | 2026-12-17 返回 50 条，含涨停时间(HH:MM)、涨停原因、连板计数、**封单额/峰值封单额**、ST/新股标记；数据真实（688228 开普云 13:46 封单 5640 万） | ✅ 可用 |
| 涨停池历史深度 | 2025-12-15~18 可查（约回溯 **1 年**）；2025-12-01 及更早报 `code=1002` | ⚠️ 仅约一年，做不了 2019-2025 全历史标签 |
| 涨停强度统计 `limit-up-statistics` | 返回 seal_rate / page_boards / exact_boards / touched_limit_up_stock_count | ✅ 可用 |
| 历史K线 `prices/historical` | 600519 2025 全年 243 交易日、前复权正常，**不受一年限制** | ✅ 可补长历史 |
| 非交易日 `date_ms` | 周末报 1002 或 total=0 | ⚠️ 需交易日历先过滤 |

鉴权：`X-api-key` header，Key 由用户提供，配置到环境变量 `HITHINK_FINANCE_API_KEY`。**Key 不得写入仓库任何文件、测试 fixture 或日志**；测试用 mock 或环境变量注入。

## 二、任务（P1，改数据层，不动策略/标签/冠军）

遵循既有架构纪律：**策略只提数据需求，数据模块负责选源与降级**。本 issue 由数据模块侧接入新 provider，策略层不感知来源。

### 任务 1：新增同花顺数据源 provider（可选源，不设为默认）

1. 在 `data_manager.py` / `data_sources` 下新增 provider `ths_finance`，封装 `fuyao.aicubes.cn` 的 REST 调用：
   - `limit-up-pool`（涨停池，按交易日）
   - `limit-down-pool` / `limit-break-pool`（跌停/炸板池）
   - `limit-up-ladder`（连板天梯，近30日）
   - `limit-up-statistics`（涨停强度统计）
   - `prices/historical`（历史K线，长历史）
2. 鉴权从 `HITHINK_FINANCE_API_KEY` 读取，缺失时 provider 标记为不可用并降级，不报错中断。
3. 遵守限流：`code=4001` 指数退避、最多重试 3 次；非交易日先用交易日历过滤 date_ms。
4. 所有取数结果注明数据时间、复权口径、报告期（沿用现有 PIT 纪律）。

### 任务 2：涨停事件研究「数据需求」扩展（只列需求，不绑定来源）

在 `STRATEGY_REQUIREMENTS["涨停事件研究"]` 中，把以下字段列为**可选增强数据需求**（标注来源无关、可降级）：

- 涨停时间、涨停原因、连板天数
- 封单额、峰值封单额（→ 封板强度特征，用于研究"山顶票"规避）
- 炸板标记、次日续封（`seal_nextday`）
- 龙虎榜上榜记录、机构买卖详情

`ensure_for_strategy()` 逻辑不变：先查库，缺则向 provider 请求；同花顺 provider 不可用时降级，不阻断。

### 任务 3：新增单测（不 mock 默认值盲区）

1. provider 在 Key 缺失时正确降级（不抛异常）。
2. 非交易日 date_ms 被过滤。
3. 涨停池字段解析正确（用固定 JSON fixture，不含真实 Key）。
4. 限流 4001 触发退避重试（mock HTTP 层）。

### 任务 4：可行性冒烟（有 Key 环境跑一次，结果写报告不写死数据）

用真实 Key 跑一次：查 2026-12-17 涨停池 → 落一份字段样本报告到 `research/`，确认字段与文档一致。**报告不得包含 Key**。

## 三、明确不做（边界）

- 不引入 QuantDinger 的任何服务或代码（评估结论：数据底座不兼容、无 Tushare、部署过重、star 与开发体量不匹配）。
- 不改动 #19 标签口径 / POS_CAP / 阶段二三 A/B。
- 不删 `ml_tb_paused`，不恢复研究循环。
- 不改默认冠军，不动任何历史业绩数字。
- 不把资金流向/高频/筹码等"端内专用"数据列为需求（API Key 拿不到）。

## 四、验收标准

1. `ths_finance` provider 可独立实例化，Key 缺失时降级不报错。
2. 单测全绿（新增 4 类测试）。
3. 涨停事件研究需求清单含上述可选字段，且来源无关、可降级。
4. 冒烟报告产出，字段与实测一致，无 Key 泄露。
5. `git diff` 中搜不到任何完整 API Key 明文（Key 仅经环境变量提供，不落盘）。

完成后回报 commit、测试结果、降级行为验证；**不自行启动 A/B 或恢复研究循环**。

