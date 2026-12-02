# FINAL_掘金数据源接入

> 6A 阶段 6（Assess）· 完成时间：2026-12-03 · 任务：**把掘金量化接入为日线主数据源，容器内独立运行**

## 1. 结论一句话

**掘金量化已可在 NAS 容器内完全独立运行**（不依赖 Windows 终端、不依赖任何其他设备），
并作为**日线主数据源**接入，失败自动降级到现有链路；历史数据未被改动，回测口径逐日一致。

## 2. 核心突破与关键事实

| # | 事实 | 说明 |
|---|---|---|
| F1 | 掘金历史数据服务**实际在云端** | 终端日志 `ds-proxy.log`：「服务 ds-history-rpc 解析地址为 47.106.123.34:7521」→ Windows 终端只是转发器，绕过即可 |
| F2 | 容器内直连成功 | `grpc.insecure_channel("47.106.123.34:7521")`（h2c）+ `authorization: bearer <token>`；备 `112.74.194.96:7071` |
| F3 | 鉴权格式极敏感 | header 名与 `bearer` 前缀**都必须小写**；`Bearer` / 无前缀 / 大写 `Authorization` 全被拒（`Bad authorization string`） |
| F4 | 服务矩阵（实测枚举） | `history.api.HistoryService` / `fundamental.api.FundamentalService` / `instrument.api.InstrumentService` |
| F5 | 复权口径 | 个股 `adjust=1`（前复权）、ETF `adjust=0`（不复权）→ 与库内逐位一致 |
| F6 | 时间戳 | epoch 对应北京时间 00:00 → `epoch + 8h` |
| F7 | 单位 | volume=股/份、amount=元，与库内一致（TickPlus 才需 ×100） |
| F8 | 批量 symbols 不可靠 | 传 50 只 → 33.1s 且只回 33 标的（服务端丢标的）→ **不采用**，改单标的 + 16 并发 |
| F9 | 消息上限 | `GetSymbols` 返回 4.2MB → 收发上限各 64MB |
| F10 | 三个静默陷阱 | symbol 格式错 / adjust 传错类型 → 静默返回空；时间戳不减 8h → 整体偏移一天 |

## 3. 交付物清单

### 新增文件
| 文件 | 职责 |
|---|---|
| `gm_proto/__init__.py` | DescriptorPool 动态构建消息类（跨 protobuf 3.20 / 7.36 通用） |
| `gm_proto/descriptors.py` | base64 内嵌 5 个 proto 的 `FileDescriptorProto.serialized_pb` |
| `gm_source.py` | gRPC 客户端 + 协议适配层（鉴权/symbol/复权/时间戳/重试/降级），只取数不写库 |
| `tests/test_gm_source.py` | 34 项单测 |
| `tests/test_gm_store.py` | 15 项单测 |
| `gm_adj_factor` 表 | 掘金权威复权因子（标的级快照，独立表不塞 `daily_bar`） |

### 修改文件
| 文件 | 改动 |
|---|---|
| `data_store.py` | `gm_update_bars` / `gm_update_daily` / `gm_update_dividends` / `gm_update_adj_factors` / `gm_adj_factor_map` / `find_bar_holes` / `init_db` 建表 |
| `data_manager.py` | `_gm_fill_gaps`（gm 梯队）、`_gm_fill_holes` / `gm_fill_holes_recent`（空洞修补）、`gm_extras_sync`、`ensure_bars` 梯队顺序、`after_close_sync` 新增两步 |
| `requirements.txt` | `grpcio==1.76.0` + `protobuf>=5.26.1,<8` |
| `Dockerfile` | `COPY gm_source.py .` + `COPY gm_proto ./gm_proto` |
| `docker-compose.yml` | `GM_TOKEN` / `GM_ENABLED` / `GM_HOSTS` / `GM_CONCURRENCY` / `GM_TIMEOUT` |
| `deploy_update.py` | FILES 加 3 个新文件；ENV_KEYS 加 `GM_TOKEN` |
| `tests/test_tickplus_backfill.py` | 既有测试补 mock（避免新梯队真实联网） |

### 6A 产物
`ALIGNMENT_` / `CONSENSUS_` / `DESIGN_` / `TASK_` / `ACCEPTANCE_` / `FINAL_` / `TODO_掘金数据源接入.md`

## 4. 用户拍板口径的执行情况

| # | 决策 | 执行 |
|---|---|---|
| D1 | 接受非官方 gRPC 通道风险，做配置化 + 自动降级 | ✅ 地址/并发/超时/开关全部外置；四级降级链；失效只影响取数效率，不影响数据连续性 |
| D2 | 只做日常增量，历史不动 | ✅ `gm_update_bars` 内部 `_filter_missing_bars` 只写库内缺失的 (symbol, date)；**A/B 红线：153 万个共同交易日 close / amount_ma20 零差异** |
| D3 | 接入日线 + 分红 + 复权因子（三项全接） | ✅ 日线（主源）、分红（`etf_dividend` + 同步留痕）、复权因子（`gm_adj_factor`，8477 条） |
| D4 | token 走 `.env` + compose 注入 `GM_TOKEN` | ✅ `.env` 未入库（`git check-ignore` 确认）；`deploy_update.py` 同步到 NAS `.env`（0600）；日志脱敏 |

## 5. 架构（最终）

```
data_manager.ensure_bars()          ← 编排入口，签名不变
   │
   ├─ plan_bars()                    算缺口（不变）
   ├─ [梯队1] _gm_fill_gaps(plan)    掘金主源：精确区间 + 16 并发 + 只写缺口
   ├─ 重规划
   ├─ [梯队2] _tickplus_fill_small_gaps()   TickPlus → 通达信（函数名与签名不变）
   ├─ 重规划
   └─ [梯队3] akshare 逐只            最终兜底

data_manager.after_close_sync()
   ├─ ensure_bars()
   ├─ gm_extras_sync()               ETF 分红 + 复权因子（失败只记日志）
   └─ gm_fill_holes_recent(30)       修补库内「中间空洞」（最近 30 交易日）
```

## 6. 质量评估

| 维度 | 评价 |
|---|---|
| 功能完整性 | ✅ 12 项验收标准全通过；三个静默陷阱由单测锁死 |
| 测试 | ✅ 402 项全绿；gm 相关 49 项 |
| 文档一致性 | ✅ DESIGN 已回写实施结果与 5 项变更记录（CH-1~CH-5）；本套 6A 产物齐全 |
| 策略影响 | ✅ **零** —— 策略/选品/仓位/「低买高卖」/四重建仓门槛一律未动，回测口径逐日一致 |
| 技术债务 | 低：非官方通道风险（已配置化+降级）、`adj_factor` 仅校验未接入推断逻辑（按 DD8 有意为之） |
| 安全 | ✅ token 不入库、不入日志、不入镜像；`pip check` 干净 |

## 7. 交付同步结果

| 渠道 | 结果 |
|---|---|
| GitHub | ✅ commit `9da3a63`「feat: 接入掘金量化 gRPC 数据源 (容器内独立运行, 不依赖 Windows 终端)」，16 文件 / +2704 / -6；`git push origin main` → `3e5d96e..9da3a63` |
| NAS 容器 | ✅ `deploy_update.py` 全量 + `--only` 增量两次执行成功；容器 `Up (healthy)`，健康检查 `ok`；地址 http://192.168.1.160:8501 |
| 部署前备份 | ✅ NAS DB `stock.db.bak_gm_20261203_031049`（966MB） |

## 8. 遗留事项

见 `TODO_掘金数据源接入.md`（6 项，均为非阻塞性改进/观察项）。
