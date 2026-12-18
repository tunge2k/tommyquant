# issue #21 评估报告：多配置并行 + 运行环境自动检测（2026-12-18）

> 本 issue 为 `[讨论]` 单：只做评估与方案设计，**零代码改动**。实测数据来自 NAS 容器
> （`research/_i21_env_probe.py` / `research/_i21_data_probe.py`）与代码只读核对。

## 0. 实测事实基线

| 项 | 实测值 | 来源 |
|---|---|---|
| 容器 CPU | 28 逻辑核（无 cgroup 核限制） | /proc, sched_affinity |
| 容器内存 | 总 96.6GB / 可用 67GB（当前 load1≈13.5，研究循环在跑） | /proc/meminfo, loadavg |
| **容器磁盘** | **zt_research 分区仅剩 5.3GB** | os.statvfs |
| 数据集体量 | 7.0M 行 × 89~100 列，**float32 为主**，单集内存峰值 2.65~2.94GB | read_parquet 实测 |
| 依赖 | psutil 7.2.2 / pyarrow 26.0.1 / joblib 1.6.0 / lightgbm 4.7.0 容器内**均已安装** | import 探测 |
| 配置隔离 | `ZT_ML_TAG→_SFX`，dataset/oos/result/model 等产物路径全部带后缀（[config.py](file:///d:/py_lezrn/stock_a/888/research/zt_ml_tb/config.py#L94-L105)） | 代码核对 |
| 唯一共享写点 | `STATUS = ml_tb_status.json`（[config.py L101](file:///d:/py_lezrn/stock_a/888/research/zt_ml_tb/config.py#L101)，注释「进度文件共用」） | 代码核对 |
| 调度现状 | zt_ml_auto 每配置一个**阻塞子进程**（[zt_ml_auto.py L250-L263](file:///d:/py_lezrn/stock_a/888/zt_ml_auto.py#L250-L263)），天然进程隔离、纯串行 | 代码核对 |
| 硬编码线程 | `num_threads=8` ×7 处（train.py:186/401/527/534、sim.py:835/910、zt_ml.py:153）；fast_backtest.py:638 `workers≤8`；prod_export.py:88/93 `n_jobs=-1` | grep 核对 |

## 1. 多配置并行可行性 —— **可行，推荐编排层子进程并行**

**可安全并行的维度**：window / label_mode / featset / up_dn / purge(embargo) / target_mode / label_variant——全部经 `ZT_ML_TAG` 隔离产物，且数据集按 tag 分文件（`_dataset_ok` 复用判定已含 logic version）。**多种子**目前不存在该维度（LightGBM 未做 seed 网格），需新增 env 后同样可并行。

**冲突点清单（并行前必须处理）**：
1. `ml_tb_status.json` 共用——多配置同写互相覆盖，界面进度失真。→ 落地时 STATUS 加 `_SFX`（一行改动，另立执行单）。
2. **同 tag 不可并行**：两个进程同时判定「数据集缺失」会重复 build 并同写一个 parquet。编排层按 tag 去重即可规避。
3. `ml_auto.log` 追加交错——可接受（乱序不影响正确性）。
4. champion/AUTO_LOG/TARGET_FLAG/LOCK 只由编排器单点写，编排器保持单进程即无冲突。
5. 研究库 SQLite 只读并发安全；`_system_fees()` 读生产库也是只读。

**资源估算（容器 28 核 / 67GB avail）**：
- 单 worker 内存峰值 ≈ 数据集 2.9GB + LightGBM hist 训练/预测开销 ≈ **4.5GB**（留 55% 余量）。
- 内存上限 `P_mem = ⌊(MemAvail − 8GB 系统保留) / 4.5GB⌋` → 当前 ≈ 13。
- CPU 上限 `P_cpu = ⌊28 / num_threads⌋`；LightGBM hist 在 8 线程后收益递减（带宽受限），按 P 反推 `num_threads = clamp(⌊28/P⌋, 2, 8)`。
- **实际卡点是磁盘（5.3GB）**：新配置首跑要落 1~2.5GB 数据集 parquet，P 路并行同时建数据集会立刻触底。zt_ml_auto 已有 `DISK_LOW_GB=6` 清理逻辑，但**先清理后并行**必须作为编排前置门。

**预估加速比**：单配置（wf 12 段 + holdout + EXEC_GRID 48 组 sim）墙钟约 40~90 分钟，训练与 sim 串行占比 >90%。P=4（threads=7）→ 吞吐 **≈3.0~3.5×**；P=6（threads=4，内存/磁盘允许时）→ ≈4×。收益上限受 LightGBM 线程缩减的部分折损（8→4 线程单次训练慢 ~30%，但 4 配置并行净赚）。

## 2. Arrow IPC + mmap + joblib loky 迁移 —— **不推荐整体照搬，收益场景不匹配**

- AlphaPurify 的 IPC+mmap 解决的是「**同一超大 DataFrame 喂给多个 worker**」的 pickle 重复问题。本项目并行单元是**配置级子进程，各读各的 parquet 数据集**（数据已按 tag 天然分片），不存在共享大帧的热点 → 迁移主收益为零。
- 唯一同数据多任务的场景是**单配置内 EXEC_GRID sim 并行**（48 组执行参数复用同一 ctx）。容器是 Linux，`fork` 后子进程 copy-on-write 共享父进程 DataFrame，**零序列化成本，不需要 IPC 文件**；loky 反而是 spawn+pickle（2.9GB 每 worker 一次），Windows 本地更慢。→ 该场景推荐 `multiprocessing fork Pool`（仅容器启用，Windows 自动退回串行）。
- 磁盘代价：IPC 临时文件 ≈ 每数据集 2~2.5GB，当前剩余 5.3GB 直接不可行。
- 衔接点若未来确需：`build.py` 产出已是 parquet（Arrow 列存），`pa.memory_map + read_table` 可无缝替换 `pd.read_parquet`，但按上述分析无必要。
- **Polars 下沉**（AlphaPurify 提速第 1 条）：本项目 build/features 的 pandas 滚动计算确有加速空间，但属大重构，且历史瓶颈主因是口径返工而非计算速度（issue 背景已认定）——列为远期观察项，不进本轮。

## 3. 运行环境自动检测模块设计（重点）—— 推荐方案

新增 `research/env_probe.py`（研究侧专用，不碰生产 engine），单一函数族：

```
probe() -> EnvProfile(cores_logical, cores_physical,
                      mem_avail_gb, load1, disk_free_gb)
plan(mem_per_worker_gb, want_n) -> (n_workers, threads_per_worker)
```

**决策公式（写死在模块，全部可 env 覆盖）**：
1. `reserve_gb = max(8, 0.10 × MemTotal)`（系统 + 研究循环共存余量）
2. `P_mem = ⌊(MemAvail − reserve_gb) / mem_per_worker_gb⌋`，`mem_per_worker_gb` 由调用方传（train≈4.5，sim≈3.5）
3. `P_cpu = ⌊cores_logical / 2⌋`（每 worker 至少 2 线程）
4. `load_factor = 1.0 if load1/cores ≤ 0.75 else 0.5`（负载高减半）
5. `n_workers = clamp(min(P_mem, P_cpu) × load_factor, 1, want_n)`；`disk_free_gb < DISK_LOW_GB 且本配置需重建数据集 → n_workers 降为 1`
6. `threads = clamp(⌊cores_logical / n_workers⌋, 2, 8)` —— 替换全部硬编码 `num_threads=8`
7. `prod_export.py` 的 `n_jobs=-1` → `threads`（同样受 6 约束），避免内存紧张 OOM
8. `fast_backtest.py` 的 `min(cpu_count, 8)` 上限 8 → `n_workers`

**覆盖与降级**：`ZT_ML_NJOBS` / `ZT_ML_THREADS` 显式钉死（复现实验用）；`ZT_ML_AUTO_ENV=0` 关闭探测回退现值；Windows 无 `os.getloadavg` → psutil 兜底，psutil 缺失 → load=0 保守取 `min(2, cores/4)`；物理核探测失败 → 按逻辑核 0.5 折算。**探测本身 <10ms、无副作用、失败必回退默认值**，不允许因环境检测抛错中断研究链路。

**适用机器**：公式自适应——28 核容器得 P=4~6；4 核笔记本得 P=1（threads=2，等效现状）；不存在「调参只在大机器生效」的偏置。

## 4. 前置极速 IC 预筛 —— **可行，且项目已有先例，定位为「新特征批次守门员」**

- 先例：v4 放巨量因子已做过 `|ic_ret|≥0.02 + 十分位单调 + 与既有因子相关 ≤0.9` 的训练段筛选（[config.py L192-L219](file:///d:/py_lezrn/stock_a/888/research/zt_ml_tb/config.py#L192-L219) 注释与 vol_spike_ic.json 产物）——方法论现成。
- **前视红线**：IC 必须只在训练段（75% 内或 wf 各折训练区间）计算；全样本/holdout 算 IC 选特征 = 特征选择泄漏，与 #1 purge 泄漏同类，禁止。
- 收益评估：现有 FEATURES 已是精选集（69~93 列），存量再筛边际小；**主要价值在 ths_finance 涨停池新字段（封单额/涨停时间/连板等）批量入模前先过 IC 门**，避免无效训练轮次。7M 行日截面 Spearman IC 用 pandas group_by 约 1~2 分钟/批，Polars 可再快 5~10 倍但非必需。
- 口径不变保证：预筛只决定「哪些列进 FEATURES」，不触碰标签/成本/purge——与现有 v4 流程一致。

## 5. 风险清单与一致性校验

**风险（按优先级）**：
| # | 风险 | 缓解 |
|---|---|---|
| R1 | **磁盘 5.3GB**——并行建数据集/临时文件直接爆盘 | 编排前置 disk gate；先归档清理旧 dataset；IPC 方案因此否决 |
| R2 | STATUS 共用文件并发写 | STATUS 加 `_SFX`（执行单第一项） |
| R3 | CPU 超订（8 线程 × N 进程 > 28 核）抖动 | 线程按 §3 公式随 P 反推，禁止 n_jobs=-1 |
| R4 | **改线程数会改变 LightGBM 浮点聚合顺序 → 结果漂移** | 一致性校验必须固定同 threads 对比「串行 vs 并行」；任何调线程的实验视作新口径记录在 meta |
| R5 | 同 tag 双进程重复 build 写冲突 | 编排层 tag 去重 + 建数据集文件锁 |
| R6 | Windows 本地 spawn/pickle 大帧慢 | 本地只跑小样本调试；并行仅容器启用（fork） |
| R7 | 并行掩盖口径变更（同批混入不同 LABEL_LOGIC_VER） | `_dataset_ok` 版本判定不变；结果行强制记录 ver 三元组 |

**一致性校验指标（加速前后同配置同 threads 应完全一致）**：
1. OOS 打分逐行 diff：`max|p_serial − p_parallel| == 0`（bit 级，线程数相同则 LightGBM 确定性成立）；
2. `ml_tb_result_*.json` 关键字段全等：`rank_ic_mean / annual / sharpe / max_dd / exit_breakdown` 各计数；
3. `ml_tb_trades_*.csv` 行数、总 PnL、逐笔 side/price 全等；
4. 验收脚本：任选 2 个历史 tag，串行重跑 vs 并行重跑，以上 3 组断言全绿才算「并行无副作用」。

## 6. 结论与建议落地顺序（供另立 [执行] 单）

1. **可行**：多配置并行走「编排层子进程 P 路 + env_probe 自适应线程」，预估容器吞吐 **3~4×**，改动集中在 zt_ml_auto 调度 + 7 处硬编码替换，不触任何口径。
2. **不建议**：Arrow IPC+mmap 整体迁移（数据已按 parquet 分片隔离，收益场景不存在，磁盘反成硬伤）；单配置内 sim 并行可用 fork Pool 轻量替代。
3. **前置修复**（执行单第 0 步）：STATUS 加后缀、磁盘清理 gate。
4. **IC 预筛**保留为 ths_finance 新字段入模守门流程，训练段口径，方法已有。
5. 环境探测公式全部参数集中 env_probe.py，符合「魔法数字进 constants」纪律；所有 env 覆盖入口保证实验可复现。

**边界确认**：本报告未改任何代码；未触 #19 阶段二/三、默认冠军、标签/成本/purge 口径；`ml_tb_paused` 现状差异说明同 #20 回报（已在 #19 流程经用户指示删除，未回退）。
