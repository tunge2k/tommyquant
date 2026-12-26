# issue #41 执行回报（草稿，部署后回填最终数字）

执行分支 main；commit 待回填；本地 898 例全量测试待回填（基线 885 + 新增 13）。

## 验收清单逐项

### 1. 超参循环已停 ✅
- 停止方式：写 `ml_tb_paused`（12:32）+ `kill -TERM` 杀尽 `zt_ml_auto.py` 进程树；docker logs 两次确认「ML 研究循环已暂停」；无 python 残留。
- 状态文件未动：`experiments_rows=3280`（issue 写 3278，停前又跑 2 轮）、`cycle=22`、`round=1238`、`holdout_consumed=['w10_u21_d11_triple_v3']`、`final=None`、status 保持原样。
- `rc=-9` 根因：SIGKILL 非 OOM——容器 cgroup `memory.events` 全 0（oom_kill=0）、`memory.max=max`、host 内存 98G 用 41G、OOMKilled=false；时间线与 12-26 10:31 `deploy_update.py` 重建容器吻合 → docker stop 的 SIGKILL 杀掉正在跑的 sim 子进程。
- ml_tb_paused 保持不动，恢复由用户另行决定。

### 2. cost 四种值审计 ✅（异口径留痕，未删除）
`ml_tb_auto.json` 3280 行分布：
| cost | n | kept |
|---|---|---|
| 0.00216 | 2300 | 0 |
| None | 766 | 6 |
| 0.0013754 | 150 | 0 |
| 0.002 | 64 | 0 |

- 异口径合计 980 行，其中 kept=6（全部 cost=None 旧行，扣费超额均大幅为负）；258 行含 wf_report（参与 DSR 分母）。
- **当前 best 行（w10_u21_d11_triple_v3，cost=None）确属异口径且曾参与 best 竞争** → 按 L0 规格处理：代码落地 `_gate_reject_reason` 将其标注「异口径费率、不得晋级」，保留留痕不删除、不重算（重算 3280 行 sim 需数周，规格允许二选一）。
- 门禁生效后新 best 候选：w20_u21_d11_triple_v2（cost=0.00216，扣费超额 +32.21%/年、换手 21.24、回撤 -26.88%、alpha 0.09951）。

### 3. `_i40_audit.py` exit=0 ⏳（chain4 重跑中）
- 本轮已过线：zt_toplist.reason 100%（修复后）、fundamental_pl 五列、is_st 100%（重建后实证 0 错配）、pick_cache。
- nav 深补 14:07-20:13 跑至 740/989 时恰逢本次增量部署重建容器被杀（exec setns 错误被误记 rc=0）；chain4 已续补（stale 判定自动跳过已补标的，剩 ~249 只 ≈ 1.5-2h），补完后自动跑 goodwill/diag1/audit 重跑，结果落 `data/zt_research/i40_audit_i41.json`。

### 4. zt_toplist.reason / etf_share_daily.nav ✅ / ⏳
- **toplist**：根因=表无唯一键+多轮重拉（清进度未删旧行）→ 1,173,583 行 / 234,159 唯一键（约 5 倍重复），重复 3~30 次/键。**去重（保留含 reason 行）后 reason 覆盖率 100%，按年最低也是 100%** ≥95% ✅；DDL 加 `UNIQUE(trade_date, ts_code)`（与 INSERT OR REPLACE 幂等）防再犯。非源端缺失、非代码断链。
- **nav**：根因=**代码断链**——东财 lsjz 接口把单页静默截到 20 行（实测 pageSize=20/49/100/200 全部返回 20 行，TotalCount=1696），旧实现按「本页行数 < page_size(200)」判定永不翻页 → 每标的只有最近 20 天（2026 年 nav 18,919 ≈ 950 标的×20 天）。已改按 TotalCount 翻页（`exchange_source.fetch_nav_history`）；`backfill_etf_nav` 改按「最早净值日 vs 最早份额日+7天」判定历史欠账，可深补已「有 nav」的标的。深补 14:07-20:13 完成 740/989（nav_bars 2.5 万→73 万，rate 3%→86.1%），因增量部署重建容器中断（持久化卷无损，chain4 续补中）。补完前数据管理页标注「溢价率仅部分可得（覆盖 86.1%）」，缺失日期溢价率因子为空、不静默伪装。

### 4b. Step 3 fundamental_ext（验收 9/10）✅
- 新建研究表 `fundamental_ext`（zt_research.db，独立于生产 `fundamental`），主键 `(symbol, report_date, ann_date, update_flag)` 保留全部修正版本；另建 `fundamental_audit`（审计意见）。
- 小样本验证（20 只）：1,924 行 / **update_flag='1' 修正版 1,038 行（54%，PIT 缺口实证：现表 `drop_duplicates("end_date")` 只留 last，历史修正版全部丢失）** / audit 492 行 / 0 失败、0 降级。
- 6 组字段按年非空率（2021-2026 样本）：g1 单季拐点 0.79-1.0；g2 盈利质量 0.52-0.99（`impai_ttm` 最低，源端披露缺口）；g3 应计收现 0.42-1.0（`capitalized_to_da` ~0.47）；g4 债务风险 0.33-0.83（`ebitda_to_debt` ~0.4）；g5 营运效率 0.73-1.0。低覆盖字段为源端披露口径差异，非写入断链（每字段独立 COUNT，无列级丢弃）。
- 全量取数（~4,113 标的）排入部署后任务链；**全量完成（chain3，15:05，rc=0）**：**344,629 行 / 4,113 标的全覆盖**（done 集=fundamental_ext 内容自动续传）+ fundamental_audit 75,805 行；g5 营运效率按年非空率 0.93+。
- **PIT 抽样（验收 9，多版本前 3 组）**：sh600028 20260331 两版本并存（ann=20260422 upd=0 无修正值 / ann=20260429 upd=1 扣非增速 29.2）——修正版在现生产表 `drop_duplicates("end_date")` 口径下必丢，实证保留价值；sh600069 20260630 ann=20260812(upd=1)/20260813(upd=0) 并存。`ann_date <= T` 定位由主键 `(symbol, report_date, ann_date, update_flag)` 保证。
- L1 增量 A/B（验收 11）候选组与判据已先声明写入脚本注释，按「基线 vs +单组 IC/分箱 → DSR/PBO 校正」执行（独立大任务，数据已就绪）。

### 部署后处置：容器缺文件根因与补跑（2026-12-26）
- **根因**：deploy_update.py 重建的镜像文件清单不含 `zt_events.py` 与 `research/_i41_fund_ext.py`，且 `/app/.env`（TUSHARE_TOKEN，gitignore）也不在镜像里 → 首个部署后任务链前两步 `Errno 2` 空跑（rc 被误记 0），nav 深补正常启动。
- **处置（chain2，14:12）**：docker cp `zt_events.py`、`research/_i41_fund_ext.py` 进容器 + 从 `/app/data/zt_research/.env` 补 `/app/.env` → events 重建 rc=0（269,461 事件，is_st 一致率 100%）；fund_ext 首波崩溃（进度表）→ 修复上传后 chain3（14:24）重跑全量。
- **遗留待办**：把 `zt_events.py` 加入 deploy_update.py 部署清单（或下次部署前确认），避免下次重建镜像后再次缺文件。
- **二次撞车（20:13）**：数据管理页崩溃修复（见下）触发增量部署重建容器，恰逢原任务链收尾——nav 深补 740/989 被杀、goodwill/diag1/audit 三步 OCI setns 空跑（rc 被误记 0）。持久化卷无损；chain4（20:2x 起）续补 nav（stale 判定自动跳过已补）→ goodwill → diag1 → audit 重跑。
- **页面崩溃修复（e5ea5f6）**：`etf_store.etf_ext_stats` 的 `SELECT COUNT(*)` 取值误写 `[0][0]`（fetchone 已是元组，[0] 即标量）→ 数据管理页整页 TypeError（6004635 引入，etf_ext_stats 无测试覆盖故 898 全绿漏网）。修复 + 新增 `TestEtfExtStatsNavRate` 回归用例（临时库 patch db.DB_PATH，nav_rate=0.5 断言）；全量 899 例 OK。容器内实测 nav_rate=0.8614/nav_bars=730,110；浏览器实测页面 0 错误渲染完整。第二次镜像清理：latest=175b6cc9f446 / rollback=72d09b0861bb，磁盘 8.0G。

### 5. daily_bar 按年 os/turn、is_st 一致率、商誉 NULL 归属 ✅
- **os/turn 按年（stock）**：2016:81.8% / 2017:81.6% / 2018:81.5% / 2019:82.3% / 2020:81.9% / 2021:82.4% / 2022:81.5% / 2023:73.8% / 2024:100% / 2025:100% / 2026:100%（总率 85.25%）。审计口径为「按年报告」无硬门槛；2024 起全量，2016-2023 缺口为源端历史覆盖不足。
- **is_st 一致性 94.26% → 根因已定位（代码断链）并修复完毕**：`zt_events.load_st_periods` 用 namechange 的 `YYYYMMDD` 与 bar 的 `YYYY-MM-DD` 直接字符串比较——同年段 `start<=date` 恒 False（'0'>'-'）漏标 ST；同年段 `date<=end` 恒 True（'-'<'0'）摘帽后仍标 ST。差异 15,011 行：bar=1/events=0 11,167 行（漏标）、bar=0/events=1 3,844 行（摘帽误标，例：sh600821 2021-05-18 摘帽，2021-10-20 events 仍标 ST）。已改统一 ISO 归一后比较。
- **重建完成（14:12-14:19，386s）**：`zt_limit_up_events` 269,461 事件，is_st=1 共 57,085（21.18%）。**重建后一致率复核 100%**：与 zt_daily_bar 按 (symbol,date) join 共 269,461 行，仅 (0,0)×212,376 与 (1,1)×57,085，0 错配（改前差异 15,011 行）。
- **商誉 NULL 归属**（三分类，按首末行情日）：goodwill NULL 9,698 = 上市前 8,606 + 在市遗漏 905 + 退市后 1；goodwill_ratio NULL 10,860 = 上市前 8,897 + 在市遗漏 1,455 + 退市后 18。**消费点 NULL 放行的 10,860 行中 82% 是上市前无行情报告期（合理放行）**；在市遗漏逐年：2016:165 / 2017:144 / 2018:61 / 2019:128 / 2020:259 / 2021:217 / 2022:170 / 2023:103 / 2024:132 / 2025:76 / 2026:0。

### 6. 临时只读查库窗口 ✅
- 落地复核：`db.get_ro_conn(path)` 白名单 + `mode=ro` + `PRAGMA query_only` + 选库选表 + LIMIT 200 分页 + 列非空率红标，#40 已上线（views/data.py）。
- 本轮操作记录（`research/_i41_ro_window.py`，全程 query_only=ON）：两库表清单（生产 40 表 / 研究 13 表）、fundamental 预览（白名单列 LIMIT 5）、zt_toplist 预览（LIMIT 5，reason 已全量非空）、etf_share_daily nav 抽样。

### 7. 成本换手门禁 ✅
- **候选集/判据（先声明，2026-12-26，写进 `research/zt_ml_tb/config.py` 注释）**：
  - G1 成本回收：`excess_annual > 0` 且 `cost_drag = turnover_annual×2×COST ≤ 0.8×毛超额`（扣费后至少保留 20% 毛超额）；
  - G2 换手上限：`turnover_annual ≤ T`，T∈{20,25,30,35}，**选用规则=满足 G1 的最小候选 T**（声明于看结果前）；
  - G3 单位换手效率 `net_excess/turnover` 仅诊断输出，不叠加硬门槛。
- **val 段证据与选定 T**：T=20 通过 0 行；T=25 通过 10 行（同一配置 w20_u21_d11_triple_v2 系，wf 覆盖 2014-2025 全部年度 OOS，扣费超额 +32.21%/年、回撤 -26.88%>−28% 下限、G3=0.0152）→ **固化 T=25**。T=30/35 通过集与 T=25 相同（10 行），按最小 T 规则取 25。
- **剔除数**：异口径 980 行全部不得晋级（含原 kept 6 行与原 best）；G1/G2 在 0.00216 行内拒绝其余 2290+ 行中的未达标者；通过集 10 行。
- **DSR 前后对照**：分母不动（n_trials=3280、PBO 口径不变，被拒行保留留痕参与分母）；top 排名只留门禁通过行，新增 `n_gate_pass` 与 `top1_dsr_all_rows`（全行 top1）对照字段。门禁前 top1_dsr=0.0（无配置达 DSR≥0.95）、pbo=0.0411、ems=1.655。
- 落地：`config.py`（开关 `ZT_ML_TURNOVER_GATE` 等，COST 附近）→ `zt_ml_auto.py`（`_gate_reject_reason` + `_sim_done` 晋级过滤 + optuna 留痕 + `_dsr_pbo_report` 排名过滤 + `_final_judge` 硬护栏「门禁拒绝不消耗留出段」）→ `sim.py`（`cost_drag`/`gross_excess_annual`/`net_excess_per_turnover` 诊断字段）。开关可关（`ZT_ML_TURNOVER_GATE=0`）做 A/B。
- L2：未消费第二次 holdout（`holdout_consumed` 保持 1、`final=None`）；门禁拒绝的配置进 `_final_judge` 直接 deferred，不消耗留出段。

### 8. 回归与容器 ✅
- 新增 `tests/test_issue41_gates.py` 13 例：异口径费率拒绝（None/0.002/0.0013754）、G1 负超额与成本拖累吞掉毛超额、G2 换手超限、开关关闭 A/B、DSR 分母不动+top 排名过滤、留痕字段、nav 分页越过截断页、空页兜底。
- 存量 fixture 适配门禁（6 处）：test_ml_issue18 两处 DSR fixture、test_ml_issue39 best fixture、test_ml_issue38 best fixture、test_exchange_source nav 分页 fake 补空页兜底——均为测试数据补齐 cost/turnover 或空页语义，非放宽生产判据。
- 静默丢列告警：#40 P1-4 已有 `test_missing_col_warns_returns_rows`（tests/test_issue40_data_chain.py），本轮复跑通过。
- 全量测试 / py_compile / commit / 部署 / 容器健康：见文末执行记录。

## 不改范围自查
- 未删任何 ml_tb_result*/equity*/oos* 文件与 experiments 历史行；未物理删除差结果。
- 未消费第二次 holdout；DSR≥0.95 / TARGET_EXCESS=0.03 / MAX_DD_FLOOR=-0.28 / COST=0.00216 / purge=11 / embargo=WINDOW 全部未动。
- 审计与补数写者串行（超参循环已停 + 顺序执行）；未重建训练窗口镜像。

## 执行记录（回填）
- commit / push：`6004635`（#41 主体）、`2232043`（fund_ext 修复+报告回填）、`e5ea5f6`（页面崩溃修复+回归用例）→ origin main ✅
- 全量测试：898 例 OK（6004635 侧）/ 899 例 OK（e5ea5f6 侧，skipped=1）✅
- deploy_update.py：两次部署均成功（8501=200、healthy）✅；两次镜像清理：第一次 rollback=4a45437e、第二次 rollback=72d09b0861bb + latest=175b6cc9f446，磁盘 8.0G 可用 ✅
- 数据管理页浏览器实测：数据资产状态卡片正常、0 个 error/Traceback ✅
- 后台任务：i41_task.log（原链：nav 740/989 后被容器重建中断）、i41_task2.log（chain2：events 重建 ✅）、i41_task3.log（chain3：fund_ext 全量 ✅ 344,629 行）、i41_task4.log（chain4：nav 续补→goodwill→diag1→audit ⏳）
- 遗留待办：deploy_update.py 部署清单补 `zt_events.py`；验收 11（L1 增量 A/B）数据已就绪待执行
