# ALIGNMENT · ML事件特征v5（issue #12）

## 1. 需求背景

2026-12-14 核查发现：研究库事件表 `zt_toplist`（龙虎榜）、`zt_forecast`（业绩预告）、
`zt_express`（业绩快报）、`zt_suspend`（停复牌）整张表 0 行 —— ML 数据链路里这四张
表从未被补数，也没有特征使用它们。issue #12 要求打通「补数 → 数据集合并 → v5 特征」
全链路，为后续评估提供事件维度信息。

## 2. 范围

### 改动一：数据层
- `zt_backfill.py`：`check_ann_permissions()` 四接口权限预检（无权限明确报错 + 降级
  方案，禁止静默写 0 行）；`backfill_ann()` 先预检再补数，返回四表行数；
  `DB_PATH` 默认值兼容容器 `data/zt_research/zt_research.db` 子目录布局。
- `update_worker.py`：`run_task()` 数据集枚举新增 `ann` 分支；`after_close()` 盘后
  步骤新增「事件数据」日频增量（复用 zt_day_progress 断点续传，限时 1800s）。
- `data_manager.py`：`STRATEGY_REQUIREMENTS` 新增「涨停事件研究」策略声明 ann 依赖；
  `ensure_for_strategy()` 支持 `ann` 数据集；`_ensure_ann_events()` 四表全空才触发
  补数（首次全量已在分析方侧完成，日常增量走 update_worker）。

### 改动二：特征层（新增独立特征集 v5，不污染 v1~v4 基线）
- `research/zt_ml_tb/build.py`：`_read_event_tables()` / `_ffill_spread()` /
  `_merge_events_v5()`；仅在 `FEATSET=v5` 时合并事件表；覆盖率显式输出。
- `research/zt_ml_tb/config.py`：`FEATURES_V5 = FEATURES_V1 + FEATURES_V5_EXTRA`
  （11 个新特征）；`FEATURES` 组合加入 v5 分支。
- `research/zt_ml_tb/features.py`：`_add_v5_features()` 滚动聚合。

### 不在范围
- v5 的 val/holdout 评估与上线决策（数据/特征就绪后另行评估，holdout 只终判一次）。
- v5 加入 zt_ml_auto FEATSETS 自动循环。
- 龙虎榜营业部明细、pause 风格扩展。

## 3. 关键口径（与用户/分析方对齐）

1. **PIT 防前视**：预告/快报按公告日（ann_date）生效——公告日是公众首次可见日，
   严禁用 end_date（报告期）对齐；龙虎榜/停复牌按 trade_date 盘后生效，顺延到
   下一交易日才可见。
2. **「无事件 ≠ 0」**：数值列保留 NaN（让 LightGBM 与标志位区分「没有数据」和
   「数据为 0」），计数类默认 0，标志位（has_forecast_20 等）显式 0/1。
3. **v5 独立枚举**：`ZT_ML_FEATSET=v5` 产出独立 parquet
   `ml_tb_dataset_w{w}_cont_v5.parquet`；v1~v4 输出列一字不动。
4. **数据时间口径修正**：实查发现事件表 trade_date/ann_date 以 `"20261204.0"`
   浮点字符串入库（pandas dtype 副作用），`_norm8()` 兼容该格式。

## 4. 假设与风险

- **假设**：分析方已在 NAS 侧触发过一次全量补数（实查 day_progress：toplist 5330
  天至 2026-12-14、forecast/express 67 期至 2026Q3、suspend 17 年）——本任务的
  「首次全量」不再重复执行，日常增量由盘后步骤接管。
- **风险**：`zt_backfill.py` 此前从未部署进容器（deploy FILES 缺失）→ 本任务补部署。
- **风险**：forecast_vip/express 需 2000 积分，无权限时预检明确跳过（不空转重试）。
  实查四接口权限全部可用。

## 5. 验收标准（来自 issue #12）

1. NAS 容器内四张表行数 > 0，最新日期 ≥ 当前交易月/季/年（按表口径）。
2. `update_worker.py` 能通过数据集枚举触发事件补数（单测覆盖）；
   `data_manager.py` STRATEGY_REQUIREMENTS 声明事件依赖。
3. `research/zt_ml_tb build`（`ZT_ML_FEATSET=v5`）能产出含事件特征的 parquet，
   覆盖率显式输出（全空即事件链路未通，禁止静默全空）。
4. 前视守护测试：ann_date > T 的预告不影响 T 日特征；龙虎榜 trade_date=T 当日不可见。
5. v1~v4 基线可复现：`FEATSET≠v5` 时输出列与现有 parquet 完全一致（单测覆盖）。
6. 全量测试通过 + py_compile。
