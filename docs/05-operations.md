# 05 · 部署与运维

> 文档基线：2026-11-17
> 配套阅读：[02-architecture.md](./02-architecture.md) 第 1、10 节。

---

## 1. 部署形态

| 形态 | 用途 | 入口 |
|---|---|---|
| 本地 Python | 开发联调 | `py -3.13 -m streamlit run streamlit_app.py` |
| 本地 Docker | 验证镜像 | `docker compose up -d --build` |
| NAS（生产） | 日常使用 | `http://<NAS_IP>:8501`（地址写在 `nas_conf.py`，不入库） |

生产事实：

- 容器名 `tommyquant`，镜像 `tommyquant:latest`。
- 远端目录 `/volume1/docker/limit-up-hunter`。
- 端口 `8501:8501`；`restart: unless-stopped`；healthcheck 访问 `/_stcore/health`。
- 卷：`./data:/app/data`（SQLite）、`./cache:/app/cache`（因子矩阵/CSV）。
- 容器 DNS：`223.5.5.5`、`119.29.29.29`、`8.8.8.8`。

---

## 2. 部署步骤

### 2.1 本地 Docker

```powershell
docker compose up -d --build
# 打开 http://localhost:8501
docker compose down          # 停止（保留数据卷）
```

### 2.2 NAS 增量部署

```powershell
# 上传改动文件 → 远端重建容器 → 轮询健康检查
py -3.13 deploy_update.py

# 只检查，不部署
py -3.13 deploy_update.py --check
```

`deploy_update.py` 上传的文件清单：`streamlit_app.py`、`backtest_engine.py`、`fast_backtest.py`、`data_store.py`、`data_manager.py`、`news_fetcher.py`、`update_worker.py`、`doh_patch.py`、`entrypoint.sh`、`Dockerfile`、`docker-compose.yml`、`requirements.txt`、`.streamlit/config.toml`。

注意：

- 新增文件必须同步加入 `FILES` 列表，否则容器里缺失。
- `deploy_to_nas.py` 是更早的全量部署脚本，`push_run.py` 是临时远端执行脚本；三者功能重叠（见 03 的 TD-04）。

### 2.3 首次启动行为

1. `data_store.init_db()` 幂等建表；
2. Worker 回填 `data_coverage`（旧库升级时）；
3. 库为空 → `bootstrap()`：全部 A 股 + 全部 ETF（2020 至今）+ 4 个季度财务；
4. 库非空但数据落后最近交易日 → 启动即补一次；
5. 后台线程预热仪表盘回测与全球市场数据。

---

## 3. 环境变量

| 变量 | 代码默认 | compose 值 | 说明 |
|---|---|---|---|
| `AUTO_DOWNLOAD_COUNT` | `0` | `0` | `0` = 全量自举；正数 = 限制股票数量 |
| `CLOSE_HOUR` | `15` | `15` | 盘后补全小时 |
| `CLOSE_MINUTE` | `35` | `35` | 盘后补全分钟 |
| `RT_FAST_INTERVAL_SEC` | `3` | `3` | 快频实时快照入库间隔（秒，走 rt_feed 多源） |
| `RT_INTERVAL_SEC` | `5` | `10` | 快频链路连续失败降级后的实时快照间隔（秒） |
| `PAPER_INTERVAL_SEC` | `60` | `15` | 模拟交易推进间隔（秒） |
| `GM_INTERVAL_SEC` | `5` | 未设置（=5） | 交易时段全球市场刷新间隔 |
| `GM_INTERVAL_IDLE` | `300` | 未设置（=300） | 非交易时段全球市场刷新间隔 |
| `NEWS_INTERVAL_MIN` | `120` | `120` | 新闻抓取间隔（分钟） |
| `CHECK_INTERVAL` | `5` | `5` | Worker 主循环间隔（秒） |
| `FUNDAMENTAL_WEEKDAY` | `4` | `4` | 每周几刷新财务（4 = 周五） |
| `TZ` | — | `Asia/Shanghai` | 容器时区 |
| `PYTHONUNBUFFERED` | — | `1` | 日志即时输出 |

约定：新增变量必须同时更新本表、`docker-compose.yml`、`Dockerfile`（如有默认值）。

> 代码中全球市场刷新注释写“交易时段 30 秒”，实际读取 `GM_INTERVAL_SEC`（默认 5 秒）。以变量为准。

---

## 4. Worker 时间线

| 触发 | 动作 | 说明 |
|---|---|---|
| 启动 | 建表、覆盖索引回填 | 幂等 |
| 启动（空库） | 全量自举 A 股 + ETF + 财务 | 耗时长，期间界面可打开但数据不全 |
| 启动（数据落后） | 立即盘后补全一次 | 如容器在盘后重启 |
| 启动（后台线程） | 预热仪表盘回测、刷新全球市场 | 不阻塞主循环 |
| 交易时段每 `RT_FAST_INTERVAL_SEC` | 最新选股持仓的实时快照入库 | 独立 `_rt_loop` 线程计时（不受 `CHECK_INTERVAL` 量化）；rt_feed 多源（腾讯主 + 新浪备） |
| 快频链路连续失败 ≥3 次 | 降级到旧链路并按 `RT_INTERVAL_SEC` 降频 | 恢复后自动切回快频 |
| 交易时段每 `PAPER_INTERVAL_SEC` | 模拟交易账户推进一轮 | 网格/调仓用实时价判定；日线信号策略按最近已完成日线推进 |
| 交易日 ≥ 15:35 | 补当日 K 线 + 新闻 + 因子预热 | 每天一次 |
| 周五盘后 | 额外刷新财务季报 | `FUNDAMENTAL_WEEKDAY` |
| 每 `NEWS_INTERVAL_MIN` | 多源新闻抓取 | 含翻译与去重 |
| 交易时段每 `GM_INTERVAL_SEC` | 全球市场刷新 | 默认 5 秒 |
| 非交易时段每 `GM_INTERVAL_IDLE` | 全球市场刷新 | 默认 300 秒 |
| 每 `CHECK_INTERVAL` | 消费一个 `data_task` | 策略触发的补数 |

### 4.1 数据链修复（2026-12-05）

| 问题 | 修复 | 影响面 |
|---|---|---|
| ETF 大额现金分红被「份额折算 + 分红复权」算两遍（512690 除息日假涨 +57%） | `add_factors` 改为**先分红后折算**（分红在原始价上算，折算只处理残差跳变） | 全部 ETF 因子；`FEAT_CACHE_VERSION` 升到 7 自动失效旧缓存 |
| 新股/快照标的只有 1 根 K 线，被 `plan_bars` 当上市日，历史永不补 | 首根 K 线仅在行数 ≥ `_MIN_BARS_FOR_LISTING=5` 时才作为起点 | 股票池补数 |
| `_filter_missing_bars` 用跨标的日期并集，批量补数成批漏写 | 去重键改为 `(symbol, date)` | 掘金/批量补数 |
| 15:35:00~15:59 触发时被判定「未收盘」，日线永久滞后一天；盘中重启占位当日任务 | `after_close_sync` 判定改 `>=`；启动补偿未覆盖当日时撤销 `last_close_date` 占位 | 每日日线 |

---

## 5. 数据源与网络

| 数据 | 来源 | 代理 |
|---|---|---|
| A 股/ETF 日线 | akshare → 新浪财经（前复权） | 不使用 |
| 实时行情（页面） | 浏览器直连东财 `push2` | 不使用 |
| 实时快照（入库） | rt_feed 多源：腾讯 `qt.gtimg.cn` 主源 → 新浪 `hq.sinajs.cn` 备源 | 不使用 |
| 券商行情（备选，未接入） | 迅投 xtquant（QMT 国金定制版/光大标准版）/ PTrade PTQuant —— 需券商开通权限，见 5.1 | 不使用 |
| 财务季报 | akshare 财务接口 | 不使用 |
| 分红历史 | `stock_fhps_em` | 不使用 |
| 全球指数/商品/汇率 | akshare 多接口候选回退 | 不使用 |
| 境内新闻 | 东财/同花顺/财联社/新浪 | 不使用 |
| 境外新闻 | 公开 RSS | 代理可配 |
| ETF 资金流/规模份额/两融/溢价 | 华泰柏瑞 ESA（`htbr_source.py` + `vendor/htbr`） | 不使用（内网可达） |
| 沪市 ETF 份额 + 单位净值 | 上交所/东财公开接口（`exchange_source.py`） | 不使用 |
| ETF 跟踪指数 PE/PB 历史 | 蛋卷基金公开接口（`danjuan_source.py`） | 不使用 |
| A 股/ETF 日线（主源） | 掘金量化云端 gRPC（`gm_source.py`） | 不使用 |
| ETF 分红 / 复权因子 | 掘金量化云端 gRPC（`gm_source.py`） | 不使用 |

**实时行情快频源**（2026-12 接入，`rt_feed.py`，替换原「新浪直连」单源方案）：

- 背景：免费通道没有可用的 WebSocket 推送（雪球/东财/网易/腾讯 WS 端点均实测不可用，新浪 L2 WS 需付费），因此免费形态只能是**多源批量拉取 + 秒级刷新**，语义上等价于推送。
- 主源：腾讯 `https://qt.gtimg.cn/q=sh600000,sz000001,...`（GBK、无需 Referer、实测 8 只 160ms / 100 只 260ms，单批 100 只切分）。
- 备源：新浪 `https://hq.sinajs.cn/list=...`（GBK、需 Referer、单批 200 只切分）。
- 字段布局（腾讯实测 88 段）：`idx1` 名称 / `idx3` 现价 / `idx4` 昨收 / `idx5` 今开 / `idx6` 成交量(手) / `idx30` 时间 / `idx32` 涨跌幅% / `idx33` 最高 / `idx34` 最低 / `idx35` "价/量/额" / `idx37` 成交额(万元) / `idx38` 换手率%。
- 单位归一：所有源统一输出 `volume` = 股、`amount` = 元（腾讯成交量 ×100、成交额取 idx35 第三段，缺失时用 idx37 ×10000）。
- **时间戳以本地到达时间为准**：上游时间语义不一致（腾讯是快照时间，新浪是最后成交时间且午休停更），新鲜度一律用本地落库时间判定。
- 熔断降级：主源连续失败 3 次 → 冷却 60 秒直接走备源；冷却结束回到主源试探，成功即复位。快频链路在 worker 侧连续失败 ≥3 次则整体降级到旧链路并按 `RT_INTERVAL_SEC` 降频。
- 快照表保留期：`realtime_quote` 按 `ts` 累积，快频采集下每天可增十万行（15 只标的 × 3s ≈ 4.3 万行/交易日），盘后由 `data_store.cleanup_realtime(keep_days=2)` 只保留近两日。
- 调度位置：实时快照由 `update_worker` 的独立 `_rt_loop` 线程计时（**不放主循环**，否则节拍会被 `CHECK_INTERVAL=5s` 量化，3s 目标达不到）。
- 兼容性：`paper_trading.MAX_SNAPSHOT_AGE_SEC = 90` 不变（快照年龄比原先更短，更不容易被判过期）。

### 5.0 掘金量化数据源（2026-12 接入，作为**日线主数据源**）

**为什么能在容器里跑**：掘金官方 SDK 要求与 Windows 终端通信，但实测终端日志
`~/.goldminer3/logs/<ts>/ds-proxy.log` 显示「服务 ds-history-rpc 解析地址为 47.106.123.34:7521」
—— **历史数据服务在云端，终端只是转发器**。因此容器内直接以 h2c gRPC 调用云端即可，
**不依赖 Windows 终端或任何其他设备**。

- 凭据：`GM_TOKEN`，存 `.env`（本地，不入库）→ compose `environment` 注入容器；远端 NAS `.env` 权限 `0600`。
- 地址：`GM_HOSTS`（默认 `47.106.123.34:7521,112.74.194.96:7071`），主备自动切换。
- 其它配置：`GM_ENABLED`（0 = 一键关闭）、`GM_CONCURRENCY`（默认 16）、`GM_TIMEOUT`（默认 30 秒）。
- 鉴权头必须严格为 `authorization: bearer <token>`（**header 名与 `bearer` 前缀都小写**）；
  大写 `Bearer` / 无前缀 / 大写 `Authorization` 都会被拒（`Bad authorization string`）。
- 复权口径：**个股 `adjust=1`（前复权）、ETF `adjust=0`（不复权）** —— 对 ETF 用前复权会破坏既有回测口径。
- 时间戳：掘金 epoch 对应北京时间 00:00 → `epoch + 8h` 转日期。
- 降级链：掘金 → TickPlus → 通达信官网盘后包 → akshare 逐只。掘金不可用时数据不中断，只是变慢。
- 安全：token 只走环境变量；日志经 `_mask()` 脱敏（服务端鉴权失败会回显 token）；不进 git、不进镜像。

**故障处置**：若掘金云端地址或协议变更 → 改 `.env` 里的 `GM_HOSTS`（必要时同步到 NAS `.env`）并重启容器即可，
无需改代码；若 token 失效 → 换 `GM_TOKEN`。两者任一失效都不影响系统运行（自动降级）。

**已知边界**：非官方内部通道，无 SLA 与配额承诺；日线批量 `symbols` 请求服务端会丢标的，
故日线采用「单标的 + 16 并发」（分红批量 `GetDividendsSnapshot` 实测无截断，可一次全量）。
份额折算校验已上线（2026-12-03）：`gm_split_check()` 用掘金权威 `share_ratio` 事件比对启发式
`_adjust_fund_splits` 的 0.80/1.25 阈值，告警落 `gm_split_alert` 表并在数据管理页展示；
**推断逻辑本身未改**。`gm_adj_factor` 仍只做数据留存（时序化见 TODO P2-5）。

### 5.1 券商行情源调研结论（2026-12-02）

结论先行：**免费多源方案已足够，券商推送源暂不接入**，但保留探针脚本以便后续随时验证。

**为什么免费源够用**

本项目策略是「日线信号 + 4% 价格触发」，对秒级延迟不敏感。免费源实测 100 只 260ms、3 秒刷新，最坏延迟 < 200ms；而券商推送源按官方文档「订阅后延迟一般大于 3 秒」，**相对免费源并无延迟优势**。券商源真正的价值只在十档深度、加权均价等免费源拿不到的字段，以及不占外网请求。**除非要做 tick 级策略，否则不值得为此维护 Windows↔NAS 跨机桥接。**

**免费通道没有可用的 WebSocket 推送**（实测穷举，5 类源多个端点全部失败）：

| 源 | 端点 | 结果 |
|---|---|---|
| 雪球 | `xq-quote-ws.xueqiu.com` | DoH 复核返回 NXDOMAIN，域名已下线 |
| 网易 | `api.money.126.net/data/feed/...` | DNS 无此域名，直连 IP 返回 403，接口已废弃 |
| 东财 | `wss://push2.eastmoney.com/api/qt/stock/get` 等 4 个 | InvalidMessage / 404 / 域名无法解析 |
| 腾讯 | `wss://proxy.finance.qq.com/.../wsgtimg/quote` | HTTP 200 普通页面，非 WS 握手 |
| 新浪 | `wss://hq.sinajs.cn/wskt` | HTTP 403，需付费 L2 token |

**券商源现状**

本机存在**两套** QMT 与一套 PTrade，均已实测：

| 项 | PTrade（国金 UAT） | QMT-国金定制版 `D:\国金QMT交易端模拟` | QMT-光大标准版 `D:\光大证券金阳光QMT实盘` |
|---|---|---|---|
| SDK | `PTradeQuantCore.pyd`（cp37） | `xtquant` | `xtquant`（同一套） |
| 客户端连接 | ZeroMQ 进程内通信 | 本地服务端口 | 本地服务端口 |
| 通道连通性 | ✅ T2 柜台 `180.169.107.19:8907` TCP 可达，日志「连接到柜台成功」 | ✅ 客户端已连券商行情服务器（`43.242.96.162`/`81.69.152.51`/`180.169.107.19`） | 目录内 `config/xtquoterconfig.xml` 已含券商服务器配置 |
| 极简组件 | — | `bin.x64` 下有 `XtMiniQmt.exe`/`miniquote.exe`/`minibroker.exe` | 同左，组件齐全 |
| 行情服务端口 | — | ❌ 国金 `config/xtdata.ini` 写 `58670`，标准模式登录后不监听；`58610`/`64000` 同样不监听 | ❌ `userdata_mini` 尚未生成，`config/xtdata.ini` 不存在 |
| 唯一监听端口 | — | `51314` = `server_tradecom_ai`（交易通道），协议与 xtquant 不匹配 | 无（客户端未启动） |
| 实测结果 | 客户端未完成登录时 `get_engine()` 阻塞；柜台返回「请求数据为空」 | `XtQuantTrader(userdata_mini, session).connect()` → **rc = -1** | 同 rc = -1 |
| 阻塞原因 | 客户端登录未完成会自行退出，需人工在 GUI 登录 | 登录框疑似裁掉【极简模式】入口：`LoginDialog.dll` 中「极简」中文串搜不到，但 `CLoginDialog::slot_startMini`/`setMiniLoginFuc` 代码与 `m_nMiniPython` 权限位仍在 | 同上（整个安装目录搜不到「极简」中文字符）；**需登录一次后看 `userdata_mini` 是否生成**才能最终判定 |
| 结论 | 需人工登录后用探针再测 | 需**券商开通极简模式/MiniQMT 权限**（本地无法绕过） | 同左，待登录验证 |

**xtquant 独立 datacenter 的可行性（不依赖 QMT 客户端）**

`xtquant.xtdatacenter` 自带本地服务能力（默认端口 58610），理论上可脱开客户端取数。实测：

- `xtdatacenter.init(start_local_service=True)` → 抛 `ConnectionError`，状态为 **「登录失败, server only support xt user mode.」**
- 逐台服务器（`115.231.218.73`、`119.147.202.41`、`43.242.96.162` 等）全部拒绝
- 即：迅投行情服务器只接受 **xt 账号体系（xt user mode）** 鉴权，券商定制客户端的登录态无法复用。**除非注册 xt 账号，否则这条免费通道也不通。**

**替代方案**：QMT 客户端内置「模型研究」可在客户端内跑策略（`bin.x64\mpython\`，内置 Python 3.6），行情由 QMT 内供，零延迟也不用跨机桥接。代价是策略要用 QMT 内置运行时重写，不能用现有 pandas/vectorbt 栈。

**探针脚本**（`tools/`，Windows 侧工具，**不属于 NAS 容器运行时文件**，未加入 `deploy_update.py` 的 FILES 列表）：

| 脚本 | 用途 | 运行方式 |
|---|---|---|
| `tools/ptrade_probe.py` | PTrade 主推延迟 / UAT 行情真实性 / 十档字段 | `"d:\gjzq\ptrade_UAT\Libs\Python\Libs\Python\python3\python.exe" tools\ptrade_probe.py --compare` |
| `tools/qmt_probe.py` | 同上，走 xtquant 路线；自动遍历两套 QMT 的 `userdata_mini`/`userdata` 依次试连 | `py -3.13 tools\qmt_probe.py --compare` |

两者都是**一次性探针**（客户端登录成功后跑一遍拿结论），不是常驻服务；全程只调行情接口，不碰 `order`/`async_order`/`cancel_order`，也不需要账号密码（鉴权由已登录客户端负责）。

踩过的坑（都已在脚本里处理）：

- **PTradeQuantCore 是 cp37 原生扩展**，必须用 PTrade 自带解释器；系统 Python 3.13 加载不了。
- **`Libs\Python\python3.exe` 是外层启动器**，连 `-c "print('hello')"` 都会挂起；真正能跑的是 `Libs\Python\Libs\Python\python3\python.exe`（3.7.6）。
- **自带 `python37._pth` 里的 `..\api` 解析成 `...\python3\Api`**（Windows 大小写不敏感命中不到真实目录），必须显式 `sys.path.insert(0, r"d:\gjzq\ptrade_UAT\Libs\Python\api")`。
- **`get_engine()`/`stocks_subscribe()`/`get_snapshot()` 在柜台未就绪时无限阻塞**（内置 90 秒重试循环），必须放子线程限时等待，否则脚本挂死。
- **xtquant 官方支持 3.6~3.12，但当前安装的 250807 已带 cp313 原生扩展**（`xtpythonclient.cp313-win_amd64.pyd`），Python 3.13 可正常导入并返回 rc=-1（此前「3.13 报模块缺失」的结论不成立，已修正）。
- **xtquant 找服务靠 `~/.xtquant/*/xtdata.cfg` 扫描 + 58610 默认端口**，不是靠 `userdata_mini` 里的配置；所以「端口不监听」= 极简服务没起 = 客户端没以极简模式登录。
- **`XtMiniQmt.exe` 不能独立运行**：`bin.x64` 下有该 exe，但单独启动后不写 `userdata_mini/log`、不监听任何端口，秒退（依赖主程序下发登录态与配置）。

**华泰柏瑞 ETF 数据源**（2026-11 接入，作为增强数据源，不替换行情主链路）：
- 凭据：`secrets/credentials.json`（宿主机，`0600`）→ 只读挂载到容器 `/root/.htbr`；不进 git、不进镜像。
- 配额：每日 500 次，本地硬闸 450 次（`app_settings['htbr_calls_YYYYMMDD']`）；调用间隔 ≥3 秒。
- 任务：盘后 `ensure_etf_extras()` 依次拉取全市场资金流（1 次）→ 池内每只的日行情/资金报表/两融（3 次）→ 持仓估值（每月 1 次）。
- 池子：近 30 日选股记录中的 ETF ∪ 近 90 日动量前 60（`top_n` 可调）。
- 落库：`etf_meta` / `etf_quote_ext` / `etf_capital` / `etf_margin` / `etf_market_flow` / `etf_valuation`，金额统一「元」、份额统一「份」。
- 降级：无凭据/网关不可达/配额耗尽时任务跳过或终止，不影响行情同步与策略运行；数据管理页显示「今日已用 x/500」。
- **历史回补**（可选任务，按配额剩余推进）：
  - `dataset="etf_flow_backfill"`：全市场资金流，按自然年切窗，约 1 次/年（2020~2026 共 7 次），已完成。
  - `dataset="etf_backfill"`：池内标的溢价率/资金流，按年 × 2 次/标的；默认合并「当前动量池 ∪ 历史 ETF 回测交易过的标的」，`max_calls` 默认 380，未完成次日继续。仅需溢价率时传 `with_capital=false`（1 次/标的/年）。
  - 经验值：42 只标的 × 5 年 ≈ 210 次调用，约 11 分钟。
- **重要口径**：盘后 `ensure_etf_extras` 本身约 180 次/日，剩余配额才可用于回补；两者叠加不可超过 450。

**交易所官方 ETF 份额**（2026-11 接入，`exchange_source.py`，免 Key、免配额）：

- 上交所 `query.sse.com.cn`：`STAT_DATE` 任意历史日，单次返回当日全市场（2020 年约 170 只、2026 年约 925 只），字段 `TOT_VOL` 为万份，落库转「份」。
- 深交所只有当日规模快照、没有份额，因此本链路**只覆盖沪市**；深市继续由华泰柏瑞提供。
- 东财 `api.fund.eastmoney.com/f10/lsjz`：单位净值历史，用于本地计算 `溢价率 = 收盘价/净值 − 1`（仅补华泰柏瑞缺失的日期，QDII 净值滞后 T-1/T-2 需注意）。
- 任务：
  - 盘后自动 `ensure_etf_shares()`：当日 1 次调用；
  - `dataset="etf_share_backfill"`：按交易日回补份额，`max_days` 默认 250（约 250 次调用 / 5 分钟），已覆盖日期自动跳过；
  - `dataset="etf_nav_backfill"`：按标的回补净值，`max_symbols` 默认 60（每只约 8 页）。
- 开关：环境变量 `ETF_OFFICIAL_ENABLED=0` 可整体关闭；接口失败只记日志，不影响行情与策略。
- 因子优先级：资金流以官方份额为准（覆盖华泰柏瑞），溢价率以华泰柏瑞实测值为准（官方口径仅兜底）。

**蛋卷指数估值（2026-11 接入，`danjuan_source.py`，免 Key、免配额）**：

- 用途：给 ETF 调仓策略的 `pe_ttm / pb / pe_pct / pb_pct` 排序指标提供数据（**跟踪指数口径**，非 ETF 净值）。
- 接口：`index_eva/dj`（63 个可估值指数清单）、`detail/{code}`、`pe_history|pb_history/{code}?day=all`（周频，2016-11 起）。
- 任务：盘后 `ensure_etf_index_valuation()`；**6 天内同步过会自动跳过**（周频数据，避免每日重复 74 次请求）。
- 落库：`etf_index_map`（ETF→指数，按名称精确匹配 + 别名，可人工覆盖）、`etf_index_val`（按 ETF 展开的 PE/PB 周频序列）。
- 实测：1680 只 ETF 中 252 只可映射（37 个指数），外盘池覆盖 51%、全池 23%；无映射的 ETF 不参与估值类指标排序。
- 数据管理页「⚡ 立即补全缺失数据」在估值表为空或 ≥7 天未更新时会顺带创建 `dataset="etf_index_val"` 任务。

代理模式（设置页）：

- `auto`（默认）：境内域名直连，境外走代理；
- `always`：全部走代理；
- `off`：全部直连。

代理探测失败时，本轮境外源自动降级直连，避免逐源超时。

DNS：容器 DNS + `doh_patch` 兜底；若 NAS 劫持 UDP 53，DoH 会接管解析。

---

## 6. 存储与备份

### 6.1 数据资产

| 路径 | 内容 | 是否可重建 |
|---|---|---|
| `data/stock.db` | 全部业务数据 | 可重建，但耗时长（全量下载 + 财务） |
| `data/feat_cache.pkl` | 因子缓存 | 可删除，自动重算 |
| `data/feat_cache.pkl.meta` | 因子缓存旁车（指纹/版本，几十字节） | 可删除，随下次写缓存重建 |
| `data/feat_cache.pkl.lock` | 跨进程重算锁（flock） | 可删除 |
| `cache/factor_matrix/` | 选股矩阵缓存 | 可删除，自动重算 |
| `cache/*.csv` | 旧版 CSV 兼容 | 可删除 |

### 6.1.1 因子缓存加载与重算（2026-11-28）

`feat_cache.pkl` 约 1.2GB / 6476 标的。冷读磁盘约 6~9 秒；指纹不一致时重算
（`load_all_bars` 约 38s + `compute_factors` 约 97s）约 2 分钟。为避免页面长时间卡在
「加载行情与因子」，加载链路做了四件事：

1. **进程 memo**：同指纹只加载一次；后台 watcher 在开机阶段预热。
2. **指纹稳定期**（`FEAT_SETTLE_SEC`，默认 90s）：盘后补全会持续写入当日 K 线，指纹每隔
   几十秒就变。watcher 只在指纹稳定 90s 后才重算，避免「算一次还没算完数据又变了」的无效重算。
3. **跨进程单飞**（`feat_cache.pkl.lock` + `flock`）：worker 与 streamlit 是两个进程，
   同一时刻只允许一个进程重算，另一个等锁后直接读对方写好的缓存，不重复烧 CPU/内存。
4. **旁车 meta** + **数据更新期复用旧因子**：`feat_cache.pkl.meta` 只存指纹/版本，判断缓存
   是否最新无需读 1.2GB；数据正在更新或后台正在重算时，页面复用最近一次已算好的因子并提示
   「行情数据正在更新」，不再阻塞 2 分钟。

排查：页面提示「行情数据正在更新」属正常状态，更新完成后刷新即可；若长时间不消失，看
`docker logs tommyquant | grep 因子缓存预热` 与 `data/feat_cache.pkl.meta` 的 `fingerprint`
是否等于当前数据指纹。

### 6.2 备份

推荐在 NAS 上停容器后复制，或用 SQLite 在线备份：

```bash
# 在线备份（推荐，不中断服务）
sqlite3 /volume1/docker/limit-up-hunter/data/stock.db \
  ".backup '/volume1/backup/stock-$(date +%F).db'"

# 或停容器后整目录复制（含 WAL，需一起复制）
docker stop tommyquant
cp -a /volume1/docker/limit-up-hunter/data /volume1/backup/data-$(date +%F)
docker start tommyquant
```

### 6.3 恢复

```bash
docker stop tommyquant
cp /volume1/backup/stock-2026-11-17.db /volume1/docker/limit-up-hunter/data/stock.db
rm -f /volume1/docker/limit-up-hunter/data/stock.db-wal \
      /volume1/docker/limit-up-hunter/data/stock.db-shm
docker start tommyquant
```

恢复后首次启动会自动补齐落后区间。

---

## 7. 监控与健康检查

| 检查项 | 方式 | 正常表现 |
|---|---|---|
| 应用存活 | `curl -sf http://localhost:8501/_stcore/health` | 返回 `ok` |
| 容器状态 | `docker ps --filter name=tommyquant` | `Up ... (healthy)` |
| Worker 心跳 | `docker logs tommyquant \| tail -20` | 有盘后/实时/新闻日志 |
| 数据新鲜度 | 数据管理页「数据范围」 | 最新日期 = 最近交易日 |
| 任务健康 | 数据管理页任务队列 | 无长期 `pending/running` |
| 新闻健康 | 设置页「立即抓取」 | 多数源有返回 |

---

## 8. 故障排查

| 症状 | 排查顺序 | 处理 |
|---|---|---|
| 页面打不开 | `docker ps` → 日志 → 端口 | 重建容器；确认 8501 未被占用 |
| healthcheck unhealthy | `docker logs` 看启动异常 | 常见为依赖缺失或 DB 损坏 |
| 数据不更新 | 看 Worker 日志、`data_task`、系统时间/时区 | 重启容器触发启动补全 |
| 盘后没补数据 | 是否交易日、是否 ≥ 15:35、`last_close_date` | 手动 `docker exec ... python update_worker.py --once` |
| 财务为空 | `fundamental_stats`、任务队列 | 提交 `fundamental` 任务或重启自举 |
| 境外新闻全失败 | 设置页测试代理、DNS | 切 `off` 或修复代理 |
| 回测结果异常/很慢 | 数据指纹、缓存版本、引擎路径 | 升缓存版本；确认数据完整 |
| `database is locked` | 并发写、WAL 文件 | 避免页面写库；重启释放 |
| 磁盘增长过快 | 检查 `realtime_quote`、`news`、矩阵缓存 | 清理历史快照/新闻；删矩阵缓存 |
| 内存占用高 | 因子缓存、矩阵 mmap | 重启容器；确认指纹稳定 |
| 实时快照不更新 | Worker 日志有无 `rt_feed` 报错、是否交易时段 | 腾讯主源连续失败 3 次会自动切新浪；两源皆失败则降级旧链路并降频，看 5.1 与 `rt_feed.py` |
| 探针脚本挂死 | 是否用了正确的解释器 | PTrade 探针必须用自带 3.7 解释器（`Libs\Python\Libs\Python\python3\python.exe`），用外层 `python3.exe` 会挂起；QMT 探针用 Python 3.6~3.13（当前 250807 版已支持 cp313） |

手动一次性补全：

```bash
docker exec -w /app tommyquant python update_worker.py --once
```

---

## 9. 安全注意事项

1. **明文凭据**：已外置（01 的 P0-3 已完成）。NAS 地址与密码写在本地 `nas_conf.py`，该文件已在 `.gitignore` 中；部署脚本优先读 `nas_conf`，缺失时回退环境变量 `NAS_HOST / NAS_PORT / NAS_USER / NAS_PASSWORD`。克隆项目后需自行创建 `nas_conf.py`。
2. **无鉴权**：Streamlit 没有登录机制，端口不要暴露到公网；只允许内网访问，必要时加反向代理与 Basic Auth。
3. **SSH 暴露**：限制 NAS SSH 来源 IP，优先使用密钥登录。
4. **用户代码执行**：`author` 页使用 `exec` 执行任意代码，当前不可达；启用前必须做隔离或删除（P1-3）。
5. **备份文件**：备份含完整行情与策略记录，按敏感数据管理。

---

## 10. 升级与回滚

已启用 git 版本管理（P0-4 完成），远端仓库 `tunge2k/tommyquant`，用 tag 标记每个发布版本。

### 10.1 版本号约定

`MAJOR.MINOR.PATCH`，语义按「对回测结果的影响」判断：

| 位 | 递增条件 | 例子 |
|---|---|---|
| MAJOR | 回测口径/数据结构不兼容，历史结果全部失效 | 引入涨跌停不可成交模型 |
| MINOR | 新增策略、新增功能页、调仓规则变化 | Topk-Drop 调仓上线 |
| PATCH | UI 调整、Bug 修复、文档更新 | 导航扁平化、原因中文化 |

### 10.2 发布流程

推荐用封装脚本（自动完成 add / commit / tag / push）：

```bash
py -3.13 git_release.py 1.2.0 "新增涨跌停不可成交建模"
```

等价的手工命令：

```bash
git add -A
git commit -m "feat: 一句话说明改动"
git tag -a v1.2.0 -m "v1.2.0 简述"
git push origin main --tags
```

随后部署到 NAS：

```bash
py -3.13 deploy_update.py
```

### 10.3 回滚

```bash
git checkout v1.1.0          # 回到指定版本的源码
py -3.13 deploy_update.py    # 重新部署该版本
```

涉及回测语义的改动回滚后，需确认 `bt_cache_key` 版本号与代码一致，避免新旧结果混用。

### 10.4 部署前检查

1. 升级前备份 `data/stock.db`；
2. 确认 `nas_conf.py` 存在（未被误删、未被提交）；
3. 部署后访问 `/_stcore/health` 确认 `ok`；
4. 跑一次全量回测，核对区间与数据指纹。
