# TASK · 策略编辑器

> 依据 [DESIGN_策略编辑器.md](./DESIGN_策略编辑器.md)。原子任务按依赖排序，每项可独立验证。
> 状态记录：完成后在「验收」列打勾并写结论。

---

## 任务列表（依赖顺序执行）

### T1 存储层：custom_strategy 表 + CRUD
- **输入**：data_store.init_db 现有结构
- **输出**：`custom_strategy` 表；data_store 或 custom_strategy.py 中 `list/save/get/delete` 基础读写
- **约束**：幂等建表；name UNIQUE；version 保存时 +1
- **依赖**：无
- **验收**：单测——建表、保存/覆盖、版本递增、重名策略

### T2 custom_strategy.py：加载与契约校验
- **输入**：T1；backtest_engine.BaseStrategy / STRATEGIES 契约
- **输出**：`load_callable`（exec + 120s 超时线程）、契约校验（func: callable 且返回签名可试跑一行 snap；class: BaseStrategy 子类且实现 on_bar）、`params`/`DATA_NEEDS` 提取
- **约束**：允许 import（R3）；语法/契约错误报行号；超时不杀进程；不写全局 STRATEGIES
- **依赖**：T1
- **验收**：单测——正常类式/函数式加载、语法错、非 BaseStrategy 类、死循环超时（短超时参数注入）

### T3 DATA_NEEDS 缺口检查与排队
- **输入**：T2；data_manager.plan_bars / fundamental 覆盖率 / data_task
- **输出**：`check_data_needs`（datasets 白名单校验 + lookback 缺口计算）→ `report_to_tasks`
- **约束**：只排队不下载（页面不下载原则）；未知数据集 →「数据源不支持: xxx」
- **依赖**：T2
- **验收**：单测——缺口计算（mock 覆盖率）、未知数据集报错、task 创建成功

### T4 NAS 自动同步
- **输入**：T1；deploy_libs SSH 通道（paramiko + scp）
- **输出**：`sync_to_nas(name)` 推送策略行 JSON → NAS stock.db upsert；页面可手动重推
- **约束**：失败仅告警不阻塞本地保存；不传凭据进代码（复用 deploy_update 连接方式）
- **依赖**：T1
- **验收**：手工——本地保存后 NAS 容器内查到该行；断网场景告警文案正确（单测可 mock）

### T5 策略实验室页（重写 author 分支）
- **输入**：T1–T3；FLAT_NAV / i18n
- **输出**：「🧩 策略实验室」注册导航；策略列表 + 编辑器（streamlit_ace 优先，import 失败降级 text_area）+ 模板（函数式 1 / 类式 2）+ 保存/另存/删除/载入 + 「验证并回测」（超时/异常可读报错，bt_cache_key 含 SHA1(code)）+ DATA_NEEDS 缺口报告 + 删除拦截提示；删除旧 author 代码与 `__custom__` 污染
- **约束**：改代码必重算缓存；回测仅调 on_bar；不改内置策略页
- **依赖**：T2、T3
- **验收**：手工冒烟（保存→回测→改代码重算→删除拦截）+ AppTest/单测覆盖按钮主路径（编辑器降级路径）

### T6 模拟交易接入：_tick_custom
- **输入**：T2；paper_trading 现有 `_buy/_sell/_rebalance_to_target/_claim_tick/session_gate`
- **输出**：`create_account` 白名单放行 `custom:<id>`；`_tick_locked` 分发 `_tick_custom`；日线 on_bar 每日一次 + 交易时段 on_tick 60s 节拍（实现 on_tick 才启用盘中）；SignalEvent→撮合映射；`INTRADAY_STRATEGIES` 判定扩展；策略加载节流缓存（version 变更才重载）
- **约束**：策略只出信号，撮合/成本/碎单/涨跌停/低买高卖全走既有函数；单账户异常 rollback 只影响自身；跨进程租约复用 `_claim_tick`
- **依赖**：T2；**与 T5 并行可做，但联调在 T5 后**
- **验收**：单测——SignalEvent 映射（buys/sells/rebalance_orders 三形态）、on_tick 有/无分支、异常账户隔离；手工——建账户产生成交

### T7 新建账户参数表单
- **输入**：T3（params 提取）；streamlit_app portfolio 页
- **输出**：策略下拉合并 `custom:` 策略；选中后按 `params` 声明渲染 number_input/checkbox 表单；建账户前跑 check_data_needs
- **依赖**：T5、T6
- **验收**：手工——表单默认值=策略声明值；缺口提示出现且账户可建

### T8 帮助文档 docs/05-strategy-api.md
- **输入**：T2–T6 定稿的契约
- **输出**：两套契约、snap 因子全表、TickEvent/SignalEvent 语义、DATA_NEEDS、params、≥3 可复制示例（函数式 / 类式基础 / 类式止损+on_tick）、禁止事项、报错速查；帮助页挂链接
- **依赖**：T5、T6（契约不再变）
- **验收**：文档内示例代码可复制进编辑器直接回测通过

### T9 交付与回归
- **输入**：T1–T8 全部完成
- **输出**：全量测试 + 新增单测全过；py_compile；docs/02 架构表补行；Dockerfile COPY + deploy FILES 加 `custom_strategy.py`；中文 commit → push → `deploy_update.py` → 回报双同步；NAS 手工冒烟（建策略→回测→建账户→推进）
- **依赖**：全部
- **验收**：GitHub 与 NAS 均更新且容器 healthy；299+新增测试通过

## 依赖图

```
T1 → T2 → T3 → T5 → T7 → T8 → T9
         └→ T4      ↘
T2 → T6 ─────────────→ T7
```

## 记录

- 2026-12-02 Approve：待用户审批（阶段 4 硬门控，未确认不动代码）
