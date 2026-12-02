# DESIGN · 策略编辑器

> 依据 [CONSENSUS_策略编辑器.md](./CONSENSUS_策略编辑器.md)。架构 / 模块 / 接口契约 / 数据流 / 异常策略。

---

## 1. 总体架构

```
┌────────────────────────── 浏览器 (策略实验室页) ┌───────────────────────────┐
│  编辑器 (streamlit_ace/text_area 降级)          │ 新建模拟账户: 策略下拉+参数表单 │
│  保存/另存/删除 · 验证并回测 · DATA_NEEDS 缺口报告  │ (含自定义策略)              │
└──────────────┬─────────────────────────────────┴────────────┬──────────────┘
               │ 读写 (经模块函数)                             │ create_account
               ▼                                              ▼
      custom_strategy.py  ◄──────────────────────►  paper_trading.py
      ┌─────────────────────┐                      ┌──────────────────────────┐
      │ CRUD (custom_strategy│                      │ _tick_custom():          │
      │   表) · load() 加载   │                      │  on_tick (交易时段节拍)    │
      │  · exec+超时隔离      │                      │  on_bar  (每日一次)        │
      │  · 契约校验 · 同步NAS  │                      │  SignalEvent→既有撮合函数  │
      └──────┬──────────────┘                      └────────────┬─────────────┘
             │ 缺口计算 (复用 plan_bars/覆盖率)                    │ 推进节拍
             ▼                                                  ▼
      data_manager ──► data_task 队列 ◄──────────── update_worker (既有线程)
                                     Worker 消费补数
      backtest_engine (run_backtest_auto, 指纹含 code SHA1)
```

**分层原则**：策略代码永远只是"信号生产者"；数据、撮合、成本、风控全在平台层。

## 2. 模块划分

| 模块 | 改动 | 职责 |
|---|---|---|
| `custom_strategy.py` | **新建** | 策略表 CRUD、加载（exec + 线程超时）、契约校验（函数式/类式识别）、DATA_NEEDS 缺口检查与排队、NAS 同步推送、版本管理 |
| `data_store.py` | 小改 | `init_db` 增表 `custom_strategy` |
| `backtest_engine.py` | 不改逻辑 | 复用 `run_backtest(use_strategy_class=True)` / `FunctionStrategyAdapter`；仅确认 `bt_cache_key` 输入加 code SHA1（在调用方拼参即可，不动引擎） |
| `paper_trading.py` | 中改 | `ALL_STRATEGIES` 放行 `custom:` 前缀策略；`_tick_locked` 分发新增 `_tick_custom`；新 tick 路径把 SignalEvent 映射到 `_buy/_sell/_rebalance_to_target` |
| `streamlit_app.py` | 中改 | `FLAT_NAV` 注册「🧩 策略实验室」页（重写 author 分支）；新建账户下拉合并自定义策略 + 参数表单；删除旧 author 代码与 `STRATEGIES["__custom__"]` 污染写法 |
| `docs/05-strategy-api.md` | **新建** | 帮助文档 |
| `Dockerfile` / `deploy_update.py` | 小改 | 逐文件 COPY 加 `custom_strategy.py`；FILES 列表同步 |

## 3. 数据模型

```sql
CREATE TABLE IF NOT EXISTS custom_strategy (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    name        TEXT NOT NULL UNIQUE,        -- 策略名, 也是账户下拉显示名
    kind        TEXT NOT NULL,               -- 'func' | 'class'
    code        TEXT NOT NULL,               -- 源码全文
    params      TEXT,                        -- JSON: 参数默认值 (类式取 cls.params, 函数式取函数签名)
    data_needs  TEXT,                        -- JSON: DATA_NEEDS 声明
    version     INTEGER NOT NULL DEFAULT 1,  -- 每次保存 +1
    created_at  TEXT, updated_at TEXT
);
-- 账户引用: paper_account.strategy 存 'custom:<id>'，params 内记录 used_version 供溯源
```

## 4. 接口契约

### 4.1 策略作者可见 API（写入帮助文档）

```python
# 函数式
def select(snap: dict, **params) -> list[str]: ...

# 类式
from backtest_engine import BaseStrategy, SignalEvent
class MyStrategy(BaseStrategy):
    name = "我的策略"
    params = {"top_n": 3, "stop_loss": 0.08}          # Q3: 表单来源
    DATA_NEEDS = {"datasets": ["daily_bar", "fundamental"],
                  "lookback_days": 300}               # Q5: 显式声明, 可省略(=平台标准)
    def on_bar(self, event) -> SignalEvent | None: ...    # 日线: event.snapshot/bars
    def on_tick(self, event) -> SignalEvent | None: ...   # 可选; 盘中: 实时价/持仓
```

**TickEvent（新增，仅模拟推进时有）**：`{date, now, snapshot(最新日线截面), prices:{code:实时价}, positions:[{code,qty,price,cost}]}` —— 策略只读。
**回测边界**：回测引擎只调 `on_bar`；`on_tick` 仅在模拟实盘推进中调用（CONSENSUS 2.2）。

### 4.2 custom_strategy.py 函数式接口

```python
list_strategies() -> list[dict]                 # 列表 (不含 code 正文可选)
save_strategy(name, kind, code) -> dict         # 校验→exec→契约校验→upsert→version+1→推送NAS
delete_strategy(name) -> dict                   # 有活跃账户引用 → 拒绝并报 N 个账户
load_callable(name) -> (fn_or_cls, meta)        # exec+超时; 返回可调用对象
check_data_needs(name_or_code) -> dict          # {ok, gaps:[{dataset, need, have, action}]}
report_to_tasks(gaps) -> int                    # 缺口→data_task (复用 plan_bars 等)
sync_to_nas(name) -> dict                       # SSH 推送单行 JSON 到 NAS DB (deploy_libs 复用)
```

### 4.3 paper_trading 推进契约

```python
def _tick_custom(conn, acc, ts, intraday: bool) -> bool
# strategy = "custom:<id>" → custom_strategy.load_callable (带节流缓存: version 变更才重载)
# intraday=True (交易时段, RT 节拍): 仅当策略定义了 on_tick → 构造 TickEvent → on_tick
# intraday=False (每日一次): 构造日线 MarketBarEvent → on_bar
# SignalEvent → buys: 走既有 _rebalance_to_target/_buy; sells: _sell (原因取 sell_reasons)
# 全程 try/except + rollback, 异常写 last_tick_msg, 不影响其他账户
```

`session_gate` 对 `custom:` 策略沿用现有四类判定；`INTRADAY_STRATEGIES` 判定扩展为"名字在内置盘中集 **或** 自定义策略实现了 on_tick"。

## 5. 数据流

1. **保存**：编辑器 → `save_strategy`（语法+契约校验，失败留在编辑器报错）→ upsert → `sync_to_nas`（失败仅 warning）→ 报告 DATA_NEEDS 缺口（不阻塞）。
2. **回测**：`check_data_needs` → 有缺口 `report_to_tasks` 并提示"补数中，完成后点重跑" → `run_backtest_auto(feat, cls实例或fn, params, bt_key含SHA1(code))`。
3. **建账户**：下拉含 `custom:<id>` → 参数表单（来自 params 声明）→ `create_account` 白名单放行 → 建账户前跑 `check_data_needs`，缺口排队。
4. **模拟推进**：worker 既有 60s 模拟线程 → `_tick_locked` 分发 `_tick_custom` → on_tick/on_bar → 信号 → 既有撮合 → 成交流水。**频率 = 数据到达速度 = 实时快照 60s 节拍**（Q4b）。

## 6. 异常策略

| 场景 | 处理 |
|---|---|
| 语法/契约错误 | 保存与验证时捕获，报错定位到行号，不入库 |
| exec / on_bar / on_tick 超时（默认 120s，推进路径 30s） | 线程 + join(timeout)；超时报错跳过本轮，策略标记"运行异常" |
| 策略抛任意异常 | 捕获 → `last_tick_msg` / 回测页面显示；单账户回滚，平台与其他账户无感 |
| NAS 推送失败 | 本地保存成功 + 页面黄字告警 + 手动重推按钮 |
| 删除被账户引用 | 拒绝，列出引用账户数 |
| DATA_NEEDS 声明未知数据集 | 保存时报「数据源不支持: xxx」（白名单校验 datasets 字段） |
| 缓存污染 | bt_cache_key 输入 = 既有参数 + `sha1(code)[:12]` + version |

## 7. 安全（本地自用口径，R3）

- 允许 `import`；仅 `exec` 于受限 globals（保留 `__builtins__` 常用集 + 平台注入 `BaseStrategy/SignalEvent/np/pd`）；
- 超时与异常隔离为主；文档注明"策略代码等同本机代码，勿来路不明"；
- `STRATEGIES["__custom__"]` 全局写法删除（A5）。

## 8. 文档与交付

- `docs/05-strategy-api.md`（帮助页挂链接）；
- `docs/02-architecture.md` 表格补 custom_strategy 模块行 + 数据流补策略实验室/推进分支；
- 交付流程照旧：全量测试 → py_compile → 中文 commit → push → `deploy_update.py`（FILES 加 `custom_strategy.py`，Dockerfile 加 COPY）→ 回报双同步。
