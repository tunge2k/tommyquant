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
- **结论：有增量（评估口径强化）——A/B 实测 a1 vs a2（embargo=0 vs 10）逐年均值
  IC +0.0828 → +0.0827、Top10 超额 +1.01% → +1.02%，差异可忽略：隔离带消除
  标签贴段风险而不损信号，属纯口径强化；DSR/PBO 让「上百次试验挑最优」的选择
  偏差第一次可量化。不改任何已有实验的行内容。**
- 注意：embargo 默认生效后，此后新跑的 walk-forward 年度 IC 与历史实验行存在
  轻微口径差（训练集少 ~10 个交易日尾部），比较时留意；已有结果文件不重算。

### ② 3.1 目标变体 + 3.2 标签权重（默认关闭，A/B 开关）
- ZT_ML_TARGET_MODE=demean|cs_rank|cs_sign|industry_rank；每日样本 <30 不算截面
  目标（NaN，训练侧剔除）；行业组 <30 回退当日 cs_rank；行业缺失不猜值。
- ZT_ML_LABEL_WEIGHT=1：权重=1/min(行序+1, W)∈[1/W,1]。
- **A/B 实测（val 段 2014–2025 逐年均值，vs a1 基线 IC +0.0828 / Top10 超额
  +1.01% / Top5 超额 +1.087% / Top5 胜率超额 +5.78%）**：
  - a4 cs_rank：IC +0.1031（虚高 24%）但 Top10 超额 +0.66%（**-35%**）、
    Top5 超额 +0.667%、胜率超额 **-1.62%** → **有害**（Rank IC 口径失真，
    排序能力实际下降）；
  - a5 cs_sign：IC +0.1029、Top10 +0.55%、Top5 +0.569%、胜率超额 -1.70%
    → **有害**（同 cs_rank 方向）；
  - a6 industry_rank：IC +0.0884、Top10 +0.35%、Top5 +0.328%、胜率超额
    -1.82%（2014 年度训练集有效行不足被守卫跳过，n=11）→ **有害**
    （行业中性化目标丢失了截面排序信息）；
  - a7 label_weight：IC +0.0821、Top10 +1.03%、Top5 +1.084%、胜率超额
    +6.00% → **无增量**（各年与基线几乎重合，权重衰减不改变排序）。
- **结论：目标变体全部有害或无增量，维持 demean 默认；标签权重无增量，
  关闭。**

### ③ 改动一 FEATSET=v7_dyn + 改动二 财务排雷（默认关闭）
- v7_dyn = FEATURES_V1 + 13 个动态因子（rolling_rank 只用 [t−w+1,t]，不足 w 行
  NaN；PIT 单测把 T 日后行情扰动后 T 日特征必须不变——已过测试）；
  feat() 输出 dyn_factor_ic.json（nonnull_rate + #6 门槛 enabled/note +
  ZT_ML_FEAT_REFS 同源相关）——**已产出**：13 因子 9 过 |IC|≥0.02。
- 财务排雷：fin_risk_flag/reason 列（hard 6 条硬判据；背离与 fun_has=0 只标记）；
  sim 侧 hard 剔除 / soft 补位，剔除数入报告；**只标记不删行 → A/B 可用同一数据集**。
- fundamental 链路扩展：industry 身份字段（无列自动降级）+ 报告期变化量
  （首次公告口径，严格 PIT）；#16 已有字段口径与 v6 数据集内容不变（keep 列未变）。
- **A/B 实测（v7_dyn vs v3 基线，同数据集同口径）**：
  - a3 v7_dyn（train 诊断）：IC +0.0817（-1.3%）、Top10 +0.97%（-4%）、
    Top5 +1.010%（-7%）、胜率超额 +4.86%（-16%）→ **无增量**（13 个动态
    因子未带来排序提升）；
  - a3 vs a3fr（sim 组合模拟，2014–2025 同窗口对比）：
    - a3 fin_risk=off：年化 +44.9%、超额 +1.73%、回撤 -27.58%、Sharpe 1.601、
      trades 1805、换手 23.21 倍/年；
    - a3fr fin_risk=hard：年化 +40.33%（**-4.6pp**）、超额 **-2.84%（转负）**、
      回撤 -21.59%（改善 5.99pp）、Sharpe 1.677、trades 1427（-21%）、
      换手 16.39 倍/年（-29%）。
    → **hard 排雷有害**：剔除标的后超额由正转负；唯一改善是回撤与换手
    （代价是收益）。软模式（只标记不剔除）未测，留作后续。
- **结论：v7_dyn 无增量，不晋升；FIN_RISK=hard 有害（超额转负），默认保持
  关闭。**

### ④ 3.4 特征中性化（默认关闭）
- ZT_ML_NEUTRAL=none|size|industry|both：T 日截面残差化，无全样本拟合；
  中性化前后逐因子 IC 对照进结果 JSON（neutral_ic）。
- **A/B 实测（vs a1 基线 IC +0.0828 / Top10 +1.01% / Top5 +1.087% /
  胜率超额 +5.78%）**：
  - a8 neutral=size：IC +0.0739（**-11%**）、Top10 +0.96%、Top5 +0.994%、
    胜率超额 +4.57% → **略有害**（规模暴露剔除后 IC 明显下降）；
  - a9 neutral=industry：IC +0.0562（**-32%**）、Top10 +0.78%、Top5 +0.825%、
    胜率超额 +3.38% → **有害**（行业暴露是信号主要载体，剔除后排序能力大减）；
  - a10 neutral=both：IC +0.0549、Top10 +0.53%、Top5 +0.607%、胜率超额
    +2.64% → **有害**（叠加双重中性化最差）。
- **结论：三种中性化全部有害，维持 none 默认；若未来推生产需同步推理侧
  残差化（当前 none 不影响生产）。**

## 验收核对（逐条）
1. py_compile 全绿；本地全量 **639 OK**（含 #18 全部新增测试：默认一致性/embargo/
   目标变体/权重/PIT 不变性/排雷判据+sim 过滤/中性化（含 both 回归）/DSR-PBO/
   v7_dyn 新进程导入）；
   容器侧全量 **628 项，622 过 / 5 失败均为与 #18 无关的既有环境问题**：
   - test_probe_tools + test_prod_export×3（4 ERROR）：容器缺 `ptrade_probe.py`、
     `zt_ml.py` 模块——deploy_update.py FILES 清单从未收录（deploy 缺口，非本次改动）；
   - test_ml_cost_calib×1（FAIL）：`_real_single_side_cost()` 直接读容器生产库
     `app_settings` 费率（实测 0.00216），测试断言硬编码默认值 0.001375（仅本地
     库无费率键时回退默认才成立）——库内容差异，非代码问题。
   #18 相关测试（39 项）容器内全部通过。
2. JSON 报告字段：train/holdout/sim/feat 均补 cost_source/路径/样本数/年份范围；
   auto 侧 N_trials 实数化；ml_dsr_pbo.json 含路径/配置数/年份。
3. 默认一致性：容器内实测 TARGET_MODE=demean、LABEL_WEIGHT=False、EMBARGO=5=WINDOW、
   FIN_RISK=False/hard、NEUTRAL=none、FEATSETS=[v3,v2,v1]、EXEC_GRID=16 组 ——
   与改前逐字段一致（测试 TestDefaults 亦断言）。
4. 未修改 paper_trading.py / engine 回测口径 / #16 已有字段口径；无新依赖
   （DSR 用 math/statistics，rolling rank 用 numpy sliding_window_view）。
5. 本三件套即结论文档；各实验项标注「有增量 / 无增量 / 有害 / 待实验」，
   A/B 跑完后在 issue 评论回填实测数值。

## 过程修正
- commit 3e46937：config.py 的 FEATURES_V7_EXTRA 原定义在 FEATURES 组合式之后：
  三元分支惰性求值 + importlib.reload 复用模块命名空间，本地默认进程与单测都
  不触发 NameError；仅全新进程以 ZT_ML_FEATSET=v7_dyn 启动才炸——NAS 容器
  首次构建启动时暴露。已把 V7 段移到组合式之前，并新增子进程回归测试
  （test_v7_dyn_fresh_process_import）防同类顺序错误再漏测。
- commit 9800296：sim() 报告块引用未定义 ctx → FIN_RISK=1 实跑 NameError；
  sim() 改为自载 ctx 复用 train 侧逻辑 + 2 回归测试。
- commit 30094a0：industry_rank 年度训练集目标大面积 NaN（fun_industry 数据
  2014 年起才密集，2014 年度训练集覆盖 2.4%）→ LightGBM 空数据 ValueError。
  train() 年度循环新增守卫：截面目标模式有效行 < MIN_TARGET_ROWS（20 万）
  跳过该年度；样本门槛提为模块常量 MIN_TEST_ROWS/MIN_TRAIN_ROWS/
  MIN_TARGET_ROWS。
- commit e08374e：NEUTRAL=both 时 size 残差化后 Series name 丢失（None），
  行业分支 `df.groupby([...])[y.name]` KeyError: 'Column not found: None'；
  改为对 y 直接 `y.groupby([df["date"], df["fun_industry"]]).transform("mean")`，
  并新增 test_both_size_then_industry 回归测试。

## 基建附带变更
- Dockerfile 增加 `COPY tests ./tests`：容器侧此前没有测试目录，无法做
  issue 工作流要求的「NAS 容器侧验收」；属一次性基建修正。
- research/_nas_exec.py：临时验收助手（paramiko 执行容器命令），验收后可删。

## 遗留 / 待办
- A/B 全部完成（val 段 12 年逐年均值 + sim 全段组合模拟），**无一项有增量**：
  embargo=纯口径强化；cs_rank/cs_sign/industry_rank/三种中性化均有害；
  v7_dyn、label_weight 无增量；FIN_RISK=hard 有害（超额转负）。
- 未测：FIN_RISK=soft（只标记不剔除）——若后续想降回撤可再跑；
  中性化的 prod_export 推理侧同步（当前 none 默认不涉及）。
- holdout 只终判一次：所有 A/B 只在 val 段比较；holdout 段留给最终终判。
- 冠军晋升未启动（#10/#15 前置依赖收口后再议）。
