## 背景

issue #21 评估已通过（Trae 实测报告 `research/_i21_eval.md`，commit `e549e3d`，零代码改动）。本 issue 按评估建议落地 **T0~T3**，不做 T4（sim 内 fork Pool）与架构级改造。

**实测基线（NAS 容器）**：28 逻辑核 / 96.6 GB 总内存（avail 67 GB）/ **磁盘仅剩 5.3 GB（最大硬约束）**；数据集 7.0M 行 × 89~100 列 float32，单集内存峰值 2.65~2.94 GB，单 worker ≈ 4.5 GB；psutil 7.2.2 / pyarrow 26.0.1 / joblib 1.6.0 已装齐；产物按 `ZT_ML_TAG→_SFX` 隔离，唯一共享写点 `ml_tb_status.json`。

## 执行范围（严格按 T0→T3 顺序）

### T0 — STATUS 后缀隔离 + 磁盘 gate + 同 tag 去重
1. `ml_tb_status.json` 写入加 `ZT_ML_TAG→_SFX` 后缀隔离或使用文件锁，消除并发写竞争（唯一共享写点）。
2. 新增磁盘余量 gate：低于阈值时，禁止启动需要重建数据集的并行配置（自动降为串行或直接拒绝并记日志）；阈值与当前余量写进日志。
3. 同 tag 双 build 去重：同一 `(tag, LABEL_LOGIC_VER)` 不允许并发重复构建。

### T1 — `research/env_probe.py` + 替换 7 处硬编码
1. 新增 `research/env_probe.py`，按 #21 评估公式实现环境探测：
   - `reserve = max(8GB, 10%·MemTotal)`
   - `P_mem = ⌊(Avail − reserve) / mem_per_worker⌋`
   - `P_cpu = ⌊cores / 2⌋`
   - `load1 / cores > 0.75` 时 load_factor 减半
   - `n_workers = clamp(min(P_mem, P_cpu) · load_factor, 1, want_n)`
   - `threads = clamp(⌊cores / n_workers⌋, 2, 8)`
   - 覆盖入口：`ZT_ML_NJOBS` / `ZT_ML_THREADS` / `ZT_ML_AUTO_ENV=0`（关闭自动探测回退原行为）
   - 探测失败必须保守回退，不抛异常中断
   - Windows 无 `os.getloadavg` 时走 psutil → 保守默认三级降级
   - 容器场景以 cgroup 配额为准（`/sys/fs/cgroup/cpu.max`、`memory.max`），不裸读宿主机 `os.cpu_count()`
2. 替换全部 7 处硬编码 `num_threads=8`：`train.py:186/401/527/534`、`sim.py:835/910`、`zt_ml.py:153`；`n_jobs=-1` 同样受 env_probe 约束（`fast_backtest.py:638`、`prod_export.py:88/93`）。
3. 预期：28 核容器得 P=4~6、threads 随 P 反推；4 核笔记本得 P=1（等效现状，无调参偏置）。

### T2 — 编排层 P 路子进程并行
1. 在 `zt_ml_auto.py` 编排层把"每配置一个阻塞子进程"改为 P 路并发子进程池（P 来自 env_probe）。
2. 可并行维度：window / label / featset / up_dn / purge / target / label_variant（靠 tag `_SFX` 隔离）；多种子需先新增 seed 维度（本轮可不做）。
3. **禁止**不同 `LABEL_LOGIC_VER` 混入同一并行批次（R7）。
4. 预估吞吐 3~4×（P=4/threads=7 起），不追求 28 核满开——磁盘 5.3 GB 是真瓶颈。
5. **不引入 Arrow IPC 临时文件 + joblib loky**（#21 结论：各配置各读各 parquet，无同 DF 喂多 worker 场景，loky spawn+pickle 2.9 GB/worker 更慢且临时文件在 5.3 GB 下不可行）。

### T3 — 一致性验收
1. 选 2 个历史 tag，同一配置、同一线程数下跑「串行 vs 并行」对跑。
2. 三项全等断言：OOS 打分 bit 级全等、result json 关键字段全等、trades csv 逐笔全等。
3. **R4 注意**：改线程数会改变 LightGBM 浮点聚合顺序导致结果漂移，因此一致性对比必须固定同 threads（threads 差异造成的变化不算并行化 bug，但需单独记录）。
4. 输出验收报告：串行/并行耗时、吞吐提升倍数、三项一致性结果、磁盘峰值与容器余量、单测数量。

## 明确不做的范围

- 不做 T4（单配置内 sim Linux fork Pool），留待 T0~T3 验收通过后再议；
- 不引入 Arrow IPC / mmap / joblib loky 方案；
- 不引入 QuantDinger，不改同花顺 `ths_finance` 数据源与 #20 产物；
- 不改标签口径（`label_ret` / `target` / `LABEL_LOGIC_VER`）、不改真实费率（买 0.1125% / 卖 0.1625%）、不改 purge/embargo 逻辑、不动默认冠军、不回退 #19 A/B 结果与已恢复的研究循环；
- 不新增特征入模，不做 IC 预筛落地（#21 已确认 v4 有先例，属后续新特征批次的守门方案）。

## 验收标准

1. `research/env_probe.py` 有单测，含容器 cgroup / Windows 降级 / 探测失败回退三类路径；7 处硬编码 `num_threads=8` 全部替换完毕。
2. T0 的 STATUS 隔离、磁盘 gate、同 tag 去重各有用例或日志证据。
3. T2 编排层 P 路并行跑通至少 1 批多配置任务，日志含 P、threads、磁盘余量、CPU 负载。
4. T3 两个历史 tag 串行 vs 并行三项全等，输出耗时与加速比报告。
5. `git diff` 中搜不到任何 API Key 明文。
