# 托米量化 · 文档中心

> 本文档体系用于回答三个问题：**项目要做什么（01）**、**系统怎么搭的（02/04）**、**怎么改和怎么运维（03/05）**。
>
> 文档基线：2026-11-17
> 代码基线：工作区 `d:\py_lezrn\stock_a\888`，8 个核心 Python 模块约 8.9k 行

---

## 1. 文档清单

| 文档 | 解决的问题 | 什么情况下必须更新 |
|---|---|---|
| [01-project-plan.md](./01-project-plan.md) | 定位、范围、里程碑、路线图、风险、决策记录 | 新增/删除里程碑、调整优先级、做出架构级决策 |
| [02-architecture.md](./02-architecture.md) | 模块职责、数据流、数据库模型、缓存、实时行情、新闻 | 改表结构、改数据流、新增外部数据源、改缓存机制 |
| [03-development-guide.md](./03-development-guide.md) | 环境搭建、编码规范、新增策略流程、测试、发版、已知坑 | 改开发流程、改缓存版本、改部署方式 |
| [04-strategy-spec.md](./04-strategy-spec.md) | **第 0 章 核心原则（低买高卖）**、三个股票策略 + ETF 策略（第 7 章）的完整规格、成本模型、绩效指标定义、回测口径 | 改选股条件/参数/交易规则/成本模型 |
| [05-operations.md](./05-operations.md) | 部署、环境变量、Worker 时间线、备份、故障排查、安全 | 改部署拓扑、改环境变量、改定时任务 |
| [06-open-source-references.md](./06-open-source-references.md) | 开源方案借鉴清单、问题→成熟做法对照、平台技能用法、调研 SOP | 引入新依赖、改变回测口径、新增可复用模块 |
| [07-cash-risk-playbook.md](./07-cash-risk-playbook.md) | 余额不足风险画像、三类下跌情景方案与应对决策表 | 改仓位比例 / 网格阈值 / 成本模型时 |

---

## 2. 阅读路径

- **第一次接触项目**：01（知道在做什么）→ 02（知道代码怎么分层）→ 03（把环境跑起来）
- **做策略研究**：04 第 0 章（先确认低买高卖原则）→ 04 第 6/7 章（市值与 ETF 规则）→ 02 第 5、7 节（数据怎么取、缓存怎么失效）→ 06（先看别人怎么解）
- **遇到新问题**：先读 06 第 2、6 节，再决定自研还是借用
- **改界面/加页面**：03 第 2、4、6 节 → 02 第 4 节（导航结构）
- **部署/排障**：05 → 02 第 3、10、11 节

---

## 3. 事实基线

排障或写文档时，以下前提默认成立：

| 项 | 值 |
|---|---|
| 生产实例 | `http://<NAS_IP>:8501`，容器名 `tommyquant`（NAS 地址见 `nas_conf.py`，不入库） |
| 远端部署目录 | `/volume1/docker/limit-up-hunter` |
| 持久化目录 | `data/`（SQLite）与 `cache/`（因子矩阵、CSV 兼容） |
| 本地开发库 | `data/stock.db`，当前仅 3 只标的 / 2076 根 K 线，**不代表生产规模** |
| 生产库规模 | 全量 A 股 + ETF，统计以「数据管理」页为准 |
| 回测数据要求 | 绩效结论必须来自全量库；本地样本库的结果无参考价值 |

> 本地库只用于联调界面和验证流程，不要用它得出的收益/回撤做任何判断。

---

## 4. 文档与代码不一致时

**以代码为准。** 发现不一致时：

1. 在 [03-development-guide.md](./03-development-guide.md) 第 11 节「已知偏差与技术债」登记；
2. 当次改动顺手修正文档，不积压。

---

## 5. 维护规则

1. **行为变更必带文档**：影响回测结果、数据写入、定时任务的改动，必须同步更新 02/04/05 对应章节。
2. **缓存版本必须记录**：改 `bt_cache_key` 的版本号（当前 `v14`）或 `fast_backtest.MATRIX_VER`（当前 `m1`）时，在 03 第 6 节和 01 第 11 节同时记录原因。
3. **新增环境变量必须进表**：05 第 3 节的环境变量表是唯一权威清单。
4. **策略增删必须双向同步**：`backtest_engine.STRATEGIES`、`data_manager.STRATEGY_REQUIREMENTS`、UI 参数区、04 文档四处保持一致。

---

## 6. 代码地图

| 文件 | 行数（约） | 职责 | 关键入口 |
|---|---|---|---|
| `streamlit_app.py` | 3473 | Web UI、i18n、导航、图表、页面路由 | `if page == "home"` 起的 9 个渲染分支 |
| `backtest_engine.py` | 1682 | 因子、选股函数、事件驱动引擎、成本/绩效 | `STRATEGIES`、`run_backtest`、`calc_performance` |
| `fast_backtest.py` | 673 | 向量化选股内核、因子矩阵磁盘缓存、网格寻优 | `supports_fast`、`run_fast` |
| `data_store.py` | 1002 | SQLite 读写、下载、缓存、任务队列 | `init_db`、`load_feat_cached` |
| `data_manager.py` | 959 | 交易日历、缺口规划、财务/分红、全球市场、基准 | `plan_bars`、`ensure_bars`、`after_close_sync` |
| `news_fetcher.py` | 677 | 多源新闻抓取、去重、翻译、代理分流 | `fetch_all_news`、`get_recent_news` |
| `update_worker.py` | 361 | 后台常驻：自举、盘后补全、实时采样、任务消费 | `main` |
| `doh_patch.py` | 72 | DNS over HTTPS 兜底 | `install` |
| `deploy_update.py` / `deploy_to_nas.py` / `push_run.py` | — | NAS 部署与远端执行 | `--check` 仅验证 |
| `research/zt_ml_tb/` | — | ML 涨停前择时：数据集构建 / walk-forward 训练 / 组合模拟 | `build` `train` `sim` `cv` `feat` `all` |
| `zt_ml_auto.py` | — | ML 研究自动循环：批次化标签配置、断点续跑、磁盘清理 | `--forever` `--once` |

---

## 7. ML 策略流程（涨停前择时 · 研究循环）

> 纯文本流程（不用流程图，避免 MD 渲染问题）。完整方案与实验结论见仓库根目录 `ML策略重整方案.md`。

### 7.1 数据 → 训练 → 模拟 主链

```
研究库 zt_research.db
  ├─ zt_daily_bar        日线行情（不复权价, 与回测引擎同口径）
  ├─ zt_limit_up_events  涨停事件（连板天数/是否一字板）
  ├─ zt_daily_basic      估值/换手/流通市值
  └─ zt_market_daily     市场情绪（涨停家数/连板高度, T-1 口径）
        │
        ▼  ① build（research.zt_ml_tb build）
   特征工程 v1/v2/v3（量价行为 + 低位启动 + 涨停事件强度/估值分位/市场情绪）
   标签：连续 max_ret_w 或三重障碍（止盈 up% / 止损 dn% / w 日到期）
        ▼  ② train（research.zt_ml_tb train）
   LightGBM 回归 · walk-forward 滚动重训 · 75% 训练 / 25% 留出(12 日 purge)
   walk-forward 年度 OOS 排除不完整年度（数据内最大年份, issue #14）
        ▼  ③ sim（research.zt_ml_tb sim）
   组合模拟：TopK 选股 + 障碍离场 + 排名缓冲换股 + 双边成本
   成本口径（issue #14 校准）: 默认读系统真实费率 app_settings（买入单边≈0.19%、
   卖出单边≈0.24%，对称单边 COST≈0.001375）; ZT_ML_COST=0.002 可回退旧口径对照
   产出：日均净收益 / 年化 / 最大回撤 / 胜率 / 年换手
        ▼
   评估：日均净收益 ≥ 1%（目标）→ 75/25 终判
        ▼
   冠军规则：年化更高 且 回撤更低 才替换 ml_tb_champion.json
```

### 7.2 自动研究循环（zt_ml_auto.py）

1. **批次化标签配置**：窗口 3/5/10/20/30 × cont/triple × up/dn 阈值 × featset v1/v2/v3，每轮自动扩展，跑完自动微调阈值进入下一轮；
2. **执行参数扫描**：gate(宽度门槛) × topn × minhold × buffer，每组实验独立落盘；
3. **断点续跑**：已完成的标签配置跳过，崩溃自动重试，`last_error` 记录原因；
4. **磁盘清理**：free < 12GB 时删除旧数据集（保留当前/冠军/最新 2 个）；
5. **守护重启**：entrypoint 1.7 段常驻拉起，容器重启自动恢复；达标写 `ml_tb_target_reached.json` 后停止拉起；
6. **监控**：页面「🧪 ML 训练监控」读 `ml_tb_auto.json`（批次/轮次/当前最优/终判状态）。

### 7.3 关键环境变量（ML 实验）

| 变量 | 默认 | 含义 |
|---|---|---|
| `ZT_ML_TAG` | 空 | 输出后缀（数据集/结果文件隔离） |
| `ZT_ML_WINDOW` | 5 | 预测/持有窗口（交易日） |
| `ZT_ML_LABEL` | cont | cont=连续 max_ret；triple=三重障碍 |
| `ZT_ML_UP` / `ZT_ML_DN` | 0.10 / 0.06 | 止盈 / 止损阈值 |
| `ZT_ML_FEATSET` | v1 | 特征集 v1/v2/v3 |
| `ZT_ML_TARGET_DAILY` | 0.01 | 达标线：日均净收益 1% |

> 约束：ML 策略遵守第 0 章低买高卖；ETF 策略仅作绩效对标（年化 19.68% / 回撤 −28.57%），不参与 ML 选品与执行。
