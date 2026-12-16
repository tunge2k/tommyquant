# DESIGN · ML 信号侧改造（issue #18）

## 开关一览（research/zt_ml_tb/config.py 单源）
| env | 默认 | 取值 | 作用 |
|---|---|---|---|
| ZT_ML_EMBARGO_DAYS | =WINDOW | 整数 | 年度 OOS 段隔离带外扩交易日数（默认生效） |
| ZT_ML_TARGET_MODE | demean | demean/cs_rank/cs_sign/industry_rank | 训练目标变体 |
| ZT_ML_LABEL_WEIGHT | 0 | 0/1 | 标签重叠加权 |
| ZT_ML_FIN_RISK | 0 | 0/1 | 财务排雷过滤 |
| ZT_ML_FIN_RISK_MODE | hard | hard/soft | 剔除 / 补位降权 |
| ZT_ML_NEUTRAL | none | none/size/industry/both | 特征 T 日截面中性化 |
| ZT_ML_FEATSET | v1 | +v7_dyn | 动态因子特征集（不进自动循环） |
| ZT_ML_FEAT_REFS / ZT_ML_FEAT_OUT / ZT_ML_FEAT_IC_MIN / ZT_ML_FEAT_CORR_MAX | vr5,volume_ratio / ml_feature_ic*.json / 0.02 / 0.9 | - | feat() 诊断输出 |

注意：ZT_ML_TARGET_MODE 与 zt_ml_auto 达标模式共用 env 名（benchmark_excess/daily/ic
与标签取值集不相交），非法值在 config 回退 demean；auto 循环 subprocess 继承进程环境，
两套语义互不干扰。

## 模块改动
### build.py
- `_train_cutoff`：隔离 = WINDOW+EMBARGO_DAYS（cutoff 行标签止于年度 OOS 段开始前
  EMBARGO_DAYS 个交易日）；`max(0,...)` 保护短历史。
- `_FUND_ID_COLS=["industry"]`：PRAGMA 探测列存在性，老库自动降级 NaN；不做数值化。
- `_load_fundamentals`：派生报告期变化量 roe_chg/debt_chg/fcff_rev_chg/gm_chg ——
  各报告期取**首次公告**值（更正公告不重算，避免用更正后上期值构成前视），
  变化量挂本期首次公告日，经 _ffill_spread 按 ann_date PIT 生效。
- `_merge_fundamentals`：映射追加 fun_industry/fun_roe_chg/fun_debt_chg/
  fun_fcff_rev_chg/fun_gm_chg（源列不存在时跳过，#16 已有映射不变）。
- `_fin_risk_flags`：输出 fin_risk_flag(int8)+fin_risk_reason(str)；硬判据 6 条
  （roe<0、利润同比<-50%且营收<0、非金融负债>70% / 放宽行业>90%、CR<1且QR<0.8、
  OCF<0、FCFF<-10%营收）；背离（利润高增但 OCF<0、|Δ毛利率|>20pp）与 fun_has=0
  只标记不剔除。**只标记不删行**（保证 A/B 同一数据集）。
- 财报加载条件扩为：v6/v7_dyn 特征 ∨ FIN_RISK ∨ industry_rank ∨ 行业中性化。
- v7 分支调 features._add_v7_features；keep 列按需追加 fun_industry /
  fin_risk_flag / fin_risk_reason；meta 记录 embargo/target_mode/fin_risk。

### features.py
- `_rolling_rank_np(x, w)`：sliding_window_view 向量化滚动分位，
  (小于数 + 0.5×并列数)/(w−1)，窗口不足 w 个有效值 NaN；禁全样本 rank(pct=True)。
- `_add_v7_features`：cap_pct250/cap_chg60/turn_pct250/turn_z60/amt_pct250/
  amt_chg20/pe_pct250/pb_pct250/vol_pct250/limit_rate20，全部只用 [t−w+1,t] 窗口；
  fun_*_chg 由 build 合并透传。

### train.py
- `_make_target`：demean（原基线）/ cs_rank（rank−0.5）/ cs_sign（前30% +1、后30% −1）
  / industry_rank（组内 rank，组<30 回退当日 cs_rank，行业缺失不猜值→NaN）；
  每日样本 < TARGET_CS_MIN(30) 不算截面目标。NaN 目标行仅训练侧剔除。
- `_neutralize_col` / `_neutral_ic_compare`：size=对 log_cap 当日 OLS 残差；
  industry=当日行业组内去均值；both=先 size 后行业；只用当日截面；输出前后 IC 对照。
- train()/holdout()/roll()/cv() 统一走 _make_target；holdout 在切段前对全量 df
  计算 target（逐日截面等值）并做中性化；holdout 只终判一次机制未动。
- res/JSON 新增：cost_source、featset、target_mode、label_weight、neutral、fin_risk、
  embargo（含逐年 cutoff/gap/排除日期带）、target_info、neutral_ic、data_path/oos_path。
- feat()：nonnull_rate、ZT_ML_FEAT_REFS 参照因子、#6 入模门槛标注（enabled/note）。

### sim.py
- `_load_ctx`：FIN_RISK=1 时 hard=从候选池剔除风险行；soft=非风险优先、
  风险候选仅补位；记录 mode/剔除数/补位数。out 新增 cost_source/target_mode/
  neutral/fin_risk(+mode)。训练/标签/OOS 打分不受影响。

### zt_ml_auto.py
- `_ann_sharpe/_expected_max_sharpe/_dsr/_min_backtest_years/_pbo_cscv/
  _dsr_pbo_report`：DSR=Φ((SR−SR0)√(n−1)/√(1−γ3·SR+((γ4−1)/4)SR²))，
  SR0 按 Bailey 公式由试验间 SR 离散度推；PBO 用年份分块 CSCV（S≤12，C(S,S/2) 组合，
  IS 最优配置 OOS 相对排名 <0.5 记过拟合事件）。每个实验行后刷新 ml_dsr_pbo.json
  （与 fundamental_ic.json 同级）并写 log["dsr_pbo"]；**不加晋升硬门槛**；
  N_trials=len(log["experiments"])，PBO 仅 N_trials≥20 才算。

## 数据流
数据集(parquet) ← build（v7 特征/排雷标记列）→ train（_make_target/_neutralize/
_label_weights → walk-forward embargo folds → OOS）→ sim（FIN_RISK 过滤 → 组合模拟）
→ zt_ml_auto（实验行 → DSR/PBO 报告）。

## 异常策略
- industry 列缺失 / fun_industry 缺失且 TARGET_MODE=industry_rank 或 NEUTRAL=industry
  → 显式 RuntimeError 提示重建数据集，不猜值。
- 财报库无 fundamental.industry 列 → 降级 NaN（老库兼容）。
- DSR/PBO 计算异常 → 记 error 不阻塞自动循环。
