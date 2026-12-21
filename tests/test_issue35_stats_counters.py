# -*- coding: utf-8 -*-
"""issue #35: 库统计增量计数 (不再全表 COUNT) + 页面不阻塞等因子重算 的单元测试。"""
import os
import sqlite3
import tempfile
import unittest
from unittest import mock

_INS = ("INSERT INTO daily_bar (symbol,date,open,high,low,close,volume,amount,"
        "outstanding_share,turnover,asset_type) VALUES (?,?,1,1,1,10,1,1,1,0.01,'stock')")


def _ins(conn, symbol: str, date: str):
    conn.execute(_INS, (symbol, date))


class StatsCounterTest(unittest.TestCase):
    """data_count / data_symbol 触发器: 与 COUNT(*) / COUNT(DISTINCT) 严格相等"""

    def setUp(self):
        import db
        import data_store
        self.db = db
        self.ds = data_store
        self._old_path = db.DB_PATH
        self._tmp = tempfile.mkdtemp()
        db.DB_PATH = os.path.join(self._tmp, "t.db")
        data_store.invalidate_stats()
        data_store.init_db()

    def tearDown(self):
        self.db.DB_PATH = self._old_path
        self.ds.invalidate_stats()

    def _conn(self):
        # 用应用连接 (带 recursive_triggers=ON), 与应用写库路径一致;
        # INSERT OR REPLACE 的隐式删除只有在 recursive_triggers 开启时才触发 DELETE 触发器
        return self.db.get_conn()

    def test_insert_replace_delete_keep_counts(self):
        """INSERT / INSERT OR REPLACE / DELETE 后计数仍与真实行数一致"""
        c = self._conn()
        _ins(c, "sh600000", "2026-12-01")
        _ins(c, "sh600001", "2026-12-01")
        c.commit()
        s = self.ds.db_stats(ttl=0)
        self.assertEqual((s["symbols"], s["bars"]), (2, 2))
        # INSERT OR REPLACE 同主键 = 删除 + 插入, 计数不得翻倍
        c.execute("INSERT OR REPLACE INTO daily_bar (symbol,date,close,volume) "
                  "VALUES ('sh600000','2026-12-01',11,5)")
        c.commit()
        s = self.ds.db_stats(ttl=0)
        self.assertEqual((s["symbols"], s["bars"]), (2, 2))
        c.execute("DELETE FROM daily_bar WHERE date='2026-12-01'")
        c.commit()
        c.close()
        self.assertEqual(self.ds.db_stats(ttl=0)["bars"], 0)

    def test_stats_equals_exact_count(self):
        """批量写入后 db_stats 与精确 COUNT 逐位相等"""
        c = self._conn()
        for i in range(20):
            _ins(c, f"sz{i:06d}", "2026-12-01")
            _ins(c, f"sz{i:06d}", "2026-12-02")
        c.commit()
        exact = c.execute(
            "SELECT COUNT(*), COUNT(DISTINCT symbol) FROM daily_bar").fetchone()
        c.close()
        s = self.ds.db_stats(ttl=0)
        self.assertEqual((s["bars"], s["symbols"]), exact)

    def test_seed_idempotent(self):
        """计数器已在时 seed_data_stats 不重复统计 (幂等)"""
        c = self._conn()
        for i in range(5):
            _ins(c, f"sh60{i:04d}", "2026-12-01")
        c.commit()
        c.close()
        self.assertFalse(self.ds.seed_data_stats())
        self.assertEqual(self.ds.db_stats(ttl=0)["bars"], 5)

    def test_counters_survive_manual_reset(self):
        """计数器被清空后 db_stats 回退一次精确统计并恢复"""
        c = self._conn()
        for i in range(3):
            _ins(c, f"sh61{i:04d}", "2026-12-01")
        c.commit()
        c.execute("DELETE FROM data_count")
        c.commit()
        c.close()
        self.assertEqual(self.ds.db_stats(ttl=0)["bars"], 3)

    def test_fingerprint_format_unchanged(self):
        """data_fingerprint 结构不变, 且新写入的 K 线仍会改变指纹"""
        c = self._conn()
        _ins(c, "sh600000", "2026-12-01")
        _ins(c, "sh600000", "2026-12-02")
        c.commit()
        c.close()
        self.ds.invalidate_stats()
        self.assertEqual(self.ds.data_fingerprint(),
                         "1_2_2026-12-01_2026-12-02_d0_n0")
        c = self._conn()
        _ins(c, "sh600000", "2026-12-03")
        c.commit()
        c.close()
        self.ds.invalidate_stats()
        self.assertEqual(self.ds.data_fingerprint(),
                         "1_3_2026-12-01_2026-12-03_d0_n0")


class StaleFeatTest(unittest.TestCase):
    """allow_stale: 有旧 memo 时立即返回, 不参与等待重算"""

    def setUp(self):
        import feat_cache as fc
        self.fc = fc
        self._old_memo = dict(fc._feat_memo)
        self._old_build = dict(fc._stale_build)

    def tearDown(self):
        self.fc._feat_memo.update(self._old_memo)
        self.fc._stale_build.update(self._old_build)

    def test_busy_but_memo_available_returns_immediately(self):
        """后台正在重算 (busy) 也不阻塞, 直接给旧因子"""
        fc = self.fc
        fc._feat_memo.update({"fingerprint": "old", "feat": {"a": 1},
                              "loading_fp": "old"})
        spawned = []
        with mock.patch.object(fc, "_spawn_stale_rebuild", lambda fp: spawned.append(fp)), \
                mock.patch.object(fc._ds(), "fingerprint_age", return_value=0.0):
            out = fc.load_feat_cached("new", allow_stale=True)
        self.assertEqual(out, {"a": 1})
        self.assertEqual(spawned, [])       # 数据仍在变 → 不起后台重算

    def test_settled_stale_starts_background_rebuild(self):
        """指纹已稳定但落后 → 立即返回旧因子, 同时起一次后台重算"""
        fc = self.fc
        fc._feat_memo.update({"fingerprint": "old", "feat": {"a": 1}, "loading_fp": None})
        spawned = []
        with mock.patch.object(fc, "_spawn_stale_rebuild", lambda fp: spawned.append(fp)), \
                mock.patch.object(fc._ds(), "fingerprint_age", return_value=1e9):
            out = fc.load_feat_cached("new2", allow_stale=True)
        self.assertEqual(out, {"a": 1})
        self.assertEqual(spawned, ["new2"])


if __name__ == "__main__":
    unittest.main()
