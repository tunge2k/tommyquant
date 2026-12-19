## 背景与实测证据

用户 2026-12-19 12:00 在 8501「ML 训练 → 因子与诊断」页截图，对应容器结果 `ml_tb_result_w20_u9_d6_cont_v1.json`（12-19 12:01，`mode=walk_forward` / `LABEL_LOGIC_VER=4` / `featset=v1`）：`ic_mean=-0.0213`、`ic_ir=-0.1449`、`ic_pos_ratio=0.4395`、`decile_monotonic=-0.1`、`top5_excess=-0.0036`、`days=2919`；组合扣费年化 **-18.63%**、相对基准超额 **-61.91%**。gain 前 15 全是价量+`log_cap`（`log_cap` 0.135 最高）。

外部分析（豆包）提出「价量因子信息重复、PE/PB/市值只做风险约束、财务单因子弱、优先加独立信息因子」。核查后**方向部分成立，但漏掉当前最大根因**：

### P0 根因：训练目标与评估目标错配（先验，比加因子优先）

- `research/zt_ml_tb/config.py:28` `LABEL_MODE=cont`；`build.py:219` `label_ret = (max_ret if LABEL_MODE == "cont" else ret_tb)`。实测 `ml_tb_dataset_w20_cont_v1.parquet`（6,931,370 行 × 76 列，2006-01-16~2026-11-05）：`label_ret == max_ret`，均值 **+0.1178**、中位 +0.0791、正收益 **91.9%**（波动率代理）；`ret_tb` 均值 **+0.0040**、中位 **−0.0500**、正收益 **45.87%**。两者逐日横截面 Rank 相关仅 **0.3261**（1200 抽样交易日 / 163.7 万行）。
- `train.py:253 _alpha_metrics()` 与 `sim` 评估的是 `ret_tb`，即**训练拟合「未来最高价」，评估「±6%/10% 三重障碍实际结算」**。
- 容器实测主 gain 因子 IC 方向对照（同 1200 日样本）：

| 因子 | IC(label_ret=max_ret) | ICIR | IC(ret_tb) | ICIR |
|---|---|---|---|---|
| amp20 | +0.1748 | 1.109 | −0.0451 | −0.272 |
| amp5 | +0.1667 | 1.151 | −0.0381 | −0.247 |
| vol60 | +0.1621 | 1.028 | −0.0383 | −0.240 |
| turn / turn5 | +0.1252 / +0.1269 | 0.85 | −0.0365 / −0.0397 | −0.25 |
| low60_dist | +0.1286 | 0.883 | −0.0346 | −0.246 |
| ret_120 / ret_250 | +0.0520 / +0.0553 | 0.31 / 0.34 | −0.0270 / −0.0226 | −0.23 / −0.20 |
| ma60_slope | +0.0418 | 0.251 | −0.0243 | −0.198 |
| log_cap | −0.1076 | −0.626 | +0.0109 | +0.077 |
| high60_dist | −0.0608 | −0.364 | −0.0040 | −0.031 |
| amount_ratio5 | +0.0162 | 0.141 | −0.0071 | −0.072 |

**12 个主因子 10 个方向反转**：模型学到「挑高波动票」，而高波动票在 −6% 止损下更容易先触止损，排序在实盘口径下系统性反向。
- 更隐蔽的一层：`train.py:639-681 feat()` 单因子筛选用 `ic_ret`（对 `ret_tb`），训练却用 `max_ret`，**筛选口径与训练口径也不一致**。已有诊断文件证据：`ml_feature_ic.json` `turn` `ic_ret=-0.0733` vs `ic_max=+0.1907`、`vp_state` `+0.0583` vs `−0.1019`；`dyn_factor_ic.json` `amt_pct250` `-0.0543` vs `+0.1029`、`pb_pct250` `-0.0397` vs `+0.1334`。
- 对照：旧 VER=3 `triple` 模式（`label_ret=ret_tb` 同源）holdout 为 IC +0.0436、IC_IR 0.56、Top5 超额 +0.00472、扣费年化 +26.63%、超额 +2.99%（75/25 旧口径，仅作方向佐证，不作为现状）。

### 已核实的项目现状（避免重复造轮子）

- **财务弱、只做排雷**：`fundamental_ic.json` 11 个财务因子 |IC|≤0.0116、|ICIR|≤0.267、单调性多在 −0.99/−0.98；`config.py:318 ZT_ML_FIN_RISK` 排雷过滤器已实现（默认关）。
- **换手/成交额分位已有且已验证**：`config.py:258-274 FEATURES_V7_EXTRA`（13 个，含 `amt_pct250`/`turn_pct250`/`turn_z60`/`amt_chg20`/`cap_chg60`/`pe_pct250`/`pb_pct250`/`vol_pct250`），`dyn_factor_ic.json` 9/13 达标（`amt_pct250` IC −0.0543 / ICIR −0.465；`turn_pct250` −0.0500 / −0.483；`cap_chg60` −0.0460 / −0.353），但 `FEATSET=v7_dyn` 未进自动循环。
- **基本面改善已有但弱**：v6/v7_dyn 的 `fun_roe_chg`/`fun_debt_chg`/`fun_fcff_rev_chg`、`fun_revenue_yoy`/`fun_profit_yoy`。
- **行业相对强弱零新增数据可做**：`stock.db.fundamental.industry` 128 个行业 / 5238 只（ann_date 2012-10-22~2026-12-15）；当前只有 `NEUTRAL=industry`（默认关）与 `TARGET_MODE=industry_rank`，没有该特征。
- **当前不可得**：筹码分布/股东户数、个股资金流、分析师一致预期均无表；`news` 表 45,272 行但 `date` 列存的是时刻（00:07:30~22:43:52）、`sentiment` 全 NULL、仅 27 只股票，不可用。本单**不处理新数据源**，留待另立单核查历史深度。

---

## Step 0 — 训练目标与评估同源 A/B（最高优先级）

**假设**：把训练目标对齐到可交易结算收益，可消除 10/12 因子符号反转与负 IC，增益大于任何新因子。

全部臂统一锁定：`LABEL_LOGIC_VER=4`、`FILL_MODE=barrier`、`COST=0.00216`（`app_settings` 真实费率对称单边，禁止 `ZT_ML_COST` 旧值）、`UP=0.10`、`DN=0.06`、`WINDOW=5`、`FIRST_TEST_YEAR=2014`、purge 三处 + `EMBARGO_DAYS=5` 不变、`featset` 固定 `v1`。每臂独立 `ZT_ML_TAG`，独立数据集/结果/状态产物，禁止覆盖既有 tag。

| 臂 | env 覆盖 | 训练 target 语义 |
|---|---|---|
| A0 基线 | `ZT_ML_LABEL=cont`（现状） | `max_ret − 当日均值` |
| **A1 主假设** | `ZT_ML_LABEL=triple` | `ret_tb − 当日均值`，与 `_alpha_metrics`/sim 完全同源 |
| A2 | `ZT_ML_LABEL_VARIANT=ret5_net_close` | 到期 `cl_ret >= 0.05` 二分类（train.py:58-66，需重建数据集含 `cl_ret`） |
| A3 | `ZT_ML_LABEL=triple ZT_ML_TARGET_MODE=cs_rank` | `ret_tb` 当日截面 rank−0.5，抗极值 |

- `ZT_ML_LABEL_VARIANT` 优先于 `ZT_ML_TARGET_MODE`（`train.py:94-96`），A2 不要同时设 `TARGET_MODE`。
- **不做** `ret5_max_real`（#19 臂 B 已证伪）；`pos_bucket_rank` 仅作可选复现臂（#19 结论：holdout 强但 walk-forward 不一致），不占主批次。
- 每臂跑完整 walk-forward 年度 OOS + sim，输出：逐年与汇总 Rank IC / IC_IR / 五分位单调性 / Top5 扣成本超额 / 年化超额 / DSR-PBO；同时输出**训练 target 与 `ret_tb` 的逐日横截面 Rank 相关**及 12 个主 gain 因子对两者的 IC 符号一致率。
- 判定：A1（或 A2/A3）在 OOS IC、单调性、Top5 扣成本超额三项均优于 A0，且因子符号一致率从 2/12 提升到 ≥10/12，才算根因确认；若 A1 仍负，则转而排查 `_label_prices` 跳空口径与 `sim` 出场逻辑，不得继续加因子。

## Step 1 — 在 Step 0 胜出目标口径下做因子增量（零新数据）

所有 Step 1 实验**必须建立在 Step 0 胜出的同源目标口径之上**，禁止在 `cont/max_ret` 错目标下筛因子。

1. **激活 v7_dyn 已验证分位因子**：`V1` vs `V1 + FEATURES_V7_EXTRA` 增量 OOS 对照；先输出 13 个新因子与 V1 的日截面 Spearman 相关矩阵，共线阈值 `ZT_ML_FEAT_CORR_MAX` 由默认 0.9 收紧到 **0.7**（`train.py:640`），保留 `ZT_ML_FEAT_IC_MIN=0.02`，并补 `|ICIR|>=0.3` 判据。
2. **新增行业相对强弱**（写进 `features.py` / `build.py`，纳入新独立枚举 `FEATSET=v8_rel`，不改 V1~V7）：
   - `rel_strength_20 = ret_20 − 同日同 fun_industry 的 ret_20 均值`，`rel_strength_60` 同理；
   - `ind_mom_20 = 同日同行业 ret_20 均值`（行业层面动量）；
   - `fun_industry` 严格按 `fundamental.ann_date` PIT 生效（复用现有财报合并逻辑，禁止用报告期末未来信息），缺失保持 NaN，不猜值。
3. **中性化对照**：`ZT_ML_NEUTRAL=both`（size=log_cap + industry，`train.py:139` 起）与 `none` 对跑，评估能否压低 `log_cap` 单因子 13.5% gain 的偏置。
4. **筛选与准入**：每个新增因子按 `feat()` 流程出 `ic_ret`、`icret_ir`、`decile_mono`、`corr_ref`；要求 `|ic_ret|>=0.02 & |icret_ir|>=0.3 & sign(mono)==sign(ic_ret) & corr_max<=0.7`，且加入后 OOS Top5 扣成本超额与年化超额改善才保留；**不得用 holdout 反复终判**，仍需过 DSR/PBO 多重检验（当前 1410 次试验最高 DSR 0.2716 < 0.95，无达标模型）。

---

## 明确不改的范围

- 不改默认 `config.py` 的任何默认值（`LABEL_MODE=cont`、`FEATSET=v1`、`NEUTRAL=none`、`FIN_RISK=0` 等保持不变），全部通过 `ZT_ML_*` 环境变量 + 独立 `ZT_ML_TAG` 做实验；
- 不动 `ml_tb_champion.json`、`ml_tb_auto.json.best`、默认冠军晋升逻辑、研究循环运行状态（`cycle=17 / round=1238 / running`，`ml_tb_paused` 不在位）；
- 不改 `LABEL_LOGIC_VER=4`、T+1 方案 B、`hd>=1`、`FILL_MODE=barrier`、真实费率 `COST=0.00216`、purge/embargo、#19/#20/#21/#22/#23 产物；
- 不引入筹码/资金流/分析师预期等新数据源（另立单），不回退 75/25 口径。

## 验收标准

1. 输出 Step 0 四臂同口径对照报告（文件路径 + tag + 参数 + 年度/汇总 IC、IC_IR、单调性、Top5 扣成本超额、年化超额、DSR/PBO），附「12 主因子对训练 target vs `ret_tb` 的 IC 符号一致率」前后对比表。
2. 明确给出目标错配是否被证实的结论，以及 Step 1 采用的胜出目标口径；若 A1 未改善则给出 `_label_prices`/`sim` 排查结论，不强行进入 Step 1。
3. Step 1 输出 13 个 v7_dyn 因子的相关矩阵与筛选表、行业相对强弱 3 个因子的 PIT/未来函数审计证据（含 `ann_date` 对齐样例）、`NEUTRAL=none vs both` 对照；附增量 OOS 收益与 DSR/PBO。
4. `ml_tb_champion.json` 与 `ml_tb_auto.json.best` 未改动（`md5sum` 前后一致）；所有新产物按独立 tag 落盘并遵循 #22 T0 磁盘 gate（余量 ≥ 6 GB）。
5. 新增特征与目标对齐逻辑有单测覆盖（含 PIT 无未来函数断言）；全量测试通过、容器部署 healthy；`git diff` 中搜不到任何 API Key / 密码明文。

—— 按契约不关闭 issue，待分析方验收。

