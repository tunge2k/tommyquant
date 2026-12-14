# DESIGN · ML事件特征v5（issue #12）

## 1. 数据流全景

```
Tushare API ──(zt_backfill.py, ZT_DB_PATH=zt_research.db)──┐
  forecast_vip → zt_forecast   (67 期, 至 2026Q3)          │
  express      → zt_express    (67 期, 至 2026Q3)          │ zt_day_progress
  suspend_d    → zt_suspend    (17 年)                     │ 断点续传
  top_list     → zt_toplist    (5330 交易日, 至 2026-12)   ┘
                     │
update_worker.run_task(ds="ann") ──► zt_backfill.backfill_ann()   ← 数据集枚举触发
update_worker.after_close()「事件数据」步 ──► 同上                  ← 盘后日频增量
data_manager.ensure_for_strategy("涨停事件研究") ──► _ensure_ann_events()  ← 四表全空才触发
                     │
zt_ml_tb build (FEATSET=v5)
  _read_event_tables() ── 日期/代码规范化 + 衍生列预计算
  _merge_events_v5()   ── PIT 对齐合并进行情主表
  features._add_v5_features() ── 滚动聚合 → ml_tb_dataset_w{w}_cont_v5.parquet
```

## 2. PIT 对齐（防前视核心）

| 表 | 事件时间字段 | 生效口径 | 实现 |
|---|---|---|---|
| zt_forecast | ann_date | T 日可见 ann_date ≤ T 的最新一条 | `_ffill_spread`: 按 (symbol, ann_date) 聚合 → 全日历 reindex+ffill |
| zt_express | ann_date | 同上 | 同上 |
| zt_toplist | trade_date | 盘后生效 → 生效日 = 下一交易日 | `_eff()`: 事件日映射到交易日序号 +1，merge on (symbol, 生效日) |
| zt_suspend | trade_date | 同上 | 同上 |

- 预告/快报**严禁用 end_date**（报告期）对齐——end_date 是未来报告期，用它构成前视。
- 公告日 == T 的记录 T 日可见（issue 口径：T 日可用 ann_date ≤ T 的记录）。
- 龙虎榜 trade_date == T 的记录 T+1 日才可见。

## 3. 特征定义（FEATURES_V5_EXTRA，11 列）

| 列 | 含义 | 缺失语义 |
|---|---|---|
| fc_days | 距最近一次业绩预告公告日的天数 | NaN = 无预告 |
| fc_pc_mid | 最近预告预增幅度中值 (p_change_min+max)/2 | NaN |
| fc_pre_inc | 最近预告是否含「预增」 | NaN |
| has_forecast_20 | 近 20 日有预告公告 | 0/1 |
| ex_income_yoy / ex_rev_yoy | 最近快报净利/收入同比 | NaN |
| has_express_20 | 近 20 日有快报 | 0/1 |
| lhb_cnt5 / lhb_cnt20 | 近 5/20 个交易日上榜次数 | 0（计数类） |
| lhb_net_ratio | 最近一次上榜净买额/流通市值（ffill ≤ 20 日，过旧回 NaN） | NaN |
| susp20 | 近 20 日是否停牌过 | 0/1 |

数值列保留 NaN（「无事件 ≠ 0」），计数/标志类默认 0/1。

## 4. 接口契约

- `zt_backfill.check_ann_permissions(pro) -> dict[key,bool]`：失败打印
  `[ann 预检] {key} 不可用: ...` + `[ann 预检]   降级方案: ...`。
- `zt_backfill.backfill_ann() -> dict[表名,行数]`：预检→按可用接口分别补数→
  打印并返回四表行数（证据：不静默写 0 行）。
- `update_worker.run_task({"dataset":"ann"})`：调用 backfill_ann；异常 → 任务 failed。
- `data_manager._ensure_ann_events() -> dict`：
  `{"cached": True}`（四表都有数据）或
  `{"backfilled": True, "empty_tables": [...], "counts": {...}}`。
- `research.zt_ml_tb.build._merge_events_v5(df, fc, ex, tl, su) -> df`：
  纯函数（数据帧进出），便于单测构造前视守护用例。

## 5. 列输出不变性

- v1/v2/v3/v4：build 流程中事件分支 `if FEATSET == "v5"` 完全旁路 → parquet 列不变。
- v5：数据集文件名独立（`..._cont_v5.parquet`，走 `_dataset_path` featset 段），
  与 v1~v4 互不覆盖。
- `FEATURES_V5_EXTRA` 单列清单 + `FEATURES_V5 = FEATURES_V1 + EXTRA` 组合视图，
  避免 `FEATURES = V1 + FEATURES_V5` 时 V1 重复进入模型（v4 存在此结构，v5 修正）。

## 6. 异常策略

- 事件表不存在（补数从未跑过）→ 空帧 + 覆盖率打印 0.00%（不报错、不静默）。
- 接口无权限 → 预检失败即跳过该子任务 + 降级方案说明，不进 call_retry 空转。
- 容器布局差异 → `zt_backfill._default_db()` 优先 `data/zt_research/zt_research.db`。
- 部署缺口 → `zt_backfill.py` 首次加入部署清单（此前容器内不存在）。
- `_insert_df` 防呆 → cols_want 含 ts_code 但 df 缺列或全空 → 拒写返回 -1，
  调用方不 mark day_progress（留待重试），杜绝「行数>0 但数据不可用」。
- `_n()` 根因（2026-12-14 实查）→ 旧版对不可 float 化字符串一律返回 None
  （`'000001.SZ'` → None）、数字串 float 化（`'20100428'` → 20100428.0），
  导致四表 ts_code 全空、日期带 `.0`，SQLite TEXT affinity 存成坏字符串。
  修复后字符串原样、NaN → None、numpy 标量 → python 原生（commit 3cfe7fb）。
  教训：三次清库重补（490383/110467/27318/80803 行 → 清 → 重补仍坏 → 修 `_n` 后第三次重补成功）。
- **旧拷贝陷阱（2026-12-14 二次实查）**→ `/app/data/zt_research/`（挂载卷, 跨容器重建
  存活）里存有 12月4日 的旧版 `zt_backfill.py`；外部触发方以 cwd=该目录运行
  `python -u zt_backfill.py ann` 时命中旧代码，第三次重补期间再度写入 9.4 万行坏数据。
  处置：用 /app 修复版覆盖该旧拷贝 + 杀残留进程 + 第四次彻底清库后单进程干净重补。
  教训：挂载卷内的脚本副本不受 Dockerfile 白名单管控，属部署盲区。
- **express 同比数据源缺失**→ Tushare express 接口 revenue_yoy/n_income_yoy
  2019~2026 各年 0 非空（用户拍板：数据源不限定 Tushare）。新增
  `backfill_express_yoy()`：东财 stock_yjkb_em 按报告期拉同比（单位 %），
  按 ts_code+end_date UPDATE 回填（不新增行），断点续传 dataset='express_yoy'；
  回填后 23670/27318 行有值（86.6%），v5 特征覆盖率 ex_*_yoy 57.4%。
- `_ffill_spread` 目标列 dtype → fc_ann/ex_ann 存日期字符串，某组先写全 NaN 时
  pandas 2.x 推断成 float64，后续赋日期串 TypeError（冒烟实查）；目标列统一
  初始化为 object dtype（commit 6f90370）。

## 7. 测试设计（tests/test_event_features.py，14 项）

- TestPitGuard（5）：未来公告不可见 / 当日公告可见 / 龙虎榜顺延 / 停牌顺延 /
  标志位联动 / 空表不炸。
- TestNorm8（1）：`20261204.0` 浮点字符串兼容。
- TestV5Config（2）：v5 清单 = V1+11；v1/v2/v4 基线结构不变（快照断言）。
- TestUpdateWorkerAnn（2）：run_task ann 分支成功/失败路径。
- TestStrategyRequirements（3）：策略声明 / cached / 触发补数。
