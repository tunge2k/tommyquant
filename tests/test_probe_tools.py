"""行情探针工具回归测试 (纯函数部分, 不触网、不依赖 PTrade/QMT 环境)。

覆盖 tools/ptrade_probe.py 与 tools/qmt_probe.py 里可独立测试的逻辑:
  - 腾讯报文解析 (字段索引 / 脏数据跳过 / 代码映射)
  - PTrade 与 QMT 两套代码格式 -> 腾讯代码格式的映射
"""
import os
import sys
import unittest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
TOOLS = os.path.join(ROOT, "tools")
for p in (ROOT, TOOLS):
    if p not in sys.path:
        sys.path.insert(0, p)

import ptrade_probe  # noqa: E402
import qmt_probe  # noqa: E402

def _tencent_line(sym, name, price, pre_close, pct, lots, ts):
    """构造一条腾讯报文 (索引 3/4/6/30/32 与实测布局一致)"""
    f = [""] * 33
    f[1], f[3], f[4], f[6], f[30], f[32] = name, price, pre_close, lots, ts, pct
    return 'v_%s="%s";' % (sym, "~".join(str(x) for x in f))


class TencentParseTest(unittest.TestCase):
    """两个探针的腾讯解析逻辑一致, 分别断言"""

    def test_parse_fields(self):
        raw = _tencent_line("sh600000", "浦发银行", "10.32", "10.33", "-0.10",
                            "395312", "20261202120558")
        for mod in (ptrade_probe, qmt_probe):
            out = mod.parse_tencent(raw)
            self.assertIn("sh600000", out, mod.__name__)
            d = out["sh600000"]
            self.assertAlmostEqual(d["price"], 10.32)
            self.assertAlmostEqual(d["pre_close"], 10.33)
            self.assertAlmostEqual(d["pct"], -0.10)
            self.assertAlmostEqual(d["volume_lots"], 395312.0)
            self.assertEqual(d["ts"], "20261202120558")

    def test_parse_multi_and_skip_garbage(self):
        raw = "\n".join([
            _tencent_line("sh600000", "浦发银行", "10.32", "10.33", "-0.1", "1", "2026"),
            "garbage line without marker",
            _tencent_line("sz000001", "平安银行", "10.30", "10.35", "-0.5", "2", "2026"),
        ])
        out = ptrade_probe.parse_tencent(raw)
        self.assertEqual(sorted(out.keys()), ["sh600000", "sz000001"])

    def test_parse_skips_short_field_line(self):
        # 字段不足 33 段必须跳过, 不能抛异常
        out = ptrade_probe.parse_tencent('v_sh600000="1~name~code~1.0";')
        self.assertEqual(out, {})

    def test_parse_skips_non_numeric(self):
        raw = _tencent_line("sh600000", "浦发银行", "abc", "10.33", "0", "1", "2026")
        self.assertEqual(ptrade_probe.parse_tencent(raw), {})


class CodeMappingTest(unittest.TestCase):
    """PTrade(XSHG/XSHE) 与 QMT(SH/SZ) 两套代码 -> 腾讯代码"""

    def test_ptrade_mapping(self):
        self.assertEqual(ptrade_probe.ptrade_to_tx("600000.XSHG"), "sh600000")
        self.assertEqual(ptrade_probe.ptrade_to_tx("000001.XSHE"), "sz000001")
        self.assertEqual(ptrade_probe.ptrade_to_tx("510300.XSHG"), "sh510300")
        # 大小写不敏感
        self.assertEqual(ptrade_probe.ptrade_to_tx("600000.xshg"), "sh600000")
        self.assertEqual(ptrade_probe.ptrade_to_tx("600000.SH"), "sh600000")

    def test_qmt_mapping(self):
        self.assertEqual(qmt_probe.qmt_to_tx("600000.SH"), "sh600000")
        self.assertEqual(qmt_probe.qmt_to_tx("000001.SZ"), "sz000001")
        self.assertEqual(qmt_probe.qmt_to_tx("510300.SH"), "sh510300")
        self.assertEqual(qmt_probe.qmt_to_tx("600000.XSHG"), "sh600000")


class CandidateDirsTest(unittest.TestCase):
    """QMT 数据目录候选: userdata_mini 必须优先于 userdata"""

    def test_mini_dir_first(self):
        orig = qmt_probe._discover_qmt_paths
        base = os.path.join(ROOT, "_fake_qmt")
        try:
            qmt_probe._discover_qmt_paths = lambda: [base]
            os.makedirs(os.path.join(base, "userdata_mini"), exist_ok=True)
            os.makedirs(os.path.join(base, "userdata"), exist_ok=True)
            dirs = qmt_probe._candidate_data_dirs()
            self.assertEqual(dirs[0], os.path.join(base, "userdata_mini"))
            self.assertIn(os.path.join(base, "userdata"), dirs)
        finally:
            qmt_probe._discover_qmt_paths = orig
            for sub in ("userdata_mini", "userdata"):
                p = os.path.join(base, sub)
                if os.path.isdir(p):
                    os.rmdir(p)
            if os.path.isdir(base):
                os.rmdir(base)

    def test_env_home_is_used(self):
        # QMT_HOME 环境变量应被纳入候选
        orig = os.environ.get("QMT_HOME")
        try:
            os.environ["QMT_HOME"] = os.path.join(ROOT, "_fake_home")
            cands = qmt_probe._discover_qmt_paths()
            self.assertIn(os.path.join(ROOT, "_fake_home"), cands)
        finally:
            if orig is None:
                os.environ.pop("QMT_HOME", None)
            else:
                os.environ["QMT_HOME"] = orig


if __name__ == "__main__":
    unittest.main()
