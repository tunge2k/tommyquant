# ACCEPTANCE_掘金数据源接入

> 6A 阶段 6（Assess）· 验收时间：2026-12-03 · 环境：NAS 容器 `tommyquant`（192.168.1.160:8501）
> 对应 `ALIGNMENT_掘金数据源接入.md` §6 验收标准（12 项）

## 1. 数据层验收

| # | 验收项 | 结果 | 证据 |
|---|---|---|---|
| 1 | 容器内 `fetch_daily_bars` 与库内同日同值 | ✅ | 容器内 protobuf **7.36.2** 下动态构建消息类成功，真实取到 600519 日线 706 根 / 510300 日线 1675 根；归一化后 close/volume/amount 与库内**逐位一致** |
| 2 | `sh510300` 2026-12-01 漏日被补上 | ✅ | 库内曾缺该根（新浪 ETF 当天未出），gm 精确区间取数补入 |
| 3 | 时间戳换算无 ±1 天偏移 | ✅ | 单测锁死 `epoch=1794931200 → 2026-11-18`；`_epoch_to_date` = `fromtimestamp(ts+8*3600, tz=utc)` |
| 4 | 4.2MB 消息不因默认上限失败 | ✅ | 通道收发上限各 64MB（`grpc.max_send/receive_message_length`） |

## 2. 降级层验收

| # | 验收项 | 结果 | 证据 |
|---|---|---|---|
| 5 | 不可用时自动降级不中断 | ✅ | `ensure_bars` 梯队：gm → 重规划 → TickPlus → 重规划 → 通达信 → akshare 逐只；`_gm_fill_gaps` 未补上的缺口**原样交回 plan** |
| 6 | 返回 0 根视为失败而非「无数据」 | ✅ | `gm_update_bars` 空结果返回 `{}` → 标的进 `left` 列表 → 交回后续梯队 |
| 7 | 单标的失败不阻塞整批 | ✅ | `fetch_daily_bars_bulk` 内 `except SourceError: continue`；`_call_with_retry` UNAVAILABLE 立即切备 host，DEADLINE_EXCEEDED/RESOURCE_EXHAUSTED 同 host 退避重试（0.5/1/2s，最多 3 次） |

## 3. 工程层验收

| # | 验收项 | 结果 | 证据 |
|---|---|---|---|
| 8 | token 不出现在代码/日志/git | ✅ | 只走 `GM_TOKEN` 环境变量（compose 注入）+ 本地 `.env` 兜底；`_mask()` 过滤 40 位 hex 与 `token:` 模式；`git check-ignore -v .env` 确认被忽略；服务端鉴权失败回显的 token 会被脱敏 |
| 9 | 全量测试通过 | ✅ | `py -3.13 -X utf8 -m unittest discover -s tests` → **Ran 402 tests in 24.732s / OK** |
| 10 | 容器 `pip check` 干净、streamlit 正常、worker 存活 | ✅ | `pip check` → "No broken requirements found."；容器 `Up (healthy)`，健康检查 `ok` |
| 11 | GitHub + NAS 同时更新 | ✅ | GitHub commit `9da3a63`（16 文件 / +2704 行）→ `3e5d96e..9da3a63` push 成功；NAS `deploy_update.py` 全量 + 增量两次均成功，容器 healthy |
| 12 | **回测口径逐日一致**（回归红线） | ✅ | A/B 红线验证：gm 补数前后 **153 万个共同交易日**的 `close` / `amount_ma20` **零差异**（不一致标的数 0 / 0） |

## 4. 关键单测锁定项

| 陷阱 | 单测 | 结果 |
|---|---|---|
| symbol 格式错 → 静默空 | `test_gm_source.py::test_symbol_mapping` / `to_gm_symbol` 非法前缀抛 `SourceError` | ✅ |
| adjust 传字符串 → 静默空 | `_adjust_for("stock")==1`、`_adjust_for("etf")==0`（硬编码枚举） | ✅ |
| 时间戳偏移一天 | `epoch=1794931200 → 2026-11-18` | ✅ |
| 鉴权头格式 | `test_metadata_format` 断言 `[("authorization", "bearer TOKEN123")]` | ✅ |
| host 切换 | `test_unavailable_switches_host_immediately` | ✅ |
| adj_factor=0 噪声 | `test_adj_factor_zero_filtered`（gm_source + data_store 双侧过滤） | ✅ |
| **历史行被覆盖**（D2 红线） | `test_gm_store.py::test_existing_row_not_overwritten`（close=1410.0 / volume=100.0 原值不变） | ✅ |
| 中间空洞误判上市前 | `test_prelisting_not_counted`（用 MIN/MAX(date) 界定 span） | ✅ |

## 5. 实测增量价值

| 指标 | 数值 |
|---|---|
| 近 2 个月（2026-10-01 ~ 12-02）gm 比库内多出的行数 | **2582 行**（涉及 1647 只标的） |
| 库内 ETF 中间空洞（修复前） | **2984 格 / 1649 只标的** |
| 容器内空洞修补 | 补入 **2571 行**，耗时 **12.2s**；剩余 5 格（已验证这些标的 gm 侧本身也返回 0，如 SHSE.512320 / SHSE.513960） |
| `daily_bar` 总行数 | 5,180,429 → 5,183,000 |
| 全市场复权因子 | 8477 条（沪深北三所） |

## 6. 遗留与限制

- **非官方通道**：云端地址/协议可能随时变更。已全部外置配置（`GM_HOSTS` / `GM_ENABLED` / `GM_CONCURRENCY` / `GM_TIMEOUT`），失效时自动降级，改配置即可切新地址。
- **无 SLA / 无配额承诺**：靠单标的并发限速（16）+ 指数退避重试兜底。
- **`adj_factor` 仅作校验**：本期不改 `_adjust_fund_splits` 的启发式推断（DD8），避免影响既有回测。
- **个股分红表未写**：`dividend` 表是报告期口径，掘金是除息日口径，本期只写 `etf_dividend`（DD7）。
- **历史空洞不修**：中间空洞只修最近 30 个交易日窗口（D2「历史不动」）。
- **实时行情未接**：`GetCurrentTicks` / `GetHistoryTicks` 本期不接（超出任务边界）。
