# ALIGNMENT · 策略编辑器

> 任务：恢复并升级被隐藏的自定义策略编辑功能（`page == "author"`），支持类式策略、回测验证、接入模拟交易、**按策略需求自动补数**，并配套策略 API 帮助文档。
> 日期：2026-12-02 ｜ 状态：**待确认第 5 节疑问（Q1–Q6）后进入 CONSENSUS**

---

## 1. 项目现状（调查结论，均有代码出处）

### 1.1 策略的两套范式（均已存在于 backtest_engine.py）

| 范式 | 契约 | 现有例子 | 注册方式 |
|---|---|---|---|
| 函数式 | `select(snap: dict, **params) -> list[code]` | select_momentum / select_etf | `STRATEGIES` 字典（L1819） |
| 类式 | 继承 `BaseStrategy`，实现 `on_bar(event) -> SignalEvent` | MarketCapStrategy（L2266） | `run_backtest(..., use_strategy_class=True)`（L3480） |

- `SignalEvent` 支持 `buys / sells / rebalance_orders / sell_reasons` 四种输出（L1844-1858）。
- 事件引擎已识别"非 FunctionStrategyAdapter → 每日检查"（L3175），类式自定义策略回测路径现成。

### 1.2 策略与平台的数据接口（喂给策略的只读上下文）

- `snap`：全市场当日截面 `{code: {因子名: 值}}`，因子由 `add_factors` 统一计算：
  价量（open/close/high/low/volume/amount/pct）、均线（ma5/10/20/60、above_ma20/60、ma60_slope）、动量（ret_5/20/60/120/250）、规模（cap_yi、turnover_pct、amount_ma20）、形态（limit_up、vol_expand、max_dd_250）。
- 财务 as-of 注入：每行附 `_f`（fundamental 字典）、`_fmed`（行业中位数）、`_sel_date`（选股日）——未来函数防护由平台保证。
- `feat`：全量历史因子 DataFrame 字典（实例挂 `self.feat` 即可读历史 K 线，MarketCapStrategy 即如此）。

### 1.3 遗留的 author 页（半成品，不可直接用）

位置：streamlit_app.py L5940-6003。问题：
1. 未注册到 `FLAT_NAV`，界面不可达（用户确认：最初有意隐藏）；
2. 模板契约 `select(df)->pd.Series` 与引擎真实契约 `select(snap,**params)->list` **不符**，运行必错；
3. `exec` 后写入全局 `STRATEGIES["__custom__"]`，污染进程、刷新即丢、无法持久化；
4. 只支持函数式，不支持类式；不能接入模拟交易。

### 1.4 模拟交易的策略绑定（接入点）

- `paper_trading.create_account`：`strategy not in ALL_STRATEGIES` 直接拒绝（L90）——四类内置策略硬编码。
- 推进链路：`tick_account → _tick_locked`：GRID/REBALANCE 走专用盘中 tick；ETF策略/市值策略走 `_tick_factor`（用 `market_cap_from_params` 重建实例选股，撮合用 paper_trading 自己的 `_buy/_sell/_rebalance_to_target`）。
- **自定义策略接入模拟交易需新增一条通用推进路径**：加载用户代码 → 实例化 → 构造 `MarketBarEvent` → `on_bar` 得 `SignalEvent` → 映射到 paper_trading 撮合函数。
- 账户参数存 `paper_account.params`（JSON），策略代码需另存并让账户引用。

### 1.5 按需补数的现有骨架（R5 的基础）

docs/02-architecture.md 4.2 节：页面声明 `request_strategy_data` → `data_manager.plan_bars(symbols, start, end)` 用 `data_coverage` 算缺口 → `data_task` 队列 → update_worker 消费下载。
**原则：页面/编辑器线程绝不直接下载数据，只排队。** R5 即把触发方从"页面"扩展到"策略声明"。

### 1.6 部署形态（影响策略存储与同步选型）

- NAS 容器：docker-compose，`./data`、`./cache` 挂载持久化；镜像逐文件 COPY。
- **本地与 NAS 各有一份独立 stock.db**——模拟账户本就"在哪创建在哪运行"；策略代码若存 DB 同样天然隔离，但本地编辑的策略不会自动出现在 NAS。

---

## 2. 已确认需求（用户 2026-12-02 答复）

| # | 结论 |
|---|---|
| R1 | 必须支持**类式策略**（BaseStrategy 范式，可写完整建仓/调仓/止损逻辑），函数式一并保留 |
| R2 | 自定义策略**可用于新建模拟交易账户**，由 worker 自动推进成交 |
| R3 | 安全口径：**仅本地自用**，允许 `import`（不做 AST 白名单），但需异常/超时隔离，编辑或运行失败绝不影响平台主进程与既有账户 |
| R4 | 恢复历史隐藏入口（author 页升级重命名），非从零发明新功能 |
| R5 | **策略声明数据需求，平台自动按缺口补数**：需要哪些数据由策略决定——已有的直接调用，缺的由平台（Worker）按策略需求查找数据源并补充 |

### R5 机制设计草案（DESIGN 阶段细化）

**关键事实**：因子列（snap 的 ret/cap_yi/ma 等）是全市场统一预计算，**不需要**按策略声明；真正按需补的是：
1. **数据集覆盖**：fundamental / dividend / ETF 份额 / 宏观等表中标的或日期段缺失；
2. **历史深度**：`ret_250` 需 ≥250 交易日、周 MA120 需 ≥120 周（约 580 交易日），`data_coverage` 不足 → 触发回补，否则因子为 NaN。

**声明方式（草案）**：策略类/函数旁提供静态声明：

```python
DATA_NEEDS = {
    "datasets": ["daily_bar", "fundamental"],   # 缺省 = 平台标准需求
    "lookback_days": 300,                        # 保证最近 300 交易日覆盖
}
```

**三个检查点（全部走 data_task 队列，不违反"页面不下载"原则）**：
1. 保存/验证策略 → 静态校验，报告缺口（如"fundamental 覆盖率 62%，需补 812 只"），不阻塞保存；
2. 「验证并回测」→ 有缺口先 `task_create` 排队，提示"数据补全中"，就绪后重跑；
3. 新建模拟账户时 + Worker 每日推进前 → 对活跃自定义账户校验，缺口自动排队（防数据过期）。

**数据源路由**：daily_bar → `data_manager.plan_bars`（TickPlus/TDX/逐只）；fundamental → 覆盖率检查 → `data_task("fundamental")`；其他数据集 → 对应已有 sync 函数挂到 worker step。
**找不到数据源的需求 → 明确报错「数据源不支持: xxx」，禁止静默用错误口径运行。**

---

## 3. 需求边界

**做：**
- 策略持久化（新建/编辑/保存/另存/删除/载入，刷新与重启不丢）
- 代码编辑器（语法高亮、模板、因子速查内嵌提示）
- 一键回测验证（复用 `run_backtest_auto`，缓存指纹含策略代码 hash，改代码不命中旧缓存）
- 接入模拟交易（新建账户策略下拉出现自定义策略；worker 通用推进路径）
- **R5 按需补数**（声明 + 三检查点 + 数据源路由 + 无源报错）
- 帮助文档 `docs/05-strategy-api.md`（接口契约、snap 因子全表、SignalEvent 语义、**DATA_NEEDS 声明说明**、完整示例、禁止事项、报错速查）
- 导航注册（恢复入口，命名见 Q1）

**不做：**
- 不做沙箱级安全（不限制 import；仅线程/超时/异常隔离）
- 不做盘中 tick 级自定义策略（统一**日线级推进**，与 ETF策略/市值策略同频）
- 不做实时/tick 级数据按需采集；不做策略运行时动态改需求（每次用声明的静态需求）
- 不改动任何内置策略逻辑与「低买高卖」撮合规则
- 不做参数寻优/稳健回测对自定义策略的支持（后续可加）

## 4. 验收标准

1. 编辑器可创建类式策略（继承 BaseStrategy），保存后重启页面仍在；
2. 「验证并回测」对语法错误 / 运行异常 / 死循环（超时可配，默认 120s）分别给出可读报错，平台不崩、既有模拟账户不受扰动；
3. 新建模拟账户下拉可选自定义策略，创建后 worker 按日线推进成交，成交流水/持仓/估值正常展示；
4. 修改已绑定账户的策略代码后，下一次推进即使用新代码（并记录策略版本）；删除策略时提示"有 N 个账户在用"并拦截；
5. 回测缓存正确失效：同参数改代码 → 结果重算；未改代码 → 秒级命中；
6. `docs/05-strategy-api.md` 覆盖两套契约 + 因子表 + **DATA_NEEDS** + ≥3 个可复制运行的示例；
7. **R5**：策略声明 lookback_days=300 + fundamental 需求 → 平台报告缺口 → 触发补数 → 就绪后回测成功；无数据源需求给出可读报错「数据源不支持」；补数全程走队列，页面无直接下载；
8. 全量测试通过 + 新增单测（策略加载/契约校验/推进映射/缓存指纹/**需求缺口计算**）；GitHub + NAS 双同步。

## 5. 待确认疑问（答复后进 CONSENSUS）

- **Q1 入口命名**：导航恢复后叫「🧩 策略实验室」还是沿用「自定义策略」？
- **Q2 策略存储与双端同步**：推荐存 SQLite 新表 `custom_strategy`（与账户同库同生命周期，NAS 无需新增挂载）。本地写的策略上 NAS 跑需「导出 JSON / 导入」辅助——**本期做不做自动同步**，还是先单环境 + 手动导入导出？
- **Q3 参数机制**：推荐类式策略声明 `params: dict` 默认值，账户创建界面按内置策略同款表单生成参数输入；还是本期参数写死在代码里？
- **Q4 推进时点口径**：自定义策略统一"最近已完成日线截面选股 + 实时价成交"（与现 ETF策略/市值策略一致），确认即可。
- **Q5 需求声明方式**：推荐**显式 `DATA_NEEDS` 静态声明**（可靠、可静态校验）；备选"平台从代码里自动推断"（不可靠，不推荐）。
- **Q6 补数检查时机**：推荐三个检查点全覆盖（保存/回测/账户推进前每日），还是只在回测与建账户时检查？

## 6. 假设（未反对即采纳）

- A1 撮合、成本、碎单规则、涨跌停拦截全部复用 paper_trading 现有函数，自定义策略只产出信号；
- A2 策略代码在 Streamlit 主进程内 `exec` + 独立线程超时保护（本地自用足够；子进程隔离成本高，留作后续）；
- A3 模拟推进时平台注入 `self.feat`（历史因子）与 `self.positions`（当前持仓），与回测上下文尽量同构；
- A4 帮助文档给「函数式 5 分钟上手」与「类式完整示例（含止损调仓）」两条路径；
- A5 旧 author 页代码废弃重写，`STRATEGIES["__custom__"]` 全局污染写法删除；
- A6 R5 的补数只做"日线深度 + 既有数据集覆盖"两类，因子列本身全市场共享无需按策略补。
