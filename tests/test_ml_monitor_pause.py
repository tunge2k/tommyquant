# -*- coding: utf-8 -*-
"""界面「研究循环暂停开关」的文件级行为测试。

只测纯文件操作(不启 Streamlit runtime): ml_monitor._set_paused/_is_paused/_pause_path
与 zt_ml_auto._paused 必须指向同一个标志文件, 否则界面开了开关、循环却读不到。
"""
import os
import tempfile
import unittest

import ml_monitor


class TestPauseSwitch(unittest.TestCase):
    def test_set_and_is_paused(self):
        with tempfile.TemporaryDirectory() as d:
            old = ml_monitor._research_dir
            ml_monitor._research_dir = lambda: d
            try:
                self.assertFalse(ml_monitor._is_paused())
                self.assertEqual(ml_monitor._set_paused(True), "ok")
                self.assertTrue(ml_monitor._is_paused())
                self.assertTrue(os.path.exists(os.path.join(d, "ml_tb_paused")))
                # 重复开启不报错, 文件不重复写坏
                self.assertEqual(ml_monitor._set_paused(True), "ok")
                self.assertEqual(ml_monitor._set_paused(False), "ok")
                self.assertFalse(ml_monitor._is_paused())
                self.assertFalse(os.path.exists(os.path.join(d, "ml_tb_paused")))
                # 关闭不存在的文件也不报错
                self.assertEqual(ml_monitor._set_paused(False), "ok")
            finally:
                ml_monitor._research_dir = old

    def test_flag_name_matches_auto_module(self):
        """界面与守护进程必须用同一个文件名"""
        import zt_ml_auto as auto
        self.assertEqual(ml_monitor.PAUSE_FLAG_NAME,
                         os.path.basename(auto.PAUSE_FLAG))

    def test_pause_path_in_research_dir(self):
        with tempfile.TemporaryDirectory() as d:
            old = ml_monitor._research_dir
            ml_monitor._research_dir = lambda: d
            try:
                self.assertEqual(ml_monitor._pause_path(),
                                 os.path.join(d, "ml_tb_paused"))
            finally:
                ml_monitor._research_dir = old


if __name__ == "__main__":
    unittest.main()
