# -*- coding: utf-8 -*-
"""从 backtest_engine.py 自动拆出的模块 (重构 v1.0.0)"""
import pandas as pd
import numpy as np
import os

from concurrent.futures import ThreadPoolExecutor, as_completed
import price_limits

from .ma30 import fundamental_asof
from .constants import IMPACT_COST_EXPONENT

"""事件类 + CostModel + Position + Portfolio"""



def _be():
    """兼容层: 测试用 mock.patch.object(backtest_engine, ...) 打桩辅助函数时,
    调用必须经 backtest_engine 命名空间解析 (拆分前单模块即如此解析)."""
    import backtest_engine
    return backtest_engine



class _Event:
    """事件基类"""
    type = "base"


class MarketBarEvent(_Event):
    """每日开盘行情事件 (含全市场截面 + 持仓标的行情)"""
    type = "bar"

    def __init__(self, date, snapshot: dict, bars: "BarIndex"):
        self.date = date
        self.snapshot = snapshot   # {code: {col:val}} 全市场截面
        self.bars = bars


class SignalEvent(_Event):
    """策略产生的买卖信号 (T日收盘后产生, T+1开盘执行)

    扩展: 自定义策略可以通过 rebalance_orders 直接指定具体数量的订单,
    用于再平衡、动态仓位调整等场景。
    """
    type = "signal"

    def __init__(self, date, buys: list = None, sells: list = None,
                 rebalance_orders: list = None, sell_reasons: dict = None):
        self.date = date                    # 信号产生日
        self.buys = buys or []              # [code, ...] 待买入 (引擎计算数量)
        self.sells = sells or []            # [code, ...] 待卖出 (引擎清仓)
        self.rebalance_orders = rebalance_orders or []  # [OrderEvent, ...] 策略指定数量
        self.sell_reasons = sell_reasons or {}          # {code: 卖出原因}, 供成交流水展示


class OrderEvent(_Event):
    """订单事件"""
    type = "order"

    def __init__(self, date, code, direction, quantity):
        self.date = date
        self.code = code
        self.direction = direction   # "buy" / "sell"
        self.quantity = quantity


class FillEvent(_Event):
    """成交事件 (含真实成本)"""
    type = "fill"

    def __init__(self, date, code, direction, quantity, fill_price,
                 commission, stamp_tax, transfer_fee, slippage_cost,
                 impact_cost, reason=""):
        self.date = date
        self.code = code
        self.direction = direction
        self.quantity = quantity
        self.fill_price = fill_price
        self.commission = commission
        self.stamp_tax = stamp_tax
        self.transfer_fee = transfer_fee
        self.slippage_cost = slippage_cost
        self.impact_cost = impact_cost
        self.reason = reason

    @property
    def total_cost(self):
        return (self.commission + self.stamp_tax + self.transfer_fee
                + self.slippage_cost + self.impact_cost)


class CostModel:
    """A 股真实交易成本模型

    佣金: 股票万9 (最低1元), 场内ETF/LOF 万1 (最低0.2元), 双向
    印花税: 0.05%, 仅卖出
    过户费: 0.001%, 双向
    滑点: 0.1% (单边)
    冲击成本: 订单金额/当日成交额 > 5% 时触发

    issue #23 P2.1: 类常量是「兜底默认」, 与 stock.db app_settings 真实费率对齐
    (万9/0.0009); 回测链路实际费率一律由调用方从 get_cost_params() 传入覆盖。
    """

    COMMISSION_RATE = 0.0009        # 股票 万9 (issue #23: 对齐 app_settings 真实值)
    COMMISSION_MIN = 1.0
    ETF_COMMISSION_RATE = 0.0001    # ETF/LOF 万1
    ETF_COMMISSION_MIN = 0.2
    STAMP_TAX_RATE = 0.0005         # 仅卖出
    TRANSFER_FEE_RATE = 0.00001
    SLIPPAGE_RATE = 0.001
    IMPACT_THRESHOLD = 0.05     # 占当日成交额 5%
    MAX_IMPACT_RATE = 0.02      # 冲击成本上限: 不超过交易金额的 2% (防止异常成交额数据导致天价成本)

    def __init__(self, commission_rate=None, commission_min=None,
                 etf_commission_rate=None, etf_commission_min=None,
                 stamp_tax_rate=None, transfer_fee_rate=None,
                 slippage_rate=None):
        if commission_rate is not None:
            self.COMMISSION_RATE = float(commission_rate)
        if commission_min is not None:
            self.COMMISSION_MIN = float(commission_min)
        if etf_commission_rate is not None:
            self.ETF_COMMISSION_RATE = float(etf_commission_rate)
        if etf_commission_min is not None:
            self.ETF_COMMISSION_MIN = float(etf_commission_min)
        if stamp_tax_rate is not None:
            self.STAMP_TAX_RATE = float(stamp_tax_rate)
        if transfer_fee_rate is not None:
            self.TRANSFER_FEE_RATE = float(transfer_fee_rate)
        if slippage_rate is not None:
            self.SLIPPAGE_RATE = float(slippage_rate)

    def commission_of(self, code, amount):
        """佣金 (双边): 股票与场内基金费率/最低收费分开"""
        if price_limits.is_etf(code):
            return max(amount * self.ETF_COMMISSION_RATE, self.ETF_COMMISSION_MIN)
        return max(amount * self.COMMISSION_RATE, self.COMMISSION_MIN)

    def calc_fill(self, code, direction, quantity, ref_price, day_amount=0.0):
        """计算成交价 + 各项成本

        direction: 'buy' 加价滑点, 'sell' 减价滑点
        day_amount: 当日该股票成交额 (用于冲击成本)
        返回 (fill_price, commission, stamp_tax, transfer_fee, slippage_cost, impact_cost)
        """
        if direction == "buy":
            fill_price = ref_price * (1 + self.SLIPPAGE_RATE)
        else:
            fill_price = ref_price * (1 - self.SLIPPAGE_RATE)

        amount = fill_price * quantity
        slippage_cost = abs(fill_price - ref_price) * quantity

        # 佣金 (双向, 股票最低1元 / ETF最低0.2元)
        commission = self.commission_of(code, amount)

        # 印花税 (仅卖出, ETF/LOF 免征)
        stamp_tax = (amount * self.STAMP_TAX_RATE
                     if direction == "sell" and not price_limits.is_etf(code) else 0.0)

        # 过户费 (双向)
        transfer_fee = amount * self.TRANSFER_FEE_RATE

        # 冲击成本:
        # - ETF/LOF 流动性极好, 散户量级订单冲击可忽略, 跳过
        # - 股票: 订单金额/当日成交额 > 5% 时触发, 但上限为交易金额的 2%
        #   (防止数据源成交额异常偏低时产生天价冲击成本, 导致仓位被强制缩量)
        impact_cost = 0.0
        if day_amount > 0 and not price_limits.is_etf(code):
            ratio = amount / day_amount
            if ratio > self.IMPACT_THRESHOLD:
                impact_cost = amount * (ratio ** IMPACT_COST_EXPONENT)
                impact_cost = min(impact_cost, amount * self.MAX_IMPACT_RATE)

        return (fill_price, commission, stamp_tax, transfer_fee,
                slippage_cost, impact_cost)


class Position:
    """持仓"""
    __slots__ = ("code", "entry_date", "entry_price", "quantity",
                 "entry_commission", "entry_cost_total")

    def __init__(self, code, entry_date, entry_price, quantity,
                 entry_commission, entry_cost_total):
        self.code = code
        self.entry_date = entry_date
        self.entry_price = entry_price
        self.quantity = quantity
        self.entry_commission = entry_commission
        self.entry_cost_total = entry_cost_total


class Portfolio:
    """账户与持仓管理"""

    def __init__(self, initial_capital: float):
        self.cash = initial_capital
        self.initial_capital = initial_capital
        self.positions: dict[str, Position] = {}
        self.trades = []         # 完成的配对交易 (buy→sell)
        self.fills = []          # 逐笔成交流水 (每笔买/卖独立记录)
        # 资金实时校验计数: 买入被现金约束拦截 / 账户现金触底次数
        # 正常情况下两者都应为 0 (先卖后买 + 下单前按可用资金定量)
        self.rejected_buys = 0
        self.cash_floor_hits = 0
        self.cost_summary = {
            "commission": 0.0, "stamp_tax": 0.0, "transfer_fee": 0.0,
            "slippage": 0.0, "impact": 0.0,
        }

    @property
    def holdings_count(self):
        return len(self.positions)

    def apply_fill(self, fill: FillEvent):
        """处理成交, 更新持仓与资金 (支持部分卖出)"""
        amount = fill.fill_price * fill.quantity
        realized_pnl = 0.0   # 本次卖出实现的盈亏 (买入为0)
        cash_before = self.cash

        if fill.direction == "buy":
            total_cost = amount + fill.total_cost
            # 资金实时校验: T+1 开盘实际成交价可能高于下单时估算价,
            # 导致实际扣款超出可用资金。按「含费单位成本」收缩到可用现金内的
            # 最大整手数, 并按数量等比例缩放各项费用, 保证现金永不为负。
            if total_cost > self.cash + 1e-9:
                orig_qty = max(float(fill.quantity), 1.0)
                unit_cost = total_cost / orig_qty
                max_qty = int(max(0.0, self.cash) / unit_cost) if unit_cost > 0 else 0
                max_qty = (max_qty // 100) * 100
                while max_qty >= 100:
                    scale = max_qty / orig_qty
                    if (fill.fill_price * max_qty + fill.total_cost * scale
                            <= self.cash + 1e-9):
                        break
                    max_qty -= 100
                if max_qty < 100:
                    # 可用资金不足一手 → 放弃本笔, 不留负现金
                    self.rejected_buys += 1
                    return False
                scale = max_qty / orig_qty
                fill.commission *= scale
                fill.stamp_tax *= scale
                fill.transfer_fee *= scale
                fill.slippage_cost *= scale
                fill.impact_cost *= scale
                fill.quantity = max_qty
                amount = fill.fill_price * fill.quantity
                total_cost = amount + fill.total_cost
            self.cash -= total_cost

            # 如果已有部分持仓 (部分卖出后再买回), 合并成本
            existing = self.positions.get(fill.code)
            if existing is not None:
                new_qty = existing.quantity + fill.quantity
                # entry_cost_total 只累计交易成本, 不含买入金额 (否则卖出时会把本金当成本扣掉)
                new_entry_cost = existing.entry_cost_total + fill.total_cost
                new_entry_commission = existing.entry_commission + fill.commission
                new_entry_price = (existing.entry_price * existing.quantity +
                                   fill.fill_price * fill.quantity) / new_qty
                self.positions[fill.code] = Position(
                    code=fill.code, entry_date=fill.date,
                    entry_price=new_entry_price, quantity=new_qty,
                    entry_commission=new_entry_commission,
                    entry_cost_total=new_entry_cost)
            else:
                self.positions[fill.code] = Position(
                    code=fill.code, entry_date=fill.date,
                    entry_price=fill.fill_price, quantity=fill.quantity,
                    entry_commission=fill.commission,
                    entry_cost_total=fill.total_cost)
        else:  # sell
            pos = self.positions.get(fill.code)
            if pos is None:
                return
            proceeds = amount - fill.total_cost
            self.cash += proceeds

            if fill.quantity >= pos.quantity:
                # 全仓卖出
                self.positions.pop(fill.code)
                realized_pnl = ((fill.fill_price - pos.entry_price) * pos.quantity
                                - fill.total_cost - pos.entry_cost_total)
                self.trades.append({
                    "code": fill.code,
                    "buy_date": pd.Timestamp(pos.entry_date).normalize() + pd.Timedelta(hours=9, minutes=30),
                    "sell_date": pd.Timestamp(fill.date).normalize() + pd.Timedelta(hours=9, minutes=30),
                    "buy_price": pos.entry_price,
                    "sell_price": fill.fill_price,
                    "buy_qty": pos.quantity,
                    "sell_qty": pos.quantity,
                    "shares": pos.quantity,
                    "pnl": realized_pnl,
                    "days": (fill.date - pos.entry_date).days,
                    "reason": fill.reason,
                    "cost": fill.total_cost + pos.entry_cost_total,
                })
            else:
                # 部分卖出: 只减少持仓
                realized_pnl = ((fill.fill_price - pos.entry_price) * fill.quantity
                                - fill.total_cost)
                pos.quantity -= fill.quantity
                self.trades.append({
                    "code": fill.code,
                    "buy_date": pd.Timestamp(pos.entry_date).normalize() + pd.Timedelta(hours=9, minutes=30),
                    "sell_date": pd.Timestamp(fill.date).normalize() + pd.Timedelta(hours=9, minutes=30),
                    "buy_price": pos.entry_price,
                    "sell_price": fill.fill_price,
                    "buy_qty": pos.quantity + fill.quantity,
                    "sell_qty": fill.quantity,
                    "shares": fill.quantity,
                    "pnl": realized_pnl,
                    "days": (fill.date - pos.entry_date).days,
                    "reason": fill.reason,
                    "cost": fill.total_cost,
                })

        # 资金兜底校验: 浮点误差外若仍出现负现金, 说明成交口径异常。
        # 记录并归零, 保证「账户余额始终非负」的硬约束。
        if self.cash < -1e-6:
            self.cash_floor_hits += 1
            self.cash = 0.0

        self.cost_summary["commission"] += fill.commission
        self.cost_summary["stamp_tax"] += fill.stamp_tax
        self.cost_summary["transfer_fee"] += fill.transfer_fee
        self.cost_summary["slippage"] += fill.slippage_cost
        self.cost_summary["impact"] += fill.impact_cost

        # 逐笔成交流水 (每笔买/卖独立记录, 含成交后账户余额与实现盈亏)
        # phase/time: 先卖 (09:30) 后买 (09:31), 同一交易日不得同时点双向交易
        self.fills.append({
            "date": fill.date,
            "time": "09:30:00" if fill.direction == "sell" else "09:31:00",
            "seq": len(self.fills) + 1,
            "code": fill.code,
            "direction": fill.direction,
            "price": round(fill.fill_price, 3),
            "qty": fill.quantity,
            "amount": round(amount, 2),
            "cost": round(fill.total_cost, 2),
            "cash_before": round(cash_before, 2),
            "cash_after": round(self.cash, 2),
            "pnl": round(realized_pnl, 2),
            "reason": fill.reason or "",
        })
        return True


    def total_value(self, date, bars) -> float:
        """按当日收盘价估值

        当日无K线 (停牌/数据缺口) 时退化为最近可用收盘价, 不能用 0 估值:
        否则回测最后一天缺行情会让全部持仓瞬间归零, 净值出现假性塌陷。
        """
        pv = self.cash
        for code, pos in self.positions.items():
            r = bars.row(code, date)
            if r is None:
                r = bars.last_row(code, date)
            if r is not None:
                pv += r["close"] * pos.quantity
            else:
                pv += pos.entry_price * pos.quantity
        return pv


class BaseStrategy:
    """策略基类

    子类实现 on_bar 产生买卖信号。
    函数式 select(snapshot) 策略可用 FunctionStrategyAdapter 包装。
    """

    name = "base"
    params: dict = {}

    def on_init(self, context: dict) -> None:
        pass

    def on_bar(self, event: MarketBarEvent) -> SignalEvent | None:
        """接收每日行情, 返回信号 (买入列表 + 卖出列表)"""
        return None

    def on_trade(self, fill: FillEvent) -> None:
        """成交回报回调"""
        pass

    def on_finish(self) -> None:
        pass


class FunctionStrategyAdapter(BaseStrategy):
    """把函数式 select(snapshot, **params) 包装成 BaseStrategy"""

    def __init__(self, select_fn, name="adaptive", **params):
        self.select_fn = select_fn
        self.name = name
        self.params = params
        self._pending_sells = []   # 上一选股日标记的卖出 (T+1 执行)

    def on_bar(self, event: MarketBarEvent) -> SignalEvent | None:
        date = event.date
        snap = event.snapshot
        buys = []
        sells = list(self._pending_sells)
        self._pending_sells = []

        # 选股日: 用当日截面选股
        if snap and len(snap) >= self.params.get("top_n", 5):
            # 注入财务上下文 (避免未来函数); _sel_date 供需要 as-of 的选股函数读取
            # (事件引擎 snapshot 行不含 date 字段, 见 BarIndex._cols)
            _ctx = _be().fundamental_asof(date)
            for _sc, _row in snap.items():
                if _ctx["map"]:
                    _row["_f"] = _ctx["map"].get(_sc)
                    _row["_fmed"] = _ctx["median"]
                _row["_sel_date"] = date
            try:
                selected = self.select_fn(snap, **self.params) or []
            except Exception:
                selected = []
            buys = [c for c in selected if c in snap][:self.params.get("top_n", 5)]
            # 现有持仓中不在新选股池的 → 标记卖出 (周度换仓)
            # (卖出在 ExecutionEngine 中根据持仓与 buys 决定)
        return SignalEvent(date, buys, sells) if (buys or sells) else None


# 价格触发再平衡: 单一标的相对"上次建仓/调仓价"涨跌达到该幅度 → 调回目标权重
# (仓位占比 75% 时, 价格变动 4% 仅带来约 1% 的权重变化, 单靠权重阈值会长期不调仓)
PRICE_REBAL_THRESHOLD = 0.04

# 建仓趋势确认: 周 MA30 上升之外, 还要求最近 N 个完整周为阳线 (收盘>开盘)
MA30_BULL_WEEKS = 2
# 不追高: 最新价相对周 MA30 的溢价上限 (10%); None/0 = 关闭
MA30_MAX_PREMIUM = 0.10



