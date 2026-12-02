# CONSENSUS_掘金数据源接入

> 6A 阶段 1（Align）· 共识文档 · 配套 `ALIGNMENT_掘金数据源接入.md`
> 生成时间：2026-12-02 · 状态：**待用户确认**

本文档是阶段 1 的收敛结论，锁定「不讨论范围」的事实与「已确认的口径」，
供阶段 2（Architect）直接作为设计输入。

## 1. 一句话结论

**掘金量化可以在 NAS 容器内独立运行，不依赖 Windows 终端或任何其他设备**，
并可作为日线主数据源接入，失败自动降级到现有链路。

## 2. 已验证的事实（实测，非推断）

| # | 事实 | 验证方式 |
|---|---|---|
| F1 | 云端历史服务地址 `47.106.123.34:7521`（h2c gRPC）；终端日志 `ds-proxy.log` 明确「服务 ds-history-rpc 解析地址为 47.106.123.34:7521」 | 读 `~/.goldminer3/logs/<ts>/ds-proxy.log` |
| F2 | 容器内用 `authorization: bearer <token>` 直连成功，取到真实 OHLCV | NAS 容器 `tommyquant` 内实测 |
| F3 | 鉴权格式严格：小写 header 名 + 小写 `bearer ` 前缀，错误写法被拒 | 5 种写法对照实测 |
| F4 | 云端可用服务：`history.api.HistoryService`、`fundamental.api.FundamentalService`、`instrument.api.InstrumentService` | 逐一枚举 + 错误差异判别 |
| F5 | 个股用 `adjust=1`、ETF 用 `adjust=0`，与库内现有口径**逐位一致** | 逐日逐字段比对（close/volume/amount） |
| F6 | 掘金 epoch 为北京时间 00:00，需 +8h 换算 | 与库内 date 逐日对齐验证 |
| F7 | 单标的 3 年日线 0.3s；64 只并发 4.9s、0 失败 | 容器内压测 |
| F8 | 批量 `symbols` 传 50 只 → 33.1s 且只回 33 标的，**不可靠** | 实测对比 |
| F9 | `GetSymbols` 返回 4.2MB，超 gRPC 默认 4MB 上限 | 实测 |
| F10 | gm 包会降级 protobuf 至 3.20.3，与 streamlit 冲突 | 实测 pip 行为 |
| F11 | 库内个股仅 2024-01-02 起、ETF 2013-01-04 起；`sh510300` 缺 2026-12-01 | 查 NAS SQLite |
| F12 | 项目周K 自行 `resample("W-FRI")` 聚合，不依赖源端 | 读 `backtest_engine.py:867` |

## 3. 已确认的口径（设计输入，不可自行更改）

| # | 口径 | 值 |
|---|---|---|
| C1 | 复权 — 个股 | `adjust=1`（前复权） |
| C2 | 复权 — ETF | `adjust=0`（不复权） |
| C3 | symbol 映射 | `sh*`→`SHSE.*`，`sz*`→`SZSE.*`；反向亦然 |
| C4 | 时间戳 | `date = utcfromtimestamp(epoch + 8*3600)` |
| C5 | 通道 | `grpc.insecure_channel`，目标 `47.106.123.34:7521`，备用 `112.74.194.96:7071` |
| C6 | 消息上限 | 收发各 64MB |
| C7 | 并发 | 16（上限实测 64，取保守值） |
| C8 | 单位 | volume=股/份，amount=元（与库内一致，无需换算） |
| C9 | 取数模式 | 单标的 + 并发；**不采用**批量 symbols |
| C10 | 依赖策略 | **不装 gm 包**，用 `grpcio-tools` 重新生成 pb |
| C11 | 降级链 | 掘金 → TickPlus → 通达信 → akshare 逐只 |
| C12 | 空结果语义 | 掘金返回 0 根 = **失败**，必须降级，不得当作「无数据」 |
| C13 | token 存放 | `.env` + compose `GM_TOKEN` 注入，不入库、不入日志 |

## 4. 明确不做的事

- 不改策略逻辑、选品规则、仓位规则、「低买高卖」原则、四重建仓门槛。
- 不接实时行情 / 交易链路（`GetCurrentTicks`、`GetHistoryTicks`）。
- 不重算既有历史数据（口径已对齐，无需重算）。
- 不因接入而改变任何既有回测结论（作为回归红线验收）。
- 不把 token 写入代码、文档、日志、git。

## 5. 交付约束（继承项目常驻规则）

1. 测试：`py -3.13 -X utf8 -m unittest discover -s tests`（不可用 `python -m unittest tests.xxx`）。
2. PowerShell 用 `;` 分隔命令；Python 带 `-X utf8`。
3. 中文 commit message 走文件 `_commit_msg.txt`。
4. 新增模块必须同时加入 `Dockerfile` COPY 清单与 `deploy_update.py` FILES 清单。
5. 交付时**同时** `git push origin main` 与 `py -3.13 -X utf8 deploy_update.py`，并在交付说明报告同步结果。
6. 改任一处 rules 必须同步另一处（`.trae/rules/project_rules.md` ↔ `AGENTS.md`）——本次预计不涉及 rules 改动。

## 6. 待用户拍板（进入阶段 2 前必须明确）

见 `ALIGNMENT_掘金数据源接入.md` §8：

1. 非官方 gRPC 通道的风险是否接受
2. 是否一次性回补历史（个股回补到 2020 → 回测样本区间变长）
3. 是否顺带接入复权因子 / 分红
4. token 存放方式确认

**用户答复后进入阶段 2（Architect），产出 `DESIGN_掘金数据源接入.md`。**
