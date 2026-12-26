# -*- coding: utf-8 -*-
"""issue #41: 成本换手门禁 + 异口径费率拒绝 + DSR 排名过滤 + nav 分页修复"""
import sys
import os
import tempfile
import unittest
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import zt_ml_auto as auto  # noqa: E402


def _row(cost=0.00216, excess=0.30, turnover=21.0):
    return {"cost": cost, "excess_annual": excess, "turnover_annual": turnover,
            "max_drawdown": -0.20}


class TestGateRejectReason(unittest.TestCase):
    """issue #41 Step 2: 异口径费率拒绝 + G1/G2 判据"""

    def test_ok_row_passes(self):
        self.assertIsNone(auto._gate_reject_reason(_row()))

    def test_legacy_cost_none_rejected(self):
        r = _row(cost=None)
        self.assertIn("异口径费率", auto._gate_reject_reason(r))

    def test_legacy_cost_0002_rejected(self):
        self.assertIn("异口径费率", auto._gate_reject_reason(_row(cost=0.002)))

    def test_legacy_cost_0013754_rejected(self):
        self.assertIn("异口径费率",
                      auto._gate_reject_reason(_row(cost=0.0013754)))

    def test_g1_negative_excess_rejected(self):
        reason = auto._gate_reject_reason(_row(excess=-0.05))
        self.assertIn("G1", reason)

    def test_g1_cost_drag_eats_alpha_rejected(self):
        # 换手 50 → drag = 50×2×0.00216 = 21.6% > 80%×(5%+21.6%)=21.28%
        reason = auto._gate_reject_reason(_row(excess=0.05, turnover=50.0))
        self.assertIn("G1", reason)

    def test_g1_marginally_ok(self):
        # 换手 49 → drag = 21.17%; 80%×(5%+21.17%) = 20.93% < 21.17% → 拒
        self.assertIn("G1", auto._gate_reject_reason(_row(excess=0.05, turnover=49.0)))

    def test_g2_turnover_over_cap(self):
        reason = auto._gate_reject_reason(_row(turnover=30.0))
        self.assertIn("G2", reason)

    def test_gate_disabled_switch_off(self):
        with mock.patch.object(auto, "TURN_GATE_ENABLE", False):
            self.assertIsNone(auto._gate_reject_reason(_row(cost=None)))
            self.assertIsNone(auto._gate_reject_reason(_row(excess=-1.0)))


def _exp(label, rnd, cost, excess, turnover, years):
    return dict(label=label, round=rnd, cost=cost, excess_annual=excess,
                turnover_annual=turnover, alpha_score=excess,
                max_drawdown=-0.20,
                wf_report={y: {"annual_return": 0.1 + i * 0.01}
                           for i, y in enumerate(years)})


class TestDsrGateFilter(unittest.TestCase):
    """issue #41: DSR 分母不动 (n_trials/全行 PBO), top 排名只留门禁通过行"""

    def test_top_ranking_filtered_denominator_unchanged(self):
        log = {"experiments": [
            # 异口径高 alpha 行 (旧 None cost) → 不进 top, 但计入分母
            _exp("old_cfg", 1, None, 0.90, 60.0, ["2020", "2021"]),
            # 门禁通过行
            _exp("new_cfg", 2, 0.00216, 0.30, 21.0, ["2020", "2021"]),
        ]}
        rep = auto._dsr_pbo_report(log)
        self.assertEqual(rep["n_trials"], 2)          # 分母不变
        self.assertEqual(rep["n_gate_pass"], 1)
        labels = [t["label"] for t in rep["top"]]
        self.assertNotIn("old_cfg#r1", labels)
        self.assertIn("new_cfg#r2", labels)
        self.assertIn("top1_dsr_all_rows", rep)  # 对照字段存在 (sr<=sr0 时可为 None)

    def test_gate_passing_rows_keep_reject_reason_none(self):
        row = _row()
        row["reject_reason"] = auto._gate_reject_reason(row)
        self.assertIsNone(row["reject_reason"])
        bad = _row(cost=None)
        bad["reject_reason"] = auto._gate_reject_reason(bad)
        self.assertIsNotNone(bad["reject_reason"])


class TestNavPagination(unittest.TestCase):
    """issue #41: 东财 lsjz 单页截断 → 按 TotalCount 翻页"""

    def _payload(self, dates, total):
        return {"TotalCount": total,
                "Data": {"LSJZList": [{"FSRQ": d, "DWJZ": "1.0"} for d in dates]}}

    def test_paginates_past_truncated_pages(self):
        import exchange_source as es
        pages = [
            self._payload([f"2026-12-{d:02d}" for d in range(31, 11, -1)], 40),
            self._payload([f"2026-11-{d:02d}" for d in range(30, 10, -1)], 40),
        ]
        calls = []

        def fake_get_json(url, referer, params):
            calls.append(params["pageIndex"])
            return pages[params["pageIndex"] - 1]

        with mock.patch.object(es, "_get_json", side_effect=fake_get_json):
            rows = es.fetch_nav_history("510050", "2020-01-01", "2026-12-26")
        # 每页只有 20 行 (<旧实现的 page_size=200 判据), 旧实现第 1 页就停;
        # 新实现按 TotalCount=40 翻到第 2 页收满 40 行
        self.assertEqual(calls, [1, 2])
        self.assertEqual(len(rows), 40)

    def test_empty_page_stops(self):
        import exchange_source as es
        pages = [self._payload(["2026-12-25"], 5), self._payload([], 5)]
        with mock.patch.object(es, "_get_json", side_effect=lambda u, r, p:
                               pages[p["pageIndex"] - 1]):
            rows = es.fetch_nav_history("159915", "2020-01-01", "2026-12-26")
        # 第 2 页空行兜底退出, 不死循环
        self.assertEqual(len(rows), 1)


class TestEtfExtStatsNavRate(unittest.TestCase):
    """回归: 6004635 曾把 COUNT(*) 取值写成 [0][0] → 'int' object is not
    subscriptable, 数据管理页整页崩溃（etf_ext_stats 无库交互测试漏网）。"""

    def test_nav_rate_and_no_crash(self):
        import sqlite3
        import db
        from etf_store import etf_ext_stats
        tmp = tempfile.mkdtemp()
        p = os.path.join(tmp, "stock.db")
        conn = sqlite3.connect(p)
        conn.executescript("""
        CREATE TABLE etf_quote_ext(symbol TEXT, date TEXT);
        CREATE TABLE etf_capital(symbol TEXT, date TEXT);
        CREATE TABLE etf_margin(date TEXT);
        CREATE TABLE etf_market_flow(date TEXT);
        CREATE TABLE etf_share_daily(symbol TEXT, date TEXT, shares REAL, nav REAL);
        CREATE TABLE etf_meta(symbol TEXT);
        INSERT INTO etf_share_daily VALUES
            ('sh510050','2026-01-05',1.0,2.5),
            ('sh510050','2026-01-06',1.0,2.6),
            ('sh510300','2026-01-05',1.0,NULL),
            ('sh510300','2026-01-06',1.0,NULL);
        """)
        conn.commit()
        conn.close()
        with mock.patch.object(db, "DB_PATH", p):
            s = etf_ext_stats()
        self.assertEqual(s["nav_bars"], 2)
        self.assertEqual(s["nav_rate"], 0.5)


if __name__ == "__main__":
    unittest.main()
