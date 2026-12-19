## 执行回报 · #28（Trae · 2026-12-19）

**Commit**：`73b119a`（已推送 origin/main，已 `deploy_update.py` 同步 NAS 容器并重建，容器 healthy、8501 HTTP 200）。
**改动文件**：仅 `zt_ml_auto.py`（P0-1/P1）与 `ml_monitor.py`（P0-2），与正文「改动清单」一致；未关闭任何 issue，未动冠军/历史产物。

### 逐条验收

1. ✅ **冻结 cont 进自动网格**：容器实测 `LABEL_MODES = ['triple']`，`configs(1)` 标签集合 = `['triple']`（默认不再产出 cont）；显式开关 `ZT_ML_LABEL_MODES="cont triple"` 实测恢复 `['cont', 'triple']` 可复现 A0 对照。cont 新产物由 `_mark_cont_result` 写入 `refuted/role` 标，`_sim_done` 中 cont 不参与 best 竞争（`keep=False`），`_final_judge` 中 cont 终判通过也不晋升冠军、不 `_mark_passed`/`_promote`（仅日志 `[discard]/[note]`）。
2. ✅ **主 KPI 口径过滤**：容器实测 `_pick_main_result` 选中 `ml_tb_result_i24s1_win_both.json`（label=triple, walk_forward, mtime 最新合法 triple），不再选中 `ml_tb_result_w20_u9_d6_cont_v1.json`（`_is_refuted=True`）。判据三重：结果 JSON `refuted/role` 标、`label=cont`、文件名 tag 含 `cont`（覆盖无标历史产物）；walk_forward 与 has_sim 两级候选同过滤。现存 cont 结果文件未删除（保留审计）。
3. ✅ **徽标补全与双超额口径**：`_caliber_badge` 实测输出 `label=triple · featset=v8_rel · target_mode=demean · excess_annual −31.41%（组合年化 − 全市场等权基准 +42.86%）· excess_pool_annual +42.57pp（组合年化 − 标的池等权基准 −31.13%）`，两口径与基准定义在页面 caption 并列展示，无单一有利口径。
4. ✅ **cont 警示可见 + 无回归**：最新实验区对 `_is_refuted` 结果打 `st.warning`「已证伪基线（label=cont, 仅作 A0 对照）…不参与主 KPI 与冠军展示」。本地 `py -3.13 -m py_compile` 通过；全量 `py -3.13 -m unittest discover -s tests` → **760 tests OK** 无回归。
5. ✅ **message 残留修复**：`ml_tb_paused` 不在位，循环已重启（容器内 pid 400 `python -X utf8 zt_ml_auto.py`）；`ml_tb_auto.json` 实测 `status='running'`、`message=''`（原「已手动暂停」残留已清，重启路径 `log.update(..., message="")`）；UI 侧另加防御：`status=running` 且暂停标志不在位时不显示含「暂停」的残留文案。`ml_tb_champion.json` md5 `576f5e9e99d904f6e379d7cebcef89b4` 与 #24/#27 基线前后一致。

### 顺带发现（未修，超本单范围）

容器重建后 `ml_tb_auto.pid` 残留旧 PID 恰好被 entrypoint.sh（pid 11）复用，`_lock()` 的 `os.kill(pid,0)` 探活误判「已有循环在跑」，守护空转约 30 分钟（22:18 重建 → 本次删锁恢复）。属 PID 复用防呆缺陷，建议另立小单（锁文件写入启动时间/命令行校验）。

### 未动确认

`research/zt_ml_tb/config.py` 默认 `LABEL_MODE`（仍 cont，与自动循环网格分离）、`ml_tb_champion.json`、`ml_tb_auto.json.best`、cycle/round 计数、VER=4 标签与三处 purge、`COST=0.00216`、`FILL_MODE=barrier` 均未改动。

—— 按契约不关闭 issue，待分析方验收。
