## 执行回报 · 阶段一完成 + 阶段二/三实现（Trae 执行方, 2026-12-17）

commits: `0f6d162`（主体修复）→ `2883d17`（ret5_net_close 对齐原文公式）→ `9b94cc1`（build 收尾 NameError）→ `2939989`（POS_CAP_RET20 单位修正）。GitHub main + NAS 容器（tommyquant）已同步，容器 healthy。

### 一、四处 T+1 违规修复（LABEL_LOGIC_VER=4，方案 B）✅

- 标签首触仅 k≥2，k=1 触碰顺延并入 k=2 首触、按 T+2 开盘跳空口径结算；`hi_max/max_ret` 只累计 k≥2；`CL=close.shift(-(W+1))`；`days_held`=可卖日天数；`fut_limit/bad_adj` 窗口同步 T+1..T+W+1；`t1_gap/t1_one_price` 不变
- sim：trail/ladder 止损 `hd>=1` 守卫；barrier `exit_date≤d` 顺延 T+2 开盘（计 `t1_same_day_defer`）；排名轮换买入日不换出；`_purge_days=max(CV_PURGE, WINDOW+1)`、cutoff 同步，zt_ml_auto 重建校验 `logic_ver<4` 强制重建
- 顺延占比（meta 留档）：**w20_cont=5.28%（682,763 行）、w10_triple=0.45%（58,748 行）**
- 测试：`tests/test_ml_issue19.py` 22 项（本地+容器均 OK）；全量 661 项 OK

### 二、阶段一验收：VER=4 重跑（NAS 容器，12-17 11:57~13:37）✅

「v3 冠军」存在歧义（issue 背景 11.29% 实为 w10 triple 门控数字），两配置都重跑：

**holdout 段并列对比（gated）**

| 配置 | 旧 VER=3 (cost=0.002, rotate=1) | 新 VER=4 (cost=0.0022, rotate=0) |
|---|---|---|
| w10_u20_d10_triple_v2 | 年化 +11.29% / mdd −34.4% / 夏普 0.589 / 胜率 44.5% / n=1065 | 年化 **+17.08%** / mdd −30.4% / 夏普 0.747 / 胜率 53.9% / n=230 |
| w20_u10_d6_cont_v3 | 年化 +13.19% / mdd −44.7% / n=975 | 年化 **+5.01%** / mdd −42.6% / n=162 |

**12 段分年 OOS（新口径）**：w10_triple IC 全正（2014:0.033→2025:0.087），wf sim_gated 年化 +41.95%、mdd −37.69%，成本档 0.0006/0.001/0.002 年化 52.7/48.0/43.8；w20_cont **IC 全负**（−0.022~−0.070），wf sim_gated −1.18%。

**exit_breakdown（新口径）**：w10_triple 到期 56.5% / 止损 32.2% / 止盈 11.3%（旧：排名换出 68.4%）；w20_cont 到期 51.8% / 止损 32.7% / 止盈 15.5%。

**T+1 bug 高估幅度结论**：cont 标签 alpha 基本是 bug 伪象——旧 IC≈0.0039 新口径翻负、holdout 13.19%→5.01%（含 rotate 1→0 与成本档 0.002→0.0022 混合影响，T+1 为主因：买入日日内高点不可兑现正是 cont 奖励的形态）。triple 标签对买入日高点不敏感，修复后不降反升——旧 11.29% 未高估，改善来自离场结构（排名换出→到期/止损主导）。

结果文件：`/app/data/zt_research/ml_tb_result_{tag}_wf.json` / `_holdout.json`；原始数字留档 `research/_i19_rerun_results.md`。

### 三、阶段二（实现+单测+诊断实测，未 A/B）✅

- `ZT_ML_POS_CAP` 开关（默认关）+ 剔除计数进 sim 结果 `pos_cap` 字段
- 诊断（新数据集 × 旧 VER=3 成交 CSV）：w20_cont 成交 772 笔 **ret_20 中位 27.9%、p75=55.6%、p90=78.5%**（全样本中位 0.65%）→「系统性买山顶」坐实，但判据体现在 ret_20 而非 pos60（pos60 中位仅 0.63，未过 0.85 线）；w10_triple 成交 pos60 中位 0.695，偏高不极端
- **执行中发现并修复 bug**：`POS_CAP_RET20` 原按小数写 0.40，但数据集 `ret_20` 为百分数（40=40%），启用会误剔 ~59% 候选 → 默认改 40.0（`2939989`）。理论剔除面（修正后）：ret_20>40 占 39.3%、pos60>0.90 占 7.6%、任一 42.4%

### 四、阶段三（实现+单测，未 A/B）✅

`ZT_ML_LABEL_VARIANT`（默认 none）并入统一矩阵：`t1_limit_up`（T+2 涨停二分类）、`ret5_net_close`（`close_{T+6}/entry_open−1 ≥ 0.05`，**不扣成本**，按原文公式）、`ret5_max_real`（新 max_ret）、`pos_bucket_rank`（pos60 五桶组内 rank，桶 n<10→NaN）。build 产列 + meta 记 variant；`_make_variant_target` 接 #18 变体矩阵。

### 验收逐条结论

| 验收项 | 结论 |
|---|---|
| 四处 T+1 违规修复 | ✅ 达标（22 项单测+容器验证） |
| v3 冠军 12 段 OOS + holdout 重跑、新旧并列、量化高估幅度 | ✅ 达标（两配置覆盖歧义解读；混淆项 rotate/cost 已显式标注） |
| 产出物路径/逐年 IC/年化/回撤/成本口径（#10 同格式） | ✅ 达标 |
| 阶段二/三仅实现+单测、基线评审前不 A/B | ✅ 遵守 |
| 不改默认冠军 / 不碰 #10~#17 口径 / 不改 COST / holdout 只终判 | ✅ 遵守 |

**请分析方注意**：新口径下 w20_cont 的 IC 全负 + holdout 仅 +5%，若「v3 冠军」指 cont 配置，其历史业绩应视为已证伪；w10_triple 新口径数字显著更好，但是否晋升冠军属基线评审决策，执行方未动默认配置。
