"""今日选股适配层测试 (engine.pick_adapters + facade 保序)。"""
import os
import sys
import unittest
from unittest import mock

import numpy as np
import pandas as pd

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)

from engine import pick_adapters as pa  # noqa: E402
from engine.facade import get_today_picks  # noqa: E402


def _stock_feat(code: str, ret_20: float, latest: pd.Timestamp, n: int = 300) -> pd.DataFrame:
    """构造单只股票的最小 feat: 末行 ret_20 可控, 其余字段供 facade 取值"""
    dates = pd.bdate_range(end=latest, periods=n)
    return pd.DataFrame({
        "date": dates,
        "close": np.full(n, 10.0),
        "pct": np.zeros(n),
        "ret_5": np.full(n, ret_20 / 4),
        "ret_20": np.full(n, ret_20),
        "turnover_pct": np.full(n, 1.0),
        "cap_yi": np.full(n, 50.0),
        "above_ma20": np.ones(n),
        "vol_expand": np.zeros(n),
    })


def _etf_feat(code: str, ret_20: float, amount: float,
              latest: pd.Timestamp, n: int = 260) -> pd.DataFrame:
    """构造单只 ETF 的最小 feat (含调仓/网格候选所需列)"""
    dates = pd.bdate_range(end=latest, periods=n)
    return pd.DataFrame({
        "date": dates,
        "close": np.full(n, 1.0),
        "amount": np.full(n, amount),
        "amount_ma20": np.full(n, amount),
        "ret_20": np.full(n, ret_20),
        "ret_60": np.zeros(n),
        "ret_120": np.zeros(n),
        "ret_250": np.zeros(n),
        "pct": np.zeros(n),
    })


LATEST = pd.Timestamp("2026-12-11")


class FacadeOrderTest(unittest.TestCase):
    """get_today_picks: 传 selected 时按传入顺序返回, 不按 ret_20 重排"""

    def test_selected_order_preserved(self):
        feat = {
            "sz000001": _stock_feat("sz000001", 50.0, LATEST),
            "sz000002": _stock_feat("sz000002", 10.0, LATEST),
            "sz000003": _stock_feat("sz000003", 30.0, LATEST),
        }
        # 故意传 ret_20 升序的顺序; 若被重排则会变成 ret_20 降序
        picks = get_today_picks(feat, selected=["sz000002", "sz000003", "sz000001"])
        self.assertEqual(list(picks["code"]), ["000002", "000003", "000001"])

    def test_top_n_limits_rows(self):
        feat = {
            "sz000001": _stock_feat("sz000001", 50.0, LATEST),
            "sz000002": _stock_feat("sz000002", 10.0, LATEST),
        }
        picks = get_today_picks(feat, selected=["sz000001", "sz000002"], top_n=1)
        self.assertEqual(list(picks["code"]), ["000001"])

    def test_no_select_fn_no_selected_returns_empty(self):
        self.assertTrue(get_today_picks({"sz000001": _stock_feat("sz000001", 1, LATEST)}).empty)


class MlPickCodesTest(unittest.TestCase):
    """ml_pick_codes: 概率降序 + 排除 ETF"""

    def test_rank_desc_and_etf_excluded(self):
        feat = {
            "sz000001": _stock_feat("sz000001", 1.0, LATEST),
            "sz000002": _stock_feat("sz000002", 1.0, LATEST),
            "sz000003": _stock_feat("sz000003", 1.0, LATEST),
            "sh513100": _etf_feat("sh513100", 1.0, 5e8, LATEST),
        }
        scorer = mock.Mock()
        scorer.score.return_value = {"sz000001": 0.1, "sz000002": 0.9, "sz000003": 0.5}
        with mock.patch("ml_limit_up.load", return_value=scorer):
            out = pa.ml_pick_codes(feat, 15)
        self.assertEqual(out, ["sz000002", "sz000003", "sz000001"])

    def test_limit_truncates(self):
        feat = {f"sz00000{i}": _stock_feat(f"sz00000{i}", 1.0, LATEST) for i in range(1, 6)}
        scorer = mock.Mock()
        scorer.score.return_value = {c: 0.1 * i for i, c in enumerate(feat, 1)}
        with mock.patch("ml_limit_up.load", return_value=scorer):
            out = pa.ml_pick_codes(feat, 2)
        self.assertEqual(len(out), 2)


class RebalanceRankTest(unittest.TestCase):
    """rebalance_rank: 动量分数降序 + 低流动性过滤"""

    def test_momentum_desc_and_liquidity_filter(self):
        feat = {
            "sh513100": _etf_feat("sh513100", ret_20=20.0, amount=5e8, latest=LATEST),
            "sh513500": _etf_feat("sh513500", ret_20=10.0, amount=5e8, latest=LATEST),
            "sh513030": _etf_feat("sh513030", ret_20=30.0, amount=5e5, latest=LATEST),  # 流动性不足
        }
        with mock.patch("backtest_engine._etf_name_map", return_value={}):
            out = pa.rebalance_rank(feat, 15)
        self.assertEqual(out, ["sh513100", "sh513500"])

    def test_short_history_excluded(self):
        feat = {
            "sh513100": _etf_feat("sh513100", 20.0, 5e8, LATEST, n=260),
            "sh513500": _etf_feat("sh513500", 10.0, 5e8, LATEST, n=100),  # 不足 250 根
        }
        with mock.patch("backtest_engine._etf_name_map", return_value={}):
            out = pa.rebalance_rank(feat, 15)
        self.assertEqual(out, ["sh513100"])


class GridRankTest(unittest.TestCase):
    """grid_rank: 20日均成交额降序"""

    def test_amount_desc(self):
        feat = {
            "sh513100": _etf_feat("sh513100", 0.0, 5e8, LATEST),
            "sh513500": _etf_feat("sh513500", 0.0, 3e8, LATEST),
            "sh513030": _etf_feat("sh513030", 0.0, 1e9, LATEST),
        }
        with mock.patch("backtest_engine._etf_name_map", return_value={}):
            out = pa.grid_rank(feat, 15)
        self.assertEqual(out, ["sh513030", "sh513100", "sh513500"])


if __name__ == "__main__":
    unittest.main()
