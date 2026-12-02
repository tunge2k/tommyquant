# DESIGN_掘金数据源接入

> 6A 阶段 2（Architect）· 输入：`ALIGNMENT_掘金数据源接入.md` + `CONSENSUS_掘金数据源接入.md`
> 生成时间：2026-12-02 · 状态：待阶段 3 拆分

## 0. 用户已拍板的口径（设计必须遵守）

| # | 决策 | 结论 |
|---|---|---|
| D1 | 非官方 gRPC 通道风险 | **接受**，地址与 service 名**外置配置**，失败自动降级 |
| D2 | 历史回补 | **只做日常增量，历史不动**（个股保持 2024-01-02 起点）→ 既有回测结论必须逐日一致 |
| D3 | 接入范围 | **日线 + 分红数据 + 复权因子 adj_factor**（三项全接） |
| D4 | token 存放 | `.env` + compose 注入 `GM_TOKEN` |

## 1. 系统架构

### 1.1 分层总览

```
┌──────────────────────────────────────────────────────────────────┐
│  编排层（现有，不改签名）                                        │
│  data_manager.after_close_sync() → ensure_bars() → plan_bars()   │
└───────────────────────────┬──────────────────────────────────────┘
                            │ 待补齐 (symbol, date区间) 清单
                            ▼
┌──────────────────────────────────────────────────────────────────┐
│  补齐执行层（新增 gm 梯队，插在最前）                             │
│                                                                   │
│   ┌──────────────┐   失败/无凭据   ┌──────────────┐              │
│   │  gm_update_  │ ────────────▶ │ tickplus_    │              │
│   │  daily()     │               │ fill_small_  │              │
│   │ 【新增】     │               │ gaps() 现有  │              │
│   └──────┬───────┘               └──────┬───────┘              │
│          │ 失败                        │ 失败                  │
│          ▼                             ▼                       │
│   ┌──────────────┐               ┌──────────────┐             │
│   │ tdx_update_  │               │ akshare 逐只 │             │
│   │ daily() 现有 │               │ download_    │             │
│   └──────────────┘               │ batch() 现有 │             │
│                                  └──────────────┘             │
└───────────────────────────┬──────────────────────────────────────┘
                            │ upsert_bars_batch()（现有，字段映射）
                            ▼
┌──────────────────────────────────────────────────────────────────┐
│  存储层  SQLite /app/data/stock.db                                │
│   daily_bar (日线)  · dividend (个股分红)                         │
│   etf_dividend (ETF分红)  · gm_adj_factor (复权因子·新增)         │
└──────────────────────────────────────────────────────────────────┘
```

### 1.2 新增模块：`gm_source.py`

**职责**：掘金 gRPC 客户端 + 协议适配层。不含任何策略逻辑、不直接写库（只返回规范化 dict 列表），便于单测。

```
gm_source.py
├── 常量与配置
│   ├── GM_HOSTS = ["47.106.123.34:7521", "112.74.194.96:7071"]   # 主/备
│   ├── GM_SERVICES = {"history": "history.api.HistoryService", ...}
│   ├── _MAX_MSG = 64 * 1024 * 1024
│   └── _TIMEOUT / _CONCURRENCY / _MAX_RETRY
├── 通道管理
│   ├── _channel()      懒加载全局 channel，含 64MB 消息上限
│   └── _call_host()    逐 host 重试（主失败切备）
├── 鉴权
│   └── _metadata()     从 GM_TOKEN 环境变量读；空则抛 SourceError
├── 协议适配
│   ├── to_gm_symbol(symbol)     sh600519 -> SHSE.600519
│   ├── to_project_symbol(gm)    SHSE.600519 -> sh600519
│   ├── _adjust_for(kind)        stock->1, etf->0
│   ├── _bar_date(epoch)         epoch + 8h -> YYYY-MM-DD
│   └── _epoch_to_date(epoch)     同上（分红/合约共用）
├── 对外接口
│   ├── available() -> bool                     凭据是否存在
│   ├── fetch_daily_bars(symbol, kind, start, end) -> list[dict]
│   ├── fetch_daily_bars_bulk(symbols, kind, start, end) -> list[dict]  # 并发
│   ├── fetch_dividends(symbol, start, end) -> list[dict]
│   ├── fetch_adj_factors() -> dict[str, float]   # 全市场一次
│   └── fetch_trading_dates(exchange, start, end) -> list[str]
└── 异常
    └── SourceError（复用项目既有异常语义，与 htbr_source 一致）
```

### 1.3 协议层生成：`gm_proto/`

**不安装 gm 包**，用 `grpcio-tools` 从 gm 官方 `.proto` 重新生成，避免 `protobuf<4` 与 streamlit `protobuf>=5.26.1` 的冲突。

需要的三组 proto（来源：gm SDK 的 `gm/pb/*.proto`）：

| proto | 用途 | 关键 message |
|---|---|---|
| `history.proto` | 日线 | `GetHistoryBarsReq` |
| `data.proto` | 日线/分红/合约响应 | `Bars`、`Dividends`、`Instruments` |
| `fundamental.proto` | 分红/合约/日历 | `GetDividendsReq`、`GetInstrumentsReq`、`GetTradingDatesReq` |

**生成流程**（一次性，产物入库）：
```bash
pip install grpcio-tools
python -m grpc_tools.protoc -I <gm_proto_src> --python_out=gm_proto --grpc_python_out=gm_proto \
    history.proto data.proto fundamental.proto
```
生成后 `gm_proto/__init__.py` 统一导出所需符号，避免 `import gm_proto.history_pb2` 的相对导入问题。

**依赖**：`grpcio`（必需）、`grpcio-tools`（仅生成期需要，**不进 requirements.txt**，生成后即可卸载）。

### 1.4 与现有代码的接入点（精确到函数）

| 文件 | 函数 | 改动 |
|---|---|---|
| `data_store.py` | 新增 `gm_update_daily(date, kind, only=None)` | 与 `tickplus_update_daily` 同签名语义；返回落库行数 |
| `data_store.py` | 新增 `gm_update_dividends(symbols)` | 写 `etf_dividend` / `dividend` |
| `data_store.py` | 新增 `gm_update_adj_factors()` | 写新表 `gm_adj_factor` |
| `data_store.py` | `init_db()` | 新增 `gm_adj_factor` 建表 |
| `data_manager.py` | `_tickplus_fill_small_gaps()` | 改为 `_fill_small_gaps()`：先试 gm，失败转 tickplus→tdx（原函数体保留） |
| `data_manager.py` | `ensure_bars()` | 调用点改名 + 新增 gm 优先的日线快补分支 |
| `data_manager.py` | `after_close_sync()` | 新增「掘金日线快补」步骤 + 分红/复权因子同步步骤 |

**关键约束**：`_tickplus_fill_small_gaps()` 改名会牵动调用方。设计上**保留原函数名不动**，在其**内部最前面**插入 gm 梯队——这样 diff 最小、回归风险最低。

### 1.5 数据流：日线增量

```
ensure_bars(plan)
  │
  ├─ [新] gm_daily_backfill(plan)
  │     对 plan 中每个 (symbol, 缺口区间):
  │       并发 fetch_daily_bars_bulk(16 workers)
  │       → 归一化 → upsert_bars_batch()
  │       → 成功数/失败数 记录
  │       → 若失败率 > 30% 或 gm 不可用 → 标记 gm 不可用，本次不重试
  │
  └─ 现有链路继续（tickplus→tdx→akshare），只补 gm 没补上的缺口
```

`plan_bars()` 已有 `end` 语义（缺口区间），掘金支持精确区间 → **无需拉全历史再裁剪**，这是相对 akshare 的核心优势。

### 1.6 数据流：分红与复权因子

```
after_close_sync()
  │
  ├─ [新] gm_update_dividends(etf_symbols)
  │     对库内 ETF 列表，逐标的 fetch_dividends()（并发 16）
  │     → 写 etf_dividend 表（除息日 + 每股分红）
  │     → 与现有 etf_dividend_map() 的「累计分红」口径对齐策略：
  │       掘金给的是「单次每股分红」，库内是「累计分红」
  │       → 需按日期升序累加换算
  │
  └─ [新] gm_update_adj_factors()
        fetch_adj_factors() 一次取全市场 10387 条（实测 1.6s）
        → 写 gm_adj_factor 表
        → 用途：为 ETF 份额折算提供权威校验，
          替代 data_store._adjust_fund_splits 的启发式兜底
```

**分红口径换算细节**：
- 掘金 `GetDividends` 返回：`cash_div`（单次每股分红，元）+ `created_at`（除息日 epoch）
- 库内 `etf_dividend` 表：`cum_div`（**自成立以来累计**分红）
- 换算：同一 symbol 的分红按 `created_at` 升序累加 → 得 `cum_div`
- `created_at` 同样需 `+8h` 换算（实测：epoch 1592928000 → 2020-06-24）

**复权因子用途**：库内 `_adjust_fund_splits` 是启发式（检测单日跌幅超阈值就推断份额折算）。有了权威 `adj_factor`，可做**校验**：若 `adj_factor` 变化比例与推断的折算比例不符 → 修正。
本期定位为**校验与告警**，不改变现有推断逻辑（避免影响既有回测）。

## 2. 接口契约

### 2.1 `gm_source` 对外契约

```python
GM_AVAILABLE: bool          # GM_TOKEN 存在且非空

def fetch_daily_bars_bulk(
    symbols: list[str],        # 项目符号: sh600519
    kind: str,                 # "stock" | "etf"
    start: str,                # "2026-12-01"
    end: str,                  # "2026-12-02"
    workers: int = 16,
) -> list[dict]:
    """
    返回 [{symbol, date, open, high, low, close, volume, amount}, ...]
    失败标的直接跳过（不抛异常），由调用方按"缺失"判断是否降级。
    """

def fetch_dividends(symbol: str, start: str, end: str) -> list[dict]:
    """返回 [{date, cash_div}, ...]，按日期升序；无分红返回 []"""

def fetch_adj_factors() -> dict[str, float]:
    """返回 {项目符号: adj_factor}，全市场一次"""

def fetch_trading_dates(exchange: str, start: str, end: str) -> list[str]:
    """返回 ['2026-12-01', ...]"""
```

**返回 dict 的字段名与库内 `daily_bar` 列名一致**，减少映射层。

### 2.2 归一化规则（核心实现细节）

| 步骤 | 规则 |
|---|---|
| symbol 入 | `sh600519` → `SHSE.600519`；`sz300750` → `SZSE.300750` |
| symbol 出 | `SHSE.600519` → `sh600519`（小写交易所前缀） |
| adjust | `stock` → `1`；`etf` → `0` |
| date | `datetime.utcfromtimestamp(epoch + 8*3600).strftime("%Y-%m-%d")` |
| volume | 掘金已是「股/份」，**直接用，不乘 100** |
| amount | 掘金已是「元」，直接用 |
| close 等 | 浮点直取，不做四舍五入（库内同为 float） |

**时间戳实现注意**：`utcfromtimestamp` 在 Python 3.13 有 DeprecationWarning，应改用：
```python
datetime.fromtimestamp(epoch + 8 * 3600, tz=timezone.utc).strftime("%Y-%m-%d")
```
（注意：这里 `epoch+8h` 本身已是"北京时间 00:00 对应的 UTC 时刻"，所以直接按 UTC 格式化即可。）

### 2.3 异常与降级语义

| 场景 | 表现 | 处理 |
|---|---|---|
| `GM_TOKEN` 未配置 | `available()` → False | 整层跳过，直接走现有链路 |
| 网络不可达 / 主机拒绝 | gRPC `UNAVAILABLE` | 切备用 host；仍失败 → 抛 `SourceError` |
| 鉴权失败 | `UNAUTHENTICATED: [GADMIN] 鉴权失败` | 抛 `SourceError`（**不重试**，重试无意义） |
| 参数非法 | `INVALID_ARGUMENT` | 抛 `SourceError`（不重试） |
| 单标的返回 0 根 | 空列表 | **视为失败**（静默空是最危险的坑）→ 该标的计失败 |
| 单标的超时 | `DEADLINE_EXCEEDED` | 重试 1 次后失败 |
| 部分标的失败 | 混合 | 不影响其他标的；失败数 > 30% 判定源异常 → 整层降级 |

**重试策略**：仅对 `UNAVAILABLE` / `DEADLINE_EXCEEDED` / `RESOURCE_EXHAUSTED` 重试，指数退避 `0.5s → 1s → 2s`，最多 3 次。

### 2.4 配置项（全部外置，D1 要求）

| 配置 | 环境变量 | 默认 | 说明 |
|---|---|---|---|
| token | `GM_TOKEN` | 空 | 空则不启用 |
| 主/备 host | `GM_HOSTS` | `47.106.123.34:7521,112.74.194.96:7071` | 逗号分隔 |
| 并发 | `GM_CONCURRENCY` | 16 | |
| 单标的超时 | `GM_TIMEOUT` | 30（秒） | |
| 启用开关 | `GM_ENABLED` | `1` | `0` 可一键关闭 |

## 3. 存储设计

### 3.1 新增表 `gm_adj_factor`

```sql
CREATE TABLE IF NOT EXISTS gm_adj_factor (
    symbol      TEXT NOT NULL,      -- 项目符号: sh600519
    adj_factor  REAL,               -- 掘金权威复权因子
    sec_type    INTEGER,            -- 1=股票 2=ETF 3=指数 7=可转债 8=其它
    updated_at  TEXT,
    PRIMARY KEY (symbol)
);
```

**为何单独建表而不塞进 `daily_bar`**：`adj_factor` 是**标的级快照**（当前值），不是**时序数据**；塞进 `daily_bar` 会造成 5400 标的 × 5000 天 = 2700 万行的巨大膨胀且无意义。

### 3.2 现有表复用

| 表 | 用途 | 改动 |
|---|---|---|
| `daily_bar` | 日线 | 无结构改动（字段已兼容） |
| `dividend` | 个股分红（报告期口径） | 掘金给的是**除息日**口径，字段不完全匹配 → **本期不写入此表** |
| `etf_dividend` | ETF 分红（除息日 + 累计分红） | 掘金数据写入此表（口径转换见 §1.6） |

**说明**：`dividend` 表是「报告期 20241231」口径，`etf_dividend` 是「除息日」口径。掘金 `GetDividends` 的 `created_at` 是**除息日**，因此只映射到 `etf_dividend`；个股分红表本期不动（避免口径污染）。

### 3.3 `data_coverage` 无 source 列

现有 `data_coverage(symbol, start_date, end_date, rows, updated_at)` 不记录来源。本次**不加列**（避免 schema 变更影响既有查询），改为在 `gm_update_daily` 内自行维护「本次 gm 覆盖到的区间」，逻辑与现有 `tickplus_update_daily` 一致（都是直接 update `data_coverage`）。

## 4. 依赖与部署

### 4.1 依赖变更

| 文件 | 变更 |
|---|---|
| `requirements.txt` | 新增 `grpcio>=1.60`（**不新增 gm，不新增 grpcio-tools**） |
| `Dockerfile` | 新增 `COPY gm_source.py .`、`COPY gm_proto ./gm_proto` |
| `deploy_update.py` | `FILES` 清单新增 `gm_source.py`、`gm_proto/__init__.py`、`gm_proto/history_pb2.py`、`gm_proto/data_pb2.py`、`gm_proto/fundamental_pb2.py`、`gm_proto/history_pb2_grpc.py` 等 |
| `docker-compose.yml` | `environment` 新增 `GM_TOKEN: ${GM_TOKEN:-}` |
| `.env`（本地，不入库） | 新增 `GM_TOKEN=fd70...b53` |

**protobuf 版本**：只装 `grpcio` 不装 `gm` → protobuf 仍为 7.x → 与 streamlit 兼容。生成的 pb 代码需用与运行时兼容的 protoc 版本（`grpcio-tools` 自带），生成后产物入库。

**依赖版本锁定**：`requirements.txt` 中 `grpcio` 需锁定具体版本（当前环境实测 1.76.0）。

### 4.2 容器内验证顺序

```
1. pip install -r requirements.txt      # 含 grpcio
2. pip check                          # 必须 "No broken requirements found."
3. python -c "import gm_source"        # pb 导入正常
4. python -c "import google.protobuf; print(version)"   # 仍 5.26+ 
5. gm_source.available()               # True（token 已注入）
6. 单标的取数 vs 库内同日值比对       # 必须逐位一致
```

## 5. 异常处理与可观测性

### 5.1 日志

- 统一前缀 `gm_source:`，便于过滤。
- **token 绝不进日志**（鉴权失败时服务端会回显 token 片段 → 必须脱敏为 `token=***`）。
- 每次批量任务输出一行汇总：`标的数/成功数/失败数/耗时秒/失败原因分布`。

### 5.2 健康与告警

- 连续 3 个交易日 gm 层成功率为 0 → 视为源失效，自动停用（写 `app_settings` 或内存标志），避免每天浪费 worker 时限。
- 该状态在 Streamlit 界面可见（供 `data_manager` 或运维页读取）。

## 6. 关键设计决策与理由

| # | 决策 | 理由 | 放弃的替代方案 |
|---|---|---|---|
| DD1 | 自己生成 pb，不用 gm 包 | gm 依赖 `protobuf<4`，与 streamlit `>=5.26.1` 硬冲突；装 gm 会毁容器 | `pip install gm --no-deps`（纯 Python protobuf 性能差 + 部分接口报 `label` 属性错） |
| DD2 | 独立 `gm_update_daily()` 函数，不改 `download_one` | 现有逐只路径拉全历史再裁剪，不适合增量；掘金支持精确区间 | 把掘金塞进 `download_one`（要改 ak 源语义，回归面大） |
| DD3 | 在 `_tickplus_fill_small_gaps` 内部插梯队，不改函数名 | diff 最小、回归风险最低 | 重命名函数（牵动多调用方） |
| DD4 | 并发 16 而非 32/64 | 实测 64 稳定，但 NAS 资源留给 streamlit；16 已达 12.5 只/秒 | 64 并发（收益边际、风险上升） |
| DD5 | 单标的请求，不用批量 symbols | 实测批量 50 只 → 33.1s 且只回 33 标的（**服务端有上限且丢标的**） | 批量请求（数据不完整） |
| DD6 | `adj_factor` 单独建表 | 标的级快照非时序数据 | 塞 `daily_bar`（2700 万行膨胀） |
| DD7 | 分红只写 `etf_dividend` | 掘金是除息日口径，与 `dividend` 表的报告期口径不同 | 强写 `dividend`（口径污染） |
| DD8 | `adj_factor` 本期只做校验告警，不改 `_adjust_fund_splits` | 改了会影响既有回测结果，违反 D2「历史不动、结论一致」 | 直接替换推断逻辑（有回测回归风险） |
| DD9 | 只做日常增量，不回补历史 | 用户 D2 决策；保证既有回测结论逐日一致 | 一次性回补 2020 起点（样本变长→结论变） |

## 7. 测试设计

| 测试文件 | 覆盖 |
|---|---|
| `tests/test_gm_source.py` | 符号映射、adjust 选择、时间戳换算、字段归一、错误映射、空结果视为失败、重试策略、host 切换、token 脱敏 |
| `tests/test_gm_integration.py` | 打真实云端（可用 `GM_LIVE=1` 开关，默认跳过）：单标的取数与库内比对、adj_factor 全市场取数 |
| `tests/test_data_store_gm.py` | `gm_update_daily` 落库、`gm_adj_factor` 建表与写入、分红「单次→累计」换算 |

**mock 边界**：`gm_source` 内部 `_call_host()` 是唯一网络出口，单测 mock 它即可覆盖全部业务逻辑。

## 8. 与既有约束的一致性检查

| 项目规则 | 本设计是否遵守 |
|---|---|
| 「低买高卖」业务原则 | ✅ 完全不涉及策略/选品/仓位逻辑 |
| 建仓确认四重门槛 | ✅ 不涉及 |
| 持仓数语义 | ✅ 不涉及 |
| 测试命令 `discover -s tests` | ✅ 新测试放 `tests/`，纳入 discover |
| PowerShell `;` 分隔 | ✅ |
| 新模块入 Dockerfile + deploy_update 清单 | ✅ 见 §4.1 |
| 凭据只存 `.env`，不入库 | ✅ `GM_TOKEN` 走环境变量 |
| 日志脱敏 | ✅ 见 §5.1 |
| 依赖版本锁定 | ✅ `grpcio` 锁版本 |
| 交付同步 GitHub + NAS | ✅ 阶段 5 末执行并报告 |
| 改代码同步改文档 | ✅ 本阶段产出 DESIGN/TASK/ACCEPTANCE/FINAL/TODO |
| 改 rules 需同步两处 | ✅ 本次不涉及 rules 改动 |

## 9. 阶段 3 待拆分的任务骨架

1. 生成 `gm_proto`（装 grpcio-tools → 从 gm proto 生成 → 校验可导入）
2. 实现 `gm_source.py` 核心（通道/鉴权/映射/归一化/异常）
3. 实现 `gm_source.py` 对外接口（bars/dividends/adj_factors/calendar）
4. `data_store.py`：`gm_adj_factor` 建表 + `gm_update_daily` + `gm_update_dividends` + `gm_update_adj_factors`
5. `data_manager.py`：接入 gm 梯队 + `after_close_sync` 新增步骤
6. 依赖与部署清单（requirements/Dockerfile/compose/deploy_update/.env）
7. 单元测试（3 个测试文件）
8. 全量回归 + 容器内实测 + NAS 部署
9. GitHub 推送
