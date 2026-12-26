### 部署后执行进展（第二次回报，2026-12-26 晚）

**验收 4b（fundamental_ext）全量完成 ✅**
- chain3 于 15:05 rc=0：**344,629 行 / 4,113 标的全覆盖**，fundamental_audit 75,805 行，g5 营运效率按年非空率 0.93+。
- **PIT 抽样（验收 9）**：sh600028 20260331 两版本并存（ann=20260422 upd=0 / ann=20260429 upd=1 扣非增速 29.2）；sh600069 20260630 ann=20260812(upd=1)/20260813(upd=0) 并存——修正版在现生产表 `drop_duplicates("end_date")` 口径下必丢，实证保留价值。`ann_date <= T` 由主键保证。

**验收 5（is_st）复核通过 ✅**
- events 重建 rc=0：269,461 事件（386s）；与 zt_daily_bar join 一致率 **100%**（(0,0)×212,376 + (1,1)×57,085，0 错配；改前差异 15,011 行）。

**验收 4（nav）⏳**
- 深补 14:07-20:13 完成 740/989（nav_bars 2.5 万→73 万，覆盖率 3%→86.1%），因增量部署重建容器被中断；chain4 续补中（stale 判定自动跳过已补标的，剩 ~249 只），补完后自动跑 goodwill/diag1/audit 重跑。

**过程中发现并修复的两个问题**
1. **容器缺文件**：deploy 镜像清单不含 `zt_events.py`/`research/_i41_fund_ext.py`/`.env` → 首个任务链前两步空跑。已 docker cp 补齐重跑。遗留待办：deploy 清单补 `zt_events.py`。
2. **数据管理页崩溃（6004635 引入，抱歉）**：`etf_store.etf_ext_stats` 的 `COUNT(*)` 取值误写 `[0][0]` → 页面整页 TypeError。已修复 + 新增回归测试 `TestEtfExtStatsNavRate`（该函数此前零测试覆盖，898 全绿仍漏网）。commit `e5ea5f6`，全量 **899 例 OK (skipped=1)**；容器实测 nav_rate=0.8614，浏览器实测页面 0 错误。

**交付链**：`6004635`/`2232043`/`e5ea5f6` 均已推送 GitHub；两次部署 + 两次镜像清理（rollback=72d09b0861bb，磁盘 8.0G）；8501=200 healthy。

**待办**：nav 续补完成后贴 `_i40_audit.py` 完整 JSON（验收 3）；验收 11（L1 增量 A/B）数据已就绪，作为独立大任务执行。
