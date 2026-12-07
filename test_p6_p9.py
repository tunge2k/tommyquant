# -*- coding: utf-8 -*-
"""P6/P9 单元级验证: 不需要 NAS, 用临时目录模拟 _load_champion 的选取逻辑"""
import os, sys, json, re, tempfile, shutil, time

tmp = tempfile.mkdtemp(prefix="p6test_")
OUT = os.path.join(tmp, "out"); os.makedirs(OUT)
AUTO_LOG = os.path.join(OUT, "ml_tb_auto.json")
CHAMPION = os.path.join(OUT, "ml_tb_champion.json")

src = open("zt_ml_auto.py", encoding="utf-8").read()
ns = {"os": os, "json": json, "time": time}
FNS = ("_consumed_tags", "_load_champion", "_champ_from", "_annual_equiv",
       "_metrics", "_pick_pair", "_pick", "_alpha_score", "_judge",
       "_fmt_daily", "_save_champion")
for fname in FNS:
    m = re.search(rf"^def {fname}\(.*?(?=^def |\Z)", src, re.S | re.M)
    if m:
        exec(compile(m.group(0), fname, "exec"), ns)
ns["OUT_DIR"] = OUT
ns["AUTO_LOG"] = AUTO_LOG
ns["CHAMPION"] = CHAMPION

prints = []
ns["print"] = lambda *a, **k: prints.append(" ".join(str(x) for x in a))


def w(path, obj):
    with open(path, "w", encoding="utf-8") as f:
        json.dump(obj, f, ensure_ascii=False)


def mk_result(tag, phase):
    """模拟一个结果 JSON: alpha 指标在 overall 段, sim 段放净值指标
    (真实结果文件的 sim 段带 tag/label, _champ_from 依赖 sim.get('tag'))"""
    return {"tag": tag, "phase": phase, "label": tag,
            "overall": {"ic_ir": 0.1, "days": 100, "top5_excess": 0.001},
            "sim": {"trades": 100, "max_drawdown": -0.2, "annual_return": 0.30,
                    "daily_mean_ret": 0.001, "excess_annual": 0.05,
                    "tag": tag, "label": tag}}


def clean():
    for f in os.listdir(OUT):
        os.remove(os.path.join(OUT, f))


ok = True
try:
    print("=== 用例1: 旧污染冠军(phase=holdout, 无selected_on) 应被作废重选 ===")
    clean()
    w(CHAMPION, {"file": "x.json", "phase": "holdout", "annual_equiv": 0.389})
    w(os.path.join(OUT, "ml_tb_result_h.json"), mk_result("holdout_tag", "holdout"))
    w(os.path.join(OUT, "ml_tb_result_v.json"), mk_result("val_tag", "val"))
    c = ns["_load_champion"]()
    print("   返回 label =", c.get("label"), "| selected_on =", c.get("selected_on"))
    assert c.get("selected_on") == "val", "重选后必须来自 val 段"
    assert any("旧冠军来源不合规" in p for p in prints), "应打印作废提示"
    print("   ✓ 旧污染冠军被作废, 已从 val 段重选, 并打印了作废提示")

    print("\n=== 用例2: 合法 val 冠军缓存应被直接复用 ===")
    clean(); prints.clear()
    w(CHAMPION, {"file": "y.json", "label": "cached_val", "selected_on": "val",
                 "phase": "holdout", "annual_equiv": 0.25})
    w(os.path.join(OUT, "ml_tb_result_v.json"), mk_result("val_tag", "val"))
    c = ns["_load_champion"]()
    print("   返回 label =", c.get("label"))
    assert c.get("label") == "cached_val", "合法 val 缓存应被复用"
    assert not any("作废" in p for p in prints), "不应打印作废提示"
    print("   ✓ 合法 val 冠军缓存被复用, 未触发重选")

    print("\n=== 用例3: holdout 段结果不得参与选冠军 ===")
    clean(); prints.clear()
    w(os.path.join(OUT, "ml_tb_result_h.json"), mk_result("h1", "holdout"))
    w(os.path.join(OUT, "ml_tb_result_v.json"), mk_result("v1", "val"))
    c = ns["_load_champion"]()
    print("   返回 label =", c.get("label"))
    assert c.get("label") == "v1", "holdout 段不得参与选冠军"
    print("   ✓ holdout 段结果被排除")

    print("\n=== 用例4: holdout_consumed 里的标签要跳过 ===")
    clean(); prints.clear()
    w(AUTO_LOG, {"holdout_consumed": ["v1"]})
    w(os.path.join(OUT, "ml_tb_result_v1.json"), mk_result("v1", "val"))
    w(os.path.join(OUT, "ml_tb_result_v2.json"), mk_result("v2", "val"))
    c = ns["_load_champion"]()
    print("   返回 label =", c.get("label"), "(v1 已消耗, 应选 v2)")
    assert c.get("label") == "v2", f"已消耗标签应被跳过, 实际 {c.get('label')}"
    print("   ✓ 已消耗留出段的标签被跳过")

    print("\n=== 用例5: 留出段冠军(selected_on=holdout) 不能当比较基准 ===")
    # 模拟 _final_judge 的 beats 判定
    champ = {"label": "old", "selected_on": "holdout", "annual_equiv": 0.389,
             "max_drawdown": -0.38}
    fin_ann, fin_dd = 0.20, -0.25
    champ_is_baseline = bool(champ) and champ.get("selected_on") == "val"
    beats = bool(fin_ann is not None and fin_dd is not None
                 and (not champ_is_baseline
                      or (fin_ann > champ["annual_equiv"]
                          and fin_dd > champ["max_drawdown"])))
    print("   champ(selected_on=holdout, annual_equiv=38.9%) vs fin(annual_equiv=20%)")
    print("   beats =", beats, "(应为 True: 污染冠军不作基准, 首次终判直接接受)")
    assert beats, "holdout 来源的冠军不应作为比较基准"
    champ2 = {"label": "v", "selected_on": "val", "annual_equiv": 0.389,
              "max_drawdown": -0.38}
    base2 = bool(champ2) and champ2.get("selected_on") == "val"
    beats2 = bool(fin_ann is not None and fin_dd is not None
                  and (not base2 or (fin_ann > champ2["annual_equiv"]
                                     and fin_dd > champ2["max_drawdown"])))
    print("   champ(selected_on=val, annual_equiv=38.9%) vs fin(20%) → beats =", beats2,
          "(应为 False: 同一 val 基准下 20% < 38.9%)")
    assert not beats2, "val 冠军应正常作为基准比较"
    print("   ✓ 只有 val 段冠军能当基准, holdout 冠军不参与比较")

except AssertionError as e:
    ok = False
    print("\n[FAIL] 断言失败:", e)
finally:
    shutil.rmtree(tmp, ignore_errors=True)

print("\n" + ("=== 全部 5 个用例通过 ===" if ok else "=== 存在失败用例 ==="))
sys.exit(0 if ok else 1)
