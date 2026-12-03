# DESIGN_掘金数据源接入

> 6A 阶段 2（Architect）· 输入：`ALIGNMENT_掘金数据源接入.md` + `CONSENSUS_掘金数据源接入.md`
> 生成时间：2026-12-02 · 状态：**已实施**（阶段 5 回写见 §9「实施结果对照」）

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
│   ├── fetch_daily_bars_bulk(symbols, kind, start, end, workers=None) -> list[dict]  # 并发
│   ├── fetch_dividends(symbol, start="", end="") -> list[dict]
│   ├── fetch_adj_factors(exchanges=None) -> dict[str, float]   # 全市场一次
│   ├── fetch_instruments(exchanges=None) -> list[dict]
│   └── fetch_trading_dates(exchange, start, end) -> list[str]
└── 异常
    └── SourceError（复用项目既有异常语义，与 htbr_source 一致）
```

### 1.3 协议层生成：`gm_proto/`（**实施中方案变更，见下方「方案变更记录」**）

**不安装 gm 包**，也**不安装 grpcio-tools**，改为「内嵌描述符字节 + 运行时动态构建消息类」，
避免 `protobuf<4` 与 streamlit `protobuf>=5.26.1` 的冲突，且跨 protobuf 版本通用。

#### 1.3.1 原始方案（已被推翻）

用 `grpcio-tools` 从 gm 官方 `.proto` 重新生成 `_pb2.py`。**推翻原因**（实施中实测）：

- gm 的 wheel 包内**不含 `.proto` 源文件**，只有旧式预生成的 `_pb2.py`
  （`_descriptor.FileDescriptor(...)` 构造式），与 protobuf 4+ 的
  `AddSerializedFile` 机制不兼容 → 无法直接复用。
- 官方 `.proto` 源需另行获取，版本与 wheel 内实现可能不一致。
- `grpcio-tools` 会把 protobuf 钉到 4.x/5.x 区间，与容器内 streamlit 要求的
  `protobuf>=5.26.1,<8` 存在二次冲突风险。

#### 1.3.2 最终方案（已实施并验证）

```
gm_proto/
├── __init__.py      # DescriptorPool 动态构建 + 消息类导出
└── descriptors.py   # base64 内嵌 5 个 proto 的 FileDescriptorProto.serialized_pb
```

流程：

1. **一次性抽取**（生成期，本地执行，不入库依赖）：
   以 `PROTOCOL_BUFFERS_PYTHON_IMPLEMENTATION=python` 从 gm wheel 的 `_pb2.py` 中
   逐个取出 `DESCRIPTOR.serialized_pb` 字节 → base64 内嵌进 `descriptors.py`。
   （纯 python 实现可绕过 protobuf 版本对 `_descriptor` 构造式的限制。）
2. **运行时构建**：
   `descriptor_pool.DescriptorPool()` → 注入 `timestamp.proto`（`timestamp_pb2.DESCRIPTOR`）
   + 5 个内嵌 proto（按依赖顺序：tradetime → common → history → data → fundamental）
   → `message_factory.GetMessageClass(pool.FindMessageTypeByName(full_name))`。
   protobuf 3.x 走 `MessageFactory(pool).GetPrototype(desc)` 兜底。
3. **gRPC 调用**：不走 `*_pb2_grpc` 桩，用 `channel.unary_unary("/包.服务/方法")` 通用调用，
   `request_serializer=lambda m: m.SerializeToString()`（**必须是包装函数**，
   否则 protobuf 3.20.3 的绑定方法会被 grpc 当作 unbound 再塞一个 message → 参数数量错误）。

**需要的 5 组 proto**：

| proto | 用途 | 关键 message |
|---|---|---|
| `tradetime.proto` | 交易时间结构 | `TradingTime`（被 common 依赖） |
| `common.proto` | 公共结构 | `InstrumentInfo` 等 |
| `history.proto` | 日线 | `GetHistoryBarsReq` |
| `data.proto` | 日线/分红/合约响应 | `Bars`、`Dividend`、`Dividends`、`Instrument`、`Instruments` |
| `fundamental.proto` | 分红/合约/日历 | `GetDividendsReq`、`GetInstrumentsReq`、`GetTradingDatesReq`/`Rsp` |

**依赖**：`grpcio`（必需，已锁 `1.76.0`）+ `protobuf>=5.26.1,<8`。
**不引入** `gm`、`grpcio-tools`。

### 1.4 与现有代码的接入点（实际实施版）

| 文件 | 函数 | 实际改动 |
|---|---|---|
| `data_store.py` | 新增 `gm_update_bars(symbols, kind, start, end)` | **精确区间**按标的取数 → 只写库内缺失行 → `upsert_bars_batch` + `coverage_set_batch`；返回 `{symbol: 写入行数}` |
| `data_store.py` | 新增 `gm_update_daily(date, kind, only=None)` | 单日补数（与 `tickplus_update_daily` 同签名语义） |
| `data_store.py` | 新增 `gm_update_dividends(symbols)` | 写 `etf_dividend`（单次→累计换算）+ `etf_dividend_sync` 留痕 |
| `data_store.py` | 新增 `gm_update_adj_factors()` / `gm_adj_factor_map()` | 写新表 `gm_adj_factor` |
| `data_store.py` | 新增 `find_bar_holes(kind, trading_days)` | 检测库内「**中间空洞**」（覆盖率索引表达不了的缺日） |
| `data_store.py` | `init_db()` | 新增 `gm_adj_factor` 建表 |
| `data_manager.py` | 新增 `_gm_fill_gaps(plan)` | **独立 gm 梯队**，不塞进 `_tickplus_fill_small_gaps` 内部（见下方变更记录 CH-2） |
| `data_manager.py` | 新增 `_gm_fill_holes(kind, days)` / `gm_fill_holes_recent(window=30)` | 中间空洞修补（只修最近 30 个交易日） |
| `data_manager.py` | `ensure_bars()` | 梯队顺序：gm → 重规划 → `_tickplus_fill_small_gaps` → 重规划 → 原逐只路径 |
| `data_manager.py` | `after_close_sync()` | 新增 `gm_extras_sync()`（分红 + 复权因子）与 `gm_fill_holes_recent()` 两步 |
| `data_manager.py` | `_tickplus_fill_small_gaps()` | **函数名与签名完全不变**（红线） |

**关键约束**：`_tickplus_fill_small_gaps()` 函数名与签名不动 → 现有调用方零改动。

### 1.5 数据流：日线增量（实际实施版）

```
ensure_bars(symbols, start, end)
  │
  ├─ plan_bars() 算缺口
  │
  ├─ [新] _gm_fill_gaps(plan)          ← 梯队 1：掘金主源（精确区间）
  │     按 kind 分组（个股 adjust=1 / ETF adjust=0）→ 16 并发单标的请求
  │     → 只写库内缺失的 (symbol, date) → upsert_bars_batch + coverage_set_batch
  │     → 未补上的缺口原样交回 plan（自动降级）
  │
  ├─ 重规划（coverage 已前移）
  │
  ├─ _tickplus_fill_small_gaps()       ← 梯队 2/3：TickPlus → 通达信（函数名与签名不变）
  │
  ├─ 重规划
  │
  └─ 原逐只 akshare 路径                ← 最终兜底
```

**降级顺序**：掘金 → TickPlus → 通达信 → akshare 逐只。
gm 支持**精确区间**（`start_time`/`end_time`），无需拉全历史再裁剪，
因此不受「缺口 ≤12 个交易日」限制 —— 这是相对 akshare 逐只路径的核心优势。

### 1.5.1 中间空洞修补（实施中新增能力，CH-3）

覆盖率索引 `data_coverage` 只表达**首尾区间**，表达不了「中间缺某几天」。
实测库内 ETF 有 **2984 个空洞格子（1649 只标的）**——多为新浪 ETF 当天未出，
会让均线/动量算错。

```
after_close_sync()
  └─ gm_fill_holes_recent(window=30)
       └─ find_bar_holes(kind, 最近30个交易日)
            → 按 MIN/MAX(date) 界定 span, 只认 first < x < last 的缺失日
              (上市前/退市后不算洞)
            → 按「缺失日期集合」分组 → gm 精确区间取数 → 只写缺口
```

只修最近 30 个交易日（D2「历史不动」），不回补全历史。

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

def fetch_dividends(symbol: str, start: str = "", end: str = "") -> list[dict]:
    """返回 [{date, cash_div}, ...]，按日期升序；无分红返回 []
    注: 服务端不带 start_date/end_date 时返回空, 故内部给默认区间 1990~2099
    """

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
| volume | 掘金已是「股/份」，**直接用，不乘 100**；取整消除 float32 噪声 |
| amount | 掘金已是「元」，直接用；取 2 位小数 |
| close 等 | 掘金用 float32 存储（1446.43994140625），**取 3 位小数**消除噪声 → 与库内（股票 2 位 / ETF 3 位）逐位一致 |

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
| `requirements.txt` | 新增 `grpcio==1.76.0`、`protobuf>=5.26.1,<8`（**不新增 gm，不新增 grpcio-tools**） |
| `Dockerfile` | 新增 `COPY gm_source.py .`、`COPY gm_proto ./gm_proto` |
| `deploy_update.py` | `FILES` 清单新增 `gm_source.py`、`gm_proto/__init__.py`、`gm_proto/descriptors.py`；`ENV_KEYS` 新增 `GM_TOKEN` |
| `docker-compose.yml` | `environment` 新增 `GM_TOKEN`/`GM_ENABLED`/`GM_HOSTS`/`GM_CONCURRENCY`/`GM_TIMEOUT` |
| `.env`（本地，不入库） | 新增 `GM_TOKEN=fd70...b53`（已用 `git check-ignore -v .env` 确认被忽略） |

**protobuf 版本**：容器内实测 protobuf = **7.36.2**，本地 = **3.20.3**。
内嵌描述符字节 + `DescriptorPool` 动态构建的方案在两个版本下均验证通过。
`pip check` → "No broken requirements found."。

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
| DD1 | 内嵌描述符字节 + 动态构建消息类，不用 gm 包也不用 grpcio-tools | gm 依赖 `protobuf<4`，与 streamlit `>=5.26.1` 硬冲突；且 gm wheel 无 `.proto` 源文件、旧式 `_pb2` 与 protobuf 4+ 不兼容 | `pip install gm --no-deps`（纯 Python protobuf 性能差 + 部分接口报 `label` 属性错）；`grpcio-tools` 重新生成（需另取 `.proto` 源，版本易漂移） |
| DD2 | 独立 `gm_update_daily()` 函数，不改 `download_one` | 现有逐只路径拉全历史再裁剪，不适合增量；掘金支持精确区间 | 把掘金塞进 `download_one`（要改 ak 源语义，回归面大） |
| DD3 | 在 `_tickplus_fill_small_gaps` 内部插梯队，不改函数名 | diff 最小、回归风险最低 | 重命名函数（牵动多调用方） |
| DD4 | 并发 16 而非 32/64 | 实测 64 稳定，但 NAS 资源留给 streamlit；16 已达 12.5 只/秒 | 64 并发（收益边际、风险上升） |
| DD5 | 单标的请求，不用批量 symbols | 实测批量 50 只 → 33.1s 且只回 33 标的（**服务端有上限且丢标的**） | 批量请求（数据不完整） |
| DD6 | `adj_factor` 单独建表 | 标的级快照非时序数据 | 塞 `daily_bar`（2700 万行膨胀） |
| DD7 | 分红只写 `etf_dividend` | 掘金是除息日口径，与 `dividend` 表的报告期口径不同 | 强写 `dividend`（口径污染） |
| DD8 | `adj_factor` 本期只做校验告警，不改 `_adjust_fund_splits` | 改了会影响既有回测结果，违反 D2「历史不动、结论一致」 | 直接替换推断逻辑（有回测回归风险） |
| DD9 | 只做日常增量，不回补历史 | 用户 D2 决策；保证既有回测结论逐日一致 | 一次性回补 2020 起点（样本变长→结论变） |

## 7. 测试设计（实际实施版）

| 测试文件 | 覆盖 | 用例数 |
|---|---|---|
| `tests/test_gm_source.py` | 符号映射、复权口径、时间戳、归一化、脱敏、`available()`、metadata 格式、重试与 host 切换、`fetch_daily_bars`/`bulk`/`dividends`/`adj_factors`/`trading_dates` | 34 |
| `tests/test_gm_store.py` | 建表、`gm_update_bars` 写入/异常/覆盖索引、**只写缺口（D2 红线）**、`gm_update_dividends` 累加口径、`gm_update_adj_factors` 幂等、`find_bar_holes`（中间洞/无洞/上市前不算/kind 隔离）、`_gm_fill_holes` 分组、`_split_kind`、`_gm_fill_gaps` 剩余缺口 | 15 |
| `tests/test_tickplus_backfill.py`（修改） | 既有测试补 `mock.patch.object(dm, "_gm_fill_gaps", ...)`，避免新梯队在单测中真实联网 | 既有 |

全量：`py -3.13 -X utf8 -m unittest discover -s tests` → **Ran 402 tests, OK**。

**mock 边界**：`gm_source._call_with_retry()` 是唯一网络出口，单测 mock 它即可覆盖全部业务逻辑。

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

## 9. 实施结果对照（阶段 5 回写）

| 原设计 | 实际实施 | 状态 |
|---|---|---|
| `grpcio-tools` 生成 `_pb2.py` | 内嵌描述符字节 + `DescriptorPool` 动态构建 | **变更**（见 §1.3.2，CH-1） |
| gm 梯队插入 `_tickplus_fill_small_gaps` 内部 | 独立 `_gm_fill_gaps` 梯队，插在 `ensure_bars` 中 `_tickplus_fill_small_gaps` **之前** | **变更**（CH-2） |
| 无「中间空洞」概念 | 新增 `find_bar_holes` + `gm_fill_holes_recent` | **新增**（CH-3） |
| `gm_update_daily` 为唯一入口 | 拆为 `gm_update_bars`（区间）+ `gm_update_daily`（单日薄封装） | 调整（CH-4） |
| 分红只写 `etf_dividend` | 写 `etf_dividend` + `etf_dividend_sync`（无分红也留痕） | 扩展（CH-5） |
| `fetch_dividends(symbol, start, end)` 必传区间 | 内部给默认值 `1990-01-01`~`2099-12-31` | 兼容（服务端不带区间返回空） |
| `fetch_adj_factors()` 全市场一次 | 支持 `exchanges` 参数，默认沪深北三所 | 扩展 |
| `adj_factor` 只做校验告警 | 同左（**不改** `_adjust_fund_splits`），另过滤 `adj_factor=0` | 一致 + 修正 |
| 逐只 `GetDividends`（1681 次请求） | 改批量 `GetDividendsSnapshot` 一次全量（约 0.3s），独立新鲜度表 `gm_dividend_sync` | **遗留项 3 已闭环**（CH-6） |
| 分红直接覆盖写 `etf_dividend` | `_merge_div_events` **只补不覆盖**（库内已有日期原值绝不动，新日期按运行累计续写） | **遗留项 2 前置**（CH-7） |
| `adj_factor` 接入折算校验 | 实现为 `gm_split_check()`：权威 `share_ratio` 事件 vs 启发式价格比，告警落 `gm_split_alert` + 页面 expander | **遗留项 2 已闭环**（CH-8，DD8：不改推断逻辑） |

### 变更记录

| # | 变更 | 原因 | 影响 |
|---|---|---|---|
| CH-1 | 协议层改为内嵌描述符字节 + 动态构建 | gm wheel 无 `.proto` 源文件，旧式 `_pb2` 与 protobuf 4+ 不兼容 | 不引入 grpcio-tools；跨 protobuf 3.20/7.36 通用 |
| CH-2 | gm 梯队独立于 `_tickplus_fill_small_gaps` | gm 是**主源**而非「小缺口补丁」，逻辑层级不同；gm 不受 ≤12 交易日限制 | `_tickplus_fill_small_gaps` 名与签名不变（红线达成） |
| CH-3 | 新增中间空洞检测与修补 | 覆盖率索引表达不了「中间缺几天」，库内实测 2984 格 | 提升均线/动量计算正确性 |
| CH-4 | `gm_update_bars` 为主、`gm_update_daily` 为薄封装 | 区间取数是 gm 的核心优势，单日只是特例 | 无 |
| CH-5 | 分红同步留痕表 | 无分红 ETF 每天重复请求 | 减少无效调用 |
| CH-6 | 分红同步改批量 `GetDividendsSnapshot` + 独立 `gm_dividend_sync` 新鲜度 | 遗留项 3：逐只 1681 次请求耗时；不能写新浪 `etf_dividend_sync`（会把其 30 天过滤「喂饱」导致新浪永久跳过） | 全库拉取约 0.3s，每日全量、不做增量窗口 |
| CH-7 | 分红合并改「只补不覆盖」`_merge_div_events` | 用户拍板：补进 `etf_dividend` 但不覆盖已有记录（新浪口径的 1120 行 cum 基准必须保住） | 实测合并 0 改写、93 只新增 378 行、合并后非单调 0 行；`BACKTEST_LOGIC_VERSION` 22→23 |
| CH-8 | 折算校验实现用权威 `share_ratio` 事件而非 `adj_factor` | share_ratio 是事件级直接权威值；adj_factor 为全市场快照、时序化属 P2-5 | 告警落 `gm_split_alert`，`_adjust_fund_splits` 推断逻辑零改动（DD8） |

### A/B 回测口径验证（遗留项 2 的前置要求，2026-12-03）

- **容器全量回测 A/B**（NAS，`use_strategy_class=True`）：补库前后指标**逐位相同**
  （total_return=56.763486 / sharpe=0.9837587 / max_drawdown=-19.779272 / calmar=0.8540720）。
  原因：NAS 库 `etf_dividend` 已含全部掘金权威事件（`GM事件日缺库行=0`），合并新增 0 行 → 指纹不变 → 缓存命中同一结果。
- **完整性对账（排除批量截断）**：本地同宇宙（1664 只）拉取 = 1107 事件/278 标的/176 折算，与容器**完全一致**；
  放宽到日线全量 ETF 宇宙（2174 只）= 2954/484/721 ≈ 历史 dump 的 2976/489/721 → 差异纯属宇宙宽度
  （多出的 511 只为 LOF/封基 sz16/sh501/sh52，不在东财选品宇宙 `get_etf_codes` 内）。
- **因子级 A/B（本地库有真实缺口时）**：本地库 742 行 vs 掘金权威 1120 行 → 合并新增 378 行/93 只，
  **52 只标的复权因子收盘价发生实质变化**（如 sh511130 最大差 3.369）→ 证明「有缺口时补库确实改变回测口径」，
  而生产 NAS 库已无缺口 → 结论不变成立且非偶然。
