## 背景

用户查看容器界面（192.168.1.160:8501 → ML 训练 → 逐笔明细）时发现：624 行记录每行都有 `entry/entry_px`（买入）和 `exit/exit_px`（卖出），但看不出"某天买了什么"——因为**买入动作不单独记录**。

代码事实（`zt_ml_tb.py`）：
- 买入（`:1147-1168`）：只建 `pos[sym] = dict(...)`，累加 `bought_notional`，**不写 `trades`**
- 卖出（`_close()`，`:1121-1134`）：才 `trades.append(...)`，回填买入日/买入价
- `_sim_ctx` 返回 `out, eq, equity_dates, tr`（`:1362`），`tr` 是平仓明细
- 界面 `ml_monitor.py:316-320` 直接展示 `tr` 的列

所以现有 `trades` 是**平仓记录表**（一行 = 一买一卖闭环），不是买卖分开的成交流水。数据没错，但无法按日核对买入、无法验证 T+1 开盘价撮合、无法审计现金流。

本单目标：**新增买卖双向流水**（每行带 `side`），不破坏现有 `trades` 和所有收益指标。

## 改动范围

### 1. `zt_ml_tb.py` — 新增 `flows` 流水清单

在 `_sim_ctx` 内部新增 `flows: list = []`，与 `trades` 并列维护：

**买入时**（`:1147-1168`，`pos[sym] = ...` 之后）追加一条：

```python
flows.append(dict(
    side="buy", sym=sym, date=d,
    price=round(float(ep), 3),
    shares=int(round(float(shares))),
    notional=round(float(shares * ep), 2),
    fee=round(float(shares * ep * cost), 2),
    cash_after=round(float(cash), 2),
    reason="entry", score=round(float(sc), 6)))
```

**卖出时**（`_close()` 内，`:1121-1134`）追加一条：

```python
flows.append(dict(
    side="sell", sym=sym, date=d,
    price=round(float(px), 3),
    shares=int(round(float(p["shares"]))),
    notional=round(float(p["shares"] * px), 2),
    fee=round(float(p["shares"] * px * cost), 2),
    cash_after=round(float(cash_after_close), 2),   # 平仓回款入账后的现金
    pnl=round(float(p["shares"] * (sell_px - buy_px)), 2),
    ret=round(float(sell_px / buy_px - 1), 6),
    hold=int(hold), reason=reason,
    score=round(float(p.get("score", 0.0)), 6)))
```

**关键点**：
- `fee` 口径与现有成本一致：买入 `shares*ep*cost`，卖出 `shares*px*cost`；`pnl` 沿用 `_close()` 现有算法（`sell_px/buy_px` 已含成本），**不得改变任何收益计算**
- `cash_after` 必须在 `cash` 更新**之后**取值（买：扣款后；卖：回款后）
- `reason` 卖出侧沿用 `_close()` 的 `reason`（止盈/止损/到期/收尾平仓）
- 收尾平仓（`:1292-1299`）也必须写 sell 流水，保证买卖笔数配平

### 2. `zt_ml_tb.py` — 把 `flows` 带进结果与返回

- `out` 字典（`:1329-1361`）新增：`flows=flows`（完整列表）、`flows_count=len(flows)`
- 返回签名（`:1362`）从 `return out, eq, equity_dates, tr` 改为 `return out, eq, equity_dates, tr, flows`
  - **必须同步修改所有调用点**（`_sim_once`、sim 命令入口等），用 grep `= _sim_ctx(` / `_sim_ctx(` 全量排查，不得遗漏
  - 若改动调用点风险过大，可保留 4 元组返回，改为把 `flows` 只放 `out["flows"]`——两种方案任选，但**结果 JSON 里必须有 `flows`**

### 3. `ml_monitor.py` — 新增"买卖流水"展示

在逐笔明细区域（`ml_monitor.py:290-328` 附近）新增一个切换或独立 tab：

- 列名：`side / sym / date / price / shares / notional / fee / cash_after / pnl / ret / hold / reason / score`
- 按 `date, sym, side` 排序
- 支持按 `side` 筛选（全部 / 买入 / 卖出）
- 顶部指标：买入笔数、卖出笔数、配平差额、总手续费
- 保留原有平仓明细表不动（向后兼容）

## 验收标准

1. **买卖配平**：同一结果 JSON 中，`flows` 里 `side=buy` 笔数 == `side=sell` 笔数 == 现有 `trades` 笔数。若有不平，逐笔列出差异。
2. **价格口径**：所有 `side=buy` 的 `price` 等于对应 `entry_px`（T+1 开盘价）；抽查前 5 笔与 `trades` 的 `entry_px` 逐笔一致。
3. **现金流闭合**：逐日按 `date` 累加 `flows` 的现金流（买 `-notional-fee`，卖 `+notional-fee`），最终现金与回测 `equity[-1]` 一致（误差 ≤ 1 元）。
4. **成本不变**：改动前后同一 val 段跑同一配置，年化/扣费超额/换手/胜率/avg_hold **逐项完全一致**（本单是纯记录改动，不许动任何收益计算）。
5. **界面可查**：截图或文字描述新的买卖流水表，确认能按 `side` 筛选、能看到买入日的成交价和股数。
6. **单元测试**：新增测试覆盖买入/卖出流水的字段完整性与配平；`py -3.13 -m unittest discover -s tests` 全绿（当前基线 451 tests）。

## 硬约束（优先级高于任何优化冲动）

1. **纯记录改动**：不得改变 `_sim_ctx` 的任何交易逻辑、成交价、手续费、持仓数、收益计算。`flows` 只是旁路记录，不参与任何决策。
2. **不动训练侧**：标签构建（`zt_ml_tb.py:466-565`）、walk-forward、purge、评估装置一律不改。
3. **不动出场侧**：`EXIT_MODE=fixed`、`ROTATE=0`、`TP=0` 保持 #5 验收状态。
4. **不与 #6/#7 冲突**：#6 做特征集 v4、#7 做成交假设/成本诊断开关。本单只加流水字段与展示；若改到同一文件，以 #6/#7 的改动为准，本单在其之上叠加最小改动。**特别注意 #7 可能给 `_sim_ctx` 加诊断开关参数，不能覆盖它。**
5. **holdout 不碰**：本单验证只用 val 段。
6. **必须同步容器**：改完同步 NAS 容器（`py -3.13 -X utf8 deploy_update.py`），在 issue 回复报告同步结果。
7. **诚实退出**：若某项无法验证，如实写原因，禁止编造数字或放宽标准。

## 自检命令

```
py -3.13 -m unittest discover -s tests
py -3.13 -m py_compile zt_ml_tb.py ml_monitor.py
```

## 交付要求

在 issue 回复中给出：
1. commit hash
2. 买卖配平与现金流闭合的验证数字（买笔数/卖笔数/差额/现金误差）
3. 改动前后收益指标逐项一致的对照表
4. 界面截图或文字描述
5. 容器同步结果

不要关闭 issue，由 WorkBuddy 验收后关闭。

