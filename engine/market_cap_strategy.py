# -*- coding: utf-8 -*-
"""从 backtest_engine.py 自动拆出的模块 (重构 v1.0.0)"""
import pandas as pd
import numpy as np
import os

from concurrent.futures import ThreadPoolExecutor, as_completed
import price_limits

from .events import MarketBarEvent, OrderEvent, SignalEvent, FillEvent, Portfolio
from .strategy_base import (BaseStrategy, FunctionStrategyAdapter,
                            PRICE_REBAL_THRESHOLD, MA30_BULL_WEEKS,
                            MA30_MAX_PREMIUM, _entry_confirm_ok)
from .universe import _filter_market_cap_universe
from .ma30 import (ma30_slope_up, ma30_close_below, ma30_rising_weeks,
                   fundamental_asof, build_ma30_cache,
                   dividend_years_asof)
from .strategies import _est_pe_pb
from .constants import (MARKET_CAP_MIN_DEFAULT, MARKET_CAP_MAX_DEFAULT,
                        CAP_CHANGE_THRESHOLD, REBALANCE_THRESHOLD,
                        AMOUNT_YI_DIVISOR, WEEKLY_RESAMPLE_FREQ)

"""MarketCapStrategy 完整实现 + 参数映射"""



def _be():
    """兼容层: 测试用 mock.patch.object(backtest_engine, ...) 打桩辅助函数时,
    调用必须经 backtest_engine 命名空间解析 (拆分前单模块即如此解析)."""
    import backtest_engine
    return backtest_engine



class MarketCapStrategy(BaseStrategy):
    """
    市值策略: 15-200亿市值主板, 等比例买入总金额的75%, 动态再平衡

    交易规则:
      1. 选股: 市值 15-200亿主板 (排除创业板/科创板), 上市 ≥3年, 按市值从小到大选 top_n
      2. 不良标的剔除 (需财务数据, 无数据自动放行):
         - ST/*ST/退市整理 (监管/造假高发)
         - 现金流背离: 盈利但经营现金流为负 (纸面利润, 造假预警)
         - 虚假盈利: 主业亏损靠变卖资产/营业外撑利润, 或营业外贡献过半
         - 长期不分红: 近 dividend_years 个完整财年无现金分红
      3. 建仓: 总账户市值 * weight_fraction (默认75%), 等比例分给 top_n 只
      4. 再平衡 (每日检查, 只调整自身偏离的标的):
         a) 标的市值(价格)相对建仓基准变化 ≥ cap_change_threshold (默认4%)
            → 下跌补仓 / 上涨减仓, 回到单只目标市值
         b) 单只持仓市值相对目标仓位偏离 ≥ rebalance_threshold (默认5%) → 补仓/减仓
         单只目标市值 = 账户总市值 × weight_fraction / 持仓数 (各标的相同目标)
         买单受可用现金约束 (卖单回款先计入), 不会透支
      5. 交易数量对100取整 (A股标准)
      6. 标的池 (universe): 指定后跳过市值/财务选股, 只在该池内建仓/调仓
         (单标的验证用, 如 universe=["sz159509"] + top_n=1)
      7. 调仓方式 rebalance_mode:
         - "deviation": 上条 4 的偏离度再平衡, 每日检查, 换手高
         - "topk_drop" (借 Qlib Topk-Drop): 持仓跌出候选前 top_n+rank_buffer 名才换出,
           空槽位才补新标的; 不做偏离度再平衡, 显著降低换手与成本
           rank_swap=False (界面默认) 时关闭「排名跌出换股」, 只有止损清出空槽才补位;
           此时股票仍走偏离度再平衡 (低买高卖 ±4% / ≥5% 权重)
         - 指定标的池 (universe) 时没有排名概念, topk_drop 自动退化为偏离度再平衡
      8. 标的池类型 pool_type:
         - "stock": 上条 1-3 的股票口径 (市值区间 + 财务/分红/ST 剔除 + 市值升序)
         - "etf": 场内 ETF 口径 (无财务/分红/市值概念), 按多周期动量加权分降序排名,
           叠加近 20 日日均成交额 >= etf_min_amount 亿元 的流动性门槛、最少
           etf_min_history 根K线的数据长度门槛; 建仓/调仓/撮合/成本与股票版完全一致
         - ETF 风控因子 (数据来自华泰柏瑞增强表, 缺失时自动不拦截):
           溢价率 > etf_premium_cap(%) 剔除; 近5日净申购/规模 < etf_flow_min(%) 剔除;
           etf_mkt_flow_guard=True 时全市场股票型 ETF 资金持续净流出 → 清仓
    """

    name = "市值策略"

    def __init__(self, top_n=3, cap_min=MARKET_CAP_MIN_DEFAULT,
                 cap_max=MARKET_CAP_MAX_DEFAULT,
                 weight_fraction=0.75, cap_change_threshold=CAP_CHANGE_THRESHOLD,
                 rebalance_threshold=REBALANCE_THRESHOLD, min_listed_years=3.0,
                 exclude_st=True, exclude_ocf_diverge=True,
                 exclude_nonop_profit=True, exclude_no_dividend=True,
                 dividend_years=3, ma30_lookback=5, universe=None,
                 ma30_exit=True, ma30_entry_weeks=1,
                 ma30_exit_confirm_weeks=1,
                 rebalance_mode="deviation", rank_buffer=2,
                 rank_swap=True,
                 check_freq="daily",
                 rank_check_freq=None,
                 pool_type="stock", etf_mom_days=60,
                 etf_min_amount=0.01, etf_min_history=60,
                 etf_premium_cap=1.0, etf_flow_min=None,
                 etf_mkt_flow_guard=False, etf_mkt_flow_days=5,
                 etf_abs_mom_days=60, etf_abs_mom_min=0.0,
                 etf_max_dd_threshold=0.30, etf_require_ma60_up=True,
                 etf_ret20_min=0.0, etf_ret60_min=0.0,
                 etf_overseas_only=True, etf_reentry_priority=True,
                 etf_reentry_price=False, ma30_exit_below=False,
                 etf_standin=True,
                 ml_rank=False, ml_min_amount=None, ml_model=None):
        self.top_n = int(top_n)
        # 标的池类型: stock=股票(市值+财务筛选) / etf=ETF(动量排名+流动性门槛)
        # 两类共用同一套建仓/调仓/撮合逻辑, 只有选品规则不同
        self.pool_type = str(pool_type)
        self.etf_mom_days = int(etf_mom_days)          # 动量窗口: 20 / 60 日涨幅
        self.etf_min_amount = float(etf_min_amount)    # 近20日日均成交额下限 (亿元)
        self.etf_min_history = int(etf_min_history)    # 最少K线根数 (次新ETF数据不足)
        # ETF 风控因子 (数据来自华泰柏瑞增强表, 缺失时自动不拦截):
        # 溢价率上限(%): 超过则剔除, 0=关闭; QDII 高溢价回落是主要亏损源
        self.etf_premium_cap = float(etf_premium_cap or 0.0)
        # 近5日净申购/规模(%) 下限: 低于则剔除, None=关闭 (负值=允许小幅流出)
        self.etf_flow_min = None if etf_flow_min is None else float(etf_flow_min)
        # 市场级风控: 全市场股票型 ETF 资金持续净流出时不开新仓并清仓
        self.etf_mkt_flow_guard = bool(etf_mkt_flow_guard)
        self.etf_mkt_flow_days = int(etf_mkt_flow_days)
        # 绝对动量过滤 (ETF): 近 N 日涨幅 < 阈值 → 建仓剔除 / 持仓清仓
        # 阈值为 0 或 None 时关闭 (与界面语义一致)
        self.etf_abs_mom_days = int(etf_abs_mom_days or 60)
        self.etf_abs_mom_min = (None if etf_abs_mom_min is None
                                else float(etf_abs_mom_min))
        # 优质标的过滤 (2026-11-20): 历史最大回撤 / MA60 趋势 / 多周期动量
        self.etf_max_dd_threshold = float(etf_max_dd_threshold)
        self.etf_require_ma60_up = bool(etf_require_ma60_up)
        self.etf_ret20_min = float(etf_ret20_min)
        self.etf_ret60_min = float(etf_ret60_min)
        # 选品范围: 只做跨境(外盘)ETF 并剔除港股系 (恒生/港股通/H股/中概等)
        self.etf_overseas_only = bool(etf_overseas_only)
        # 止损后再入场优先回补原标的 (v16): 空槽补位时, 此前止损且趋势已修复的
        # 原标的排到候选最前, 不再换成当日排名第一的新标的 → 减少标的切换损耗。
        self.etf_reentry_priority = bool(etf_reentry_priority)
        # 止损后再入场判定口径 (v16): False=周K MA30 斜率转正; True=收盘重新站上周 MA30。
        # 后者在 V 型反弹里更早确认趋势修复, 缩短踏空期。
        self.etf_reentry_price = bool(etf_reentry_price)
        # 趋势止损额外条件 (v16): True 时除「MA30 走弱」外还要求收盘跌破周 MA30,
        # 过滤牛市中的浅回撤假摔 (价格未破趋势线即不清仓)。
        self.ma30_exit_below = bool(ma30_exit_below)
        # 止损后是否允许买入「替代标的」(v16): True=按当日排名补位 (原行为);
        # False=只回补此前止损且趋势已修复的原标的, 原标的未修复前该槽位留现金。
        # 目的: 避免「止损换成次优标的 → 原标的修复后无槽位可回 → 永久错失」。
        self.etf_standin = bool(etf_standin)
        self._etf_ext = None        # {premium/flow/market} 按日索引的因子字典
        self._mkt_ok = None         # {date: 市场资金流是否健康}
        # 标的池: 指定后跳过市值/财务选股, 只在这些标的内建仓与调仓 (单标的验证用)
        self.universe = [str(c) for c in universe] if universe else None
        self.cap_min = float(cap_min)
        self.cap_max = float(cap_max)
        self.weight_fraction = float(weight_fraction)
        self.cap_change_threshold = float(cap_change_threshold)
        self.rebalance_threshold = float(rebalance_threshold)
        self.min_listed_years = float(min_listed_years)
        self.exclude_st = bool(exclude_st)
        self.exclude_ocf_diverge = bool(exclude_ocf_diverge)
        self.exclude_nonop_profit = bool(exclude_nonop_profit)
        self.exclude_no_dividend = bool(exclude_no_dividend)
        self.dividend_years = int(dividend_years)
        self.ma30_lookback = int(ma30_lookback)  # 周K线 MA30 斜率判断回看周数
        self.ma30_exit = bool(ma30_exit)         # 周K线 MA30 拐头向下是否清仓换出
        # 止损确认周数 (ETF 默认 2): MA30 走弱需连续 N 个已完成周成立才清仓,
        # 过滤长牛中的单周假摔 (1=原行为, 单周即卖)
        self.ma30_exit_confirm_weeks = max(1, int(ma30_exit_confirm_weeks or 1))
        # 建仓趋势确认: 周K MA30 需连续 N 周上升 (0=关闭), 避免刚建仓就遇 MA30 走弱
        self.ma30_entry_weeks = int(ma30_entry_weeks)
        # 调仓方式: deviation=偏离度再平衡 (旧逻辑); topk_drop=排名缓冲 (借 Qlib Topk-Drop)
        self.rebalance_mode = str(rebalance_mode)
        self.rank_buffer = int(rank_buffer)      # topk_drop: 排名跌出 top_n+rank_buffer 才换出
        # 排名跌出是否换股 (2026-11-24): 默认 True 保持直调兼容;
        # 界面默认 False → 只有持仓数 < top_n (止损清出空槽) 才补位, 不做排名驱动的换股,
        # 避免频繁换股; 关闭时股票仍走第 3 步偏离度调仓 (低买高卖 ±4% / ≥5% 权重)。
        self.rank_swap = bool(rank_swap)
        # 排名检查频率: daily=每日; weekly=每周最后一个交易日
        # (ETF 60日动量排名日间噪声大, 日频检查会带来无谓换手与成本)
        self.check_freq = str(check_freq)
        # 换股/补位的排名复核周期 (2026-11-25 用户需求: 调仓保留, 换股拉长到1年或可关闭)。
        # None → 回退到 check_freq (保持股票策略与旧配置行为不变);
        # 可选 daily/weekly/monthly/quarterly/yearly/off。
        # off=关闭换股: 初始建仓后不再因排名补入新标的, 止损清出的仓位留现金,
        # 仅保留持仓内部的偏离度调仓 (低买高卖)。
        self.rank_check_freq = rank_check_freq
        _allowed = {"daily", "weekly", "monthly", "quarterly", "yearly", "off"}
        _eff = (rank_check_freq or check_freq)
        self._eff_rank_freq = _eff if _eff in _allowed else "weekly"
        self._check_days = None

        # 运行时状态 (由 on_init / on_bar 维护)
        self.portfolio = None
        self.bars = None
        self.feat = None
        self._entry_cap_ratios = {}   # {code: 建仓当日的 cap_yi}
        self._entry_prices = {}       # {code: 建仓/上次调仓当日价格} (无市值数据时用价格判断偏离)
        self._target_weights = {}     # {code: 目标权重, 初始等比例 1/top_n}
        self._last_ma30_check = {}    # {code: 上次 MA30 检查日期}
        self._ma30_cache = None       # {code: (周结束日, MA30, MA30.shift)} 预计算, 首次使用时构建
        self._reentry_codes = set()    # ETF 止损标的: 趋势修复后走快速再入场通道

        # ---- 机器学习排序 (阶段 5): 仅作用于股票池的选品次序, 默认关闭 ----
        # ml_rank=True 时, 用涨停概率模型对候选池重排 (概率高者优先);
        # 候选池仍先经原有市值/财务/MA30 过滤, 只替换"排序"这一步。
        self.ml_rank = bool(ml_rank)
        # 流动性门槛 (亿元): 20 日均成交额不足者从候选池剔除; None/0=关闭
        self.ml_min_amount = (None if ml_min_amount in (None, "", 0)
                              else float(ml_min_amount))
        self.ml_model = ml_model      # 模型 tag (None=生产模型), 供样本外 A/B
        self._ml = None               # 懒加载 ml_limit_up.Scorer
        self._ml_date_arr = {}        # {code: datetime64[ns] 数组} 成交额门槛查表用

    @property
    def n_slots(self) -> int:
        """持仓槽位数: 指定标的池时=池内标的数, 否则=top_n"""
        return len(self.universe) if self.universe else self.top_n

    def _ensure_ma30_cache(self) -> dict:
        if self._ma30_cache is None:
            self._ma30_cache = build_ma30_cache(self.feat, self.ma30_lookback)
        return self._ma30_cache

    # ---- 机器学习排序 (阶段 5) ----
    def _ensure_ml(self):
        if self._ml is None:
            import ml_limit_up
            self._ml = ml_limit_up.load(self.ml_model)
        return self._ml

    def _date_arr_of(self, code):
        """缓存某标的的日期数组 (成交额门槛按 as-of 查表)"""
        a = self._ml_date_arr.get(code)
        if a is None:
            df = self.feat.get(code) if self.feat else None
            if df is None or "date" not in df.columns:
                a = False
            else:
                a = df["date"].to_numpy().astype("datetime64[ns]")
            self._ml_date_arr[code] = a
        return a

    def _amount_ok(self, code, date) -> bool:
        """20 日均成交额是否达门槛 (ml_min_amount 单位: 亿元; amount 单位: 元)"""
        if not self.ml_min_amount:
            return True
        a = self._date_arr_of(code)
        if a is False:
            return True
        df = self.feat.get(code)
        if df is None or "amount_ma20" not in df.columns:
            return True
        i = int(np.searchsorted(a, np.datetime64(pd.Timestamp(date)), side="right")) - 1
        if i < 0:
            return False
        v = df["amount_ma20"].iloc[i]
        if v is None or not np.isfinite(v):
            return False
        return float(v) >= self.ml_min_amount * AMOUNT_YI_DIVISOR

    def _ml_rank_candidates(self, codes: list, date) -> list:
        """按次日涨停概率降序重排候选 (ml_rank 关闭/非股票池时原样返回)

        顺序即选品优先级: 补齐空槽时取靠前者; topk_drop 的排名缓冲也以此为准。
        异常时回退原顺序, 保证不影响正常回测。
        """
        if not self.ml_rank or self.pool_type != "stock" or not codes:
            return codes
        if self.ml_min_amount:
            codes = [c for c in codes if self._amount_ok(c, date)]
        if len(codes) <= 1:
            return codes
        try:
            sc = self._ensure_ml()
            scores = sc.score(self.feat, date, codes)
        except Exception:
            return codes
        if not scores:
            return codes
        return sorted(codes, key=lambda c: scores.get(c, -1.0), reverse=True)


    def _ensure_etf_ext(self) -> dict:
        """按需加载 ETF 增强因子 (溢价/资金流/全市场资金流), 只读库一次"""
        if self._etf_ext is None:
            from data_store import load_etf_factor_maps
            self._etf_ext = load_etf_factor_maps()
            if self.etf_mkt_flow_guard:
                self._mkt_ok = {}
                vals = []
                for d in sorted(self._etf_ext["market"]):
                    v = self._etf_ext["market"][d].get("stock")
                    if v is None:
                        v = self._etf_ext["market"][d].get("all")
                    vals.append(v if v is not None else np.nan)
                    win = [x for x in vals[-self.etf_mkt_flow_days:] if np.isfinite(x)]
                    need = min(2, self.etf_mkt_flow_days)
                    self._mkt_ok[d] = (sum(win) >= 0) if len(win) >= need else True
        return self._etf_ext

    def _selection_kwargs(self, date):
        """选股过滤参数: 财务/分红上下文按 as-of 加载 (避免未来函数)"""
        if self.pool_type == "etf":
            # ETF 不依赖财务/分红/市值: 只给动量/流动性/数据长度 + MA30 上下文
            kw = dict(pool_type="etf", etf_mom_days=self.etf_mom_days,
                      etf_min_amount=self.etf_min_amount,
                      etf_min_history=self.etf_min_history,
                      ma30_up_only=True, ma30_lookback=self.ma30_lookback,
                      ma30_entry_weeks=self.ma30_entry_weeks,
                      ma30_cache=self._ensure_ma30_cache(), date=date,
                      max_dd_threshold=self.etf_max_dd_threshold,
                      require_ma60_up=self.etf_require_ma60_up,
                      ret20_min=self.etf_ret20_min,
                      ret60_min=self.etf_ret60_min,
                      overseas_only=self.etf_overseas_only,
                      reentry_codes=self._reentry_codes,
                      reentry_price_mode=self.etf_reentry_price)
            # 溢价/资金流/市场风控: 仅有增强数据时才参与, 否则保持原行为
            if (self.etf_premium_cap or self.etf_flow_min is not None
                    or self.etf_mkt_flow_guard):
                ext = self._ensure_etf_ext()
                d = str(pd.Timestamp(date))[:10] if date is not None else None
                kw.update(premium_cap=self.etf_premium_cap,
                          premium_map=ext["premium"].get(d),
                          flow_min=self.etf_flow_min,
                          flow_map=ext["flow"].get(d))
                if self.etf_mkt_flow_guard and self._mkt_ok is not None:
                    kw["market_ok"] = self._mkt_ok.get(d, True)
            return kw
        f_map = None
        if self.exclude_st or self.exclude_ocf_diverge or self.exclude_nonop_profit:
            f_map = _be().fundamental_asof(date)["map"]
        div_map = None
        if self.exclude_no_dividend:
            div_map = dividend_years_asof(str(date)[:10])
        return dict(cap_min=self.cap_min, cap_max=self.cap_max,
                    min_listed_years=self.min_listed_years,
                    exclude_st=self.exclude_st,
                    exclude_ocf_diverge=self.exclude_ocf_diverge,
                    exclude_nonop_profit=self.exclude_nonop_profit,
                    exclude_no_dividend=self.exclude_no_dividend,
                    dividend_years=self.dividend_years,
                    ma30_up_only=True,
                    ma30_lookback=self.ma30_lookback,
                    ma30_entry_weeks=self.ma30_entry_weeks,
                    ma30_cache=self._ensure_ma30_cache(),
                    f_map=f_map, div_map=div_map, date=date)

    def on_init(self, context: dict) -> None:
        self.portfolio = context.get("portfolio")
        self.bars = context.get("bars")
        self.feat = context.get("feat")
        # 排名/换股复核日: daily=每个交易日; off=永不; 其余取各周期最后一个交易日
        self._check_days = self._compute_check_days()

    def _compute_check_days(self) -> set | None:
        if self.bars is None:
            return None
        freq = self._eff_rank_freq
        if freq in ("daily", "off"):
            return None
        dates = pd.DatetimeIndex(self.bars.all_dates)
        if freq == "weekly":
            groups = dates.strftime("%Y-%W")
        elif freq == "monthly":
            groups = dates.strftime("%Y-%m")
        elif freq == "quarterly":
            groups = dates.to_period("Q").astype(str)
        elif freq == "yearly":
            groups = dates.strftime("%Y")
        else:
            groups = dates.strftime("%Y-%W")
        return {pd.Timestamp(d) for d in
                pd.Series(dates).groupby(groups.to_numpy()).max().tolist()}

    def _is_check_day(self, date) -> bool:
        """排名/换股检查日: daily=每个交易日; off=永不; 其余=对应周期最后一个交易日"""
        if self._eff_rank_freq == "daily":
            return True
        if self._eff_rank_freq == "off":
            return False
        if not self._check_days:
            return True
        return pd.Timestamp(date) in self._check_days

    def _allow_rank_action(self, date, has_positions: bool) -> bool:
        """是否允许在当日进行排名驱动的换股/补位 (买入新标的)。
        - 空仓 (含初始建仓): 始终允许, 否则策略无法建仓;
        - 已有持仓: 仅在复核日允许; off 模式下永不补入新标的 (止损清出的仓位留现金)。
        调仓 (持仓内部低买高卖) 由价格/权重偏离触发, 与换股周期无关, 不受此限制。"""
        if not has_positions:
            return True
        if self._eff_rank_freq == "off":
            return False
        return self._is_check_day(date)

    def _prioritize_reentry(self, codes: list) -> list:
        """止损后再入场优先回补原标的 (v16)

        候选顺序决定空槽补位买谁: 原设计只按动量排名取第一个, 止损后往往换成
        当日排名第一的另一只 ETF, 长期把最强资产 (纳指) 换掉, 是收益差距的主因。
        这里把「此前止损且已通过趋势修复判定」的原标的排到最前, 保持原有筛选
        口径不变, 只调整优先级。开关 etf_reentry_priority=False 时恢复旧顺序。
        """
        if not codes or not self.etf_reentry_priority or not self._reentry_codes:
            return codes
        head = [c for c in codes if c in self._reentry_codes]
        if not head:
            return codes
        tail = [c for c in codes if c not in self._reentry_codes]
        return head + tail

    def _allow_candidate(self, code) -> bool:
        """空槽补位是否允许买入该标的 (v16)

        etf_standin=False 时, 只要还有「待回补的原标的」(止损集合非空), 就只允许
        买入这些原标的本身, 不买替代标的 → 避免止损后换成次优标的、原标的修复后
        再无槽位可回。
        """
        if self.etf_standin or not self._reentry_codes:
            return True
        return code in self._reentry_codes

    def _current_cap(self, code, date) -> float:
        """取标的当日市值 (亿)"""
        if self.bars is None:
            return np.nan
        row = self.bars.row(code, date)
        if row is None:
            return np.nan
        return row.get("cap_yi", np.nan)

    def _current_price(self, code, date) -> float:
        if self.bars is None:
            return np.nan
        row = self.bars.row(code, date)
        if row is None:
            # 当日无K线 (停牌/数据缺口): 退化为最近可用收盘价, 与 Portfolio.total_value 口径一致
            row = self.bars.last_row(code, date)
        if row is None:
            return np.nan
        return row.get("close", row.get("open", np.nan))

    def _round_lot(self, shares: float) -> int:
        """A股100股取整, 至少100股"""
        qty = int(shares // 100) * 100
        return max(qty, 0)

    def _weekly_closes(self, code, date=None) -> np.ndarray | None:
        """把 feat[code] 的日线 close 重采样到周线 (取该周最后一个交易日的收盘价)"""
        if self.feat is None or code not in self.feat:
            return None
        df = self.feat[code]
        close_col = "close" if "close" in df.columns else "adj_close"
        sub = df[["date", close_col]].dropna().copy()
        sub["date"] = pd.to_datetime(sub["date"])
        if date is not None:
            sub = sub[sub["date"] <= pd.Timestamp(date)]
        if len(sub) < 5:
            return None
        sub = sub.sort_values("date").set_index("date")
        # resample 到周五为界的周线, 取该周最后一个交易日的收盘价
        wk = sub[close_col].resample(WEEKLY_RESAMPLE_FREQ).last().dropna()
        return wk.values if len(wk) >= 30 else None

    def _ma30_is_decreasing(self, code, date) -> bool:
        """周K线 MA30 走弱 (趋势止损): 需连续 N 个确认周成立, N=ma30_exit_confirm_weeks

        单周口径 (N=1) 在长牛中会被单周假摔反复打出止损; N>=2 时要求
        「当前周 + 往前 N-1 周」的 MA30 斜率全部走弱才清仓, 以整周为粒度回看,
        不引入日内噪声。任一周数据不足 → False (不做判断), 与原有口径一致。
        """
        confirm = int(getattr(self, "ma30_exit_confirm_weeks", 1) or 1)
        for k in range(max(1, confirm)):
            d = date if k == 0 else pd.Timestamp(date) - pd.Timedelta(weeks=k)
            if not self._ma30_weak_at(code, d):
                return False
        return True

    def _ma30_weak_at(self, code, date) -> bool:
        """单个时点 周K线 MA30 是否在减小 (数据不足 → False, 不做判断)

        ma30_exit_below=True 时额外要求收盘跌破同周 MA30: 只有「均线走弱 + 价格
        失守趋势线」才算趋势破位, 避免牛市浅回撤中 MA30 斜率短暂转负就清仓。
        """
        if self._ma30_cache is not None or self.feat:
            up = _be().ma30_slope_up(self._ensure_ma30_cache(), code, date,
                               completed_only=self.pool_type == "etf")
            if up is not None:
                if up:
                    return False
                if getattr(self, "ma30_exit_below", False):
                    below = _be().ma30_close_below(self._ensure_ma30_cache(), code, date,
                                             completed_only=self.pool_type == "etf")
                    if below is not None:
                        return bool(below)
                return True
        closes = self._weekly_closes(code, date)
        if closes is None:
            return False
        need = 30 + self.ma30_lookback
        if len(closes) < need:
            return False
        ma30_now = closes[-30:].mean()
        ma30_past = closes[-need:-self.ma30_lookback].mean()
        return ma30_now <= ma30_past

    def _ma30_entry_ok(self, code, date) -> bool:
        """建仓趋势确认: 周K MA30 连续 N 周上升 + 最近 M 周阳线 + 不追高

        数据不足时不拦截 (与 MA30 选股过滤的放行口径一致)。
        """
        weeks = int(self.ma30_entry_weeks)
        cache = self._ensure_ma30_cache()
        if weeks > 0:
            up = _be().ma30_rising_weeks(cache, code, date, weeks)
            if up is False:
                return False
        return _be()._entry_confirm_ok(cache, code, date)

    def _abs_mom_enabled(self) -> bool:
        """绝对动量过滤是否启用 (ETF 专用, 阈值 0/None = 关闭)"""
        return (self.pool_type == "etf" and self.etf_abs_mom_min is not None
                and abs(self.etf_abs_mom_min) > 1e-12)

    def _abs_mom_ok(self, code, date) -> bool:
        """近 N 日涨幅是否不低于绝对动量阈值 (数据缺失时放行)"""
        if not self._abs_mom_enabled() or self.bars is None:
            return True
        row = self.bars.row(code, date)
        if row is None:
            return True
        r = row.get(f"ret_{self.etf_abs_mom_days}")
        if r is None or not np.isfinite(r):
            return True
        return float(r) >= self.etf_abs_mom_min

    def _build_rebalance(self, date, targets: dict, extra_cash: float = 0.0) -> list:
        """
        根据 target 市值目标生成再平衡订单 (先卖后买 + 可用现金约束)
        targets: {code: 目标市值金额}
        extra_cash: 本日另行走 sells 通道的卖单回款估算 (Topk-Drop 换股时用)
        返回: [OrderEvent] — 全部走 rebalance_orders (T+1 开盘执行)
        """
        sells, buy_requests = [], []
        # 可用现金: 当前现金 + 全部卖单回款估算 (略扣手续费), 不允许透支
        # 先结算所有卖单, 再按可用现金生成买单 (与 targets 的插入顺序无关)
        avail = max(0.0, self.portfolio.cash) + max(0.0, float(extra_cash))
        for code, target_mv in targets.items():
            pos = self.portfolio.positions.get(code)
            cur_price = self._current_price(code, date)
            if cur_price is None or np.isnan(cur_price) or cur_price <= 0:
                continue

            cur_mv = cur_price * pos.quantity if pos is not None else 0.0
            diff = target_mv - cur_mv
            # 最小交易额过滤: 既不足 100 股, 又不足 max(3000元, 持仓0.5%) → 视为噪音, 不交易
            min_trade_mv = max(3000.0, cur_mv * 0.005)
            if abs(diff) < cur_price * 100 or abs(diff) < min_trade_mv:
                continue

            if diff < 0:
                if pos is None:
                    continue
                qty = min(self._round_lot(abs(diff) / cur_price), pos.quantity)
                if qty >= 100:
                    order = OrderEvent(date, code, "sell", qty)
                    order.reason = "mc_rebalance"
                    sells.append(order)
                    avail += qty * cur_price * 0.998   # 卖单回款 (扣费后)
            else:
                qty = self._round_lot(diff / cur_price)
                buy_requests.append((code, qty, cur_price, pos is None))

        buys = []
        for code, qty, cur_price, is_new in buy_requests:
            # 现金上限: 不足则按可用现金能买的整手数部分补仓
            qty = min(qty, self._round_lot(avail / (cur_price * 1.0015)))
            if qty >= 100:
                order = OrderEvent(date, code, "buy", qty)
                order.reason = "mc_new_entry" if is_new else "mc_rebalance"
                # 附带目标市值: T+1 开盘撮合时按实际成交价重算股数,
                # 避免「信号日收盘价 → 次日开盘价」跳空导致实际买入金额偏离目标 (建仓超配)
                order.target_mv = float(targets[code])
                buys.append(order)
                avail -= qty * cur_price * 1.0015  # 含费用
        return sells + buys

    def on_bar(self, event: MarketBarEvent) -> SignalEvent | None:
        date = event.date
        snap = event.snapshot
        portfolio = self.portfolio

        total_value = portfolio.total_value(date, self.bars)

        buys = []
        sells = []
        sell_reasons = {}
        rebalance_orders = []

        # =========================================
        # 1. 换股逻辑: 持仓中某只 MA30 减小 → 卖出
        # =========================================
        if portfolio.positions:
            for code in list(portfolio.positions.keys()):
                if self.ma30_exit and self._ma30_is_decreasing(code, date):
                    sells.append(code)
                    sell_reasons[code] = "ma30_exit"
                    if self.pool_type == "etf":
                        self._reentry_codes.add(code)
                    self._entry_cap_ratios.pop(code, None)
                    self._entry_prices.pop(code, None)
                    self._target_weights.pop(code, None)
                elif self._abs_mom_enabled() and not self._abs_mom_ok(code, date):
                    # 绝对动量转弱: 强制清仓 (与 MA30 走弱同级)
                    sells.append(code)
                    sell_reasons[code] = "abs_mom_exit"
                    self._reentry_codes.add(code)
                    self._entry_cap_ratios.pop(code, None)
                    self._entry_prices.pop(code, None)
                    self._target_weights.pop(code, None)

        # =========================================
        # 2. 空仓或换股后仓位不足 → 建仓 (MA30 上升过滤)
        # =========================================
        sell_codes = set(sells)
        remaining = [c for c in portfolio.positions.keys() if c not in sell_codes]
        need_fill = self.n_slots - len(remaining)
        # 是否允许当日买入新标的 (换股/补位): 初始空仓始终允许; 已有持仓仅复核日允许;
        # off 模式下不补入新标的。调仓 (持仓内部低买高卖) 不受影响。
        regular_rank_ok = self._allow_rank_action(date, bool(remaining))
        # 止损后的快速回补不受年度/月度换股周期限制; 非复核日只允许回补旧标的
        reentry_ok = (self.pool_type == "etf" and need_fill > 0
                      and bool(self._reentry_codes) and self._eff_rank_freq != "off")
        rank_ok = regular_rank_ok or reentry_ok

        # =========================================
        # 2a. Topk-Drop 换股 (借 Qlib 思路):
        #     持仓只有跌出候选前 top_n+rank_buffer 名才卖出;
        #     空槽位才补最靠前的候选; 不做偏离度再平衡
        #     → 换手从"每天全额重排"降到"只在排名变化时换股"
        #     补充 (2026-11-22): 清仓当日即用当日排名补位, 不等到下一个检查日,
        #     保证「持仓数」始终被填满 (有合格候选时不会出现 0 仓)
        # =========================================
        if self.rebalance_mode == "topk_drop" and snap and not self.universe:
            ranked = None
            if self._is_check_day(date):
                ranked = _be()._filter_market_cap_universe(
                    snap, feat=self.feat, **self._selection_kwargs(date))
                ranked = self._ml_rank_candidates(ranked, date)
                rank_map = {c: i + 1 for i, c in enumerate(ranked)}
                keep_limit = self.n_slots + self.rank_buffer
                # 持仓跌出候选前 top_n+rank_buffer 名即换出 (2026-11-23: ETF 也启用)。
                # 此前 ETF 只靠周K MA30 走弱退出, 实测出现「排名已跌出标的池仍死扛 85 天」,
                # 是 2026 年两笔大额亏损的主要来源。
                # (2026-11-24) rank_swap=False 时关闭排名换股: 只有止损清出空槽才补位,
                #   不再因排名跌出而换股, 避免频繁换股; 接受排名跌出但未止损时的持有风险。
                if self.rank_swap:
                    for code in list(remaining):
                        r = rank_map.get(code)
                        if r is None or r > keep_limit:
                            sells.append(code)
                            sell_reasons[code] = "rank_drop"
                            remaining.remove(code)
                            sell_codes.add(code)
                            self._entry_cap_ratios.pop(code, None)
                            self._entry_prices.pop(code, None)
                            self._target_weights.pop(code, None)

            # 换出后重新计算空槽位 (上面 need_fill 是换出前的值)
            need_fill = self.n_slots - len(remaining)
            if need_fill > 0 and rank_ok:
                if ranked is None:
                    # 非检查日出现空槽 (清仓后): 用当日排名即时补位
                    ranked = _be()._filter_market_cap_universe(
                        snap, feat=self.feat, **self._selection_kwargs(date))
                    ranked = self._ml_rank_candidates(ranked, date)
                candidates = [c for c in ranked
                              if c not in portfolio.positions and c not in sell_codes
                              and (regular_rank_ok or c in self._reentry_codes)
                              and self._allow_candidate(c)
                              and self._abs_mom_ok(c, date)]
                candidates = self._prioritize_reentry(candidates)[:need_fill]
                if candidates:
                    # 按实际持仓数(remaining+candidates)均分目标仓位,
                    # 避免候选不足 n_slots 时每只只分到 1/n_slots 导致总仓位不足
                    _actual_n = len(remaining) + len(candidates)
                    target_each = total_value * self.weight_fraction / max(_actual_n, 1)
                    # 换出回款当日可用于买入 (卖单先于买单执行)
                    proceeds = 0.0
                    for code in sell_codes:
                        pos = portfolio.positions.get(code)
                        px = self._current_price(code, date)
                        if pos is not None and px and not np.isnan(px):
                            proceeds += px * pos.quantity * 0.998
                    # 新仓与存量一起回到等权: 否则旧标的独占总仓位时,
                    # 新标的只能用到剩余现金, 名义上补满槽位、实际长期严重偏仓
                    targets = {c: target_each for c in remaining + candidates}
                    rebalance_orders = self._build_rebalance(
                        date, targets, extra_cash=proceeds)
                    for code in candidates:
                        self._target_weights[code] = 1.0 / max(_actual_n, 1)
                        cap = self._current_cap(code, date)
                        if not np.isnan(cap):
                            self._entry_cap_ratios[code] = cap
                        px = self._current_price(code, date)
                        if px and not np.isnan(px):
                            self._entry_prices[code] = px
            need_fill = 0  # 本分支已处理建仓, 跳过下面的偏离度建仓

        if need_fill > 0 and snap and len(snap) >= need_fill:
            if self.universe:
                # 固定标的池 (单标的验证): 跳过市值/财务选股, 只要求当日有行情且 MA30 未走弱
                selected = []
                for code in self.universe:
                    if code in portfolio.positions or code in sell_codes:
                        continue
                    px = self._current_price(code, date)
                    if px is None or np.isnan(px):
                        continue
                    if self.ma30_exit and self._ma30_is_decreasing(code, date):
                        continue
                    if code not in self._reentry_codes and not self._ma30_entry_ok(code, date):
                        continue
                    if not self._abs_mom_ok(code, date):
                        continue
                    selected.append(code)
            elif rank_ok:
                # 选股池: MA30 上升 + 市值/财务过滤 (已由 _filter_market_cap_universe 内置)
                selected = _be()._filter_market_cap_universe(
                    snap, feat=self.feat, **self._selection_kwargs(date))
                selected = self._ml_rank_candidates(selected, date)
                # 排除已持有 + 已卖出的
                selected = [c for c in selected
                            if c not in portfolio.positions and c not in sell_codes
                            and (regular_rank_ok or c in self._reentry_codes)
                            and self._allow_candidate(c)
                            and self._abs_mom_ok(c, date)]
                selected = self._prioritize_reentry(selected)
            else:
                # 非复核日 / 关闭换股: 不补入新标的, 空槽留现金 (调仓仍在存量持仓内进行)
                selected = []
            candidates = selected[:need_fill]

            # 对 sell_codes 也清理 _target_weights (可能已在上一步清)
            for code in sells:
                self._target_weights.pop(code, None)

            # 计算: 卖出后回笼资金 + 现有持仓市值 → 均分
            # 等比例目标: 总持有标的 (remaining + candidates) 均分 weight_fraction * total_value
            held_plus_new = remaining + candidates
            # 只有真正要新建仓时才重算等权; 否则 (无候选可补) 不要每天对存量持仓做精确对齐,
            # 否则会产生每天几百股的碎单 (偏离度调仓由第 3 步的阈值逻辑负责)
            if held_plus_new and candidates:
                # 换标的时的资金闭环: 先卖出 sell_codes 回笼资金,
                # 再用「现金 + 卖出回款」按等权目标买入 remaining + candidates。
                # 卖单由 sells 通道排队, 引擎按「卖出阶段 → 买入阶段」执行。
                proceeds = 0.0
                for code in sell_codes:
                    pos = portfolio.positions.get(code)
                    px = self._current_price(code, date)
                    if pos is not None and px and not np.isnan(px):
                        proceeds += px * pos.quantity * 0.998

                # 同时维护 _target_weights (等比例)
                for code in held_plus_new:
                    self._target_weights[code] = 1.0 / len(held_plus_new)
                    if code not in remaining:
                        # 新建仓, 记录基准市值/价格
                        cap = self._current_cap(code, date)
                        if not np.isnan(cap):
                            self._entry_cap_ratios[code] = cap
                        px = self._current_price(code, date)
                        if px and not np.isnan(px):
                            self._entry_prices[code] = px

                # 统一走 rebalance_orders 精确控制数量 (含卖出回款)
                target_each = total_value * self.weight_fraction / len(held_plus_new)
                targets = {code: target_each for code in held_plus_new}
                rebalance_orders = self._build_rebalance(
                    date, targets, extra_cash=proceeds)
                buys = []  # 已由 rebalance_orders 处理

        # =========================================
        # 3. 动态调仓 (等权再平衡 + 仓位维持):
        #    a) 总持仓市值 < weight_fraction * 总资产 且差额超阈值 → 买入补足
        #    b) 多标的时, 个股市值偏离等权目标超阈值 → 卖高买低, 拉平仓位
        #    手续费感知: 预计交易金额 < 往返手续费则不调 (避免摩擦损耗)
        # =========================================
        held_codes = [c for c in portfolio.positions.keys() if c in self._target_weights]
        held_codes = [c for c in held_codes if c not in sell_codes]

        _deviation_rebal = ((self.rebalance_mode != "topk_drop")
                            or bool(self.universe)
                            or self.pool_type == "etf"
                            or not self.rank_swap)
        if _deviation_rebal and held_codes and not rebalance_orders:
            # 当前总持仓市值
            cur_total_mv = 0.0
            code_mv = {}
            for code in held_codes:
                pos = portfolio.positions.get(code)
                px = self._current_price(code, date)
                if pos is None or not px or np.isnan(px):
                    continue
                mv = px * pos.quantity
                code_mv[code] = (px, mv)
                cur_total_mv += mv

            if cur_total_mv > 0:
                n = len(code_mv)
                # 目标总持仓 = 总资产 × 仓位比例
                target_total = total_value * self.weight_fraction
                # 等权目标 = 目标总持仓 / 持仓数
                target_each = target_total / max(n, 1)

                # 阈值: 统一使用「持仓偏离阈值」(默认 5%), 不再混用市值变化阈值
                mv_thresh = max(0.0, float(self.rebalance_threshold))
                # 往返手续费率估算 (佣金+印花税+过户费, 约 0.25%)
                fee_rate = 0.0025

                targets = {}
                for code, (px, cur_mv) in code_mv.items():
                    dev = cur_mv / target_each - 1.0 if target_each > 0 else 0.0
                    # 价格触发: 相对上次建仓/调仓价涨跌超 4% → 视为需要调回目标权重
                    base_px = self._entry_prices.get(code)
                    dev_px = (px / base_px - 1.0) if (base_px and base_px > 0) else 0.0
                    # 触发条件:
                    #   股票: 权重偏离超阈值 或 价格涨跌超 4% (严格执行低买高卖)
                    #   ETF : 下跌 ≥4% 补仓, 或权重偏离 ≥5% 再平衡;
                    #         上涨未达权重阈值时不因 +4% 削赢 (2026-11-23 确认)
                    if self.pool_type == "etf":
                        if not (dev_px <= -PRICE_REBAL_THRESHOLD
                                or abs(dev) >= mv_thresh):
                            continue
                    elif abs(dev) < mv_thresh and abs(dev_px) < PRICE_REBAL_THRESHOLD:
                        continue
                    # 手续费感知: 调整金额不足以覆盖往返手续费则不调
                    adj_amount = abs(cur_mv - target_each)
                    if adj_amount < target_each * fee_rate:
                        continue
                    # 100 股整数倍约束: 调整量不足 100 股则不调
                    if adj_amount < px * 100:
                        continue
                    targets[code] = target_each

                # 总仓位不足: 以「个体调仓后的预计总市值」判断是否仍低于阈值。
                # 避免单标的偏离时连带触发其他处于阈值内的标的 (测试: 单标的偏离不得连带调仓)。
                proj_total = cur_total_mv
                for code, tgt in targets.items():
                    proj_total += (tgt - code_mv[code][1])
                total_dev = proj_total / target_total - 1.0 if target_total > 0 else 0.0
                if total_dev < -mv_thresh and targets:
                    # 差额仅分摊给已触发调仓的标的, 不再新增处于阈值内的标的
                    shortfall = (target_total - proj_total) / len(targets)
                    for code in list(targets.keys()):
                        px, cur_mv = code_mv[code]
                        tgt = min(targets[code] + shortfall, target_each * (1 + mv_thresh))
                        if (tgt - cur_mv) >= px * 100:
                            targets[code] = tgt

                if targets:
                    rebalance_orders = self._build_rebalance(date, targets)

        if buys or sells or rebalance_orders:
            return SignalEvent(date, buys=buys, sells=sells,
                               rebalance_orders=rebalance_orders,
                               sell_reasons=sell_reasons)
        return None

    def on_trade(self, fill: FillEvent) -> None:
        """成交后以实际成交价重置调仓基准
        (信号用 T 日收盘价, 撮合在 T+1 开盘, 两者差额会反复触发再平衡)
        """
        code = fill.code
        if fill.direction == "sell" and code not in self.portfolio.positions:
            # 已清仓 (MA30 走弱换出): 基准一并清除, 重新建仓时再记录
            self._entry_cap_ratios.pop(code, None)
            self._entry_prices.pop(code, None)
            return
        if fill.direction == "buy":
            self._reentry_codes.discard(code)
        px = fill.fill_price
        if px and not np.isnan(px):
            self._entry_prices[code] = px
        cap = self._current_cap(code, fill.date)
        if not np.isnan(cap):
            self._entry_cap_ratios[code] = cap


def market_cap_from_params(params: dict) -> MarketCapStrategy:
    """按参数字典构造 MarketCapStrategy (回测页与模拟交易共用同一映射)"""
    return MarketCapStrategy(
        top_n=params["top_n"],
        universe=params.get("universe") or None,
        pool_type=params.get("pool_type", "stock"),
        etf_mom_days=params.get("etf_mom_days", 60),
        etf_min_amount=params.get("etf_min_amount", 0.01),
        etf_min_history=params.get("etf_min_history", 120),
        cap_min=params.get("cap_min", MARKET_CAP_MIN_DEFAULT),
        cap_max=params.get("cap_max", MARKET_CAP_MAX_DEFAULT),
        weight_fraction=params["weight_fraction"],
        cap_change_threshold=params["cap_change_threshold"],
        rebalance_threshold=params["rebalance_threshold"],
        min_listed_years=params.get("min_listed_years", 3.0),
        exclude_st=params.get("exclude_st", True),
        exclude_ocf_diverge=params.get("exclude_ocf_diverge", True),
        exclude_nonop_profit=params.get("exclude_nonop_profit", True),
        exclude_no_dividend=params.get("exclude_no_dividend", True),
        dividend_years=params.get("dividend_years", 3),
        ma30_lookback=params["ma30_lookback"],
        ma30_exit=params["ma30_exit"],
        ma30_entry_weeks=params["ma30_entry_weeks"],
        ma30_exit_confirm_weeks=params.get("ma30_exit_confirm_weeks", 1),
        ma30_exit_below=params.get("ma30_exit_below", False),
        etf_standin=params.get("etf_standin", True),
        rebalance_mode=params["rebalance_mode"],
        rank_buffer=params["rank_buffer"],
        rank_swap=params.get("rank_swap", True),
        check_freq=params.get("check_freq", "daily"),
        rank_check_freq=params.get("rank_check_freq"),
        etf_premium_cap=params.get("etf_premium_cap", 0.0),
        etf_flow_min=params.get("etf_flow_min"),
        etf_mkt_flow_guard=params.get("etf_mkt_flow_guard", False),
        etf_mkt_flow_days=params.get("etf_mkt_flow_days", 5),
        etf_abs_mom_days=params.get("etf_abs_mom_days", 60),
        etf_abs_mom_min=params.get("etf_abs_mom_min", 0.0),
        etf_max_dd_threshold=params.get("etf_max_dd_threshold", 0.30),
        etf_require_ma60_up=params.get("etf_require_ma60_up", True),
        etf_ret20_min=params.get("etf_ret20_min", 0.0),
        etf_ret60_min=params.get("etf_ret60_min", 0.0),
        etf_overseas_only=params.get("etf_overseas_only", True),
        ml_rank=params.get("ml_rank", False),
        ml_min_amount=params.get("ml_min_amount"),
        ml_model=params.get("ml_model"),
    )



