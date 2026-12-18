## 背景

对 AlphaPurify（https://github.com/eliasswu/AlphaPurify）做速度机制剖析，其提速核心是：
1. 计算全下沉 Polars 表达式层，无 Python 逐行循环（`FactorAnalyzer.py:1324` 用 `group_by().agg(pl.corr(..., method="spearman"))`）；
2. 主进程写一次 Arrow IPC 临时文件，`Parallel(backend="loky", mmap_mode="r")` + `pa.memory_map` 只读共享，避免大 DataFrame 反复 pickle（`run_stats_parallel:2007`）；
3. 按「周期 × horizon」切 6 个无依赖任务并行；部分中性化按截面 `Parallel(n_jobs=-1)`。
- README 称「标准 i7 25 秒处理 400 万行」，**未实测**，且只对应 IC/分层确定性统计路径。

只读核对本项目 `research/zt_ml_tb/` 与相关脚本的环境与并行现状：
- `train.py:186`、`train.py:401/527/534`、`sim.py:835/910`、`zt_ml.py:153`：LightGBM 硬编码 `num_threads=8`；
- `fast_backtest.py:638`：`workers = min(os.cpu_count() or 1, 8)`，上限 8；
- `prod_export.py:88/93`：`n_jobs=-1` 无脑全核，不看内存与负载；
- 无 `psutil` / 可用内存 / 负载感知；多配置（多种子、多窗口、多标签、多 purge）实验为串行单配置试错。

单次 LightGBM 训练（`num_boost_round=800~1200` + `early_stopping(80)`）本身是分钟级，并非天级。历史多日返工的主要根源是评估口径修正（#1 purge 泄漏虚增 16.49pp、#2 成本吃掉 13.68pp、#19 T+1 可实现性），但「串行单配置 + 无环境自适应」确实是可优化的工程瓶颈。

## 评估目标（本 issue 只做评估与方案设计，不落地代码改动）

1. **多配置并行可行性**：梳理哪些实验配置可安全并行（多种子 / 多窗口 / 多标签 / 多 purge / 多特征集），任务粒度如何切分，单 worker 内存峰值与总内存占用如何估算，是否存在共享状态或写文件冲突。
2. **Arrow IPC + mmap + joblib loky 迁移评估**：是否值得引入 `pyarrow`/`joblib`；与现有 `build.py` / `train.py` / `sim.py` 的衔接点；相比直接 pickle 的量化收益与额外磁盘 I/O 成本；在 Windows 与 Linux 容器下的兼容差异（spawn vs fork、临时目录权限）。
3. **运行环境自动检测（重点）**：设计统一的环境探测模块，至少覆盖逻辑核 / 物理核、可用内存、当前 CPU 负载，据此动态决定 `n_jobs` 与 `num_threads`，并支持环境变量覆盖。需给出具体公式（例如每 worker 预留内存、保留系统余量、内存不足时降级），避免 `n_jobs=-1` 在内存紧张时 OOM，也避免 28 核机器上硬编码 `num_threads=8` 浪费算力。
4. **前置极速 IC 预筛可行性**：在 LightGBM 训练前用轻量截面 IC/RankIC 筛无效特征，减少无效训练轮次；需评估是否会引入前视或改变现有特征口径。
5. **风险清单**：任何并行化都不得改变标签、成本费率、purge/embargo、切分与评估口径；需明确哪些指标可作为加速前后一致性校验（同一配置串行 vs 并行结果应完全一致）。

## 明确不触动的边界

- **不涉及 issue #19 的阶段二 POS_CAP / 阶段三标签变体 A/B**；
- **不删 `ml_tb_paused`，不恢复研究循环，不动默认冠军**；
- 不改 `label_ret` / `target` / 真实费率（买 0.1125% / 卖 0.1625%）/ purge 逻辑；
- 本 issue 仅产出评估结论与方案，不提交代码改动；若评估通过，再另立 `[执行]` issue 落地。

## 验收输出

给出结构化评估结论：可行性判断、推荐方案、量化参数（worker 数公式 / 内存预留 / 预估加速比 / 适用机器范围）、一致性校验方法与风险清单。
