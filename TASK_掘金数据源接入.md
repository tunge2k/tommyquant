# TASK_掘金数据源接入

> 6A 阶段 3（Atomize）· 依赖顺序自上而下，每项可独立验证
> 输入：`ALIGNMENT_掘金数据源接入.md` / `CONSENSUS_掘金数据源接入.md` / `DESIGN_掘金数据源接入.md`
> 生成时间：2026-12-02 · 状态：待阶段 4 审批

## 任务清单

| # | 任务 | 输入 | 输出 | 约束 | 依赖 | 验证 |
|---|---|---|---|---|---|---|
| **T1** | 生成 `gm_proto` 包 | gm SDK 的 `.proto` 源文件（`D:\py_lezrn\Lib\site-packages\gm\pb\*.proto` 或官方源码） | `gm_proto/__init__.py`、`history_pb2.py`、`data_pb2.py`、`fundamental_pb2.py` 及 `_grpc.py` | **不装 `gm` 包**；只保留 3 组 proto；生成物入库（不依赖运行时下载）；兼容容器 protobuf 7.x | — | 容器内 `python -c "from gm_proto import GetHistoryBarsReq; print('ok')"` 成功；`pip check` 无冲突 |
| **T2** | `gm_source.py` 基础层 | T1、设计 §1.2/§2.2/§2.3 | 常量、channel 懒加载（含 64MB 消息上限）、鉴权 `_metadata()`、host 切换、`_call()` 重试退避、`SourceError` 异常 | token 只从 `GM_TOKEN` 环境变量读；日志脱敏（token 回显 → `***`）；`UNAUTHENTICATED`/`INVALID_ARGUMENT` 不重试 | T1 | 单测：mock grpc，验证鉴权头格式为 `authorization: bearer <token>`、主 host 失败切备、指数退避次数 |
| **T3** | `gm_source.py` 协议适配层 | T2、设计 §2.2 | `to_gm_symbol()`、`to_project_symbol()`、`_adjust_for(kind)`、`_epoch_to_date()` | 映射唯一入口；`stock`→adjust=1、`etf`→adjust=0；时间戳 `epoch+8h`；用 `datetime.fromtimestamp(..., tz=utc)` 避免 DeprecationWarning | T2 | 单测：`sh600519`→`SHSE.600519`、`sz300750`→`SZSE.300750`、`epoch=1794931200`→`2026-11-18`；**错格式必须抛异常而非静默返回空** |
| **T4** | `gm_source.py` 对外接口 | T3、设计 §2.1 | `available()`、`fetch_daily_bars()`、`fetch_daily_bars_bulk()`、`fetch_dividends()`、`fetch_adj_factors()`、`fetch_trading_dates()` | 返回字段名与 `daily_bar` 列名一致；**返回 0 根视为失败**（计失败，不当无数据）；单标的失败不中断整批；并发默认 16 | T3 | 单测（mock `_call`）：空结果计失败、部分失败不影响其他、批量并发数受限；**live 测试**（`GM_LIVE=1`）：600519 取数与库内同日 close/volume/amount 逐位一致 |
| **T5** | `data_store.py`：`gm_adj_factor` 建表 | 设计 §3.1 | `init_db()` 内建表 `gm_adj_factor(symbol PK, adj_factor, sec_type, updated_at)` | 幂等（`IF NOT EXISTS`）；独立表不塞 `daily_bar` | T1 | 单测：临时库建表后重复 `init_db()` 不报错；表结构符合设计 |
| **T6** | `data_store.gm_update_daily()` | T4、T5、设计 §1.5 | 按 (symbol, 区间) 并发取数 → `upsert_bars_batch()` 落库 → 更新 `data_coverage` | 落库字段与库内一致；失败标的跳过；不抛异常打断整体 | T4,T5 | 单测（mock `gm_source`）：成功写入、失败跳过、`data_coverage` 区间正确推进 |
| **T7** | `data_store.gm_update_dividends()` | T4、设计 §1.6 | 逐标的取分红 → **单次每股分红按日期升序累加** → 写 `etf_dividend(date, cum_div)` | 只写 `etf_dividend`（除息日口径）；**不写 `dividend` 表**（报告期口径不同）；`created_at` 需 `+8h` 换算 | T4 | 单测：mock 返回 2 次分红 → cum_div 分别为第 1 次值、第 1+2 次累计值 |
| **T8** | `data_store.gm_update_adj_factors()` | T4、T5、设计 §3.1 | 全市场 `GetInstruments` 一次 → 写 `gm_adj_factor` | 一次调用覆盖沪深全市场（实测 10387 条 / 1.6s）；不逐标的调用 | T4,T5 | 单测（mock）：映射符号正确、`adj_factor` 数值写入；live：600519 与 510300 的 factor 与云端一致 |
| **T9** | `data_manager` 接入 gm 梯队 | T6、设计 §1.4 | `_tickplus_fill_small_gaps()` **内部最前**插入 gm 梯队（**函数名与签名不变**）；新增 `gm_daily_backfill()` | diff 最小；gm 失败自动落 tickplus→tdx；不改策略/选品/仓位逻辑 | T6 | 单测（mock gm 抛异常）：确认仍走 tickplus 分支；mock gm 成功：确认不再调 tickplus |
| **T10** | `after_close_sync()` 新增同步步骤 | T7、T8、T9 | 盘后流程加入：日线 gm 快补 → 分红同步 → 复权因子同步 | 任一步失败只记日志，不阻断后续步骤；单步限时遵守现有 `update_worker` 1800s 预算 | T7,T8,T9 | 干跑验证步骤顺序与失败隔离 |
| **T11** | 依赖与部署清单 | T1、全部 | `requirements.txt` 加 `grpcio`（锁版本，**不加 gm / grpcio-tools**）；`Dockerfile` COPY `gm_source.py` + `gm_proto/`；`deploy_update.py` FILES 清单加全部新文件；`docker-compose.yml` 加 `GM_TOKEN: ${GM_TOKEN:-}`；`.env` 加 `GM_TOKEN`（**不入 git**） | `grpcio-tools` 仅生成期用，不进 requirements；`.env` 已被 `.gitignore` 排除（需确认） | T1,T4 | `git status` 确认无 token 泄露；`deploy_update.py` 的 FILES 覆盖全部新文件（脚本校验） |
| **T12** | 单元测试补齐 | T4、T6、T7、T8 | `tests/test_gm_source.py`、`tests/test_gm_store.py` | mock 边界 = `gm_source._call()`；live 测试用 `GM_LIVE=1` 开关，默认跳过（CI/离线可跑） | T4,T6,T7,T8 | `py -3.13 -X utf8 -m unittest discover -s tests` 全绿 |
| **T13** | 全量回归 + 容器内验证 | T12 | 本地全量测试通过；容器内 `pip check` 干净、streamlit 正常、worker 存活；单标的与库内逐位比对 | **回测结果与接入前逐日一致**（D2 红线） | T12 | 全量测试报告；容器健康检查输出；回测对比 diff 为空 |
| **T14** | NAS 部署 | T11、T13 | `py -3.13 -X utf8 deploy_update.py` 成功；容器内 gm 源可用（`available()`=True）；真实跑一次日线增量 | 部署前备份 DB；部署后核对 `daily_bar` 行数增量与内容正确 | T11,T13 | 部署脚本输出成功；容器内 `gm_source.fetch_daily_bars` 与库内一致；`docker logs` 无异常 |
| **T15** | GitHub 推送 + 交付说明 | T14 | `git add` + `git commit -F _commit_msg.txt` + `git push origin main` | 中文 message 走文件（避免 GBK 乱码）；**GitHub 与 NAS 必须同时更新** | T14 | `git log` 确认提交成功；`git status` 干净 |
| **T16** | 文档同步 | 全部 | `docs/04-strategy-spec.md` 或数据源文档增补「掘金数据源」章节；`ACCEPTANCE_掘金数据源接入.md`、`FINAL_掘金数据源接入.md`、`TODO_掘金数据源接入.md` | 记录云端地址、鉴权格式、复权口径、降级链、风险；**不写 token** | T15 | 文档可读、无过期信息；规则要求的产物齐全 |

## 依赖图

```
T1 ──┬─► T2 ─► T3 ─► T4 ─┬─► T6 ──┬─► T9 ─┐
     │                   │        │        │
     │                   ├─► T7 ──┤        ├─► T10 ──┐
     │                   └─► T8 ──┘        │          │
     └─► T5 ──────────────────────────────┘          │
                                                       ▼
                              T11 ──────────────────► T13 ─► T14 ─► T15 ─► T16
                                                       ▲
                              T12 ──────────────────────┘
```

**无环**。T5 与 T1/T4 可并行；T11 可在 T6~T9 完成后与 T12 并行。

## 各任务的可独立验证要点

### T1 生成 gm_proto

- gm SDK 的 `.proto` 源文件位置需在实施时确认（若 wheel 内不含 `.proto`，从官方 GitHub 仓库取对应版本）。
- 生成后必须能在 **protobuf 7.x** 环境下 import（这是不用 gm 包的核心理由）。
- 产物入库 → 容器构建不依赖 grpcio-tools。

### T3 协议适配（本任务最关键）

三个静默陷阱必须由单测锁死：

| 陷阱 | 错误表现 | 正确处理 |
|---|---|---|
| symbol 格式错 | `history` **静默返回空** | 映射层唯一入口 + 单测 |
| `adjust` 传错类型 | **静默返回空** | 硬编码 `1`/`0`，禁止字符串 |
| 时间戳不减 8h | 整体偏移一天 | 单测锁死 `epoch=1794931200 → 2026-11-18` |

### T4 对外接口

**空结果必须视为失败**：掘金对错误 symbol 静默返回空 DataFrame，若当成「该日无数据」会导致该标的被永久跳过。

### T9 接入点

**保留 `_tickpick_fill_small_gaps()` 原函数名与签名**（实际为 `_tickplus_fill_small_gaps`），只在函数体最前面插入 gm 梯队 → 现有调用方零改动。

## 明确不做（本任务边界）

- **不修改任何策略逻辑**：选品排序、建仓确认四重门槛、止损、仓位管理、「低买高卖」原则一律不动。
- **不回补历史**：个股保持 2024-01-02 起点，ETF 保持 2013-01-04 起点（用户 D2 决策）。
- **不重算既有历史数据**：复权口径已对齐，无需重算。
- **不修改 `_adjust_fund_splits` 的推断逻辑**：`adj_factor` 本期只做校验告警（DD8），避免影响既有回测。
- **不接实时行情 / 交易链路**：`GetCurrentTicks`、`GetHistoryTicks` 不接。
- **不写 `dividend` 表**（报告期口径与掘金除息日口径不一致）。
- **不安装 `gm` 包**：只用自行生成的 pb + `grpcio`。
- **不实现 6A 阶段 5 之外的任何额外优化**：不重构 `download_one` / `download_etf_one` 的 akshare 语义。
- **不改 `.trae/rules/project_rules.md` 与 `AGENTS.md`**：本次不涉及规则变更。

## 风险与应对（对应 DESIGN §7）

| 风险 | 应对 | 落在哪个任务 |
|---|---|---|
| 云端协议变更 | 地址/service 外置配置 + 自动降级 | T2、T4、T9 |
| 复权口径用错 | adjust 硬编码 + 单测 | T3、T4 |
| symbol 格式错 | 映射唯一入口 + 单测 | T3 |
| 时间戳偏移 | 单测锁死 | T3 |
| protobuf 冲突毁容器 | 不用 gm 包 + `pip check` 验收 | T1、T13 |
| 静默降级掩盖问题 | 汇总日志 + 源失效自动停用 | T4、T10 |
| 回测结论变化 | D2 红线：只做增量，逐日对比 | T13 |
