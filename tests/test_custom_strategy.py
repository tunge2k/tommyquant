"""自定义策略 (策略实验室) 测试

覆盖:
  1. validate: 函数式 / 类式 / 语法错 / 非 BaseStrategy 子类 / 空
  2. entry_from_code: 取入口
  3. save / list / get / delete + version 递增 + 删除被账户引用拦截
  4. code_sha1 指纹
  5. DATA_NEEDS 归一化: 未知数据集报错, 缺省补默认
  6. report_to_tasks: 缺口入队 (mock task_create)
运行: py -3.13 -X utf8 -m unittest discover -s tests -p "test_custom_strategy.py"
"""
import os
import sys
import unittest
from unittest import mock

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)

import data_store as ds
import db  # noqa: E402
import custom_strategy as cs  # noqa: E402


FUNC_CODE = '''
DATA_NEEDS = {"datasets": ["daily_bar"], "lookback_days": 260}
def select(snap, top_n=3, min_ret20=5.0):
    return [c for c, f in snap.items() if (f.get("ret_20") or 0) >= min_ret20][:top_n]
'''

CLASS_CODE = '''
from backtest_engine import BaseStrategy, SignalEvent
class MyStrategy(BaseStrategy):
    name = "我的策略"
    params = {"top_n": 2, "weight_fraction": 0.75}
    def on_bar(self, event):
        return SignalEvent(date=event.date, buys=list(event.snapshot)[:self.top_n])
'''


class StoreCase(unittest.TestCase):
    def setUp(self):
        import tempfile
        fd, self.path = tempfile.mkstemp(suffix=".db")
        os.close(fd)
        self._patch = mock.patch.object(db, "DB_PATH", self.path)
        self._patch.start()
        ds.init_db()
        cs._load_cache.clear()

    def tearDown(self):
        self._patch.stop()
        try:
            os.unlink(self.path)
        except OSError:
            pass


class TestValidate(unittest.TestCase):
    def test_func(self):
        v = cs.validate(FUNC_CODE)
        self.assertTrue(v["ok"])
        self.assertEqual(v["kind"], "func")
        self.assertEqual(v["params"]["top_n"], 3)
        self.assertEqual(v["data_needs"]["lookback_days"], 260)

    def test_class(self):
        v = cs.validate(CLASS_CODE)
        self.assertTrue(v["ok"])
        self.assertEqual(v["kind"], "class")
        self.assertEqual(v["params"]["top_n"], 2)

    def test_syntax_error(self):
        v = cs.validate("def select(:\n  pass")
        self.assertFalse(v["ok"])
        self.assertIn("语法错误", v["error"])

    def test_no_entry(self):
        v = cs.validate("x = 1\n")
        self.assertFalse(v["ok"])
        self.assertIn("未找到策略入口", v["error"])

    def test_empty(self):
        self.assertFalse(cs.validate("   ")["ok"])

    def test_class_missing_on_bar(self):
        v = cs.validate("from backtest_engine import BaseStrategy\nclass A(BaseStrategy):\n    pass\n")
        self.assertFalse(v["ok"])
        self.assertIn("on_bar", v["error"])

    def test_unknown_dataset(self):
        with self.assertRaises(ValueError):
            cs._normalize_needs({"datasets": ["tick_data"], "lookback_days": 10})

    def test_default_needs(self):
        self.assertEqual(cs._normalize_needs(None)["datasets"], ["daily_bar"])


class TestEntry(StoreCase):
    def test_entry_from_code(self):
        entry, kind = cs.entry_from_code(FUNC_CODE)
        self.assertEqual(kind, "func")
        self.assertTrue(callable(entry))
        entry2, kind2 = cs.entry_from_code(CLASS_CODE)
        self.assertEqual(kind2, "class")

    def test_code_sha1(self):
        self.assertEqual(cs.code_sha1("abc"), cs.code_sha1("abc"))
        self.assertNotEqual(cs.code_sha1("abc"), cs.code_sha1("abd"))


class TestCRUD(StoreCase):
    def test_save_list_get_delete(self):
        r = cs.save_strategy("动量", FUNC_CODE, sync_nas=False)
        self.assertTrue(r["ok"])
        self.assertEqual(r["version"], 1)
        self.assertIn("动量", [s["name"] for s in cs.list_strategies()])
        row = cs.get_strategy("动量")
        self.assertEqual(row["kind"], "func")
        # 再保存 → version+1
        r2 = cs.save_strategy("动量", FUNC_CODE + "\n# edit\n", sync_nas=False)
        self.assertEqual(r2["version"], 2)
        # 删除
        d = cs.delete_strategy("动量")
        self.assertTrue(d["ok"])
        self.assertIsNone(cs.get_strategy("动量"))

    def test_save_invalid_rejected(self):
        r = cs.save_strategy("坏", "def select(:", sync_nas=False)
        self.assertFalse(r["ok"])
        self.assertIsNone(cs.get_strategy("坏"))

    def test_delete_blocked_by_account(self):
        cs.save_strategy("在用", CLASS_CODE, sync_nas=False)
        conn = ds.get_conn()
        conn.execute("INSERT INTO paper_account (name,strategy,created_at,status) "
                     "VALUES (?,?,?,?)", ("A", "custom:在用", "2026-01-01", "active"))
        conn.commit()
        conn.close()
        d = cs.delete_strategy("在用")
        self.assertFalse(d["ok"])
        self.assertIn("账户", d["error"])

    def test_build_instance_class(self):
        cs.save_strategy("实例", CLASS_CODE, sync_nas=False)
        inst, fn, meta = cs.build_instance("实例", {"top_n": 5})
        self.assertIsNone(fn)
        self.assertEqual(inst.top_n, 5)
        self.assertEqual(meta["kind"], "class")


class TestNeedsAndTasks(StoreCase):
    def test_check_data_needs_empty_fundamental(self):
        # 空库: fundamental 无数据 → 报缺口
        g = cs.check_data_needs({"datasets": ["fundamental"], "lookback_days": 10})
        self.assertFalse(g["ok"])
        self.assertTrue(any(x["dataset"] == "fundamental" for x in g["gaps"]))

    def test_report_to_tasks(self):
        with mock.patch.object(ds, "task_create") as tc:
            n = cs.report_to_tasks([
                {"dataset": "daily_bar", "need": "", "have": "", "action": "plan_bars"},
                {"dataset": "fundamental", "need": "", "have": "", "action": "sync"},
            ])
            self.assertEqual(n, 2)
            self.assertEqual(tc.call_count, 2)


if __name__ == "__main__":
    unittest.main()
