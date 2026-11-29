"""ETF 名称到跟踪指数的独立映射测试。

纯价格网格不再读取估值指标；这里仅保留仍由 data_manager 提供的通用映射能力。
"""
import os
import sys
import unittest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)

import data_manager as dm  # noqa: E402

IDX = {
    "SH000300": "沪深300",
    "SZ399006": "创业板",
    "SZ399975": "证券公司",
    "SZ399989": "中证医疗",
    "NDX": "纳指100",
    "SP500": "标普500",
}


class MappingTest(unittest.TestCase):

    def test_exact_index_name(self):
        self.assertEqual(dm.match_track_index("沪深300ETF华泰柏瑞", IDX)[0], "SH000300")
        self.assertEqual(dm.match_track_index("创业板ETF易方达", IDX)[0], "SZ399006")

    def test_alias_name(self):
        self.assertEqual(dm.match_track_index("券商ETF华宝", IDX)[0], "SZ399975")
        self.assertEqual(dm.match_track_index("纳指ETF国泰", IDX)[0], "NDX")
        self.assertEqual(dm.match_track_index("标普500ETF博时", IDX)[0], "SP500")

    def test_no_false_positive(self):
        for name in ("创业板软件ETF国泰", "医疗设备ETF大成", "沪深300红利ETF",
                     "日经225ETF华夏", "恒生医疗ETF博时"):
            self.assertIsNone(dm.match_track_index(name, IDX), name)


if __name__ == "__main__":
    unittest.main()
