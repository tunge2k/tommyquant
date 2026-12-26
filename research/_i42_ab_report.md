# issue #42 Step 2 · L1 增量 A/B 报告（判据预注册版，看数前落盘 2026-12-26）

## 0. 判据预注册（跑数据之前声明，跑完不得修改）

**臂定义**（共用同一底座 `ml_tb_feat_v6i42.parquet` 与同一窄标签，唯一差异 = 训练特征列）：

| 臂 | TAG | 训练特征 |
|---|---|---|
| 基线 | i42_base | FEATSET=v6 现有 11 个财务特征（fun_roe/gross_margin/debt_ratio/current_ratio/quick_ratio/roic/revenue_yoy/profit_yoy/ocf_rev/fcff_rev/fun_has）+ fun_industry 身份列随底座保留；即「现有财务特征全集」（issue「16 个」= 本口径 11 数值+标志 + 4 报告期变化量列在现有 FEATURES 组合中未入模，fun_industry 为身份列；此处以「今天真实入模口径」为准并留痕） |
| A | i42_a | 基线 + g2（fun_q_dtprofit / fun_profit_dedt / fun_extra_item） |
| B | i42_b | 基线 + g1（fun_q_roe / fun_q_sales_qoq） |
| C | i42_c | 基线 + g2 + g1（ZT_ML_FUND_EXT=g2,g1 全量底座共享） |

**共同口径**（与冠军 `w10_u20_d10_triple_v2` 对齐）：WINDOW=10、UP=0.20、DN=0.10、
LABEL=triple（LABEL_LOGIC_VER=4）、TARGET_MODE=demean、COST=系统真实费率（0.00216 单边）、
rotate=0、EXIT_MODE=fixed、TOP_N=5、TARGET_POS=0.75、purge/embargo 用现值不调。
评估 = `train()` walk-forward 年度 OOS（FIRST_TEST_YEAR=2014，2026 不完整年排除）+
`sim`（gated/ungated 两档）。全程不碰 25% 留出段（holdout_consumed 保持 1）。

**预处理（跑前声明）**：5 个新字段经 `ann_date<=T` 的 ffill 合并后，统一做 T 日横截面
秩标准化 `rank(pct=True) − 0.5`（原始金额 q_dtprofit/profit_dedt/extra_item 禁止跨期直接
入模——WorkBuddy 已实证年度 RankIC 为正但全样本五分位单调下降的 Simpson 悖论）。

**增量判据（预注册）**：

- **J1 信号增量**：臂相对基线「年度 RankIC 均值」提升 ≥ +0.002，且 IC 同号年占比不下降；
- **J2 组合增量**：扣费超额（gated）提升 ≥ +0.01/年，且回撤不劣化 >1pp（且 ≥ −0.28 红线），
  换手不超过基线 +5 倍/年（换手门禁 T=25 语境不变）；
- **J3 多重检验**：新增 3 试验如实计入 DSR 分母（3280→3283），逐臂报 DSR；PBO 用 4 臂
  年度序列做 CSCV 局部对照，全局 pbo=0.0411 语境不变；
- **结论规则**：某组同时满足 J1+J2 → 「值得入模」；仅 J1 → 「信号有增量但组合未验证」；
  都不满足 → 「对不上，不入模」。基线臂本身不设达标门槛（它是参照系）。

**纪律硬护栏（跑前快照，跑后核验）**：COST=0.00216 / LABEL_LOGIC_VER=4 / DSR≥0.95 /
TARGET_EXCESS=0.03 / MAX_DD_FLOOR=−0.28 / T=25 不动；`ml_tb_auto.json` 的
holdout_consumed=1、final=None、experiments 行数不减少；`ml_tb_paused` 不动；
不删任何 `ml_tb_result*`。

## 1. 执行记录

- 链路: build(exit=0, 745s) → 4 臂 train+sim(全部 exit=0)，总耗时 22:27–00:58（约 2.5h），NAS 容器后台执行，日志 `/app/data/zt_research/i42_ab.log`，manifest `i42_ab_manifest.json`（9 阶段全 0）。
- 底座: `ml_tb_feat_v6i42.parquet` 12,943,557 行 × 89 列，指纹含 `fundamental_ext`；窄标签 `ml_tb_lbl_i42.parquet` 6,888,190 行。
- 覆盖率: 现有财务特征 74–78%（fun_has 100%）；fund_ext 5 列全部 83.7%（高于生产 fundamental 口径）——链路已通，非静默全空。
- PIT: `ann_date<=T` 同生产口径；5 个新字段合并后统一 T 日横截面秩标准化 `rank(pct)−0.5`（原始金额未跨期直接入模）。
- 成本: COST=0.002160 单边，来源「系统真实费率(app_settings)」✓；purge=20 交易日（max(CV_PURGE, WINDOW+1) 现值）、embargo=WINDOW 未动。

## 2. 结果（2026-12-27 生成，i42_dsr_pbo.json）

**逐臂年度 OOS（walk-forward 2014–2025，COST=0.00216 实费）**：

| 臂 | 年度 IC 均值 | IC 同号年 | IC_IR | top5_excess | gated 扣费超额 | gated 回撤 | gated 换手 | ungated 超额 | DSR |
|---|---|---|---|---|---|---|---|---|---|
| base 基线 | **0.0675** | 12/12 | 0.7775 | 0.0086 | −6.11% | −39.29% | 20.33 | +4.84% | 0.0555 |
| A 基线+g2 | 0.0670 | 12/12 | 0.7771 | 0.0090 | −0.02% | −32.67% | 20.70 | +10.53% | 0.0991 |
| B 基线+g1 | 0.0665 | 12/12 | 0.7805 | 0.0090 | −7.63% | −29.04% | 20.33 | −9.85% | 0.0226 |
| C 基线+g2+g1 | 0.0661 | 12/12 | 0.7663 | 0.0083 | +8.53% | −30.27% | 20.50 | +5.75% | 0.0225 |

注: 分箱单调性 decile_monotonic 四臂全部 = 1.0；换手全部 < 门禁 T=25。

**多重检验**：sr0（期望最大 Sharpe）= 1.6558（分母 = 既有实验行 SR + 3 个新臂，n=3280+3）；四臂 DSR 0.02–0.10 全部 ≪ 0.95（与全局 `top1_dsr=0.0`、`pbo=0.0411` 同语境）。4 臂年度序列局部 CSCV **PBO=0.83**（924 组合）——IS 最优臂 83% 概率落入 OOS 后半，臂间组合排名大概率是过拟合噪声。

## 3. 结论（按预注册规则，跑完未改判据）

1. **J1 信号增量（须 IC 均值提升 ≥ +0.002 且同号不降）：三臂全部不满足**——A −0.0005、B −0.0010、C −0.0014，IC_IR 亦无提升。5 个 ext 字段的横截面信息已被现有 65+ 个量价/形态/规模因子吸收，边际增量≈0。
2. **J2 组合增量**：gated 超额 A +6.09pp、C +14.64pp 看似可观，但与 IC 层零增量矛盾，且局部 PBO=0.83 直接判明这是「4 个候选里挑好看的」的过拟合排名；DSR 全部远低于 0.95 门禁。
3. **最终回答（验收 3 要求）**：**`q_dtprofit` / `profit_dedt` / `extra_item` / `q_roe` / `q_sales_qoq` 五个字段均对不上，不值得入模**。WorkBuddy 只读筛选的单字段横截面 IC（q_dtprofit +0.0285）真实存在，但在完整模型里无增量。
4. 遗留：研究开关（`ZT_ML_FUND_EXT` / `v6i42` 底座）保留，默认关闭对冠军链路零影响；`ml_tb_paused` 保持不动，是否重启自动循环由用户决定。

## 4. 纪律核验（验收 4，跑前/跑后双快照 `_i42_snapshot.py`）

| 项 | 跑前 | 跑后 | 结论 |
|---|---|---|---|
| holdout_consumed | `["w10_u21_d11_triple_v3"]` | 同左 | ✓ 未消费第二次 |
| final | null | null | ✓ |
| experiments | 3280 行, md5 `98169f7b…` | 3280 行, md5 `98169f7b…`（逐字节一致） | ✓ 未删未改 |
| ml_tb_paused | 空文件 | 空文件 | ✓ 未动 |
| ml_tb_result* | 218 个 | 222 个（+4 个 i42_* 新文件，0 删除） | ✓ |
| COST / LABEL_LOGIC_VER | 0.00216 / 4 | 0.00216 / 4 | ✓ |

## 5. 交付链

- commit `0683e91`：FUND_EXT/FEATURE_SUBSET/v6i42 开关 + `_load_fund_ext`/`_merge_fund_ext`（PIT + 横截面秩标准化）+ 底座校验放宽为子集校验 + 单测 10 例（全量 911 例 OK）。
- 增量部署 + 镜像清理：rollback=6e52a896ebba，prune 后磁盘余 8.0G。
