# -*- coding: utf-8 -*-
"""常驻契约 ① · 数据同源与量纲（issue #34）

门禁目标：训练与推断的换手/流通市值特征不得再次分裂；写入日线不得抹掉
已有非空换手/股本；量纲（百分数 vs 小数、万元 vs 亿元）不得串位。

运行：python -m unittest discover -s tests/contracts -p 'test_*.py' -v
"""
import inspect
import os
import sqlite3
import sys
import tempfile
import unittest


def _project_root() -> str:
    """定位项目根：CONTRACT_PROJECT_ROOT > 当前目录 > 向上查找 > 容器默认 /app。"""
    candidates = [os.environ.get("CONTRACT_PROJECT_ROOT"), os.getcwd(), "/app"]
    d = os.path.dirname(os.path.abspath(__file__))
    for _ in range(6):
        candidates.append(d)
        parent = os.path.dirname(d)
        if parent == d:
            break
        d = parent
    for c in candidates:
        if c and os.path.isfile(os.path.join(c, "ml_limit_up.py")):
            return os.path.abspath(c)
    raise RuntimeError("cannot locate project root containing ml_limit_up.py")


ROOT = _project_root()
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)

TURN_CAP_FEATURES = (
    "turn5", "turn20", "turn_ratio", "turn5_ratio", "turn_z20",
    "lu_turn_ratio", "vp_state", "log_circ_mv",
)


class TestFeatureSourceContract(unittest.TestCase):
    """推断侧必须真实消费对齐后的换手/流通市值，不得静默全 NaN。"""

    @classmethod
    def setUpClass(cls):
        try:
            import numpy as np
            import pandas as pd
        except ImportError as e:
            raise unittest.SkipTest(f"缺少 numpy/pandas: {e}")
        cls.np, cls.pd = np, pd

    def test_prod_features_keep_turn_and_cap(self):
        import ml_limit_up as mlu
        missing = [f for f in TURN_CAP_FEATURES if f not in mlu.PROD_FEATURES]
        self.assertEqual(missing, [], f"PROD_FEATURES 缺少契约特征: {missing}")

    def test_research_map_units_and_priority(self):
        """研究库 turn 为百分数、circ_mv 为万元；对齐后应覆盖生产库缺口且不二次放大。"""
        import ml_limit_up as mlu
        np, pd = self.np, self.pd
        df = pd.DataFrame({
            "date": ["2026-12-01", "2026-12-02", "2026-12-03"],
            "close": [10.0, 11.0, 12.0],
            "turnover_pct": [1.0, np.nan, np.nan],
            "cap_yi": [50.0, np.nan, np.nan],
        })
        mkt = {"sh600000": pd.DataFrame({
            "date": ["2026-12-01", "2026-12-02"],
            "turn": [2.0, 3.0],
            "circ_mv": [100000.0, 200000.0],
        })}
        st = {"filled": 0, "stock": 0, "missing": 0}
        out, st = mlu.align_market_cols("sh600000", df, mkt, st)
        # 研究库优先，百分数直接落入 turnover_pct（不得 ×100）
        self.assertAlmostEqual(out["turnover_pct"].iloc[0], 2.0, places=9)
        self.assertAlmostEqual(out["turnover_pct"].iloc[1], 3.0, places=9)
        # 万元 → 亿元
        self.assertAlmostEqual(out["cap_yi"].iloc[1], 20.0, places=9)
        # 两源皆无则保留 NaN，禁止填 0 伪造
        self.assertTrue(np.isnan(out["turnover_pct"].iloc[2]))
        self.assertTrue(np.isnan(out["cap_yi"].iloc[2]))
        self.assertEqual(st["filled"], 2)
        self.assertEqual(st["missing"], 1)

    def test_compute_series_consumes_aligned_columns(self):
        """同源断言：compute_series 必须把对齐后的 turnover_pct / cap_yi 转成契约特征。"""
        import ml_limit_up as mlu
        np, pd = self.np, self.pd
        n = 80  # compute_series 要求 len(df) >= 70
        dates = pd.bdate_range("2026-08-01", periods=n).strftime("%Y-%m-%d").tolist()
        base = pd.DataFrame({
            "date": dates,
            "open": [10.0] * n, "high": [10.5] * n, "low": [9.5] * n,
            "close": [10.1] * n, "volume": [1e6] * n, "amount": [1e7] * n,
            "limit_up": [1.0 if i % 20 == 10 else 0.0 for i in range(n)],
            "pct": [0.5] * n,
            "ma5": [10.05] * n, "ma10": [10.05] * n,
            "ma20": [10.05] * n, "ma60": [10.05] * n,
        })
        good = base.copy()
        # 换手/市值取递增序列: 常量序列会让 turn_z20 的 20 日标准差为 0,
        # z 分数按 0/0 无定义置 NaN (与训练源 research/zt_ml_tb/features.py 同口径,
        # 属有意为之而非特征断裂), 故 fixture 用真实数据的变动形态
        good["turnover_pct"] = 1.5 + 0.05 * np.arange(n)
        good["cap_yi"] = 50.0 + 0.1 * np.arange(n)
        bad = base.copy()
        bad["turnover_pct"] = np.nan
        bad["cap_yi"] = np.nan

        offset = float(np.log(1e4))
        # 现有 API 为 (特征 dict, dates) 二元组（tests/test_ml_limit_up_contract.py 契约）；
        # 本门禁只校验「对齐后的 turnover_pct / cap_yi 被真实消费」，故解包取特征
        fg, _ = mlu.compute_series(good, offset)
        fb, _ = mlu.compute_series(bad, offset)
        self.assertIsInstance(fg, dict, "compute_series 输入完整时应返回特征 dict")
        present = [f for f in TURN_CAP_FEATURES if f in fg]
        self.assertGreater(len(present), 0, "compute_series 未产出任何换手/市值契约特征")
        for f in present:
            self.assertTrue(np.isfinite(float(fg[f].iloc[-1])),
                            f"{f} 在有换手/市值输入时仍非有限值（特征源可能已断裂）")
        # 输入缺失与输入有效必须产生可区分结果；完全相同说明输入被忽略
        diff = [f for f in present if not (
            (np.isnan(float(fb[f].iloc[-1])) and np.isnan(float(fg[f].iloc[-1])))
            or abs(float(fg[f].iloc[-1]) - float(fb[f].iloc[-1])) < 1e-12
        )]
        self.assertTrue(diff, f"换手/市值输入对 compute_series 无影响: {present}")


class TestUpsertContract(unittest.TestCase):
    """写库路径禁止整行覆盖抹掉非空换手/股本；量纲异常必须被拒绝。"""

    def test_upsert_sql_uses_coalesce_not_replace(self):
        import data_store
        sql = getattr(getattr(data_store, "_DailyBarUpsert", None), "SQL", "")
        self.assertIn("ON CONFLICT(symbol, date) DO UPDATE", sql)
        self.assertIn("turnover = COALESCE(excluded.turnover, daily_bar.turnover)", sql)
        self.assertIn("outstanding_share = COALESCE(excluded.outstanding_share, "
                      "daily_bar.outstanding_share)", sql)
        self.assertNotIn("INSERT OR REPLACE", sql.upper())

    def test_second_write_preserves_old_market_cols(self):
        import data_store
        p = os.path.join(tempfile.mkdtemp(), "contract.db")
        c = sqlite3.connect(p)
        c.execute("CREATE TABLE daily_bar (symbol TEXT, date TEXT, open REAL, high REAL, "
                  "low REAL, close REAL, volume REAL, amount REAL, "
                  "outstanding_share REAL, turnover REAL, asset_type TEXT, "
                  "PRIMARY KEY(symbol, date))")
        cols = ",".join(data_store._DailyBarUpsert.COLS)
        ph = ",".join(["?"] * len(data_store._DailyBarUpsert.COLS))
        c.execute(f"INSERT INTO daily_bar ({cols}) VALUES ({ph})",
                  ["sh600000", "2026-12-01", 1, 2, .5, 10, 1000, 1000, 5e8, 0.002, "stock"])
        c.execute(data_store._DailyBarUpsert.SQL,
                  ["sh600000", "2026-12-01", 1, 2, .5, 10.5, 1000, 1000, None, None, "stock"])
        row = c.execute("SELECT close, outstanding_share, turnover FROM daily_bar").fetchone()
        c.close()
        self.assertAlmostEqual(row[0], 10.5)
        self.assertAlmostEqual(row[1], 5e8)
        self.assertAlmostEqual(row[2], 0.002)

    def test_clean_rejects_out_of_range_units(self):
        import data_store
        rows = [
            ["sh600000", "2026-12-01", 1, 2, .5, 10, 100, 1000, 5e8, 0.002, "stock"],
            ["sh600001", "2026-12-01", 1, 2, .5, 10, 100, 1000, -1, 12.0, "stock"],
        ]
        bad = data_store._DailyBarUpsert.clean(rows)
        self.assertEqual(bad, 2)
        self.assertAlmostEqual(rows[0][9], 0.002)
        self.assertIsNone(rows[1][8])
        self.assertIsNone(rows[1][9])


class TestRealDbCoverageContract(unittest.TestCase):
    """真实库覆盖率门禁：容器 /app 环境自动启用；本地历史快照默认跳过。"""

    @classmethod
    def setUpClass(cls):
        cls.db = os.environ.get("CONTRACT_STOCK_DB") or (
            "/app/data/stock.db" if os.path.isfile("/app/data/stock.db") else "")
        if not cls.db or not os.path.isfile(cls.db):
            raise unittest.SkipTest("未指定实时 stock.db（本地历史快照不用于覆盖率门禁）")

    def test_recent_turnover_and_share_coverage(self):
        c = sqlite3.connect("file:" + self.db + "?mode=ro", uri=True)
        try:
            dates = [r[0] for r in c.execute(
                "SELECT DISTINCT date FROM daily_bar ORDER BY date DESC LIMIT 20")]
            self.assertTrue(dates, "stock.db 无日线")
            ph = ",".join(["?"] * len(dates))
            # 口径限定 asset_type='stock'：本契约服务 ML 特征链路，训练源
            # (research/zt_ml_tb) 与 #34 回填脚本均为 stock 口径，ml_limit_up
            # 也不消费 ETF 行。ETF 换手无法补齐（etf_share_daily 仅上交所，
            # 深市无官方场内份额源，近 20 日仅 18% 的 ETF 行可匹配），
            # 计入会把整体覆盖率稀释到 75%，掩盖 stock 侧真实回归。
            row = c.execute(
                f"SELECT COUNT(*), SUM(turnover IS NOT NULL), "
                f"SUM(outstanding_share IS NOT NULL), "
                f"SUM(turnover < 0 OR turnover > 1), "
                f"SUM(outstanding_share <= 0) "
                f"FROM daily_bar WHERE date IN ({ph}) AND asset_type='stock'",
                dates).fetchone()
        finally:
            c.close()
        total, turn_ok, share_ok, turn_bad, share_bad = [int(x or 0) for x in row]
        self.assertGreater(total, 0)
        self.assertGreaterEqual(turn_ok / total, 0.99,
                                f"近 20 交易日换手覆盖率(stock) {turn_ok/total:.4f} < 0.99")
        self.assertGreaterEqual(share_ok / total, 0.99,
                                f"近 20 交易日股本覆盖率(stock) {share_ok/total:.4f} < 0.99")
        self.assertEqual(turn_bad, 0, "turnover 必须在 [0,1]（小数口径）")
        self.assertEqual(share_bad, 0, "outstanding_share 必须 > 0")


if __name__ == "__main__":
    unittest.main()
