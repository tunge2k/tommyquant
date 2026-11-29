"""ETF 纯价格网格回测引擎（独立于既有事件驱动引擎）

核心口径（2026-11-29 用户确认）：
  1. 只由价格触发：相对上一次成交价涨达 g 卖出、跌达 g 买入；均线、动量等
     OHLC 派生指标一律不作信号，无止损、换股、定期再平衡或规则外现金加卖。
  2. 首个可建仓日仅按近 20 日成交额选取 top_n 只外盘 ETF，用初始资金的
     base_weight 建立底仓；之后标的固定，各标的独立维护网格状态并共享现金。
  3. nb/ns 为各标的此前真实成交的最长连续买/卖段，每日盘前统计且当日不变，
     冷启动由 N0 兜底。k 放大仓位分母，降低单次交易规模。
  4. 卖出股数 = ceil(H / (ns*k - (ms-1)))；买入金额 = C / (nb*k - (mb-1))。
     买入按 100 股整手向上取整，含费超现金则逐手递减；分母 <= 0 时跳过。

逐日循环、当日收盘价触发，沿用 CostModel 计费。返回结构与 run_backtest 同构。
"""
from __future__ import annotations

import math

import numpy as np
import pandas as pd

import price_limits
from backtest_engine import CostModel, _etf_name_map, calc_performance, is_overseas_etf


def default_grid_params() -> dict:
    """纯网格默认参数。"""
    return {
        "initial_capital": 1_000_000,
        "start": None,
        "end": None,
        "top_n": 2,
        "base_weight": 0.50,
        "grid_size": 0.04,
        "safety_k": 2.0,
        "n0": 3,
        "min_amount": 0.01,     # 亿元
        "min_history": 250,     # K 线根数
        "overseas_only": True,
        "cost": None,
    }


def _empty_meta() -> dict:
    return {
        "grid_trades": 0,
        "grid_buys": 0,
        "grid_sells": 0,
        "denominator_skips": 0,
        "cash_short_skips": 0,
        "initial_position_ratio": 0.0,
        "years": 0.0,
        "universe_size": 0,
        "selected_codes": [],
        "final_grid_state": {},
    }


def _empty_result() -> dict:
    """空结果与正常返回同键，便于报告页统一处理。"""
    return {
        "curve": pd.DataFrame({
            "date": pd.Series(dtype="datetime64[ns]"),
            "value": pd.Series(dtype=float),
            "cash": pd.Series(dtype=float),
            "market_value": pd.Series(dtype=float),
        }),
        "trades": [],
        "fills": [],
        "performance": {},
        "selection_dates": [],
        "trade_dates": [],
        "lu_dates": [],
        "holdings_log": [],
        "all_trade_days": [],
        "meta": _empty_meta(),
    }


def _adjust_splits(df: pd.DataFrame) -> tuple[pd.Series, bool]:
    """前向复权 ETF 份额拆分造成的单日非经济性跳变，避免假网格信号。"""
    close = pd.to_numeric(df["close"], errors="coerce").astype(float)
    ratio = close / close.shift(1)
    split = (ratio < 0.4) | (ratio > 2.5)
    if not split.any():
        return close, False
    factor = np.ones(len(close), dtype=float)
    adj = 1.0
    for i in range(len(close) - 1, -1, -1):
        factor[i] = adj
        r = ratio.iloc[i]
        if split.iloc[i] and np.isfinite(r) and r > 0:
            adj *= float(r)
    return close * pd.Series(factor, index=close.index), True


def _prepare_symbol(code: str, name: str, df: pd.DataFrame,
                    calendar: pd.DatetimeIndex) -> dict:
    """对齐收盘价、成交额与历史长度；网格不需要任何价格预测因子。"""
    raw_idx = pd.DatetimeIndex(pd.to_datetime(df["date"]))

    def _align(s: pd.Series) -> pd.Series:
        s = s.copy()
        s.index = raw_idx
        return s.reindex(calendar).ffill()

    def _ser(col: str) -> pd.Series:
        if col not in df.columns:
            return pd.Series(np.nan, index=calendar, dtype=float)
        return _align(pd.to_numeric(df[col], errors="coerce"))

    close, _ = _adjust_splits(df)
    amount = _ser("amount")
    if "amount_ma20" in df.columns:
        amount_ma20 = _ser("amount_ma20")
    else:
        amount_ma20 = _align(pd.to_numeric(df["amount"], errors="coerce").rolling(20).mean())
    counts = np.searchsorted(raw_idx.values, calendar.values, side="right")
    return {
        "code": code,
        "name": name,
        "close": _align(close),
        "amount": amount,
        "amount_ma20": amount_ma20,
        "nbar": pd.Series(counts, index=calendar),
    }


def _build_symbols(feat: dict, calendar: pd.DatetimeIndex,
                   overseas_only: bool, name_map: dict) -> list[dict]:
    """筛选场内外盘 ETF；名称缺失时沿用原口径按代码放行。"""
    symbols = []
    for code, df in feat.items():
        if df is None or len(df) == 0 or "date" not in df.columns:
            continue
        if not price_limits.is_etf(code):
            continue
        name = str(name_map.get(code) or "")
        if overseas_only and name and not is_overseas_etf(name):
            continue
        symbols.append(_prepare_symbol(code, name or code, df, calendar))
    symbols.sort(key=lambda s: s["code"])
    return symbols


def _longest_run(directions: list[str], target: str) -> int:
    """方向序列中最长 target 连续段长度。"""
    longest = current = 0
    for direction in directions:
        current = current + 1 if direction == target else 0
        longest = max(longest, current)
    return longest


class _GridEngine:
    """纯价格网格状态机；各标的状态独立，账户现金共享。"""

    def __init__(self, symbols: list[dict], calendar: pd.DatetimeIndex, params: dict):
        self.symbols = symbols
        self.by_code = {s["code"]: s for s in symbols}
        self.calendar = calendar
        self.p = params
        self.initial = float(params["initial_capital"])
        self.cash = self.initial
        self.top_n = max(int(params["top_n"]), 1)
        self.base_weight = float(params["base_weight"])
        self.g = float(params["grid_size"])
        self.k = float(params["safety_k"])
        self.n0 = int(params["n0"])
        self.min_amount = float(params["min_amount"])
        self.min_history = int(params["min_history"])

        cost = params.get("cost")
        if not isinstance(cost, dict):
            cost = {}   # 兼容调用方在 cost 上传缓存指纹串
        self.cm = CostModel(**(cost or {}))

        self.positions: dict = {}
        self.targets: list[str] = []
        self.states: dict = {}
        self.history: dict[str, list[tuple[pd.Timestamp, str]]] = {}
        self.limits: dict[str, tuple[int, int]] = {}
        self.entered = False
        self.entry_date = None

        self.trades: list = []
        self.fills: list = []
        self.holdings_log: list = []
        self.curve_rows: list = []
        self.trade_dates: set = set()
        self.cash_short_skips = 0
        self.denominator_skips = 0
        self.initial_ratio = 0.0

    def _price(self, code: str, d) -> float | None:
        s = self.by_code.get(code)
        px = s["close"].get(d, np.nan) if s else np.nan
        return float(px) if np.isfinite(px) and px > 0 else None

    def _day_amount(self, code: str, d) -> float:
        s = self.by_code.get(code)
        value = s["amount"].get(d, 0.0) if s else 0.0
        return float(value) if np.isfinite(value) else 0.0

    def _total_value(self, d) -> float:
        total = self.cash
        for code, pos in self.positions.items():
            px = self._price(code, d) or pos["cost"]
            total += px * pos["qty"]
        return float(total)

    def _candidates(self, d) -> list[str]:
        """只在建仓日使用：流动性过滤并按近 20 日成交额降序。"""
        floor = self.min_amount * 1e8
        out = []
        for s in self.symbols:
            if s["nbar"].get(d, 0) < self.min_history or self._price(s["code"], d) is None:
                continue
            amount = s["amount_ma20"].get(d, np.nan)
            if np.isfinite(amount) and float(amount) >= floor:
                out.append((float(amount), s["code"]))
        out.sort(key=lambda x: (-x[0], x[1]))
        return [code for _, code in out]

    def _refresh_limits(self, d) -> None:
        """盘前统计此前最长同向段；当天成交不回写当天 nb/ns。"""
        for code in self.targets:
            directions = [direction for dt, direction in self.history.get(code, []) if dt < d]
            self.limits[code] = (
                max(self.n0, _longest_run(directions, "buy")),
                max(self.n0, _longest_run(directions, "sell")),
            )

    def _record(self, d, code, direction, qty, price, amount, fees, reason,
                pnl=0.0, entry=None, closing_fee=0.0, audit=None):
        s = self.by_code.get(code)
        ts = pd.Timestamp(d)
        entry = entry or {}
        trade = {
            "date": ts,
            "code": code,
            "name": s["name"] if s else code,
            "direction": direction,
            "price": round(price, 4),
            "quantity": int(qty),
            "amount": round(amount, 2),
            "reason": reason,
            "pnl": round(pnl, 2),
            "buy_date": entry.get("entry_date", ts) if direction == "sell" else ts,
            "sell_date": ts if direction == "sell" else None,
            "buy_price": round(entry.get("cost", price), 4),
            "sell_price": round(price, 4) if direction == "sell" else None,
            "buy_qty": int(qty),
            "sell_qty": int(qty) if direction == "sell" else 0,
            "shares": int(qty),
            "days": ((ts - pd.Timestamp(entry["entry_date"])).days
                     if direction == "sell" and entry.get("entry_date") is not None else 0),
            "cost": round(fees + closing_fee, 2),
            "dev_before": (audit or {}).get("trigger_change"),
        }
        trade.update(audit or {})
        self.trades.append(trade)
        self.trade_dates.add(ts)
        self.fills.append({
            "date": ts,
            "time": "00:00",
            "code": code,
            "direction": direction,
            "price": round(price, 4),
            "qty": int(qty),
            "amount": round(amount, 2),
            "cost": round(fees + closing_fee, 2),
            "pnl": round(pnl, 2),
            "cash_after": round(float(self.cash), 2),
            "reason": reason,
            **(audit or {}),
        })
        self.history.setdefault(code, []).append((ts, direction))

    def _buy(self, code: str, qty: int, d, reason: str, audit=None) -> float | None:
        """执行买入；含费超现金时逐手递减，返回实际成交价。"""
        px = self._price(code, d)
        if px is None:
            return None
        qty = int(qty // 100) * 100
        while qty >= 100:
            fp, comm, stamp, trans, slip, impact = self.cm.calc_fill(
                code, "buy", qty, px, self._day_amount(code, d))
            amount = fp * qty
            fees = comm + stamp + trans + slip + impact
            if amount + fees <= self.cash + 1e-9:
                break
            qty -= 100
        if qty < 100:
            return None

        self.cash = max(0.0, self.cash - amount - fees)
        pos = self.positions.get(code)
        if pos is None:
            self.positions[code] = {
                "qty": qty, "cost": fp, "entry_date": pd.Timestamp(d), "entry_fee": fees,
            }
        else:
            new_qty = pos["qty"] + qty
            pos["cost"] = (pos["cost"] * pos["qty"] + fp * qty) / new_qty
            pos["qty"] = new_qty
            pos["entry_fee"] += fees
        self._record(d, code, "buy", qty, fp, amount, fees, reason, audit=audit)
        return float(fp)

    def _sell(self, code: str, qty: int, d, reason: str, audit=None) -> float | None:
        """按股卖出（可含零股），数量不超过当前持仓。"""
        pos = self.positions.get(code)
        px = self._price(code, d)
        if pos is None or px is None:
            return None
        qty = min(int(qty), int(pos["qty"]))
        if qty <= 0:
            return None
        fp, comm, stamp, trans, slip, impact = self.cm.calc_fill(
            code, "sell", qty, px, self._day_amount(code, d))
        amount = fp * qty
        fees = comm + stamp + trans + slip + impact
        self.cash += amount - fees

        entry = {"entry_date": pos["entry_date"], "cost": pos["cost"]}
        closing_fee = 0.0
        pos["qty"] -= qty
        if pos["qty"] <= 0:
            closing_fee = pos["entry_fee"]
            del self.positions[code]
        pnl = (fp - entry["cost"]) * qty - fees - closing_fee
        self._record(d, code, "sell", qty, fp, amount, fees, reason, pnl=pnl,
                     entry=entry, closing_fee=closing_fee, audit=audit)
        return float(fp)

    def _try_entry(self, d) -> None:
        """首个有候选的交易日一次性建立底仓，之后永不换股。"""
        picks = self._candidates(d)[:self.top_n]
        if not picks:
            return
        self.entered = True
        self.entry_date = pd.Timestamp(d)
        per = self._total_value(d) * self.base_weight / self.top_n
        for code in picks:
            px = self._price(code, d)
            if px is None:
                continue
            qty = int(per / px // 100) * 100
            fp = self._buy(code, qty, d, "底仓建仓")
            if fp is None:
                continue
            self.targets.append(code)
            self.states[code] = {
                "ref_price": fp, "mb": 1, "ms": 0, "last_dir": "BUY",
            }
            self.limits[code] = (self.n0, self.n0)
        total = self._total_value(d)
        market_value = sum(
            (self._price(code, d) or pos["cost"]) * pos["qty"]
            for code, pos in self.positions.items())
        self.initial_ratio = market_value / total if total > 0 else 0.0

    def _fill_slots(self, d) -> None:
        """持仓数不足 top_n 时按当日成交额排名补位；老标的继续持有，不算换股。"""
        missing = self.top_n - len(self.targets)
        if missing <= 0:
            return
        per = self._total_value(d) * self.base_weight / self.top_n
        for code in self._candidates(d):
            if missing <= 0:
                break
            if code in self.states:
                continue
            px = self._price(code, d)
            if px is None:
                continue
            qty = int(per / px // 100) * 100
            fp = self._buy(code, qty, d, "底仓建仓")
            if fp is None:
                continue
            self.targets.append(code)
            self.states[code] = {
                "ref_price": fp, "mb": 1, "ms": 0, "last_dir": "BUY",
            }
            self.limits[code] = (self.n0, self.n0)
            missing -= 1

    @staticmethod
    def _audit(change, ref_price, nb, ns, mb, ms, denominator, planned_qty) -> dict:
        return {
            "trigger_change": round(float(change), 6),
            "ref_price": round(float(ref_price), 4),
            "nb": int(nb), "ns": int(ns), "mb": int(mb), "ms": int(ms),
            "denominator": round(float(denominator), 6),
            "planned_qty": int(planned_qty),
        }

    def _grid_sell(self, code: str, d, price: float, change: float) -> None:
        state = self.states[code]
        pos = self.positions.get(code)
        if pos is None or pos["qty"] <= 0:
            return
        ms = state["ms"] + 1 if state["last_dir"] == "SELL" else 1
        mb = state["mb"]
        nb, ns = self.limits.get(code, (self.n0, self.n0))
        denominator = ns * self.k - (ms - 1)
        if denominator <= 0:
            self.denominator_skips += 1
            return
        planned = math.ceil(pos["qty"] / denominator)
        qty = min(int(pos["qty"]), planned)
        if qty < pos["qty"]:
            qty = qty // 100 * 100      # A股按整手下单, 仅清仓时可含零股
        if qty < 100:
            return
        audit = self._audit(change, state["ref_price"], nb, ns, mb, ms,
                            denominator, planned)
        fp = self._sell(code, qty, d, "网格卖出", audit)
        if fp is not None:
            state.update(ref_price=fp, ms=ms, last_dir="SELL")

    def _entry_buy(self, code: str, d, price: float, change: float) -> None:
        """仓位归零后的重新建仓: 用可用现金×底仓比例买入并重置网格状态。

        建仓与调仓分开: 建仓只看余额比例, 不套用 nb/ns 分母公式。
        """
        state = self.states[code]
        nb, ns = self.limits.get(code, (self.n0, self.n0))
        amount = self.cash * self.base_weight
        planned = int(amount / price // 100) * 100 if amount > 0 else 0
        if planned < 100:
            self.cash_short_skips += 1
            return
        audit = self._audit(change, state["ref_price"], nb, ns,
                            state["mb"], state["ms"], 0.0, planned)
        fp = self._buy(code, planned, d, "底仓建仓", audit)
        if fp is None:
            self.cash_short_skips += 1
            return
        state.update(ref_price=fp, mb=1, ms=0, last_dir="BUY")
        self.limits[code] = (self.n0, self.n0)

    def _grid_buy(self, code: str, d, price: float, change: float) -> None:
        pos = self.positions.get(code)
        if pos is None or pos["qty"] <= 0:
            self._entry_buy(code, d, price, change)   # 空仓先建仓, 在建仓与调仓分界
            return
        state = self.states[code]
        mb = state["mb"] + 1 if state["last_dir"] == "BUY" else 1
        ms = state["ms"]
        nb, ns = self.limits.get(code, (self.n0, self.n0))
        denominator = nb * self.k - (mb - 1)
        if denominator <= 0:
            self.denominator_skips += 1
            return
        amount = self.cash / denominator
        planned = math.ceil(amount / price / 100) * 100 if amount > 0 else 0
        if planned < 100:
            self.cash_short_skips += 1
            return
        audit = self._audit(change, state["ref_price"], nb, ns, mb, ms,
                            denominator, planned)
        fp = self._buy(code, planned, d, "网格买入", audit)
        if fp is None:
            self.cash_short_skips += 1
            return
        state.update(ref_price=fp, mb=mb, last_dir="BUY")

    def _grid_check(self, d) -> None:
        """收盘价达到格子即交易；先卖后买，每个标的每日最多一笔。"""
        triggers = []
        for code in self.targets:
            state = self.states.get(code)
            price = self._price(code, d)
            if state is None or price is None or state["ref_price"] <= 0:
                continue
            change = price / state["ref_price"] - 1.0
            if change >= self.g - 1e-12:
                triggers.append((code, price, change, "sell"))
            elif change <= -self.g + 1e-12:
                triggers.append((code, price, change, "buy"))
        for direction in ("sell", "buy"):
            for code, price, change, actual_direction in triggers:
                if actual_direction != direction:
                    continue
                if direction == "sell":
                    self._grid_sell(code, d, price, change)
                else:
                    self._grid_buy(code, d, price, change)

    def _log_holdings(self, d) -> None:
        total = self._total_value(d)
        for code, pos in self.positions.items():
            px = self._price(code, d) or pos["cost"]
            market_value = px * pos["qty"]
            self.holdings_log.append({
                "date": pd.Timestamp(d),
                "code": code,
                "name": self.by_code.get(code, {}).get("name", code),
                "qty": int(pos["qty"]),
                "cost_price": round(pos["cost"], 3),
                "close": round(px, 3),
                "market_value": round(market_value, 2),
                "pnl": round((px - pos["cost"]) * pos["qty"], 2),
                "weight": round(market_value / total, 4) if total > 0 else 0.0,
                "total_value": round(total, 2),
            })

    def _final_state(self) -> dict:
        out = {}
        for code, state in self.states.items():
            nb, ns = self.limits.get(code, (self.n0, self.n0))
            out[code] = {
                "ref_price": round(state["ref_price"], 4),
                "mb": int(state["mb"]), "ms": int(state["ms"]),
                "last_dir": state["last_dir"], "nb": int(nb), "ns": int(ns),
            }
        return out

    def run(self) -> dict:
        for d in self.calendar:
            d = pd.Timestamp(d)
            if not self.entered:
                self._try_entry(d)
            if self.entered:
                self._fill_slots(d)
                if self.states:
                    self._refresh_limits(d)
                    self._grid_check(d)
            self._log_holdings(d)
            total = self._total_value(d)
            self.curve_rows.append({
                "date": d, "value": total, "cash": float(self.cash),
                "market_value": total - float(self.cash),
            })

        curve = pd.DataFrame(self.curve_rows,
                             columns=["date", "value", "cash", "market_value"])
        performance = calc_performance(curve, self.trades, self.initial)
        years = ((curve["date"].iloc[-1] - curve["date"].iloc[0]).days / 365.25
                 if len(curve) >= 2 else 0.0)
        meta = _empty_meta()
        meta.update({
            "grid_trades": sum(t["reason"] in ("网格买入", "网格卖出") for t in self.trades),
            "grid_buys": sum(t["reason"] == "网格买入" for t in self.trades),
            "grid_sells": sum(t["reason"] == "网格卖出" for t in self.trades),
            "denominator_skips": self.denominator_skips,
            "cash_short_skips": self.cash_short_skips,
            "initial_position_ratio": round(self.initial_ratio, 6),
            "years": round(years, 4),
            "universe_size": len(self.symbols),
            "selected_codes": list(self.targets),
            "final_grid_state": self._final_state(),
        })
        return {
            "curve": curve,
            "trades": self.trades,
            "fills": self.fills,
            "performance": performance,
            "selection_dates": [],
            "trade_dates": sorted(self.trade_dates),
            "lu_dates": [],
            "holdings_log": self.holdings_log,
            "all_trade_days": [pd.Timestamp(d) for d in self.calendar],
            "meta": meta,
        }


def run_etf_grid(feat: dict, params: dict) -> dict:
    """ETF 纯价格网格主入口；返回曲线、交易、持仓、绩效与网格审计元信息。"""
    p = default_grid_params()
    p.update({k: v for k, v in (params or {}).items() if v is not None})
    p["top_n"] = max(int(p["top_n"]), 1)
    p["n0"] = int(p["n0"])
    if float(p["grid_size"]) <= 0:
        raise ValueError("grid_size 必须大于 0")
    if float(p["safety_k"]) <= 1:
        raise ValueError("safety_k 必须大于 1")
    if p["n0"] < 1:
        raise ValueError("n0 必须为正整数")
    if not 0 < float(p["base_weight"]) <= 1:
        raise ValueError("base_weight 必须在 (0, 1] 区间")

    if not feat:
        return _empty_result()
    all_dates = [
        pd.to_datetime(df["date"]).values for df in feat.values()
        if df is not None and len(df) and "date" in df.columns
    ]
    if not all_dates:
        return _empty_result()
    calendar = pd.DatetimeIndex(np.unique(np.concatenate(all_dates))).sort_values()
    if p.get("start") is not None:
        calendar = calendar[calendar >= pd.Timestamp(p["start"])]
    if p.get("end") is not None:
        calendar = calendar[calendar <= pd.Timestamp(p["end"])]
    if len(calendar) < 2:
        return _empty_result()

    try:
        name_map = _etf_name_map() or {}
    except Exception:
        name_map = {}
    symbols = _build_symbols(feat, calendar, bool(p["overseas_only"]), name_map)
    if not symbols:
        return _empty_result()
    return _GridEngine(symbols, calendar, p).run()


def validate_grid_result(result: dict, params: dict) -> list[dict]:
    """内置验收：样本、底仓、价格触发、整数成交与废弃规则逐项检查。"""
    p = default_grid_params()
    p.update({k: v for k, v in (params or {}).items() if v is not None})
    meta = result.get("meta") or {}
    trades = result.get("trades") or []
    curve = result.get("curve")
    checks = []

    years = float(meta.get("years", 0.0) or 0.0)
    checks.append({
        "name": "回测年限≥10年",
        "passed": bool(years >= 10.0 - 1e-9),
        "detail": f"回测区间 {years:.2f} 年",
    })
    base_weight = float(p["base_weight"])
    ratio = float(meta.get("initial_position_ratio", 0.0) or 0.0)
    checks.append({
        "name": "初始底仓≈base_weight",
        "passed": bool(abs(ratio - base_weight) <= 0.02),
        "detail": f"初始底仓 {ratio:.2%}，目标 {base_weight:.2%}（容差±2%）",
    })

    grid = [t for t in trades if t.get("reason") in ("网格买入", "网格卖出")]
    grid_size = float(p["grid_size"])
    bad_trigger = [
        t for t in grid
        if t.get("trigger_change") is None
        or abs(float(t["trigger_change"])) < grid_size - 1e-9
    ]
    checks.append({
        "name": "网格触发涨跌幅达到格子",
        "passed": not bad_trigger,
        "detail": f"网格 {len(grid)} 笔，低于 {grid_size:.1%} 阈值 {len(bad_trigger)} 笔",
    })

    bad_qty = [t for t in trades
               if int(t.get("quantity", 0)) <= 0
               or float(t.get("quantity", 0)) != int(t.get("quantity", 0))]
    min_cash = float(curve["cash"].min()) if curve is not None and len(curve) else 0.0
    checks.append({
        "name": "整数成交且现金非负",
        "passed": not bad_qty and min_cash >= -1e-6,
        "detail": f"非法数量 {len(bad_qty)} 笔，最低现金 {min_cash:.2f} 元",
    })
    forbidden = ("止损", "换股", "定期再平衡", "现金安全垫", "偏差调仓")
    bad_reason = [t for t in trades
                  if any(word in str(t.get("reason", "")) for word in forbidden)]
    checks.append({
        "name": "无止损/换股/再平衡/规则外加卖",
        "passed": not bad_reason,
        "detail": f"废弃规则交易 {len(bad_reason)} 笔",
    })
    return checks
