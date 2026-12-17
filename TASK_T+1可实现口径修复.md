# TASK · T+1 可实现口径修复（issue #19）— 执行记录

commits: 0f6d162（主体修复）+ 2883d17（ret5_net_close 口径对齐 issue 原文）
GitHub main 已推送；NAS 容器已部署（deploy --only + 容器内 22 项单测 OK）。

## 阶段一：T+1 违规修复（LABEL_LOGIC_VER=4，方案 B）✅ 已实现

时间轴：T 日特征 / T+1 开盘买入 / 标签窗口 T+1~T+W+1（HORIZON=W+1）/
可卖日 T+2..T+W+1（恰 W 个）/ CL=close.shift(-(W+1))。

四处违规的修复与单测证据（tests/test_ml_issue19.py，22 项全过）：

| 违规点 | 修复 | 测试 |
|---|---|---|
| 标签 k=1 买入日结算 UP/DN | 首触仅允许 k≥2；k=1 触碰写 pend_up/pend_dn 顺延并入 k=2 首触，按 T+2 开盘走跳空口径 | TestComputeLabels 顺延/跳空/永不在买入日结算 |
| max_ret 含买入日日内高点 | hi_max 只累计 k≥2 | 同上 |
| CL=T+5 到期 | shift(-(W+1))；exit_date 同步；days_held=可卖日天数 | 到期/尾部 NaN |
| sim trail 买入日当日触发当日卖 | `hd >= 1` 守卫（hd=di−entry_idx） | TestSimT1 |
| sim barrier 当日平仓 | exit_date≤d 时顺延 T+2 开盘，计 t1_same_day_defer | TestSimT1 |
| 排名轮换买入日换出 | hd 去 max(1,·)，买入日 hd=0 不换出 | TestSimT1 |
| purge/embargo 未适配 HORIZON | `_purge_days=max(CV_PURGE, WINDOW+1)`；cutoff idx=len(prior)−WINDOW−1−EMBARGO；zt_ml_auto 校验同步 | TestPurgeCutoff / TestAutoRebuild |

meta.json / 结果文件显式记录 `label_logic_ver=4` 与 `label_variant`；
顺延样本占比 label_deferred/label_deferred_ratio 进 meta。

## 阶段二：高位票诊断 + ZT_ML_POS_CAP 开关 ✅ 实现+单测（基线评审前不 A/B）

- `ZT_ML_POS_CAP`（默认 0=关）：进场候选剔除 `ret_20>0.40` 或 `pos60>0.90`
  （阈值 config 常量，可 env 覆盖）；剔除计数进 sim 结果 `pos_cap` 字段。
- 诊断脚本 research/_issue19_highpos_diag.py：全样本 vs 成交样本
  pos60/ret_20/dd_hi60 分位数 + POS_CAP 阈值理论剔除面。

## 阶段三：标签变体并入统一矩阵 ✅ 实现+单测（不做 A/B）

`ZT_ML_LABEL_VARIANT`（默认 none）：
- t1_limit_up：买入日次日（T+2）涨停二分类（build 产 t1_limit_up 列=shift(-2)）
- ret5_net_close：`close_{T+6}/entry_open − 1 ≥ 0.05` 二分类（**不另扣成本**，
  2883d17 已对齐 issue 原文公式）
- ret5_max_real：新 max_ret（可实现浮盈口径）
- pos_bucket_rank：T 日 pos60 分位桶（LABEL_POS_BUCKETS=5）内 rank(pct)−0.5，
  桶 n<10 → NaN

## 阶段一验收：VER=4 重跑 ✅ 完成（12-17 13:37, r1=0 r2=0）

commits 追加: 9b94cc1（build 收尾 NameError 修复）+ 2939989（POS_CAP_RET20 单位修正）。
结果文件: /app/data/zt_research/ml_tb_result_{tag}_wf.json / _holdout.json。
meta 确认: logic_ver=4；顺延占比 w20_cont=5.28%（682763 行）、w10_triple=0.45%（58748 行）。

### 新旧口径并列对比（holdout 段, gated）

| 配置 | 旧 VER=3 (cost=0.002, rotate=1) | 新 VER=4 (cost=0.0022, rotate=0) | 变化 |
|---|---|---|---|
| w10_u20_d10_triple_v2 | 年化 +11.29% / mdd −34.4% / 夏普 0.589 / 胜率 44.5% / n=1065 | 年化 **+17.08%** / mdd −30.4% / 夏普 0.747 / 胜率 53.9% / n=230 | 不降反升 |
| w20_u10_d6_cont_v3 | 年化 +13.19% / mdd −44.7% / n=975 | 年化 **+5.01%** / mdd −42.6% / n=162 | **−8.2pp** |

12 段分年 OOS（新口径）：
- w10_triple: IC 全正（2014:0.033 → 2025:0.087）；wf sim_gated 年化 +41.95%、mdd −37.69%；成本档 0.0006/0.001/0.002 年化 52.7/48.0/43.8
- w20_cont: IC 全负（−0.022~−0.070）；wf sim_gated 年化 −1.18%

**T+1 bug 高估幅度结论**：cont（连续收益）标签的 alpha 基本是 bug 伪象——旧 IC≈0.0039
在新口径下翻负、holdout 年化 13.19%→5.01%（含 rotate 1→0 与成本档微升的混合影响，
T+1 为主因：买入日日内高点不可兑现正是 cont 标签奖励的形态）。triple（障碍首触）标签
对买入日高点不敏感，修复后 IC/年化双双改善——旧 11.29% 并未高估，改善来自离场结构
（排名换出 68% → 到期 56.5%/止损 32.2%/止盈 11.3%）。

## 阶段二诊断实测 ✅（新 VER=4 数据集 × 旧 VER=3 成交 CSV）

- w20_cont 成交 772 笔: **ret_20 中位 27.9%、p75=55.6%、p90=78.5%**（全样本中位 0.65%）
  → "模型系统性买山顶"坐实（判据体现在 ret_20 而非 pos60：pos60 中位仅 0.63）
- w10_triple 成交 1060 笔: pos60 中位 0.695（全样本 0.465）、ret_20 中位 4.8% → 偏高不极端
- POS_CAP 理论剔除面（百分数口径修正后）: 全样本 ret_20>40 占 39.3%、pos60>0.90 占 7.6%、
  任一 42.4%
- **发现并修复 bug**（2939989）: config.POS_CAP_RET20 原写 0.40，但数据集 ret_20 为百分数
  （40=40%），启用会误剔 ~59% 候选 → 默认改 40.0，诊断脚本/单测同步

### w20_cont 成交 ret_20 中位 27.9% 成因分析（12-17 补充，只读诊断）

数据证据（新 VER=4 数据集特征 × 旧 VER=3 成交 772 笔；特征列两版本相同）：

1. **标签本质是波动/涨停数标签**：corr(max_ret, amp)=0.19、vol20=0.166、limit20=0.126、
   ret_60=0.099，而 corr(max_ret, ret_20) 仅 0.064 → 标签最直接奖励的是振幅与近期涨停数。
2. **成交画像=连板妖股**：772 笔成交 limit20 中位 **4~5 次**（20 日内 4-5 个涨停）、
   amp 中位 7.6~8.6%；ret_20 高（18.7~33.7%）是连板的**伴生结果**而非模型直接目标——
   score 四分位内 score 越高 ret_20 反而越低（Q0 33.7→Q3 18.7），说明驱动项是
   "刚启动的涨停动量"而非单纯涨幅。
3. **模型放大动量外推**：corr(score, ret_20)=0.212 > corr(标签, ret_20)=0.064，
   LightGBM 用 v3 特征里的 ret/pos60/limit 族做分裂时对动量特征的外推强于标签本身。
4. **VER=3 bug 的定向放大**：旧 max_ret 含买入日（T+1）日内高点——妖股恰是买入日
   冲高最频繁的形态，bug 系统性抬高妖股标签 → 旧模型尾部（top_n=5+gate0.90 全市场
   ~0.2% 极端分位）妖股浓度远高于新口径。对照：新模型 top10% score 组 ret_20 中位
   仅 7.1%（>40 占比 8.4%），旧成交 27.9%（>40 占比 39%）→ 剥离买入日尖峰后
   "追妖"偏好大幅消退，证实高估主要来自 bug 而非真实 alpha。
5. **对照 w10_triple**：corr(ret_tb, 所有动量特征)≈0（±0.01），corr(score, ret_20)=−0.11
   → triple 对称障碍标签天然不追高，成交 ret_20 中位仅 4.8%。
6. **追高不产生盈利**：亏损笔 ret_20 中位 26.9 vs 盈利笔 32.6，无显著差异——
   妖股偏好是风险来源不是收益来源。

结论：27.9% 的成因链 = cont 标签奖励波动/涨停密度 → v3 动量特征被模型放大 →
T+1 bug 定向膨胀妖股标签（买入日冲高兑现不了却计为标签收益）→ 极端 top5 选择把
浓度推到成交层面。修复后（VER=4）该偏好大幅减弱，且 w20_cont 的 IC 翻负说明
其旧 alpha 主体即此伪象。

## 阶段三（实现+单测，未 A/B）

见上；ret5_net_close 口径已对齐 issue 原文（不扣成本，commit 2883d17）。

## 附：重跑执行细节与旧基线留档

「v3 冠军」存在两种解读，两配置都重跑覆盖：
1. `w20_u10_d6_cont_v3`（featset=v3 冠军，window=20/up=0.10/dn=0.06/cont）
2. `w10_u20_d10_triple_v2`（12-12 VER=3 重建的生产冠军，issue 背景 11.29% 出处）

执行：NAS 容器 nohup 串行 build→train(12段wf)→sim→holdout→sim，
日志 /app/data/zt_research/i19_<tag>.log，完成标志 i19_rerun_done.flag。
环境：ZT_ML_FILL_MODE=barrier、ZT_ML_COST_SENS=0.00064,0.002、
COST=系统真实费率（当前 0.00216，与旧记录 0.00064/0.002 档并列给出）。

### 旧口径对照基线（VER=3，cost=0.002，holdout 段 2021-08-27~）

w10_u20_d10_triple_v2（ml_tb_result_w10_u20_d10_triple_v2.json）：
- sim_gated：年化 **+11.29%**、回撤 −34.38%、夏普 0.589、胜率 44.51%、
  trades 1065、超额 −12.54%、平均持有 4.11 天
- sim（无门槛）：年化 +3.84%、回撤 −43.79%
- 离场：排名换出 68.36% / 止损 14.93% / 止盈 7.89%（单笔 **+20.40%**，
  含 T+1 违规的当日触碰结算）/ 到期 8.83%
- 12 段 wf：VER=3 时代未跑（12-12 只重建 75/25 holdout），无直接对照

w20_u10_d6_cont_v3（acc_holdout_result.json，cost=0.002）：
- sim_gated：年化 +13.19%、回撤 −44.72%、夏普 0.52、trades 975
- sim：年化 +11.74%、回撤 −51.82%、trades 1283
- 另有 cost=0.00064 口径 holdout 记录（年化 +11.29%、回撤 −24.69%、
  夏普 0.567、trades 1003）——结果文件已被 12-15 disk_cleanup 删除，
  数字留档于本表
- 旧 wf result JSON 同样被清理，对照以 acc 记录 + 归档 CSV 为准

## 分析方验收（12-17 12:29 评论）：阶段一认可，一项不通过 → 已修复

- 不通过项: config.POS_CAP_RET20 被赋值两次（L340 旧行 0.40 覆盖 L338 的 40.0），
  2939989 修单位时漏删；mock 注入测试盲区所致
- 修复 commit `fb0fb44`: 删重复行 + 新增不 mock 回归测试
  `test_pos_cap_ret20_default_no_mock`（断言 ==40.0 且 >1.0），23 项 OK
- 容器实测生效值 40.0；评论回报 `3c98531`；ml_tb_paused 保持在位（默认冠军未动）

## A/B 矩阵结果（12-17 夜，NAS 容器，评论 `#issuecomment-7817105935`）

基线 = w10_u20_d10_triple_v2 VER=4；三臂复用基线数据集，新 TAG 隔离，holdout 各只终判一次。

| 臂（holdout gated） | 年化 | 回撤 | 夏普 | IC(6段) | pos60>0.9 |
|---|---|---|---|---|---|
| 基线 | 17.08% | -30.4% | 0.747 | +0.044 | 16.4% |
| A POS_CAP=1 | 18.25% | -24.4% | 0.787 | +0.044 | 0 |
| B ret5_max_real | -17.69% | -70.0% | -0.483 | -0.073（0/6正） | 11.6% |
| C pos_bucket_rank | 18.80% | **-18.4%** | **0.997** | **+0.080（6/6正）** | 3.9% |

wf 12 段：C 的 IC +0.0903（12/12 正）> 基线 +0.0685；但 C wf 年化 22.9% < 基线 42.0%（两阶段方向不一致，已提请分析方复核）。

结论：B 证伪淘汰（max_ret 波动奖励是标签固有缺陷）；C 为本轮最强变体（去妖气化彻底：成交 ret_20 中位 6.65→0.68）；A 有改善满足启用条件（与 C 的增益可能重叠，叠加臂待分析方定）。

## 循环恢复（12-17 22:40）

A/B 完成后删除 ml_tb_paused，entrypoint 守护 10 秒内拉起 zt_ml_auto（/proc 确认在跑）。
晋升仍由分析方评审 + 既有 production_ready 门槛把关。

## 纪律自查

- 未改默认冠军、未碰 #10~#17 已完成口径、未改 COST 费率口径；
- holdout 只终判一次（重跑为口径修复验证，非调参）；
- issue #19 不关闭，评论回报由分析方验收。
