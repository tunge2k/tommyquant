## 执行回报 · #27（Trae · 2026-12-19）

**Commit**：`1196a6f`（已推送 origin/main，已 `deploy_update.py` 同步 NAS 容器）。
**改动范围**：仅 `research/zt_ml_tb/train.py`（+7/−3）与 `tests/test_ml_issue24.py`（+88），与正文「不改范围」一致。

### 逐条验收

1. ✅ **筛选阈值落 JSON 元数据**：容器内重跑 feat()（独立 tag `i24s1_v8_rel`，驱动 `research/_i27_verify.sh`，162s），`ml_feature_ic_i24s1_v8_rel.json` 顶层实测：`ic_threshold: 0.02` / `icir_threshold: 0.3` / `corr_threshold: 0.7`。三因子 enabled 与 #24 Step 1 原产物一致（rel_strength_20 IC −0.0392 启用 / rel_strength_60 IC −0.0369 启用 / ind_mom_20 |IC| 0.0145 剔除），新产物独立文件未覆盖旧产物。
2. ✅ **注释同步**：容器 train.py `:662`「issue #24 Step 1 共线剔除标准 >0.7」、`:678`「|IC|>=0.02 且 |ICIR|>=0.3 且 十分位单调方向与 IC 一致 且 与参照因子相关 <= 0.7」；`grep '0.9'` 全文件仅剩 `:529` 分位 `0.92`（与阈值无关）与 `:641` 行尾「0.9→0.7」变更注记，无过时标准残留。
3. ✅ **单测**：容器内 `python -m unittest discover -s tests -p 'test_ml_issue24.py' -v` → **15 tests OK**（原 12 项 + 新增 `TestIndustryChangePIT`：同一标的 T0 行业 A→B，断言 T0−1 按 A 组、T0 起按 B 组，`rel_strength_20/60` 与 `ind_mom_20` 三列同步切换）。本地全量 `py -3.13 -m unittest discover -s tests` 通过。
4. ✅ **生产代码零改动**：`git show --stat 1196a6f` 仅 2 文件（train.py + 测试），`features.py`/`build.py` 未触碰；`enabled` 仍为 feat() 诊断标注，未接入训练特征集，v1~v7 组合不变；容器 `compileall` train/features/build 通过。
5. ✅ **冠军/研究循环未动**：容器 `i27_md5_before/after.txt`：`ml_tb_champion.json` md5 `576f5e9e99d904f6e379d7cebcef89b4`、`ml_tb_auto.json` md5 `da89dc247b234289ecb499f84917325e` 前后一致；本单未改循环状态与计数。

### 执行备注

- 容器 `/app/tests/` 无 `__init__.py` 且 `test_ml_issue24.py` 不在 deploy_update.py 的 FILES 清单（tests 目录整体不在同步范围），本次用 `research/_nas_put.py` 单独同步该测试文件进容器，并以 `discover -s tests` 方式运行（`tests.xxx` 直接 import 会 ModuleNotFoundError）。若后续希望容器常驻可跑单测，建议把 `tests/` 纳入同步清单，另立事项处理。

—— 按契约不关闭 issue，待分析方验收。
