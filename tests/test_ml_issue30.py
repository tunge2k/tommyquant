"""issue #30 测试: 特征底座 × 窄标签 拆层拼接。

覆盖:
- _join_base_label: 拼接结果必须包含底座全部特征/sim 列 + 窄标签全部标签列
  (回归护栏: 早期实现只并入校验用的 3 列切片, 丢光特征列, train/sim 会崩);
  按 (date, symbol) 排序; entry_open 与底座 open.shift(-1) 抽样一致;
  键不唯一 / 缺失键 / 行数不符 / entry_open 不符 → 报错退出。
"""
import os
import sys
import unittest
from unittest import mock

import numpy as np
import pandas as pd

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)

from research.zt_ml_tb import build  # noqa: E402

FEAT_COLS = ["open", "high", "low", "close", "pct", "limit_up", "amount_ma20",
             "env_up_ma5", "env_up_ratio", "ret_5", "pct_lag"]
LBL_COLS = ["entry_open", "ret_tb", "max_ret", "label_ret", "days_held",
            "fut_limit", "exit_price", "entry_date", "exit_date", "t1_gap",
            "t1_one_price", "bad_adj"]
KEEP = ["symbol", "date"] + FEAT_COLS + LBL_COLS


def _base(n=6):
    return pd.DataFrame(dict(
        symbol=["a"] * n,
        date=[f"2020-01-{i + 1:02d}" for i in range(n)],
        open=[10.0, 11.0, 12.0, 13.0, 14.0, 15.0],
        high=[10.5] * n, low=[9.8] * n,
        close=[10.2, 11.2, 12.2, 13.2, 14.2, 15.2],
        pct=[1.0] * n, limit_up=[0] * n,
        amount_ma20=[1e6] * n, env_up_ma5=[2.0] * n, env_up_ratio=[0.5] * n,
        ret_5=[0.1] * n, pct_lag=[1.0] * n))


def _lbl(m=4, entry=None):
    entry = entry if entry is not None else [11.0, 12.0, 13.0, 14.0]
    d = dict(symbol=["a"] * m,
             date=[f"2020-01-{i + 1:02d}" for i in range(m)],
             ret_tb=[0.05] * m, max_ret=[0.1] * m, label_ret=[0.05] * m,
             days_held=[5] * m, fut_limit=[0] * m, exit_price=[10.5] * m,
             entry_date=["2020-01-02"] * m, exit_date=["2020-01-06"] * m,
             t1_gap=[0.01] * m, t1_one_price=[0] * m, bad_adj=[0] * m)
    d["entry_open"] = entry[:m]
    return pd.DataFrame(d)


class TestSplitJoin(unittest.TestCase):
    def _join(self, base, lbl):
        with mock.patch.object(build, "_wide_keep", lambda: list(KEEP)), \
             mock.patch.object(build, "FEATURES", list(FEAT_COLS)):
            return build._join_base_label(base, lbl)

    def test_keeps_all_base_and_label_columns(self):
        out = self._join(_base(), _lbl())
        # 回归护栏: 底座特征/sim 列不能因只并切片而丢失
        for c in KEEP:
            self.assertIn(c, out.columns, f"拼接结果缺列 {c}")
        self.assertFalse([c for c in out.columns if c.endswith(("_x", "_y"))])
        self.assertEqual(len(out), 4)

    def test_sorted_by_date_symbol(self):
        out = self._join(_base(), _lbl())
        self.assertTrue(out["date"].is_monotonic_increasing)

    def test_feature_dtype_float32(self):
        out = self._join(_base(), _lbl())
        for c in FEAT_COLS:
            self.assertEqual(out[c].dtype, "float32", f"{c} 非 float32")

    def test_entry_open_mismatch_raises(self):
        with self.assertRaises(RuntimeError) as ctx:
            self._join(_base(), _lbl(entry=[99.0, 99.0, 99.0, 99.0]))
        self.assertIn("entry_open", str(ctx.exception))

    def test_missing_key_raises(self):
        lbl = _lbl(m=4)
        lbl.loc[0, "date"] = "2020-02-99"        # 底座无此键
        with self.assertRaises(RuntimeError) as ctx:
            self._join(_base(), lbl)
        self.assertIn("缺失键", str(ctx.exception))

    def test_duplicate_key_raises(self):
        lbl = pd.concat([_lbl(m=4), _lbl(m=1)], ignore_index=True)  # d1 重复
        with self.assertRaises(RuntimeError) as ctx:
            self._join(_base(), lbl)
        self.assertIn("不唯一", str(ctx.exception))


if __name__ == "__main__":
    unittest.main()
