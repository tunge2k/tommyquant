# ALIGNMENT · ML 信号侧改造（issue #18, 研究态）

## 需求来源
issue #18《[执行] ML 信号侧改造（研究态）：动态因子 + 财务排雷 + 标签/验证纪律（默认冠军不变）》。

## 背景与事实核查（实现前已核实）
- 训练目标已是截面 demean（train.py 原 `label_ret − 当日截面均值`），本任务研究
  cs_rank / cs_sign / industry_rank 变体，不推翻已有口径。
- #16 结论维持：财务字段做**风险过滤**不做排序信号（v6 单因子 |IC|<0.02）；
  市现率(mvr)继续在黑名单，不进任何特征集。
- 当前冠军 v2（alpha_score 0.84774）不动；EXEC_GRID 16 组、FEATSETS=[v3,v2,v1] 不变。

## 边界
- **研究态**：所有新因子/标签/过滤器默认关闭或仅加强评估纪律，不得替换现有冠军，
  不得改 #10~#17 已完成口径。
- 不修改：paper_trading.py、engine 回测口径、#16 数据链路已有字段口径、
  不引入新 Python 依赖或新数据源（industry/chg 复用 fundamental 表已有列）。
- 黑名单（不重启）：ladder、rotate、MIN_HOLD/RANK_BUFFER 调参、1990s 数据、
  alpha_score 扣费硬门槛、市现率、财务值直接当排序信号、#15 v5 并入、#17 盘口精细化。

## 验收标准（来自 issue，实现后逐条核对）
1. py_compile + 全量测试绿 + 新增 PIT / embargo / 权重 / 过滤器测试。
2. 所有 JSON 报告给出实际文件路径、样本数、年份范围、COST_SOURCE、N_trials。
3. 默认配置与改前逐字段一致（FEATSETS / FEATURES_V1 / TARGET_MODE=demean /
   ZT_ML_FIN_RISK=0 / ZT_ML_NEUTRAL=none / holdout 只终判一次）。
4. 不修改 paper_trading.py、engine 回测口径、#16 数据链路；不引入新依赖/数据源。
5. 结论文档回写（本三件套），每项实验给出有增量 / 无增量 / 有害结论或「待实验」。

## 假设与澄清（实现取舍，均写入 DESIGN）
- embargo 落地口径：隔离带从 WINDOW 外扩到 WINDOW+EMBARGO_DAYS（默认=WINDOW），
  即训练标签结束日距年度 OOS 段开始至少 EMBARGO_DAYS 个交易日；逐年报告排除日期。
- ZT_ML_TARGET_MODE 与 zt_ml_auto 的达标模式共用 env 名（取值集不相交），
  非标签模式值在研究 config 回退 demean。
- 长任务（v7 数据集构建 / A/B 训练）放 NAS 容器；本地只做实现与单测。
