# -*- coding: utf-8 -*-
"""常驻契约 ③ · 晋升留痕、阈值可复现与 rerun 性能（issue #32 / #35）

门禁目标：生产晋升 meta 必带终判证据且手工路径不得伪装自动终判；终判阈值
走环境变量可复现；切页 rerun 路径不得出现全表 COUNT 或阻塞等因子重算。
"""
import inspect
import os
import sys
import unittest


def _project_root() -> str:
    candidates = [os.environ.get("CONTRACT_PROJECT_ROOT"), os.getcwd(), "/app"]
    d = os.path.dirname(os.path.abspath(__file__))
    for _ in range(6):
        candidates.append(d)
        parent = os.path.dirname(d)
        if parent == d:
            break
        d = parent
    for c in candidates:
        if c and os.path.isfile(os.path.join(c, "prod_export.py")):
            return os.path.abspath(c)
    raise RuntimeError("cannot locate project root containing prod_export.py")


ROOT = _project_root()
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)


def _src(relpath: str) -> str:
    with open(os.path.join(ROOT, relpath), encoding="utf-8") as f:
        return f.read()


class TestPromotionAuditContract(unittest.TestCase):
    """生产晋升证据链不可被绕过或静默抹除。"""

    def test_export_default_is_safe_override(self):
        import prod_export
        sig = inspect.signature(prod_export.export)
        self.assertEqual(sig.parameters["promote_source"].default, "manual_override")
        self.assertIsNone(sig.parameters["final_judge"].default)

    def test_meta_contains_final_judge_evidence(self):
        import prod_export
        meta0 = prod_export._build_meta(["f1"], "triple", "v2", {}, "d.parquet", 10, 100)
        for k in ("promote_source", "final_judge", "champion_file",
                  "exported_at", "pipeline_version"):
            self.assertIn(k, meta0)
        self.assertEqual(meta0["promote_source"], "manual_override")
        self.assertIsNone(meta0["final_judge"])

        fj = {"passed": True, "fail_reasons": [], "judge_at": "2026-12-21 20:00:00",
              "holdout_file": "ml_tb_result_x.json", "excess_annual": 0.05}
        meta1 = prod_export._build_meta(
            ["f1"], "triple", "v2", {"file": "ml_tb_result_x.json",
                                    "selected_on": "val", "annual_equiv": 0.25},
            "d.parquet", 10, 100, promote_source="auto_final_judge", final_judge=fj)
        self.assertEqual(meta1["promote_source"], "auto_final_judge")
        self.assertEqual(meta1["final_judge"], fj)

    def test_auto_promote_passes_evidence_and_manual_cannot_forge(self):
        auto = _src("zt_ml_auto.py")
        self.assertIn('promote_source="auto_final_judge"', auto)
        self.assertIn("final_judge=fj", auto)
        manual = _src("prod_export.py")
        self.assertIn('promote_source="manual_override"', manual)
        self.assertIn("手工晋升绕过终判", manual)

    def test_picks_ui_distinguishes_missing_evidence(self):
        src = _src("engine/pick_adapters.py")
        for token in ("promote_source", "final_judge", "终判证据未记录"):
            self.assertIn(token, src)


class TestThresholdAuditContract(unittest.TestCase):
    """阈值变更须走环境变量、可复现，不得靠临时改源码默认值放行。"""

    def test_thresholds_are_env_injectable(self):
        auto = _src("zt_ml_auto.py")
        for name in ("ZT_ML_TARGET_MODE", "ZT_ML_TARGET_EXCESS",
                     "ZT_ML_TARGET_DAILY", "ZT_ML_MAX_DD"):
            self.assertIn(name, auto, f"阈值缺环境变量入口: {name}")

    def test_default_guardrails_not_silently_weakened(self):
        import zt_ml_auto as a
        self.assertEqual(a.TARGET_MODE, "benchmark_excess")
        self.assertAlmostEqual(a.TARGET_EXCESS, 0.03)
        self.assertAlmostEqual(a.MAX_DD_FLOOR, -0.28)
        self.assertIn("triple", a.LABEL_MODES)


class TestRerunPerformanceContract(unittest.TestCase):
    """Streamlit rerun 路径性能门禁（#35）。"""

    def test_db_stats_has_no_full_table_count(self):
        import data_store
        src = " ".join(inspect.getsource(data_store.db_stats).upper().split())
        self.assertNotIn("SELECT COUNT(*) FROM DAILY_BAR", src)
        self.assertNotIn("SELECT COUNT(DISTINCT SYMBOL) FROM DAILY_BAR", src)

    def test_readonly_conn_no_journal_mode_probe(self):
        import db
        src = inspect.getsource(db.get_conn)
        self.assertNotIn("PRAGMA journal_mode=WAL", src)

    def test_fingerprint_keeps_bars_semantics(self):
        import data_store
        src = inspect.getsource(data_store.data_fingerprint)
        self.assertIn("bars", src, "数据指纹必须包含 bars 总数，否则补数不触发缓存失效")
        fp = data_store.data_fingerprint()
        self.assertIsInstance(fp, str)
        self.assertGreaterEqual(len(fp.split("_")), 4)

    def test_streamlit_never_waits_for_factor_recompute(self):
        import feat_cache
        sig = inspect.signature(feat_cache.load_feat_cached)
        self.assertIn("allow_stale", sig.parameters)
        ui = _src("ui/data.py")
        self.assertIn("allow_stale=True", ui)


if __name__ == "__main__":
    unittest.main()
