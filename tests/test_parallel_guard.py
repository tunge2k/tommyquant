# -*- coding: utf-8 -*-
"""issue #22 T0: 并行防护单测

覆盖: STATUS 按 tag 后缀隔离与读取端兼容、磁盘 gate 触发、同数据集构建文件锁
互斥（两线程抢锁）、等锁期间已建成则跳过重建、真实默认环境断言（不 mock）。
"""
import importlib
import json
import os
import sys
import tempfile
import threading
import time
import unittest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)

import zt_ml_auto as auto
from research.zt_ml_tb import build as tb_build
from research.zt_ml_tb import config


class TestStatusIsolation(unittest.TestCase):
    """config.STATUS 带 tag 后缀; 读取端优先当前 tag 文件、mtime 最新兜底"""

    def tearDown(self):
        os.environ.pop("ZT_ML_TAG", None)
        importlib.reload(config)

    def test_status_suffix_with_tag(self):
        os.environ["ZT_ML_TAG"] = "w20_cont_v2"
        cfg = importlib.reload(config)
        self.assertTrue(cfg.STATUS.endswith("ml_tb_status_w20_cont_v2.json"),
                        cfg.STATUS)

    def test_status_no_tag_keeps_legacy_name(self):
        # 真实默认环境: TAG 为空 → STATUS 仍是 ml_tb_status.json（旧文件兼容）
        cfg = importlib.reload(config)
        self.assertEqual(os.path.basename(cfg.STATUS), "ml_tb_status.json")

    def test_status_file_prefers_tag_then_mtime(self):
        with tempfile.TemporaryDirectory() as d:
            legacy = os.path.join(d, "ml_tb_status.json")
            tagged = os.path.join(d, "ml_tb_status_foo.json")
            with open(legacy, "w", encoding="utf-8") as f:
                json.dump({"cycle": 1}, f)
            time.sleep(0.02)
            with open(tagged, "w", encoding="utf-8") as f:
                json.dump({"cycle": 2}, f)
            saved_out, saved_tag = auto.OUT_DIR, os.environ.get("ZT_ML_TAG")
            try:
                auto.OUT_DIR = d
                # 有当前 tag 文件 → 优先带后缀
                os.environ["ZT_ML_TAG"] = "foo"
                self.assertEqual(auto._status_file(), tagged)
                # 无 tag 且精确文件存在 → 旧无后缀文件
                os.environ.pop("ZT_ML_TAG", None)
                self.assertEqual(auto._status_file(), legacy)
                # 精确文件缺失 → mtime 最新兜底
                os.environ["ZT_ML_TAG"] = "bar"
                self.assertEqual(auto._status_file(), tagged)
            finally:
                auto.OUT_DIR = saved_out
                if saved_tag is None:
                    os.environ.pop("ZT_ML_TAG", None)
                else:
                    os.environ["ZT_ML_TAG"] = saved_tag


class TestDiskGate(unittest.TestCase):
    def test_blocks_only_rebuild_configs(self):
        saved = auto._disk_free_gb
        try:
            auto._disk_free_gb = lambda: 1.0          # 磁盘紧张
            self.assertTrue(auto._disk_gate(True))     # 需重建 → 拦
            self.assertFalse(auto._disk_gate(False))   # 不重建 → 放行
            auto._disk_free_gb = lambda: 100.0
            self.assertFalse(auto._disk_gate(True))    # 余量充足 → 放行
        finally:
            auto._disk_free_gb = saved

    def test_explicit_free_value(self):
        self.assertTrue(auto._disk_gate(True, auto.DISK_LOW_GB - 0.01))
        self.assertFalse(auto._disk_gate(True, auto.DISK_LOW_GB + 0.01))

    def test_probe_failure_does_not_block(self):
        # _disk_free_gb 探测失败返回 inf → 不阻塞（与改造前行为一致）
        saved = auto.shutil.disk_usage
        try:
            def boom(_):
                raise OSError("no fs")
            auto.shutil.disk_usage = boom
            self.assertEqual(auto._disk_free_gb(), float("inf"))
            self.assertFalse(auto._disk_gate(True))
        finally:
            auto.shutil.disk_usage = saved


class TestBuildLock(unittest.TestCase):
    """同数据集构建文件锁: 互斥、残留锁过期清理、等锁期间已建成跳过重建"""

    def test_mutex_two_threads(self):
        with tempfile.TemporaryDirectory() as d:
            lock = os.path.join(d, "ds.parquet.lock")
            got = []
            barrier = threading.Barrier(2)

            def worker(i):
                barrier.wait()
                # 赢家持有 0.8s > 输家等待 0.3s → 输家必然超时返回 False
                ok, _ = tb_build._acquire_build_lock(
                    lock, wait_s=0.3, stale_s=60.0, poll_s=0.05)
                got.append((i, ok))
                if ok:
                    time.sleep(0.8)
                    tb_build._release_build_lock(lock)

            ts = [threading.Thread(target=worker, args=(i,)) for i in (0, 1)]
            for t in ts:
                t.start()
            for t in ts:
                t.join(10)
            self.assertEqual(sorted(ok for _, ok in got), [False, True],
                             "两线程抢锁必须恰好一个成功")
            self.assertFalse(os.path.exists(lock), "成功方退出后锁应已释放")

    def test_stale_lock_cleanup(self):
        with tempfile.TemporaryDirectory() as d:
            lock = os.path.join(d, "ds.parquet.lock")
            with open(lock, "w", encoding="utf-8") as f:
                f.write("pid=dead")
            old = time.time() - 3600
            os.utime(lock, (old, old))
            ok, contended = tb_build._acquire_build_lock(
                lock, wait_s=1.0, stale_s=60.0, poll_s=0.05)
            self.assertTrue(ok)
            self.assertIsNotNone(contended)
            tb_build._release_build_lock(lock)

    def _patch_build(self, d, exists, contended_at):
        """把 build() 的依赖指到临时目录: 返回 (parq路径, _build_impl 调用记录)"""
        parq = os.path.join(d, "ds.parquet")
        if exists:
            with open(parq, "wb") as f:
                f.write(b"x")
            if contended_at is not None:
                os.utime(parq, (time.time(), time.time()))
        calls = []
        saved = (tb_build.DATA_PARQ, tb_build._build_impl,
                 tb_build.BUILD_LOCK_POLL_S, tb_build.BUILD_LOCK_WAIT_S,
                 tb_build.BUILD_LOCK_STALE_S)
        tb_build.DATA_PARQ = parq
        tb_build._build_impl = lambda *a, **k: calls.append(1)
        tb_build.BUILD_LOCK_POLL_S = 0.05
        tb_build.BUILD_LOCK_WAIT_S = 0.3
        tb_build.BUILD_LOCK_STALE_S = 60.0
        return parq, calls, saved

    @staticmethod
    def _restore(saved):
        (tb_build.DATA_PARQ, tb_build._build_impl, tb_build.BUILD_LOCK_POLL_S,
         tb_build.BUILD_LOCK_WAIT_S, tb_build.BUILD_LOCK_STALE_S) = saved

    def test_build_skips_when_built_during_wait(self):
        # 等锁后拿到锁、且数据集 mtime 晚于开始等锁时刻 → 跳过重建
        with tempfile.TemporaryDirectory() as d:
            parq, calls, saved = self._patch_build(
                d, exists=True, contended_at=time.time() - 1)
            real = tb_build._acquire_build_lock
            try:
                tb_build._acquire_build_lock = lambda *a, **k: (
                    True, os.path.getmtime(parq) - 1)
                tb_build.build()
            finally:
                tb_build._acquire_build_lock = real
                self._restore(saved)
            self.assertEqual(calls, [])

    def test_build_runs_when_lock_free_immediately(self):
        # 无竞争（contended_at=None）→ 即使数据集存在也照常重建（--rebuild 语义）
        with tempfile.TemporaryDirectory() as d:
            parq, calls, saved = self._patch_build(
                d, exists=True, contended_at=None)
            try:
                tb_build.build()
            finally:
                self._restore(saved)
            self.assertEqual(calls, [1])
            self.assertFalse(os.path.exists(parq + ".lock"), "锁应已释放")

    def test_build_skips_when_lock_held_timeout(self):
        # 锁被他人持有且未过期 → 等待超时, 跳过重建并记日志
        with tempfile.TemporaryDirectory() as d:
            parq, calls, saved = self._patch_build(d, exists=False,
                                                   contended_at=None)
            holder = parq + ".lock"
            with open(holder, "w", encoding="utf-8") as f:
                f.write("pid=other")
            try:
                tb_build.build()
            finally:
                self._restore(saved)
                if os.path.exists(holder):
                    os.remove(holder)
            self.assertEqual(calls, [], "锁超时应跳过重建, 不进 _build_impl")


class TestRealDefaultNoMock(unittest.TestCase):
    """真实默认环境: 不设任何 ZT_ML_* env, 验证与改造前等效"""

    def setUp(self):
        self._saved = {}
        for k in ("ZT_ML_NJOBS", "ZT_ML_THREADS", "ZT_ML_AUTO_ENV"):
            self._saved[k] = os.environ.pop(k, None)

    def tearDown(self):
        for k, v in self._saved.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v

    def test_defaults(self):
        from research.env_probe import lgb_threads, plan
        self.assertGreaterEqual(os.cpu_count() or 0, 8)
        self.assertEqual(lgb_threads(), 8)       # 等效旧硬编码
        n, t = plan(4.5, 4)                       # 不抛、值域合法
        self.assertGreaterEqual(n, 1)
        self.assertTrue(2 <= t <= 8)
        self.assertEqual(os.path.basename(importlib.reload(config).STATUS),
                         "ml_tb_status.json")

    def test_status_file_falls_back_when_dir_missing(self):
        saved = auto.OUT_DIR
        try:
            auto.OUT_DIR = os.path.join(saved, "_no_such_dir_")
            # 目录不存在也不抛, 返回精确名
            self.assertTrue(auto._status_file().endswith("ml_tb_status.json"))
        finally:
            auto.OUT_DIR = saved


if __name__ == "__main__":
    unittest.main()
