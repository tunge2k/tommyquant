"""交易日历双源测试 (新浪主源 + zzshare 兜底)

覆盖:
  1. 新浪主源正常时直接返回, 不碰兜底
  2. 新浪失败时 zzshare 兜底生效
  3. 两路都失败返回空列表 (调用方退化为工作日判断)
  4. 无 token 时兜底立即返回空, 不发网络请求
  5. zzshare 返回 DataFrame / list 两种形态都转成 YYYY-MM-DD

运行: py -3.13 -m unittest tests.test_data_calendar
"""
import os
import sys
import types
import unittest
from unittest import mock

import pandas as pd

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)

import data_manager as dm  # noqa: E402


def _fake_zzshare(out):
    """构造 zzshare 假模块 (types.ModuleType 走真实 import 机制)"""
    client = types.ModuleType("zzshare.client")

    class _Api:
        def __init__(self, token=None):
            pass

        def trade_days(self, **kw):
            return out

    client.DataApi = _Api
    pkg = types.ModuleType("zzshare")
    pkg.client = client
    return {"zzshare": pkg, "zzshare.client": client}


class TestCalendar(unittest.TestCase):
    def test_primary_ok_no_fallback(self):
        """新浪主源正常: 直接返回, 不调用兜底"""
        with mock.patch.object(dm, "_ak_calendar",
                               return_value=["2026-12-01"]), \
                mock.patch.object(dm, "_zz_calendar") as zz:
            self.assertEqual(dm._fetch_calendar(1), ["2026-12-01"])
            zz.assert_not_called()

    def test_fallback_when_primary_fails(self):
        """新浪异常: zzshare 兜底返回"""
        with mock.patch.object(dm, "_ak_calendar",
                               side_effect=RuntimeError("新浪挂了")), \
                mock.patch.object(dm, "_zz_calendar",
                                  return_value=["2026-12-01", "2026-12-02"]):
            self.assertEqual(dm._fetch_calendar(1),
                             ["2026-12-01", "2026-12-02"])

    def test_both_fail_return_empty(self):
        """两路都失败: 返回空列表 (上层退化为工作日判断)"""
        with mock.patch.object(dm, "_ak_calendar",
                               side_effect=RuntimeError("a")), \
                mock.patch.object(dm, "_zz_calendar",
                                  side_effect=RuntimeError("b")):
            self.assertEqual(dm._fetch_calendar(1), [])

    def test_no_token_skips_network(self):
        """无 token: 兜底立即返回空, 不发网络请求"""
        with mock.patch.dict(os.environ, {}, clear=False), \
                mock.patch.dict(sys.modules, {"dotenv": None}):
            os.environ.pop("ZZSHARE_TOKEN", None)
            self.assertEqual(dm._zz_calendar(), [])

    def test_zz_formats_dataframe_and_list(self):
        """zzshare 两种返回形态都归一为 YYYY-MM-DD 列表"""
        cases = [
            pd.DataFrame({"trade_date": ["20261201", "20261202"]}),
            ["2026-12-01", "2026-12-02"],
        ]
        for out in cases:
            with mock.patch.dict(os.environ, {"ZZSHARE_TOKEN": "t"}), \
                    mock.patch.dict(sys.modules, _fake_zzshare(out)):
                self.assertEqual(dm._zz_calendar(),
                                 ["2026-12-01", "2026-12-02"])


if __name__ == "__main__":
    unittest.main()
