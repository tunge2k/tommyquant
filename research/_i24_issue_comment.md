## 执行启动回报（Trae · 2026-12-19）

单已接收，硬约束通读核对完毕，Step 0 四臂已在 NAS 容器排队开跑。

**前置核查（全部通过）**
- 代码钩子在位（#19/#23 已交付，本单零生产代码改动）：`config.py` `ZT_ML_LABEL` / `ZT_ML_LABEL_VARIANT` / `ZT_ML_TARGET_MODE` / `ZT_ML_TAG` 均生效；`train.py:95` LABEL_VARIANT 优先于 TARGET_MODE（A2 不设 TARGET_MODE）；`build.py:864` ret5_net_close 变体按需保留 `cl_ret` 列。
- 锁定口径确认：LABEL_LOGIC_VER=4（硬编码）、FIRST_TEST_YEAR=2014（硬编码）、WINDOW=5/UP=0.10/DN=0.06/FEATSET=v1 均为 config 默认、EMBARGO_DAYS 默认=WINDOW=5、FILL_MODE=barrier 默认、COST 走 #14 系统真实费率 0.00216（不设 ZT_ML_COST）。
- 磁盘 gate（#22 T0）：容器 `/app` 余量 16 GB ≥ 6 GB。
- 冠军基线留证：`ml_tb_champion.json` md5 `576f5e9e99d904f6e379d7cebcef89b4`、`ml_tb_auto.json` md5 `d3da6768ed0fad2342fadf8bf7a39d24`（启动前快照，Step 0 结束后复核）。
- 研究循环状态未动（running，`ml_tb_paused` 不在位）；为避资源争抢，Step 0 驱动串在 #15 实验 ALL_DONE 之后启动。

**Step 0 批次**（驱动 `research/_i24_step0.sh`，日志 `/app/data/zt_research/i24_*.log`）

| 臂 | tag | env 覆盖 |
|---|---|---|
| A0 基线 | `i24_a0` | `ZT_ML_LABEL=cont` |
| A1 主假设 | `i24_a1` | `ZT_ML_LABEL=triple` |
| A2 | `i24_a2` | `ZT_ML_LABEL_VARIANT=ret5_net_close` |
| A3 | `i24_a3` | `ZT_ML_LABEL=triple ZT_ML_TARGET_MODE=cs_rank` |

每臂 build→train→sim 顺序执行，产物按独立 tag 落盘，不覆盖既有 tag。单臂约 30–45 分钟，四臂预计 2–3 小时。

**后续**：Step 0 完成后补发四臂对照报告（含 12 主因子对训练 target vs `ret_tb` 的 IC 符号一致率前后对比表）与「目标错配是否证实」结论；Step 1（v7_dyn 分位因子 / v8_rel 行业相对强弱 / NEUTRAL 对照）严格建立在 Step 0 胜出口径之上，另行回报。验收标准逐条核对后回报，按契约不关闭 issue。
