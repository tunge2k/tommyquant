# ALIGNMENT_掘金数据源接入

> 6A 阶段 1（Align）· 任务：把「掘金量化」接入项目作为**日线主数据源 + 自动降级**
> 生成时间：2026-12-02 · 状态：待用户确认（阶段 4 审批门）

## 1. 任务与目标

### 1.1 用户原始诉求（逐轮演进）

| 轮次 | 用户原话 | 含义 |
|---|---|---|
| 1 | 「xtquant也不要考虑了，我目前没有24小时开机的windows」 | 否决 xtquant 路线（依赖 Windows 常开） |
| 2 | 「掘金量化的数据怎么样，我有掘金量化的toker: fd70...b53」 | 评估掘金数据质量，提供 token |
| 3 | 「**如果掘金量化能够在容器里面运行，不依赖其他设备运行还可以**」 | **本次任务的硬判据**：必须能在 NAS 容器内独立运行 |
| 4 | 选定：主数据源 + 自动降级；走完整 6A | 范围与流程已定 |

### 1.2 目标

1. 在 **NAS 容器 `tommyquant` 内**接入掘金量化作为日线**主数据源**，无需 Windows 终端常开、无需任何其他设备。
2. 掘金不可用（网络/鉴权/协议变更）时**自动降级**到现有链路（TickPlus → 通达信 → akshare 逐只），保证数据不中断。
3. 复权口径与库内现有数据**完全对齐**，不污染既有回测结论。

### 1.3 非目标（边界）

- 不改策略逻辑、选品规则、仓位规则（「低买高卖」与四重建仓门槛一律不动）。
- 不引入实时行情/交易链路（`GetCurrentTicks`/`GetHistoryTicks` 本期不接）。
- 不重算历史数据（口径已对齐，见 §4.3），不因接入而变更任何既有回测结论。
- 不把 token 写入代码、文档、日志、git。

## 2. 关键可行性结论（本轮实测，结论已成立）

### 2.1 核心突破：容器可完全脱离 Windows 终端直连掘金云端

掘金官方 FAQ 明确「SDK 需要和掘金终端通信」「掘金终端只有 Windows 版本」。但终端日志
`~/.goldminer3/logs/<ts>/ds-proxy.log` 显示：

```
[BasicFactory] 服务 ds-history-rpc 解析地址为 47.106.123.34:7521
```

即**历史数据服务实际在云端，Windows 终端只是转发器**。因此绕过终端、直接以 gRPC
(h2c) 调用云端服务即可。

**已在 NAS 容器 `tommyquant` 内实测成功**，调用栈与结果：

```
容器 → 47.106.123.34:7521 (h2c gRPC)
       metadata: authorization: bearer <token>
```

鉴权格式实测（错误写法会被拒，必须严格匹配）：

| 写法 | 结果 |
|---|---|
| `authorization: bearer <token>` | ✅ 成功 |
| `authorization: Bearer <token>` | ❌ `Bad authorization string` |
| `authorization: <token>`（无前缀） | ❌ `Bad authorization string` |
| `Authorization: bearer <token>`（大写 A） | ❌ `Bad authorization string` |
| 无效 token | ❌ `UNAUTHENTICATED: [GADMIN] 鉴权失败。Token: XXX` |

### 2.2 云端可用服务矩阵（实测枚举所得）

服务端未开 gRPC reflection，采用「unknown service / unknown method」错误差异逐一枚举得出：

| 服务 | 可用方法 | 用途 |
|---|---|---|
| `history.api.HistoryService` | `GetHistoryBars` / `GetHistoryBarsN` / `GetHistoryTicks` / `GetCurrentTicks` | 日线/分钟线/快照 |
| `fundamental.api.FundamentalService` | `GetTradingDates` / `GetPreviousTradingDate` / `GetNextTradingDate` / `GetDividends` / `GetInstruments` / `GetFundamentals` | 交易日历/分红/合约/基本面 |
| `instrument.api.InstrumentService` | `GetSymbols` | 全量代码表 |

### 2.3 实测数据样本

| 项 | 结果 |
|---|---|
| 600519 日线 | 706 根（2024-01-02 ~ 2026-12-02），OHLCV+amount 完整 |
| 510300 ETF 日线 | 1675 根（2020-01-02 ~ 2026-12-02） |
| 600519 分红 | 11 条 |
| 交易日历 | `GetTradingDates("SHSE", ...)` 正常返回 |
| 60s 分钟线 | 239 根 |
| `GetInstruments` | 含 `adj_factor`（复权因子）、涨跌停价 |
| `GetSymbols` | 全量代码表 4.2MB（**超过 gRPC 默认 4MB 上限，必须放大消息限制**） |
| `GetInstruments` ETF | 空（`sec_types` 传参格式未探明，本期不依赖） |

### 2.4 性能（容器内实测）

| 场景 | 结果 |
|---|---|
| 单标的 3 年日线 | 0.3s |
| 200 只 × 2 年日线（16 并发） | 15.9s（12.5 只/秒），0 失败 |
| 64 只（32/64 并发） | 4.9s，0 失败（并发 64 稳定） |
| 批量 symbols 传 50 只 | 33.1s（**明显劣化，且只回 33 个标的 → 不可靠，不采用**） |

→ **结论：单标的 + 并发（16~32）是正确模式**；批量 `symbols` 逗号分隔不采用。

### 2.5 已排除的路径（避免后续返工）

| 路径 | 结论 |
|---|---|
| `set_serv_addr("47.106.123.34:7521")` | ❌ `status 1001 无法连接到终端服务` |
| `set_serv_addr_v5(addr, "myquant", "service-site-1")` | ❌ 同上 |
| `set_serv_addr("120.79.236.137:7021")` | ❌ 同上 |
| `set_serv_addr("discovery.myquant.cn:7061")` | ❌ 同上 |
| `pip install gm`（带依赖） | ❌ 降级 protobuf 至 3.20.3，与 streamlit 的 `protobuf>=5.26.1` 冲突 |
| `import gm` 后用 `gm.history` | ❌ SDK 顶层是空壳，须 `from gm.api import ...` |
| 掘金 symbol 用 `SH600519` | ❌ 报「无效格式的symbol」；`history` 更糟——**静默返回空** |
| `adjust` 传字符串 `"pre"` | ❌ 静默返回空；必须传枚举 `1` |

## 3. 现状盘点（项目侧）

| 项 | 现状 |
|---|---|
| 行情库 | `data/stock.db` → `daily_bar(symbol,date,open,high,low,close,volume,amount,outstanding_share,turnover,asset_type)` |
| 实际规模 | 5,180,429 根 / 6,710 标的（ETF 1,681 + stock 5,029）；覆盖 2013-01-04 ~ 2026-12-02 |
| 覆盖索引 | `data_coverage(dataset,symbol,start_date,end_date,rows,updated_at)`；**无 source 列**（无法区分数据来源） |
| 日线主链路 | `data_manager.ensure_bars()` → `plan_bars()` 算缺口 → 小缺口走 `_tickplus_fill_small_gaps()`（TickPlus 按日全市场，备胎通达信官网盘后包）→ 剩余缺口走逐只 `data_store.download_batch()` / `download_etf_one()`（akshare 新浪） |
| 盘后入口 | `data_manager.after_close_sync()` → `ensure_bars()`；`update_worker.after_close()` 单步限时 1800s |
| 符号格式 | 库内 `sh600519` / `sz300750` / `sh510300`（小写交易所前缀 + 6 位代码） |
| ETF 判定 | 代码前缀 `51/56/58` → sh，`15` → sz；股票 `6` → sh，`0/3` → sz |
| 周K | **项目自行 `resample("W-FRI")` 聚合**（`backtest_engine.py:867`），不需要源端提供周线 |
| 凭据 | `.env` + `docker-compose.yml` environment 注入（`TICKPLUS_TOKEN` / `THS_API_KEY` / `ZZSHARE_TOKEN` 三例） |
| 现有降级范式 | TickPlus → 通达信 → 逐只 akshare（`data_store.py:303-307`）；akshare 源类模块统一 `SourceError` 异常 + `available()` 判凭据 |
| 测试风格 | `tests/test_htbr_source.py` 等，mock 掉网络层，断言归一化与降级语义 |

### 3.1 现有链路的痛点（本次接入的收益来源）

1. **小缺口依赖 TickPlus token**：`TICKPLUS_TOKEN` 未配置时整条快补路径直接返回 0（`data_store.py:1599-1600`），只能退化为逐只新浪全历史拉取——1680 只 ETF 串行必然超 worker 时限。
2. **akshare 逐只路径慢且脆**：新浪 ETF 接口不支持区间参数，每次拉全历史再本地裁剪；个股新浪接口在容器内曾因网络被拒。
3. **无权威复权因子源**：`adj_factor` 目前拿不到，ETF 份额折算的假暴跌只能靠 `_adjust_fund_splits` 兜底。

## 4. 关键设计约束

### 4.1 依赖冲突（必须解决，否则装 gm 就毁容器）

| 组件 | protobuf 要求 | 冲突 |
|---|---|---|
| `gm` 3.0.193 SDK | `protobuf<4.0` | ✗ |
| `streamlit` 1.68.0 | `protobuf>=5.26.1,<8` | ✗ |

**解法（已验证）**：**不装 `gm` 包**，改为「从 gm 的 `.proto` 源文件用 `grpcio-tools` 重新生成 pb」，
只引入 `grpcio` + `grpcio-tools`（纯 gRPC，无 protobuf 版本约束）。这样：
- 彻底避开 gm 对旧 protobuf 的依赖；
- 只保留真正需要的 3 个 proto（history / data / fundamental），代码量小；
- 生成的 pb 代码可版本化进仓库，无需运行时下载。

> 备选：`pip install gm --no-deps` + `PROTOCOL_BUFFERS_PYTHON_IMPLEMENTATION=python`。
> 已实测可行但性能差（纯 Python 实现）且 `get_dividend`/`current`/`get_symbols` 会报
> `FieldDescriptor has no attribute 'label'`。**不采用**，仅作为协议参考来源。

### 4.2 符号映射（强制）

```
项目 sh600519  <->  掘金 SHSE.600519
项目 sz300750  <->  掘金 SZSE.300750
项目 sh510300  <->  掘金 SHSE.510300
项目 sz159915  <->  掘金 SZSE.159915
```

映射规则：`sh` → `SHSE.`，`sz` → `SZSE.`。
**用错格式不会报错、只会静默返回空**（最高危的坑，必须有单测锁死）。

### 4.3 复权口径对齐（已逐位核对，无需重算历史）

实测比对（同一交易日、同一标的）：

| 标的 | 库内口径 | 对应掘金 adjust | 一致性 |
|---|---|---|---|
| 个股 `sh600519` | 前复权（akshare `qfq` / TickPlus `dividend=1`） | `adjust=1` (ADJUST_PREV) | ✅ close/volume/amount **逐位相同**（仅浮点尾数差异） |
| ETF `sh510300` | **不复权**（新浪 ETF 接口原值） | `adjust=0` (ADJUST_NONE) | ✅ **逐位相同** |

> 附加发现（本次接入的额外收益）：库内 `sh510300` 缺 `2026-12-01` 一根（新浪 ETF 接口当天未出），
> 掘金有。**说明现有链路确实会漏日**，新主源可修复此类缺口。

**设计结论**：掘金接入时按资产类型分别指定 adjust：
- `asset_type == "stock"` → `adjust=1`
- `asset_type == "etf"` → `adjust=0`

**绝不能**对 ETF 用前复权（会让既有 ETF 回测的收益率曲线整体改变）。

### 4.4 时间戳换算（强制）

掘金返回的 `bob` 是 **epoch 秒，对应北京时间 00:00**（UTC 显示为前一日 16:00）。
换算：`date = datetime.utcfromtimestamp(epoch + 8*3600).strftime("%Y-%m-%d")`。
用错会整体偏移一天（实测确认库内 `2026-11-18` 对应 `epoch=1794931200`）。

### 4.5 字段与单位映射

| 库内字段 | 掘金字段 | 单位 | 备注 |
|---|---|---|---|
| open/high/low/close | 同名 | 元 | ✅ 一致 |
| volume | `volume` | **股/份** | ✅ 一致（掘金已是股，非手；TickPlus 需 ×100） |
| amount | `amount` | 元 | ✅ 一致（真实成交额，非估算） |
| outstanding_share | — | — | 掘金日线不提供；走 `GetInstruments`（本期不接） |
| turnover | — | — | 同上 |

### 4.6 gRPC 通道参数（强制）

- 目标：`47.106.123.34:7521`（h2c，`grpc.insecure_channel`）
- 备用目标：`112.74.194.96:7071`（同样实测可用，纳入故障切换）
- `grpc.max_receive_message_length` = 64MB（`GetSymbols` 4.2MB 会超默认 4MB）
- `grpc.max_send_message_length` = 64MB
- 超时：单标的 30s；批量按标的数放大
- 并发：16~32（实测 64 稳定，但保守取 16 以给 NAS 留余量）

### 4.7 非官方通道的风险（必须让用户知情）

| 风险 | 影响 | 缓解 |
|---|---|---|
| 云端地址/协议随时可能变 | 掘金源直接失效 | 自动降级到现有链路；地址与 service 名**外置为配置项**，改配置即可切新地址 |
| 无 SLA、无配额承诺 | 限流或封禁 | 单标的并发限速 + 指数退避重试；失败自动降级 |
| token 泄露 | 账号被盗用 | 只存 `.env`，compose 注入；日志脱敏；不进 git |
| 鉴权格式敏感 | 静默返回空 | 单测锁死 `authorization: bearer <token>` 格式；空结果与「无数据」区分 |

## 5. 方案设计

### 5.1 架构

```
data_manager.ensure_bars()                       ← 现有编排入口，不改签名
   │
   ├─ plan_bars()  算缺口（不变）
   │
   ├─ 【新增】data_store.gm_update_daily(date, kind, only)   ← 掘金按日全市场批量快补
   │     └─ gm_source.fetch_daily_bars()  单标的并发 → 写 daily_bar
   │
   ├─ 现有 _tickplus_fill_small_gaps()  (TickPlus → 通达信)     ← 保留为第二梯队
   │
   └─ 现有逐只 akshare 路径                                        ← 保留为最终兜底
```

**降级顺序**：掘金 → TickPlus → 通达信 → akshare 逐只。
每级失败自动落到下一级；全失败则保留已落库数据、下次按缺口续补（现有 `plan_bars` 语义天然支持）。

### 5.2 为什么不把掘金塞进 `download_one` / `download_etf_one`

现有逐只路径每次拉**全历史**再本地裁剪（akshare 接口限制），适合补历史大缺口但不适合日常增量。
掘金支持**精确区间**，且单标的 0.3s、并发 12.5 只/秒，因此单独做**按日全市场快补**接口，
与现有 TickPlus 快补路径**并列同级**（`gm_update_daily` 与 `tickplus_update_daily` 同签名语义），
在 `_tickplus_fill_small_gaps` 里加一级优先即可，改动面最小、回归风险最低。

### 5.3 新增模块

| 文件 | 职责 |
|---|---|
| `gm_source.py` | 掘金 gRPC 客户端：channel 管理、鉴权、symbol 映射、字段归一、重试退避、`available()` 判凭据、`SourceError` |
| `gm_proto/` | 由 gm 的 `.proto` 重新生成的 pb 代码（history / data / fundamental 三个） |
| `tests/test_gm_source.py` | 单元测试：symbol 映射、adjust 选择、时间戳换算、字段归一、降级语义、错误处理 |

改动到现有文件：
- `data_store.py`：新增 `gm_update_daily()`（与 `tickplus_update_daily` 同签名）
- `data_manager.py`：`_tickplus_fill_small_gaps()` 增加掘金为第一梯队
- `Dockerfile` / `requirements.txt` / `deploy_update.py` / `docker-compose.yml`：新增依赖与文件清单、`GM_TOKEN` 注入

## 6. 验收标准

### 数据层
1. 容器内 `gm_source.fetch_daily_bars("sh600519", ...)` 返回的 close/volume/amount 与库内**同日同值**（误差 < 1e-6 相对）。
2. `sh510300` 的 2026-12-01 缺口能被掘金补上（现有链路漏日问题的修复验证）。
3. 时间戳换算正确：返回的 date 与库内 date 逐日对齐，无 ±1 天偏移。
4. `GetSymbols`（4.2MB）不因 4MB 默认上限失败。

### 降级层
5. 掘金 token 缺失 / 网络不可达 / 返回空 → 自动落到 TickPlus → 通达信 → akshare，数据不中断。
6. 掘金返回 0 根（非法 symbol 静默空）时，必须**视为失败降级**，不得当成「该日无数据」而跳过。
7. 单标的失败不阻塞整批（失败计数与日志可见）。

### 工程层
8. token 只从环境变量/`.env` 读取；代码、日志、git 中均无明文 token。
9. `py -3.13 -X utf8 -m unittest discover -s tests` 全部通过。
10. 容器 `pip check` 无冲突；streamlit 正常；worker 存活。
11. GitHub + NAS 容器**同时**更新，交付说明报告同步结果。

### 策略层
12. 回测结果与接入前**逐日一致**（口径已对齐，策略逻辑未动 → 不得有变化）。此项作为回归红线。

## 7. 风险登记

| # | 风险 | 等级 | 缓解 |
|---|---|---|---|
| R1 | 云端协议/地址变更 | 高 | 地址外置配置；自动降级；文档记录已知地址 |
| R2 | 复权口径用错（ETF 误用前复权） | 高 | adjust 按 asset_type 硬编码映射 + 单测锁死 |
| R3 | symbol 格式错→静默空 | 高 | 映射层唯一入口 + 单测；空结果视为失败降级 |
| R4 | 时间戳偏移一天 | 高 | 单测锁死 epoch→date 换算 |
| R5 | protobuf/grpcio 依赖冲突毁容器 | 高 | 不用 gm 包；自行生成 pb；`pip check` 验收 |
| R6 | 静默降级掩盖问题 | 中 | 降级次数与原因入库/记日志；界面可见 |
| R7 | 全市场首次回补压力 | 中 | 掘金单标的 0.3s、并发 12.5 只/秒 → 5400 只约 7 分钟，无需分批 |
| R8 | 挤占 worker 时限 | 中 | 掘金快补先跑，占用小；现有每步限时机制兜底 |

## 8. 待确认问题（阻塞阶段 2 Architect）

1. **掘金通道定位**：接受「非官方内部 gRPC 通道」这一风险吗？（可选项：接受并做配置化 + 降级 / 暂缓直到掘金出官方 Linux 方案）
2. **首次全市场回补**：是否在接入时**一次性把库内历史补齐到 2013/2020 起点**（个股目前只到 2024-01-02，ETF 到 2013-01-04）？
   - 会改变个股历史回测样本区间 → 既有回测结论**可能变化**（不是口径问题，是样本变长）。
   - 备选：只做日常增量，历史缺口暂不动。
3. **是否顺带接入 `GetInstruments` 的复权因子与 `GetDividends`**（可给 ETF 份额折算提供权威校验，消除假暴跌兜底）？
4. **token 存放**：确认放 `.env`（与 `TICKPLUS_TOKEN` 同列），compose 注入 `GM_TOKEN`。

## 9. 阶段 4 审批要点

请在以下四点给出结论，随后我进入阶段 2 出 `DESIGN_掘金数据源接入.md`：

- §8.1 非官方通道风险是否接受
- §8.2 是否一次性回补历史（影响回测样本区间）
- §8.3 是否顺带接入复权因子/分红
- §8.4 token 存放方式确认
