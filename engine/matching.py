# -*- coding: utf-8 -*-
"""T+1 开盘撮合层 —— 事件驱动引擎与向量化引擎的唯一实现（任务 #6）

此前 FastBacktest._execute_orders/_do_fill 与 EventDrivenBacktest 的同名方法
是复制粘贴, 涨跌停拦截 / 碎单过滤 / 先卖后买 / 跌停顺延规则双份维护, 已发生
口径漂移 (fast 侧曾缺 _dust 碎单过滤与 target_mt T+1 重算)。本模块收敛为单点:

- _execute_orders: 顺延卖单重试 → 卖出阶段 → 买入阶段, 严格先卖后买
- _do_fill: 按开盘价成交 + CostModel 计费 + Portfolio 入账
- _after_fill: 成交后钩子 (事件引擎用它回调策略 on_trade; 向量化引擎空实现)

约束与事件引擎一致:
- 买入遇涨停 → 放弃本笔 (不追高), 计 buy_limit_up
- 卖出遇跌停/停牌 → 顺延到下一可卖日, 不静默丢弃
- 碎单 (< _dust) 不买卖, 清仓单不受碎单限制
- 买单带 target_mv 时按 T+1 实际开盘价反算整手数, 消除跳空建仓超配
"""
import pandas as pd

from .events import FillEvent
from .limit_rules import _order_block_reason


class MatchingMixin:
    """供 EventDrivenBacktest / FastBacktest 继承的撮合层"""

    # ---- 共享状态 (宿主类必须提供) ----
    # portfolio / bars / cost_model / limit_rules / initial_capital /
    # _pending / _deferred_sells / fill_blocks / trade_dates

    def _dust(self) -> float:
        """碎单过滤门槛: 避免微小偏离反复买卖 (100 万本金 → 3000 元)"""
        return max(500.0, min(3000.0, self.initial_capital * 0.003))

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
        self._after_fill(fill)
        return True

    def _after_fill(self, fill) -> None:
        """成交后钩子; 事件引擎覆盖为 strategy.on_trade(fill)"""
        return None

    def _execute_orders(self, date):
        """T+1 开盘撮合待执行订单 (涨跌停约束 + 碎单过滤 + 先卖后买)"""
        if not self._pending and not self._deferred_sells:
            return
        enforce = bool(self.limit_rules.get("enforce", True))
        if not enforce:
            self._deferred_sells.clear()
        executed = False
        dust = self._dust()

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
        #    调仓换标的时卖出回笼资金必须先入账再用于买入, 同一交易日不允许
        #    先买后卖 (否则可用资金不足会透支)。
        pending = self._pending
        sell_orders = [o for o in pending if o.direction == "sell"]
        buy_orders = [o for o in pending if o.direction == "buy"]

        # 2a) 卖出阶段: 回笼资金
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
            if (_pos is not None and order.quantity * _px < dust
                    and order.quantity < _pos.quantity):
                continue  # 碎单不卖 (清仓单不受限制)
            if self._do_fill(order, date, row):
                executed = True

        # 2b) 买入阶段: 只使用卖出后已到账的现金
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
            # 按 T+1 实际成交价重算股数: 信号用 T 日收盘价算目标, 撮合却在 T+1
            # 开盘, 跳空会让实际买入金额偏离目标市值 (建仓超配 → 首次下跌触发
            # 变成减仓)。用「目标市值 / 开盘价」反算整手数; 现金不足仍由
            # apply_fill 收缩。
            _tgt = getattr(order, "target_mv", 0.0)
            if _tgt and _px > 0:
                order.quantity = max(int(_tgt / _px // 100) * 100, 0)
            if order.quantity * _px < dust:
                continue  # 碎单不买
            if self._do_fill(order, date, row):
                executed = True

        if executed:
            self.trade_dates.add(date)
        self._pending = []
