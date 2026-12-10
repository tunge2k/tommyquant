# -*- coding: utf-8 -*-
"""
抓涨停策略回测引擎 —— 模块化重构版 (v1.0.0)

原 3753 行单文件已按职责拆分为 engine/ 子包：
  cache / utils / factors / barindex / strategies / ma30
  universe / events / strategy_base / market_cap_strategy
  limit_rules / event_driven / facade

本文件保留为兼容入口：所有 `from backtest_engine import X`
的既有调用零改动，继续可用。
"""
from engine.cache import *
from engine.utils import *
from engine.factors import *
from engine.barindex import *
from engine.strategies import *
from engine.ma30 import *
from engine.universe import *
from engine.events import *
from engine.strategy_base import *
from engine.market_cap_strategy import *
from engine.limit_rules import *
from engine.event_driven import *
from engine.facade import *

# 私有函数 (以 _ 开头, 不被 * 导出): 显式 re-export 保兼容
from engine.universe import _filter_market_cap_universe, _filter_etf_universe
from engine.factors import _etf_name_map, _adjust_fund_dividends, _adjust_fund_splits
from engine.strategy_base import _entry_confirm_ok
from engine.limit_rules import _order_block_reason
from engine.strategies import _est_pe_pb
