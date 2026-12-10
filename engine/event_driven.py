# -*- coding: utf-8 -*-
"""从 backtest_engine.py 自动拆出的模块 (重构 v1.0.0)"""
import pandas as pd
import numpy as np
import os

from concurrent.futures import ThreadPoolExecutor, as_completed
import price_limits

from .events import MarketBarEvent, OrderEvent, FillEvent, CostModel, Portfolio
from .strategy_base import BaseStrategy, FunctionStrategyAdapter
from .barindex import build_date_index, get_selection_dates
from .limit_rules import normalize_limit_rules, _order_block_reason

"""EventDrivenBacktest 事件驱动回测主引擎"""


class EventDrivenBacktest:
    """事件驱动回测主引擎

    时序: T日收盘后选股 → T+1开盘成交 (无前视偏差)
    成本: 佣金/印花税/过户费/滑点/冲击成本
    """

    def __init__(self, feat: dict, strategy: BaseStrategy,
                 initial_capital: float = 1_000_000, top_n: int = 5,
                 hold_days: int = 5, limit_up_pct: float = 9.5,
                 start_date=None, end_date=None, cost_params: dict = None,
                 limit_rules: dict = None):
        self.feat = feat
        self.strategy = strategy
        self.initial_capital = initial_capital
        self.top_n = top_n
        self.hold_days = hold_days
        self.limit_up_pct = limit_up_pct
        self.limit_rules = normalize_limit_rules(limit_rules)
        self.bars = build_date_index(feat)
        self.all_dates = self.bars.all_dates
        self.sel_dates = get_selection_dates(feat)
        self.cost_model = CostModel(**(cost_params or {}))
        self.portfolio = Portfolio(initial_capital)
        self._date_idx = {pd.Timestamp(d): i for i, d in enumerate(self.all_dates)}

        # 时间区间
        if start_date:
            sd = pd.Timestamp(start_date)
            self.all_dates = self.all_dates[self.all_dates >= sd]
        if end_date:
            ed = pd.Timestamp(end_date)
            self.all_dates = self.all_dates[self.all_dates <= ed]
        # 选股日也限定到回测区间 (日历展示用)
        date_set = set(self.all_dates.tolist())
        self.sel_dates = {d for d in self.sel_dates if d in date_set}

        # 待执行订单 (T日产生, T+1开盘撮合)
        self._pending_orders: list[OrderEvent] = []
        # 跌停/停牌拦住卖不掉的订单: 顺延到下一可卖日, 不静默丢弃
        self._deferred_sells: dict[str, OrderEvent] = {}
        self.fill_blocks = {
            "buy_limit_up": 0, "buy_suspended": 0,
            "sell_limit_down": 0, "sell_suspended": 0,
        }
        self.curve_rows = []
        self.holdings_log = []   # 每日持仓明细: [{date, code, qty, price, mv, cost}]
        self.trade_dates = set()
        self.lu_dates = set()

    def run(self) -> dict:
        # 识别策略类型: 自定义策略类 (非 FunctionStrategyAdapter) → 每日检查
        is_custom = not isinstance(self.strategy, FunctionStrategyAdapter)

        # 初始化策略上下文 (自定义策略类需要 portfolio/bars/feat)
        self.strategy.on_init({
            "portfolio": self.portfolio,
            "bars": self.bars,
            "feat": self.feat,
        })

        for i, current_date in enumerate(self.all_dates):
            # === 1. 撮合上一日产生的订单 (T+1 开盘) ===
            self._execute_orders(current_date)

            # === 2. 生成当日截面并发布行情事件 ===
            # 自定义策略类: 每日都传 snapshot (用于每日再平衡检查)
            # 函数式策略: 仅选股日传 snapshot
            if is_custom:
                snapshot = self.bars.snapshot(current_date)
            elif current_date in self.sel_dates:
                snapshot = self.bars.snapshot(current_date)
            else:
                snapshot = None

            event = MarketBarEvent(current_date, snapshot, self.bars)
            signal = self.strategy.on_bar(event)

            # === 3. 自定义策略类: 跳过固定持有期/涨停退出 (由策略自己控制) ===
            if not is_custom:
                self._check_exits(current_date, signal)

            # === 4. 把信号转为待执行订单 (T+1 执行) ===
            # (a) 策略直接指定的 rebalance_orders → 全部排队
            if signal and signal.rebalance_orders:
                self._pending_orders.extend(signal.rebalance_orders)

            # (b) 标准 buys/sells → 引擎按默认逻辑计算数量
            if signal and (signal.buys or signal.sells):
                # 卖出旧持仓 + 买入新股
                sell_reasons = getattr(signal, "sell_reasons", None) or {}
                for code in list(self.portfolio.positions.keys()):
                    if code in signal.sells:
                        order = OrderEvent(
                            current_date, code, "sell",
                            self.portfolio.positions[code].quantity)
                        order.reason = sell_reasons.get(code, "rebalance")
                        self._pending_orders.append(order)
                per = self.portfolio.cash / max(self.top_n, 1)
                # 买入预算必须包含当日卖出回款 (T+1 先卖后买), 否则换标的时
                # 只能用剩余现金建仓, 造成仓位不足或异常缩量。
                if signal.sells:
                    est_proceeds = 0.0
                    for _c in signal.sells:
                        _pos = self.portfolio.positions.get(_c)
                        if _pos is None:
                            continue
                        _row = self.bars.row(_c, current_date)
                        _px = _row["close"] if _row is not None else None
                        if _px and _px > 0:
                            est_proceeds += _pos.quantity * _px * 0.998
                    per = (self.portfolio.cash + est_proceeds) / max(self.top_n, 1)
                for code in signal.buys:
                    if code in self.portfolio.positions:
                        continue  # 已持有, 不动
                    row = self.bars.row(code, current_date)
                    if row is None:
                        continue
                    ref_px = row.get("open", row["close"])
                    if not ref_px or ref_px <= 0:
                        continue
                    qty = int(per / ref_px / 100) * 100
                    if qty < 100:
                        continue   # 资金不足一手 → 不下单, 避免强行买入
                    self._pending_orders.append(OrderEvent(
                        current_date, code, "buy", qty))


            # === 5. 记录净值 + 每日持仓明细 ===
            pv = self.portfolio.total_value(current_date, self.bars)
            self.curve_rows.append({
                "date": current_date, "value": pv,
                "cash": self.portfolio.cash,
                "holdings": self.portfolio.holdings_count,
            })
            # 每日持仓快照 (仅记录有持仓的日期)
            if self.portfolio.positions:
                for code, pos in self.portfolio.positions.items():
                    row = self.bars.row(code, current_date)
                    if row is None:
                        row = self.bars.last_row(code, current_date)
                    px = row["close"] if row is not None else pos.entry_price
                    mv = px * pos.quantity
                    self.holdings_log.append({
                        "date": current_date,
                        "code": code,
                        "qty": pos.quantity,
                        "cost_price": round(pos.entry_price, 3),
                        "close": round(px, 3),
                        "market_value": round(mv, 2),
                        "pnl": round((px - pos.entry_price) * pos.quantity, 2),
                    })

        # 期末: 用最后一日收盘价更新最后一条净值
        if self.curve_rows:
            last = self.curve_rows[-1]
            self.curve_rows[-1]["value"] = self.portfolio.total_value(
                last["date"], self.bars)

        curve_df = pd.DataFrame(self.curve_rows)
        perf = calc_performance(curve_df, self.portfolio.trades,
                                self.initial_capital)
        perf["cost_summary"] = dict(self.portfolio.cost_summary)
        return {
            "curve": curve_df,
            "trades": self.portfolio.trades,
            "performance": perf,
            "selection_dates": sorted(self.sel_dates),
            "trade_dates": sorted(self.trade_dates),
            "lu_dates": sorted(self.lu_dates),
            "all_trade_days": self.all_dates.tolist(),
            "holdings_log": self.holdings_log,
            "fills": self.portfolio.fills,
            "fill_blocks": dict(self.fill_blocks),
            # 资金实时校验结果: 正常应为 0 (无拒单 / 无负现金兜底)
            "rejected_buys": self.portfolio.rejected_buys,
            "cash_floor_hits": self.portfolio.cash_floor_hits,
        }

    def _do_fill(self, order, date, row):
        """按当日开盘价成交一笔订单"""
        ref_px = row.get("open", row["close"])
        if not ref_px or ref_px <= 0:
            return False
        day_amount = row.get("amount", 0.0) or 0.0
        fp, comm, stamp, trans, slip, impact = self.cost_model.calc_fill(
            order.code, order.direction, order.quantity, ref_px, day_amount)
        fill = FillEvent(date, order.code, order.direction, order.quantity,
                         fp, comm, stamp, trans, slip, impact,
                         reason=getattr(order, "reason", "rebalance"))
        if not self.portfolio.apply_fill(fill):
            return False
        self.strategy.on_trade(fill)
        return True

    def _execute_orders(self, date):
        """T+1 开盘撮合待执行订单

        涨跌停约束:
        - 买入遇涨停 → 放弃本笔 (不追高), 计入 buy_limit_up
        - 卖出遇跌停/停牌 → 顺延到下一可卖日, 计入 sell_limit_down / sell_suspended
        """
        if not self._pending_orders and not self._deferred_sells:
            return
        enforce = bool(self.limit_rules.get("enforce", True))
        if not enforce:
            self._deferred_sells.clear()
        executed = False
        # 碎单过滤门槛: 避免因微小偏离反复买卖 (默认 1 万元本金 → 1000 元, 100 万 → 3000 元)
        _dust = max(500.0, min(3000.0, self.initial_capital * 0.003))

        # 1) 先重试此前被跌停/停牌拦住的卖单
        for code, order in list(self._deferred_sells.items()):
            pos = self.portfolio.positions.get(code)
            if pos is None:
                self._deferred_sells.pop(code, None)
                continue
            order.quantity = pos.quantity
            row = self.bars.row(code, date)
            if row is None:
                self.fill_blocks["sell_suspended"] += 1
                continue
            block = _order_block_reason(self.bars, order, date, self.limit_rules)
            if block:
                self.fill_blocks[f"sell_{block}"] += 1
                continue
            if self._do_fill(order, date, row):
                self._deferred_sells.pop(code, None)
                executed = True

        # 2) 拆分为「卖出阶段」与「买入阶段」: 严格先卖后买
        #    ETF/股票调仓换标的时, 卖出回笼的资金必须先入账, 再用于买入;
        #    同一交易日不允许先买后卖 (否则可用资金不足会透支)。
        pending = self._pending_orders
        sell_orders = [o for o in pending if o.direction == "sell"]
        buy_orders = [o for o in pending if o.direction == "buy"]

        # 2a) 卖出阶段 (09:30): 回笼资金
        for order in sell_orders:
            if order.code in self._deferred_sells:
                continue  # 同一标的已有更早的顺延卖单, 以它为准
            row = self.bars.row(order.code, date)
            if row is None:
                if enforce and order.code in self.portfolio.positions:
                    self._deferred_sells[order.code] = order
                    self.fill_blocks["sell_suspended"] += 1
                continue
            block = _order_block_reason(self.bars, order, date, self.limit_rules)
            if block:
                self._deferred_sells[order.code] = order
                self.fill_blocks[f"sell_{block}"] += 1
                continue
            _pos = self.portfolio.positions.get(order.code)
            _px = row.get("open", row["close"]) or 0
            if _pos is not None and order.quantity * _px < _dust and order.quantity < _pos.quantity:
                continue  # 碎单不卖 (清仓单不受限制)
            if self._do_fill(order, date, row):
                executed = True

        # 2b) 买入阶段 (09:31): 只使用卖出后已到账的现金
        for order in buy_orders:
            row = self.bars.row(order.code, date)
            if row is None:
                self.fill_blocks["buy_suspended"] += 1
                continue
            block = _order_block_reason(self.bars, order, date, self.limit_rules)
            if block:
                self.fill_blocks[f"buy_{block}"] += 1
                continue
            _px = row.get("open", row["close"]) or 0
            # 按 T+1 实际成交价重算股数: 信号用 T 日收盘价算目标, 撮合却在 T+1 开盘,
            # 跳空会让实际买入金额偏离目标市值 (建仓超配 → 首次下跌触发变成减仓).
            # 这里用「目标市值 / 开盘价」反算整手数; 现金不足仍由 apply_fill 收缩。
            _tgt = getattr(order, "target_mv", 0.0)
            if _tgt and _px > 0:
                order.quantity = max(int(_tgt / _px // 100) * 100, 0)
            if order.quantity * _px < _dust:
                continue  # 碎单不买
            if self._do_fill(order, date, row):
                executed = True

        if executed:
            self.trade_dates.add(date)
        self._pending_orders = []

    def _check_exits(self, date, signal):
        """检查持有到期 / 涨停, 产生卖出订单 (T+1 执行)"""
        cur_idx = self._date_idx.get(pd.Timestamp(date))
        for code in list(self.portfolio.positions.keys()):
            pos = self.portfolio.positions[code]
            row = self.bars.row(code, date)
            if row is None:
                continue
            entry_idx = self._date_idx.get(pd.Timestamp(pos.entry_date))
            if entry_idx is not None and cur_idx is not None:
                held = cur_idx - entry_idx + 1
            else:
                held = (date - pos.entry_date).days
            sell = False
            reason = ""
            if held >= self.hold_days:
                sell = True
                reason = "hold_expire"
            elif row.get("limit_up", 0) == 1 and held >= 1:
                sell = True
                reason = "limit_up"
                self.lu_dates.add(date)
            if sell:
                order = OrderEvent(date, code, "sell", pos.quantity)
                order.reason = reason
                self._pending_orders.append(order)




def calc_performance(curve_df: pd.DataFrame, trades: list, initial: float) -> dict:
    """计算完整绩效指标"""
    if len(curve_df) < 2:
        return {}

    init = initial
    final = curve_df["value"].iloc[-1]
    days = (curve_df["date"].iloc[-1] - curve_df["date"].iloc[0]).days
    years = max(days / 365.25, 0.001)

    total_ret = (final / init - 1) * 100
    cagr = ((final / init) ** (1 / years) - 1) * 100

    # 最大回撤
    curve_df = curve_df.copy()
    curve_df["peak"] = curve_df["value"].cummax()
    curve_df["dd"] = (curve_df["value"] - curve_df["peak"]) / curve_df["peak"] * 100
    mdd = curve_df["dd"].min()

    # 夏普
    curve_df["ret"] = curve_df["value"].pct_change().dropna()
    daily_std = curve_df["ret"].std()
    sharpe = (curve_df["ret"].mean() / daily_std) * np.sqrt(252) if daily_std > 0 else 0

    # 日胜率
    wr = (curve_df["ret"] > 0).sum() / len(curve_df["ret"]) * 100 if len(curve_df) > 1 else 0

    # 涨停命中率
    if trades:
        hit_lu = sum(1 for t in trades if t["reason"] == "limit_up")
        hit_rate = hit_lu / len(trades) * 100
    else:
        hit_rate = 0

    # 盈亏比
    wins = [t for t in trades if t["pnl"] > 0]
    losses = [t for t in trades if t["pnl"] < 0]
    avg_win = np.mean([t["pnl"] for t in wins]) if wins else 0
    avg_loss = abs(np.mean([t["pnl"] for t in losses])) if losses else 1
    profit_factor = avg_win / avg_loss if avg_loss > 0 else 999

    # 最大连亏
    df_ret = curve_df["ret"].dropna()
    loss_streak = 0
    max_streak = 0
    for val in df_ret:
        if val < 0:
            loss_streak += 1
            max_streak = max(max_streak, loss_streak)
        else:
            loss_streak = 0

    # 索提诺比率 (下行波动率)
    neg_ret = df_ret[df_ret < 0]
    downside_std = neg_ret.std() if len(neg_ret) > 1 else 0
    sortino = (df_ret.mean() / downside_std) * np.sqrt(252) if downside_std > 0 else 0

    # 卡尔玛比率 (CAGR / |最大回撤|)
    calmar = cagr / abs(mdd) if mdd < 0 else (999 if cagr > 0 else 0)

    # 最大回撤持续天数 (水下最长连续交易日数)
    underwater = curve_df["dd"] < 0
    dd_dur = 0
    max_dd_dur = 0
    for u in underwater:
        if u:
            dd_dur += 1
            max_dd_dur = max(max_dd_dur, dd_dur)
        else:
            dd_dur = 0

    # 换手率 & 成本占比 (基于成交明细)
    total_buy = 0.0
    total_sell = 0.0
    total_cost = 0.0
    for t in trades:
        shares = t.get("shares", 0) or 0
        total_buy += (t.get("buy_price", 0) or 0) * shares
        total_sell += (t.get("sell_price", 0) or 0) * shares
        total_cost += t.get("cost", 0) or 0
    total_notional = total_buy + total_sell
    avg_pv = curve_df["value"].mean() if len(curve_df) else 1
    n_days = max(len(curve_df), 1)
    # 日均换手率 = 日均成交金额 / 平均账户市值
    daily_turnover = (total_notional / n_days) / avg_pv * 100 if avg_pv > 0 else 0
    # 成本占比 = 总交易成本 / 总成交金额
    cost_ratio = (total_cost / total_notional * 100) if total_notional > 0 else 0

    return {
        "initial_capital": init,
        "final_value": final,
        "total_return": total_ret,
        "cagr": cagr,
        "max_drawdown": mdd,
        "sharpe": sharpe,
        "sortino": sortino,
        "calmar": calmar,
        "win_rate": wr,
        "hit_rate": hit_rate,
        "trades_count": len(trades),
        "wins_count": len(wins),
        "losses_count": len(losses),
        "profit_factor": profit_factor,
        "max_loss_streak": max_streak,
        "max_dd_duration": max_dd_dur,
        "daily_turnover": daily_turnover,
        "cost_ratio": cost_ratio,
        "total_cost": total_cost,
        "days": days,
        "years": years,
    }
