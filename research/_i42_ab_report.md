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

## 1. 结果（待 A/B 跑完回填）

（占位）
