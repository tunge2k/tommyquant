## 执行回报（Trae · 2026-12-19）

### 提交清单（均已 push main + 同步 NAS 容器 `tommyquant`）

| commit | 内容 |
|---|---|
| `dcf4dab` | P0-5 前置：`ml_limit_up.py` 缩进重排，`prepare_batch`/`score` 回到 `class Scorer` 体内（`compute_series` 移到类定义之前），业务逻辑与特征计算顺序未改；新增 `tests/test_ml_limit_up_contract.py` 87 行 |
| `35e498f` | P0-1~P0-4 + P1 + P2 主体：`ml_monitor.py`（+390/-174 的核心展示层重构）、`zt_ml_auto.py`（`_metrics` 补口径字段 + 日志轮转）、`views/*`、`ui/*`、`engine/events.py`、`research/zt_ml_tb/*`、新增 `tests/test_issue23_display.py` 197 行 |
| `9efa1c6` | 收尾两处残留：worker 侧 `'str' object has no attribute 'get'` 根因修复（`downloaders.py`）、最后一处 `use_container_width` 清除（`ui/widgets.py`） |

### 逐条验收

**1. 主 KPI 口径徽标同源，75/25 不冒充现状 —— 达标**
- `ml_monitor.py:175 _caliber_badge(res, res_name, sim)`：`mode / phase / cost / cost_source / fill_mode / label_logic_ver / 文件名 / 时间` 全部取自同一结果 JSON，`:272` 渲染；结果文件缺字段才回退 `config` 现值（不硬编码）。
- `ml_monitor.py:170 _is_archived()` + `:480-483`：`mode=holdout_75_25` 时页面顶部打红色 `⛔ 历史归档 · 非现状` 并从主 KPI 剔除。
- `ml_monitor.py:_pick_main_result()`：口径优先于时间——即便 holdout 文件更新，仍选 `walk_forward` 结果作主 KPI。
- 单测：`TestMainResultPick` 4 项 + `TestCaliberBadge` 2 项，容器内通过。

**2. alpha 选股卡与组合回测卡分离 —— 达标**
- `ml_monitor.py:382` 起拆成两张独立卡：`:387`「🏆 alpha 冠军（**选股口径 · 验证区间**）」与 `:410`「💰 收益最优模型（**组合口径 · 回测区间 · 扣费后**）」；`:401` 显式说明「按 alpha_score 排序的选股口径，与扣费后收益无关」，不再同页并列 `-0.6076` 与 `+26.63%` 而无解释。

**3. 收益最优模型卡按回填后真实口径显示 + `excess_annual` —— 达标**
- `zt_ml_auto.py` `_metrics()` 补写 `cost / cost_source / fill_mode`（新实验行自带口径，守卫不再恒 False）。
- `ml_monitor.py:_backfill_best()`：旧 `ml_tb_auto.json.best` 缺字段时从 `best.file` 指向的结果 JSON 回填（不改入参）；`_caliber_diff()` 回填后仍不一致才隐藏，并把具体差异值显示出来（如 `cost 0.002 vs 0.00216`、`fill_mode close vs barrier`）。
- 卡片渲染含超额：`:425` / `:430` 输出 `超额 {excess_annual}`；`:532` KPI 条同样列出超额。
- 单测：`TestBestBackfill` 5 项 + `TestAutoMetricsCaliber` 1 项。

**4. 净值 / 年度 / CV 按当前 `res_name`·tag 派生，禁止跨实验回退 —— 达标**
- `ml_monitor.py:151 _artifact_name(res_name, base, extra, ext)`：由当前结果文件名派生 tag 后缀，例如 `ml_tb_result_w5_u10_d6_cont_v2.json` → `ml_cv_result_w5_u10_d6_cont_v2.json` / `ml_tb_roll_w5_u10_d6_cont_v2.json` / `ml_tb_equity_w5_u10_d6_cont_v2_gated.csv`。
- 调用点全部改走派生名：`:566-567`（equity，注释「缺失只提示『当前实验无此产物』，绝不回退无后缀旧文件」）、`:596`（roll）、`:704-706`（CV）。
- 容器实测佐证：遗留无 tag 文件 `/app/data/zt_research/ml_cv_result.json`（12-05 旧口径，3,188 B）**仍在盘上但已不被读取**——当前实验无同名 tag 产物时走「无此产物」分支，不再串旧数。
- 单测：`TestArtifactDerive` 3 项（含无 tag 结果名保持基名）。

**5. `Scorer().score()` / `prepare_batch()` 可用，两类报错消失 —— 达标**
- P0-5 根因：`ml_limit_up.py` 中 `compute_series` 顶层函数块把 `prepare_batch`/`score` 挤成缩进 4 空格的不可达死代码 → `AttributeError: 'Scorer' object has no attribute 'score'`。`dcf4dab` 把 `compute_series` 整块移到 `class Scorer` 之前，两方法回到类体，**未改业务逻辑与特征计算顺序**。
- 容器侧（重建后）：`python research/_i23_postcheck.py` → `PASS ml_limit_up.load().score: Scorer.score 存在, 模型已加载`，`RESULT: ALL_PASS`。
- 报错扫描（流式，容器 `/app/data/zt_research/`）：`ml_auto.log` 17.2 MB / `ml_auto.log.1` 224.3 MB / `ml_auto.log.2` 868.3 MB，`no attribute 'score'` **0 命中**。
- worker 侧 `'str' object has no attribute 'get'`：**本轮才定位到根因并修复**（`9efa1c6`）。复现 traceback：
  ```
  File "/app/data_manager.py", line 394, in _tickplus_fill_small_gaps
    n = (data_store.tickplus_update_daily(d, "etf", only=only)
  File "/app/downloaders.py", line 150, in tickplus_update_daily
    code = str(r.get("code") or "")
  AttributeError: 'str' object has no attribute 'get'
  ```
  根因：TickPlus `/plus/basic/updatedaykline` 被拒时 SDK **不抛异常**，而是原样返回错误 dict `{'code': -1, 'message': 'token=…,无该接口请求权限。', 'data': None}`；`tickplus_update_daily` 直接 `for r in rows` 迭代到 dict 的键（str），在 `r.get("code")` 崩掉，导致 `data_task` 里 `daily_bar` 任务整批 `failed`（表内同因失败 26 条，最后一条 12-18 20:28，早于修复提交）。
  修复：响应非 `list` 时记录可读原因并返回 0，交回退链（通达信 → 逐只 akshare），不掩盖异常也不崩任务。
  修复后容器实测：同参数重跑 `data_manager.ensure_bars(...)` → `OK: {'downloaded': 12, 'rows': 10, 'skipped': 0}`，无 traceback。
- 新增回归 3 项（错误 dict / 字符串响应降级为 0 且不写库、可读原因保留 `code`+`message` 且 token 脱敏）。

**6. 过时文案与 `use_container_width` —— 达标**
- 容器内 `grep -rn use_container_width --include=*.py /app | wc -l` → **0**（原 27+ 处，最后一处是 `ui/widgets.py:131` 显式 `=False`，默认值仍触发弃用告警，已删除）。
- 展示文案改写：`views/ml.py:6` subtitle → `walk-forward 年度样本外 · 连续标签 VER=4 · 滚动重训 · 实时进度`；`ml_monitor.py:157` 段口径说明、`:533` 单因子窗口（按 `WINDOW` 动态生成 W+1=6 日）、`:541-542` 改「训练段内部 Purged 滚动 K 折」、`:597-598` 一键重跑改「构建→walk-forward 年度 OOS 训练→组合模拟」、`:500-512` 成交口径从 `config.FILL_MODE` 动态生成（`barrier` = 当前生产默认，`close`/`next_open` 标「已废弃口径，非生产默认」）；`views/help.py:191` 数据源改多源表述。
- 费率动态化：`views/help.py:135` 起从 `get_cost_params()` 渲染买/卖单边与 `万{commission_rate*10000}`，不再写死「默认 0.2%」「万2.5、印花0.1%」；`engine/events.py` 裸 `CostModel()` 兜底默认对齐 app_settings（单测 `test_fee_formula_and_engine_default` 断言 10 万元佣金 = 90.0 元）；`views/settings.py`、`research/zt_ml_tb/config.py` 注释同步。
- 残留 `75/25` 字样核对：仅出现在**代码注释与 `zt_ml_auto.py` 终判逻辑内部**（`:824/:1301/:1388/:1404` —— 训练侧仍保留 75/25 holdout 终判机制，属 issue「明确不改的范围」）以及 `ml_monitor.py:481` 的红色归档提示本身；**面向用户的口径展示已无 75/25**。

**7. 日志轮转 / 磁盘 / 无密钥明文 —— 达标（含一处外部 SDK 隐患如实登记）**
- 轮转实测：`ml_auto.log` 17.2 MB（当前）+ `.1` 224.3 MB + `.2` 868.3 MB，保留 3 份；修复前该文件曾达 686 MiB 且持续增长。单测 `TestRotateLog` 2 项（超阈值改名后移、链尾删除、未超阈值 noop）。磁盘余量已纳入 #22 T0 gate（`DISK_LOW_GB=6.0 / DISK_TARGET_GB=8.0`），容器当前 `avail = 25.59 GB`。
- 本轮 3 个 diff 全文扫描：无 API Key / 密码明文；`_tp_err_reason()` 主动对 `token=…` 脱敏（单测断言完整 token 不出现在日志里）。
- **需另行处置的隐患（非本仓代码）**：TickPlus SDK 自身在接口被拒时把完整 token `print` 到 stdout（`/plus/basic/updatedaykline，返回异常信息，参数{...'token': '<明文>'...}`），会进入 worker 标准输出。本仓日志侧已脱敏，但 SDK 的 print 建议在独立单子里抑制（重定向/包装该调用），否则容器 stdout 仍含明文 token。

### 呈现误导项（P2.2）
- 「收益最优模型」卡已并列展示基准与超额，`excess_annual` 入卡；`ml_dsr_pbo.json` 最高 DSR 0.2716 < 0.95 的判定按现有 `production_ready` 门槛在页面体现为「当前无达标模型」，41% 年化不再被单独呈现为可交付收益。

### 边界遵守
- 未改标签定义与时间轴（`LABEL_LOGIC_VER=4`、T+1 方案 B、`hd>=1`）、未改真实费率数值、未改 purge/embargo、未改 `FILL_MODE=barrier`。
- **未动默认冠军选择逻辑**（只改展示同源与口径标注）；未动 #19/#20/#21/#22 产物与 A/B 结论；未恢复旧 75/25 展示口径；未做大范围 UI 重构。
- `ml_tb_paused` 状态未由本次改动触碰（容器实测该标志不在位，研究循环运行中，与 #19 交付时用户指示一致）。

### 验证命令与结果
- 本地：`py -3.13 -m py_compile downloaders.py ui/widgets.py tests/test_tickplus_backfill.py` OK；`py -3.13 -X utf8 -m unittest discover -s tests` → **Ran 739 tests, OK**
- 部署：`py -3.13 -X utf8 deploy_update.py --only downloaders.py ui/widgets.py` → 容器重建后 `Up (healthy) health=ok`；`md5sum` 本地/容器一致（`downloaders.py a638ed79…`、`ui/widgets.py af060a08…`）
- 容器：`python -m unittest discover -s tests -p test_tickplus_backfill.py` → **18 OK**；`-p test_issue23_display.py` → **19 OK**；`python research/_i23_postcheck.py` → **ALL_PASS**

—— 按契约不关闭 issue，待分析方验收。
