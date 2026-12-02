# 05 · 策略 API（策略实验室）

> 适用：「🧩 策略实验室」中编写的自定义策略。
> 原则：**策略只产出信号**；数据补全、撮合、成本、涨跌停、碎单、低买高卖全部由平台把关。
> 安全口径：仅本地自用，允许 `import`；运行失败被线程超时与异常隔离，不影响平台与既有账户。

---

## 1. 两套契约

### 1.1 函数式（只决定"选哪几只"）

```python
def select(snap: dict, **params) -> list[str]:
    ...
```

- 入参 `snap`：当日全市场截面 `{code: {因子名: 值}}`（见第 3 节）。
- 返回：选中的代码列表（建议 ≤ `top_n`）。
- 仓位/数量由平台按 `top_n`、`weight_fraction` 等权分配，策略无需计算。

### 1.2 类式（完整建仓 / 调仓 / 止损）

```python
from backtest_engine import BaseStrategy, SignalEvent

class MyStrategy(BaseStrategy):
    name = "我的策略"
    params = {"top_n": 3, "weight_fraction": 0.75}      # 第 4 节
    DATA_NEEDS = {"datasets": ["daily_bar"], "lookback_days": 300}  # 第 5 节

    def on_bar(self, event) -> SignalEvent | None:      # 日线: 每个已完成交易日一次
        snap = event.snapshot                            # 当日全市场截面
        ...
        return SignalEvent(date=event.date, buys=[...], sells=[...],
                           sell_reasons={code: "原因"})

    def on_tick(self, event) -> SignalEvent | None:     # 可选: 仅模拟实盘盘中调用
        for p in event.positions:
            px = event.prices.get(p.code)
            ...
        return SignalEvent(date=event.date, sells=[...], sell_reasons={...})
```

- 必须实现 `on_bar`；`on_tick` 可选（不实现则退化为日线级推进）。
- 持仓统一读 `self.portfolio.positions`，每项含 `.code / .qty / .cost`。
- 历史 K 线读 `self.feat`：`{code: DataFrame}`，每行含 `date/open/high/low/close/volume` 及因子列。

---

## 2. SignalEvent 语义

```python
SignalEvent(date, buys=None, sells=None, sell_reasons=None)
```

| 字段 | 含义 | 平台执行 |
|---|---|---|
| `buys` | 目标买入代码列表 | 等权建仓到 `weight_fraction`，整手、扣成本、涨跌停拦截 |
| `sells` | 整仓卖出的代码列表 | 全部清仓 |
| `sell_reasons` | `{code: 卖出原因}` | 写入成交流水「原因」列 |

> 平台会自动把"持仓中不在 `buys` 里"的标的视为换股清出，因此 `on_bar` 通常只需给出新的 `buys` 与显式 `sells`。
> `rebalance_orders` 为引擎内部字段（OrderEvent 列表），自定义策略**不要**直接填写。

---

## 3. `snap` 可用因子全表

每行 `snap[code]` 是一个 dict，常用因子：

| 类别 | 字段 | 说明 |
|---|---|---|
| 价量 | `open high low close volume amount pct` | 当日 OHLC、成交量/额、涨跌幅% |
| 均线 | `ma5 ma10 ma20 ma60` | 收盘价均线 |
| 趋势 | `above_ma20 above_ma60 ma60_slope` | 是否站上均线 / MA60 斜率 |
| 动量 | `ret_5 ret_20 ret_60 ret_120 ret_250` | N 日涨幅（%） |
| 规模 | `cap_yi turnover_pct amount_ma20` | 市值(亿) / 换手率% / 20日均额 |
| 形态 | `limit_up vol_expand max_dd_250` | 是否涨停 / 放量 / 近250日高点回撤 |
| 财务 | `_f _fmed _sel_date` | as-of 财务字典 / 行业中位数 / 选股日（防未来函数） |

`_f` 内含 `pe_ttm pb roe profit_yoy revenue_yoy gross_margin debt_ratio ...`（季报口径，按公告日 as-of 注入，无未来函数）。

---

## 4. 参数声明（账户表单来源）

类式：`params = {...}` 类属性；函数式：`select` 函数签名默认值（除 `snap` 外）。
新建模拟账户时，平台按声明的参数自动生成输入表单（int→整数、float→小数、bool→勾选、str→文本）。
实例化时参数以关键字注入：`MyStrategy(top_n=5, ...)`，可在 `on_bar` 内用 `self.top_n` 读取。

---

## 5. 数据需求声明 `DATA_NEEDS`

```python
DATA_NEEDS = {"datasets": ["daily_bar", "fundamental"], "lookback_days": 300}
```

- `datasets`：用到的数据集，白名单：`daily_bar / fundamental / dividend / etf_quote_ext / etf_capital / etf_margin / etf_index_val / macro_series`。声明未知数据集 → 保存时报「数据源不支持: xxx」。
- `lookback_days`：需要的日线历史深度（交易日）。`ret_250` 约需 250、周 MA120 约需 580。
- 因子列（第 3 节）由平台全市场统一预计算，**无需声明**。
- 平台在「保存 / 回测 / 建账户 / 每日推进」四个时点检查缺口，缺数自动进 `data_task` 队列由 Worker 补全（页面不直接下载）。

---

## 6. 推进时点与回测边界

| 场景 | 调用 | 频率 |
|---|---|---|
| 回测 | 仅 `on_bar` | 每个历史交易日 |
| 模拟·日线 | `on_bar` | 每个已完成交易日一次 |
| 模拟·盘中 | `on_tick`（若实现） | 交易时段按实时快照节拍（约 60s，取决于数据到达速度） |

> **回测不执行 `on_tick`**：库内只有日线历史，无分钟/tick 数据。盘中逻辑（如止损）只在模拟实盘生效，回测结果不含盘中止损，评估时注意口径。

---

## 7. 完整示例

### 7.1 函数式·动量低市值

```python
DATA_NEEDS = {"datasets": ["daily_bar"], "lookback_days": 260}

def select(snap, top_n=3, min_ret20=5.0):
    rows = [(c, f["ret_20"]) for c, f in snap.items()
            if f.get("ret_20") and f.get("cap_yi")
            and f["ret_20"] >= min_ret20 and 20 <= f["cap_yi"] <= 300]
    rows.sort(key=lambda x: -x[1])
    return [c for c, _ in rows[:top_n]]
```

### 7.2 类式·建仓 + 排名换股

```python
from backtest_engine import BaseStrategy, SignalEvent

class MyStrategy(BaseStrategy):
    name = "我的策略"
    params = {"top_n": 3, "weight_fraction": 0.75}
    DATA_NEEDS = {"datasets": ["daily_bar", "fundamental"], "lookback_days": 300}

    def on_bar(self, event):
        snap = event.snapshot or {}
        cand = sorted(((c, f.get("ret_20") or 0) for c, f in snap.items()
                       if f.get("above_ma20") and (f.get("ret_20") or 0) > 0),
                      key=lambda x: -x[1])
        picks = [c for c, _ in cand[:self.top_n]]
        held = [p.code for p in self.portfolio.positions]
        sells = [c for c in held if c not in picks]
        return SignalEvent(date=event.date, buys=picks, sells=sells,
                           sell_reasons={c: "策略换股" for c in sells})
```

### 7.3 类式 + 盘中止损

```python
from backtest_engine import BaseStrategy, SignalEvent

class StopLossStrategy(BaseStrategy):
    name = "止损策略"
    params = {"top_n": 2, "weight_fraction": 0.75, "stop_loss": 0.08}
    DATA_NEEDS = {"datasets": ["daily_bar"], "lookback_days": 260}

    def on_bar(self, event):
        snap = event.snapshot or {}
        cand = sorted(((c, f.get("ret_20") or 0) for c, f in snap.items()
                       if f.get("above_ma20")), key=lambda x: -x[1])
        picks = [c for c, _ in cand[:self.top_n]]
        held = [p.code for p in self.portfolio.positions]
        sells = [c for c in held if c not in picks]
        return SignalEvent(date=event.date, buys=picks, sells=sells,
                           sell_reasons={c: "排名跌出" for c in sells})

    def on_tick(self, event):
        sells, reasons = [], {}
        for p in event.positions:
            px = event.prices.get(p.code)
            if px and p.cost and (px / p.cost - 1) <= -self.stop_loss:
                sells.append(p.code); reasons[p.code] = "盘中止损"
        if not sells:
            return None
        return SignalEvent(date=event.date, sells=sells, sell_reasons=reasons)
```

---

## 8. 禁止事项

- ❌ 未来函数：只能用 `_sel_date` 及之前可见的数据（平台已按 as-of 注入 `_f`，勿自行读当日收盘后信息）。
- ❌ 在策略里写库 / 联网 / 起线程做交易——策略只返回信号。
- ❌ 顶层死循环 / 长耗时 import（加载有 30s 超时，回调有 30s 超时，会报错跳过）。
- ❌ 直接填 `SignalEvent.rebalance_orders`（引擎内部字段）。
- ⚠️ 策略代码等同本机 Python 代码，**勿引入来路不明的代码**。

---

## 9. 常见报错速查

| 报错 | 原因 | 处理 |
|---|---|---|
| `未找到策略入口` | 没定义 `select` 或 `BaseStrategy` 子类 | 检查函数名/类继承 |
| `类式策略必须实现 on_bar` | 子类漏写 `on_bar` | 补 `def on_bar(self, event)` |
| `数据源不支持: xxx` | `DATA_NEEDS.datasets` 含白名单外名称 | 用第 5 节白名单 |
| `策略代码执行超时` | 顶层死循环/慢 import | 把重活移到 `on_bar` 内并保证返回 |
| `策略回调执行超时` | `on_bar/on_tick` 单次跑太久 | 优化循环，避免全市场重算 |
| 回测报错但模拟正常 | 模拟有 `on_tick`、回测无 | 属正常，见第 6 节口径 |
