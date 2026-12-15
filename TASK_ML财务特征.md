# TASK_ML财务特征（issue #16）

## 需求

GitHub issue #16《[执行] 涨停事件研究补 fundamental 数据需求》：策略只提需求，数据模块负责补齐。
- A 策略侧：`STRATEGY_REQUIREMENTS["涨停事件研究"]` 声明 `fundamental` + 字段需求 note（无数据源字样）。
- B 数据模块：扩展 fundamental 表字段（FCFF/流动比率/速动比率/ROIC/经营现金流占营收），财报历史回填覆盖 ML 训练区间。
- C ML 消费侧：build.py 按 ann_date PIT 并入财务字段，独立特征集 v6（默认不进自动循环），先单因子 IC 筛查。

架构纪律：策略层只提需求；数据源选择/降级/回填/全源失败报错全在数据模块内部；全源失败明确报错，禁止静默写 0 行。

## 数据源实测结论（2026-12-14 本地探测 akshare 1.16.85）

- 季度批接口（每期 4 次请求）：`stock_yjbb_em`（业绩主表）、`stock_zcfz_em`（资产负债率/资产-总资产/公告日期）、`stock_lrb_em`（营业利润/利润总额/财务费用/公告日期）、`stock_xjll_em`（经营性现金流净额/公告日期）。
- 批量资产负债表/现金流量表**没有**流动资产合计/流动负债合计/购建固定资产列 → 流动比率/速动比率/FCFF/ROIC 只能走个股维度全量报表接口：`stock_balance_sheet_by_report_em`（TOTAL_CURRENT_ASSETS/TOTAL_CURRENT_LIAB/INVENTORY/TOTAL_ASSETS/NOTICE_DATE，一次调用返回该股全部报告期）、`stock_cash_flow_sheet_by_report_em`（NETCASH_OPERATE/CONSTRUCT_LONG_ASSET）。

### 换源决策（2026-12-15，用户确认「换 Tushare 源」）

- akshare 个股明细接口 3 只/分钟（每股分页多次请求 + 限频），ETA 约 29h，不可接受。
- Tushare `fina_indicator` 按个股 1 次请求返回全部报告期（无分页），实测茅台 100 期全返回；按期全市场版需 2000 积分（当前权限不够），按个股可用。
- 字段映射：`current_ratio/quick_ratio/roic/fcff/ocf_to_or`（ocf_to_or 为小数比例 ×100）；`ann_date` 直接来自 Tushare；同一 end_date 多版本（更正公告）按 ann_date 取最新。
- `backfill_fundamental_detail` 重构为双源：Tushare 为主（`_fund_pro()` 取 token），akshare 保留为兜底（全源失败 → RuntimeError）；断点续跑口径不变。
- 交付：commit `1d4b678`；TUSHARE_TOKEN 经 docker-compose environment 注入容器（`docker-compose.yml` 新增 `TUSHARE_TOKEN=${TUSHARE_TOKEN:-}`，NAS 侧 .env 补 token，`_fund_pro()` 容器内验证 pro_ok=True）。
- 速率对比：akshare 3 只/分钟（ETA 29h）→ Tushare 约 0.6 只/秒（ETA <1h）。

## 实现

### A 策略声明（data_manager.py）
- datasets: `["daily_bar", "ann", "fundamental"]`
- note: 只描述字段需求（财务健康/现金流/估值/ST）+ ann_date PIT 要求。

### B 数据模块
- db.py 迁移段新增 7 列：`ocf_to_revenue / ebt / fin_exp / current_ratio / quick_ratio / fcff / roic`（ebt/fin_exp 是 ROIC 中间量）。
- data_store.upsert_fundamentals 写入新字段；cleanup_fundamentals / 按报告期主键去重不变。
- data_manager.py：
  - `_fetch_quarter_items(q)`：单报告期批拉取 + 派生；`ann_date = 4 表公告日期最大值`（整行 PIT 保守——任一来源晚公告则整行延后生效）。
  - `ensure_fundamentals` 重构为调用助手，行为不变（近 N 期 + 估值快照 + 分红）。
  - `backfill_fundamentals(start_q, end_q)`：季度批历史回填，库内已有该期行数>0 即跳过（断点续跑）；某期失败计入 failed；一期都没写进去 → RuntimeError。
  - `backfill_fundamental_detail()`：个股维度回填明细，每股 2 次请求拿全部报告期，只更新已有 (symbol, report_date) 行；派生 current_ratio/quick_ratio/fcff/roic；ann_date 只增不减；已有非空 current_ratio 的标的跳过；全部失败 → RuntimeError。
- 派生公式：
  - ocf_to_revenue = 经营现金流净额 / 营业收入 × 100
  - current_ratio = 流动资产合计 / 流动负债合计
  - quick_ratio = (流动资产合计 − 存货) / 流动负债合计
  - fcff = 经营现金流净额 − 购建固定资产、无形资产和其他长期资产支付的现金
  - roic = (利润总额 + 财务费用) / (总资产 − 流动负债合计) × 100（投入资本口径，分母 ≤0 不算）

### C ML 消费（research/zt_ml_tb）
- config.py：`FEATURES_V6_EXTRA = [fun_roe, fun_gross_margin, fun_debt_ratio, fun_current_ratio, fun_quick_ratio, fun_roic, fun_revenue_yoy, fun_profit_yoy, fun_ocf_rev, fun_fcff_rev, fun_has]`；`ZT_ML_FEATSET=v6` 启用。zt_ml_auto 的 FEATSETS 循环不含 v6（默认不进自动循环）。
- fundamental 表的 pe_ttm/pb/total_mv 是估值快照（写在最新一期上），无 PIT 性，不入特征（估值分位已由 v2 的 pe_rank/pb_rank 日频提供）。
- build.py：`_load_fundamentals()`（生产 stock.db 只读，路径随 ZT_SYS_DB 或研究库上级目录推断；ann_date 为空的行丢弃）+ `_merge_fundamentals()`（复用 _ffill_spread，T 日取最近 ann_date≤T 的财报；无财报 NaN + fun_has=0）。
- 单因子筛查：复用 `train.feat()`（`ZT_ML_FEATSET=v6` 建数据集 → `ZT_ML_FEAT_CHECK=<v6 因子>` → ZT_ML_FEAT_OUT 存档 JSON）。达标口径沿用 issue #6：|IC(ret)|≥0.02 且十分位单调。

## 成本与取舍

- 季度批回填 2012Q3~2026Q3 共 58 期 × 4 请求 ≈ 232 次（分钟级，容器内跑）。
- 个股明细回填约 5200 只 × 2 请求，本地实测单股约 10s → 约 15 小时，NAS 容器后台跑（24h 开机）；断点续跑按「已有非空 current_ratio 的标的跳过」。
- 起点选 2012Q3：FIRST_TEST_YEAR=2014 之前留足 PIT 可见的历史财报（≥2 年公告缓冲）。

## 验收记录

| # | 标准 | 结果 |
|---|---|---|
| 1 | requirements_for 含 fundamental 且无数据源字样 | ✅ TestStrategyRequirement 3 项 |
| 2 | ensure_for_strategy 缺失触发 / 有则缓存 | ✅ TestEnsureForStrategy 2 项 |
| 3 | 报告期覆盖扩宽 + 新增字段非空率 | ✅ 批回填 57 期(2012Q3~2026Q3)/24.2 万行/5238 只，0 失败；个股明细回填 5152 只全部 Tushare 源（86 只缓存跳过），23.7 万行更新，0 失败，耗时 30 分钟；build v6 非空率：fun_roe 77.8% / current_ratio 75.5% / quick_ratio 74.9% / roic 73.8% / fcff_rev 76.7% / fun_has 100% |
| 4 | build 冒烟 PIT 抽样核对 | ✅ **PASS**：容器 _pit_check.py v3，8 标的 × T 日抽样 10820 行核对，0 mismatch。中途排掉两类假阳性：①同 ann_date 多期（年报更正与新一期同日）rowid 序不确定 → build.py 平局固定取 report_date 最新（含回归单测）；②核对脚本自身未按 ann_date 排序（sz000927 ST 延期年报案例），已修 |
| 5 | 单因子 IC 存档 JSON | ✅ fundamental_ic.json（512s，新数据集）：11 个 v6 因子 |IC(ret)| 全部 <0.02（最高 fun_has +0.0116 / fun_ocf_rev +0.0093），无因子达标 issue #6 线（|IC|≥0.02 且十分位单调）→ 维持 v6 不进自动循环，待分析方定夺 |
| 6 | 全链路无策略层指定数据源 | ✅ note 无源字样；build 只读生产库表，不涉源名；源选择全在 data_manager 内部 |

测试：tests/test_ml_fundamental.py 18 项全过（含 ann_date 平局回归测试）；全量见交付记录。

## 交付

- commit：`4fbe295`（主改动）+ `6673efe`（明细回填 unpack 修正）+ `1d4b678`（Tushare 换源）+ 平局修复与 docker-compose token 注入（见本次提交），均已推送 GitHub
- 部署：deploy_update.py 增量（db/data_store/data_manager/config/build/docker-compose.yml），容器 healthy；NAS 侧 .env 补 TUSHARE_TOKEN（compose environment 注入，容器内 `_fund_pro()` pro_ok=True）
- NAS 执行记录：
  - 季度批回填 2012Q3~2026Q3：57 期完成，0 失败，约 25 分钟
  - 个股明细回填：5152 只全 Tushare 源（0 akshare 兜底），23.7 万行，30 分钟完成（akshare 方案 ETA 29h → 1h 内）
  - build v6 终版：7.03M 行 × 87 列，2006-01-16~2026-11-27，486s
  - PIT 终核 PASS（0 mismatch）；IC 筛查存档 fundamental_ic.json
- 临时脚本已清理（NAS zt_research 保留 _pit_check.py 供复核；本地 %TEMP% 同步清空）


