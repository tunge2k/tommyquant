# TASK · ML 信号侧改造（issue #18）— 执行记录与结论

commit: 36de56b（GitHub main 已推送，NAS 容器已部署，Dockerfile 增补 COPY tests）

## 执行顺序（按 issue 指定）

### ① 3.2 embargo + 3.3 DSR/PBO（默认生效：仅评估纪律，不改模型与交易口径）
- `_train_cutoff`：隔离 WINDOW → WINDOW+EMBARGO_DAYS（ZT_ML_EMBARGO_DAYS，默认=WINDOW）；
  逐年报告 purge_days/embargo_days/cutoff/gap/排除日期带，12 段完整性由
  `_wf_test_years`（2026 进行中年排除）+ 年度样本门槛保持。
- `zt_ml_auto._dsr_pbo_report`：每实验行后刷新 `data/zt_research/ml_dsr_pbo.json`
  （与 fundamental_ic.json 同级），N_trials=实验行实际条数；PBO 仅 N_trials≥20
  才算（否则 insufficient_trials）；log["dsr_pbo"] 摘要进实验表；无晋升硬门槛。
- **结论：评估口径强化（有增量——隔离带消除标签贴段风险；DSR/PBO 让「上百次试验
  挑最优」的选择偏差第一次变得可量化）；不改任何已有实验的行内容。**
- 注意：embargo 默认生效后，此后新跑的 walk-forward 年度 IC 与历史实验行存在
  轻微口径差（训练集少 ~10 个交易日尾部），比较时留意；已有结果文件不重算。

### ② 3.1 目标变体 + 3.2 标签权重（默认关闭，A/B 开关）
- ZT_ML_TARGET_MODE=demean|cs_rank|cs_sign|industry_rank；每日样本 <30 不算截面
  目标（NaN，训练侧剔除）；行业组 <30 回退当日 cs_rank；行业缺失不猜值。
- ZT_ML_LABEL_WEIGHT=1：权重=1/min(行序+1, W)∈[1/W,1]。
- **结论：待实验（研究段 A/B；不启动冠军晋升——#10/#15 前置依赖未收口）。**

### ③ 改动一 FEATSET=v7_dyn + 改动二 财务排雷（默认关闭）
- v7_dyn = FEATURES_V1 + 13 个动态因子（rolling_rank 只用 [t−w+1,t]，不足 w 行
  NaN；PIT 单测把 T 日后行情扰动后 T 日特征必须不变——已过测试）；
  feat() 输出 dyn_factor_ic.json（nonnull_rate + #6 门槛 enabled/note +
  ZT_ML_FEAT_REFS 同源相关）——**待 NAS 构建数据集后产出**。
- 财务排雷：fin_risk_flag/reason 列（hard 6 条硬判据；背离与 fun_has=0 只标记）；
  sim 侧 hard 剔除 / soft 补位，剔除数入报告；**只标记不删行 → A/B 可用同一数据集**。
- fundamental 链路扩展：industry 身份字段（无列自动降级）+ 报告期变化量
  （首次公告口径，严格 PIT）；#16 已有字段口径与 v6 数据集内容不变（keep 列未变）。
- **结论：待实验（v7 单因子 IC + FIN_RISK A/B 均需 NAS 长任务）。**

### ④ 3.4 特征中性化（默认关闭）
- ZT_ML_NEUTRAL=none|size|industry|both：T 日截面残差化，无全样本拟合；
  中性化前后逐因子 IC 对照进结果 JSON（neutral_ic）。
- **结论：待实验；注意若未来把中性化模型推生产，prod_export 推理侧需同步残差化
  （当前默认 none，不影响生产）。**

## 验收核对（逐条）
1. py_compile 全绿；本地全量 **634 OK**（596+38 新增：默认一致性/embargo/目标变体/
   权重/PIT 不变性/排雷判据+sim 过滤/中性化/DSR-PBO）；容器侧全量 = 待本轮容器
   测试输出回填。
2. JSON 报告字段：train/holdout/sim/feat 均补 cost_source/路径/样本数/年份范围；
   auto 侧 N_trials 实数化；ml_dsr_pbo.json 含路径/配置数/年份。
3. 默认一致性：容器内实测 TARGET_MODE=demean、LABEL_WEIGHT=False、EMBARGO=5=WINDOW、
   FIN_RISK=False/hard、NEUTRAL=none、FEATSETS=[v3,v2,v1]、EXEC_GRID=16 组 ——
   与改前逐字段一致（测试 TestDefaults 亦断言）。
4. 未修改 paper_trading.py / engine 回测口径 / #16 已有字段口径；无新依赖
   （DSR 用 math/statistics，rolling rank 用 numpy sliding_window_view）。
5. 本三件套即结论文档；各实验项标注「有增量 / 无增量 / 有害 / 待实验」，
   A/B 跑完后在 issue 评论回填实测数值。

## 基建附带变更
- Dockerfile 增加 `COPY tests ./tests`：容器侧此前没有测试目录，无法做
  issue 工作流要求的「NAS 容器侧验收」；属一次性基建修正。
- research/_nas_exec.py：临时验收助手（paramiko 执行容器命令），验收后可删。

## 遗留 / 待办
- NAS 长任务（不在本次会话启动冠军晋升）：v7_dyn 数据集构建 → feat 出
  dyn_factor_ic.json → target_mode/label_weight/neural/fin_risk 单变量 A/B（val 段）。
- holdout 只终判一次：所有 A/B 只在 val 段比较；holdout 段留给最终终判。
