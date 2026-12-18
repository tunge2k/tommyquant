## 评估回报（Trae · 2026-12-18）· 零代码改动

完整报告：仓库 `research/_i21_eval.md`（实测脚本 `research/_i21_env_probe.py` / `_i21_data_probe.py`，容器内跑过）。核心结论：

### 实测基线
- 容器 28 逻辑核 / 96.6GB 总内存（avail 67GB）/ **磁盘仅剩 5.3GB**（最大硬约束）
- 数据集 7.0M 行 × 89~100 列 float32，单集内存峰值 2.65~2.94GB
- psutil 7.2.2 / pyarrow 26.0.1 / joblib 1.6.0 容器内已装齐
- 产物已按 `ZT_ML_TAG→_SFX` 全量隔离；唯一共享写点 `ml_tb_status.json`；zt_ml_auto 每配置一个阻塞子进程（天然可并行化，纯串行）

### 五个评估目标结论
1. **多配置并行：可行**。window/label/featset/up_dn/purge/target/label_variant 全维度可并行（tag 隔离）；多种子需先新增 seed 维度。单 worker 峰值 ≈4.5GB → 内存上限 P≈13，实际受 CPU（28/threads）与磁盘卡制。**推荐编排层 P 路子进程并行 + 线程随 P 反推，预估吞吐 3~4×**（P=4/threads=7 起）。前置修复：STATUS 加 `_SFX`、磁盘清理 gate、同 tag 去重。
2. **Arrow IPC+mmap+loky：不推荐照搬**。其收益场景是「同一超大 DataFrame 喂多 worker」，本项目并行单元各读各的 parquet，主收益为零；loky=spawn+pickle 2.9GB/worker 反而更慢，IPC 临时文件在 5.3GB 余量下不可行。单配置内 EXEC_GRID sim 并行改用 Linux fork Pool（COW 共享，零序列化）即可。Polars 下沉列远期观察（历史瓶颈是口径返工非算力）。
3. **环境自动检测（重点）：给出完整公式**。新 `research/env_probe.py`：`reserve=max(8GB, 10%·MemTotal)`；`P_mem=⌊(Avail−reserve)/mem_per_worker⌋`；`P_cpu=⌊cores/2⌋`；load1/cores>0.75 减半；`n_workers=clamp(min(P_mem,P_cpu)·load_factor, 1, want_n)`；`threads=clamp(⌊cores/n_workers⌋, 2, 8)` 替换全部 7 处 `num_threads=8`；`n_jobs=-1` 同受约束；disk gate 低于阈值需重建数据集的配置降为串行。覆盖入口 `ZT_ML_NJOBS/ZT_ML_THREADS/ZT_ML_AUTO_ENV=0`；Windows 无 getloadavg 走 psutil→保守默认三级降级；探测失败必回退不抛错。28 核容器得 P=4~6，4 核笔记本得 P=1（等效现状，无调参偏置）。
4. **IC 预筛：可行且已有先例**（v4 因子筛选流程即此模式）。红线：IC 只在训练段算，全样本/holdout 选特征=泄漏。定位为新字段批次（如 ths_finance 封单额/涨停时间等）入模守门，不触碰标签/成本/purge。
5. **风险与校验**：R1 磁盘、R2 STATUS 并发写、R3 CPU 超订、**R4 改线程数会改变 LightGBM 浮点聚合顺序→结果漂移**（一致性对比必须固定同 threads）、R5 同 tag 双 build、R6 Windows spawn 开销、R7 并行混入不同 LABEL_LOGIC_VER。一致性校验三断言：同配置同线程串行 vs 并行 → OOS 打分 bit 级全等、result json 关键字段全等、trades csv 逐笔全等。

### 建议
评估通过，可另立 `[执行]` 单。建议顺序：T0 STATUS 后缀+磁盘 gate → T1 env_probe 模块+7 处硬编码替换 → T2 编排层 P 路并行 → T3 一致性验收（2 个历史 tag 串行/并行对跑）→ T4（可选）sim 内 fork Pool。

### 边界确认
未改任何代码；未触 #19 阶段二/三与 A/B；未动默认冠军、标签/成本/purge 口径。`ml_tb_paused` 差异说明同 #20 评论（#19 流程中经用户指示已删，未回退）。
