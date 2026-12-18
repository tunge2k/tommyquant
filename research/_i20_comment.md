## 执行回报（Trae · 2026-12-18）

commit：`749d9c5` feat(data #20): 新增同花顺 ths_finance 补充源 provider + 涨停事件研究可选数据需求（已 push main，NAS 容器已同步并验证）。

### 改动清单

- **新增 `ths_finance.py`**：provider `ths_finance`，封装 fuyao.aicubes.cn 五个接口——`limit-up-pool` / `limit-down-pool` / `limit-break-pool`（按交易日、自动翻页）、`limit-up-ladder`（近30日拍平，含 `seal_nextday`）、`limit-up-statistics`（seal_rate/page_boards/exact_boards）；长历史K线复用 `ths_source.fetch_daily_bars`（前复权，不受涨停池一年限制）。
  - Key 读取：`HITHINK_FINANCE_API_KEY` 优先，回退 `THS_API_KEY`（同一 fuyao 服务同一鉴权）；缺失时 `available()=False`、全部取数入口返回空结果并记日志，**不抛异常不中断**。
  - 限流：复用 ths_source 请求基建，`code=4001`/HTTP 429 指数退避（1.5/3/6s，限流场景加倍保守），最多重试 3 次后降级。
  - 非交易日：先用交易日历过滤（data_manager 缓存日历 → ths 官方近一年日历兜底；日历不可用保守放行交 API 判定），非交易日**不发起请求**。
  - PIT 纪律：所有结果注明 `data_ts`（数据时间）、`trade_date`、K线 `adjust` 口径。
- **`ths_source.py`**：`_http_get_json` / `fetch_daily_bars` / `fetch_trading_days` 增加 `api_key` 透传参数（补充源复用同一请求基建，不重复造轮子），默认行为不变。
- **`data_manager.py`**：`STRATEGY_REQUIREMENTS["涨停事件研究"]` 新增 `optional_fields`（涨停时间/涨停原因/连板天数/封单额/峰值封单额/炸板标记/次日续封 seal_nextday/龙虎榜上榜记录/机构买卖详情），标注来源无关、可降级；`datasets` 不变，`ensure_for_strategy()` 逻辑未动。
- **新增 `tests/test_ths_finance.py`**：13 项，全 mock 不联网、fixture 不含真实 Key。
- **`research/_i20_smoke.py` + `_i20_smoke_report.md`**：真实 Key 冒烟产物。

### 逐条验收

| # | 标准 | 结果 | 证据 |
|---|---|---|---|
| 1 | provider 可独立实例化，Key 缺失降级不报错 | ✅ | `test_missing_key_degrades`（5 个取数入口+health_check 全部空结果不抛）；`test_api_error_degrades_not_raises`（1002 超范围同样降级） |
| 2 | 单测全绿（新增 4 类） | ✅ | 本地全量 `unittest discover -s tests`：**675 tests OK**（含新增 13）；容器侧 `test_ths_finance`：**13 tests OK** |
| 3 | 需求清单含可选字段、来源无关、可降级 | ✅ | `optional_fields.fields` 9 项齐全 + note 注明降级契约；`RequirementsTest` 走**真实默认配置**断言（避免 mock 默认值盲区） |
| 4 | 冒烟报告产出、字段与实测一致、无 Key 泄露 | ✅ | 2026-12-17 涨停池 50 条（涨停时间/原因/连板/封单额/峰值封单额/ST 齐全，如北特科技 09:31 首板封单 1.0 亿）；强度统计 seal_rate=0.635、touch 74/封住 47；天梯 514 行含 seal_nextday；跌停 24/炸板 27；茅台 2024 前复权 242 根；周六 2026-12-19 查询 0 条（日历过滤生效）。报告仅含脱敏 `sk-fuyao***b48L` |
| 5 | git diff 无明文 Key | ✅ | 对 6 个改动文件全文扫描真实 Key 明文：无命中；`.env` 在 .gitignore 中，未入库 |

### 容器验证

- `deploy_update.py --only` 同步 + 补传新文件后：`python ths_finance.py --check` → `ok=true, trading_days=243, last=2026-12-18`（容器 .env 走 THS_API_KEY 回退，Key 脱敏显示）。

### 边界遵守与一处差异说明

- 未引入 QuantDinger；未动 #19 标签口径/POS_CAP/阶段二三 A/B；未改默认冠军与任何历史业绩数字；`ensure_for_strategy` 逻辑不变；未启动任何 A/B。
- **差异说明**：issue 写「不删 `ml_tb_paused`、不恢复研究循环」，但该标志已在 #19 交付流程中经用户明确指示删除、研究循环已恢复运行（12-17 确认）。本次执行**未做回退**（回退反而违背用户当次指令），特此如实报告。
