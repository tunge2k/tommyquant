# 迅投 xtquant 数据接入说明

> 官方文档：<https://knowledge.thinktrader.net/docs/dictionary/>
> 接入代码：`xt_source.py`　采集工具：`tools/xt_sync.py`　测试：`tests/test_xt_source.py`
> 文档与代码按 2026-12-02 的官方权限表与本机实测核对

---

## 1. 为什么走 xtquant（而不是券商 QMT）

券商 QMT 与迅投投研端是两套独立体系：

| 维度 | 券商 QMT（国金/光大定制版） | 迅投投研端（xt 账号） |
|---|---|---|
| 申请方式 | 需跟券商申请，逐一审批 | xuntou.net 手机号注册即得 |
| 登录态 | 客户端本地会话，跨机不可用 | Token 鉴权，可脱离客户端 |
| 本机实测 | 登录框裁掉「极简模式」入口，`connect` rc=-1 | 独立行情服务模式可直连 |
| 运行平台 | 需装券商客户端 | 纯 Python + 原生扩展 |

**结论**：xtquant 走 xt 账号体系，不依赖券商客户端与券商权限，是本项目唯一可行的
「脱离客户端取数」路径。

---

## 2. 两种运行形态

`xt_source.connect()` 按优先级自动降级：

1. **独立行情服务模式（主用）**
   ```
   xtdatacenter.set_token(token)   # 鉴权
   xtdatacenter.init()             # 拉取合约与权限, 约十几秒
   xtdatacenter.listen(0.0.0.0, 58610)
   xtdata.connect(port=58610)      # 本进程接入
   ```
   官方文档另提供「进程1 启动 datacenter + 进程2 连接」的跨进程模式，
   本项目用同进程方式，避免额外常驻进程。

2. **客户端模式（兜底）**
   券商 MiniQMT（`userdata_mini`）或迅投投研端（`userdata`）已运行时，
   `xtdata.connect()` 扫本机 58610 端口直接接入。

---

## 3. 平台约束（重要）

**xtquant 的原生扩展只有 win_amd64**。PyPI 上的 `xtquant-250807.1.2-py3-none-any.whl`
虽是纯 Python 轮子，但内含 22 个 `.pyd`，**没有任何 Linux `.so`**。

| 环境 | 能否运行 xtquant |
|---|---|
| Windows（本机） | 可以 |
| NAS 容器（`python:3.13-slim`，Linux） | **不行**，import 即失败 |

因此：

- `xt_source.is_available()` 在容器内返回 `False`，调用方据此静默跳过，不影响其他数据源。
- 跨机落地走 `tools/xt_sync.py`：Windows 侧采集 → SSH 推送到 NAS 容器库。
- `tools/` 目录属 Windows 侧工具，**不加入** `deploy_update.py` 的 FILES 列表
  （与 `tools/ptrade_probe.py`、`tools/qmt_probe.py` 同理）。

---

## 4. 行情权限矩阵

官方「VIP 行情用户优势对比」（2026-12 核对）：

| 能力 | 券商版权限 | 基础版权限（免费） | 投研版权限（VIP） |
|---|---|---|---|
| 行情数量 | 100 | 100 | 300 |
| 盘口档位 | 最高 1 档 | 仅最新价 | 最高 5 档 |
| 品种 | 仅股票 | 仅股票 | 股票 + 期货 |
| 下载历史范围 5m/1m | 1 年 | 1 年 | 3 年 |
| 下载历史范围 tick | 1 个月 | 1 个月 | 1 年 |
| 下载流速 | 限制 | 限制 | 无限制 |

**对本项目的意义**：

- 项目核心需求是补 **日线（1d）** 缺口 —— 日线不在上述历史范围限制内，
  **免费基础版权限即可满足**。
- 分钟线/tick 历史受 1 年限制，不足以支撑长周期分钟级回测；
  `xt_source` 对受限请求抛 `XtPermissionError`，调用方按「权限不足」降级跳过，
  不静默产生数据空洞。

---

## 5. 鉴权与凭据管理

| 项 | 规范 |
|---|---|
| Token 来源 | 环境变量 `XTQUANT_TOKEN`，其次项目根目录 `.env` |
| Token 生成 | xuntou.net 投研平台 → 用户中心 → 个人设置 → 接口 TOKEN |
| 硬编码 | **禁止**；`.env` 已在 `.gitignore` 中 |
| 日志脱敏 | 统一用 `xt_source.mask_token()`，只显示 `abcdef***mnop` |
| Token 刷新 | 官方限制：一次生成一个，刷新后旧 Token 立即失效，勿频繁刷新 |

`.env` 写法（不要提交）：

```ini
XTQUANT_TOKEN=你的token
```

---

## 6. 使用方式

### 6.1 健康检查

```powershell
py -3.13 tools\xt_sync.py --check
```

输出平台可用性、Token 脱敏值、连接状态与端口，不泄露完整 Token。

### 6.2 补历史日线

```powershell
# 补 ETF 2013-01-01 至今的日线
py -3.13 tools\xt_sync.py --sync --type etf --start 2013-01-01

# 补全部标的并推送到 NAS 容器库
py -3.13 tools\xt_sync.py --sync --type all --start 2013-01-01 --push

# 只取本地已缓存数据, 不重新下载
py -3.13 tools\xt_sync.py --sync --type etf --no-download --push
```

参数：

| 参数 | 说明 |
|---|---|
| `--check` | 只做健康检查 |
| `--sync` | 执行采集 |
| `--type` | `etf` / `stock` / `all`，默认 `etf` |
| `--start` / `--end` | 采集区间，默认 `2013-01-01` ~ 今天 |
| `--push` | 采集后把增量推到 NAS 容器 `stock.db` |
| `--no-download` | 跳过 download，只取本地缓存 |
| `--dry-run` | 只报告不落库 |

---

## 7. 接口速查

| 函数 | 用途 |
|---|---|
| `get_token()` | 读取 Token，缺失抛 `XtAuthError` |
| `mask_token()` | Token 脱敏，日志专用 |
| `is_available()` | 本机是否具备运行条件（Linux 容器返回 False） |
| `connect(port=None)` | 建立连接，返回实际端口 |
| `download_daily()` | 下载日线到本地缓存（分批 200 只） |
| `fetch_daily_bars()` | 取日线，返回 `{symbol: DataFrame}` |
| `fetch_snapshot()` | 取全推快照，字段对齐 `realtime_quote` |
| `sync_daily_bars()` | 下载 + 取数 + 写 `daily_bar` + 更新覆盖索引 |
| `sync_snapshot()` | 拉快照写 `realtime_quote` |
| `health_check()` | 自检，返回结构化状态 |

异常体系：`XtError`（基类）→ `XtAuthError` / `XtConnectError` /
`XtPermissionError` / `XtNoDataError`。

---

## 8. 常见问题排查

| 现象 | 根因 | 处理 |
|---|---|---|
| `未配置 XTQUANT_TOKEN` | `.env` / 环境变量缺失 | 按第 5 节配置 |
| `server only support xt user mode` | Token 无效或账号无行情权限 | 重新生成 Token，确认账号已开通行情 |
| `无法连接 xtquant 服务` | datacenter 未起且无客户端在跑 | 配 Token 后重试；或启动券商客户端极简/投研模式 |
| 下载历史日线报 VIP 权限 | 账号权限不足 | 免费权限仅 1 年分钟线历史，日线不受影响；分钟级需求需购买 VIP |
| 容器内 `is_available()` 为 False | xtquant 无 Linux 原生扩展 | 属预期，走 `tools/xt_sync.py` Windows 侧采集 + `--push` |
| 目标区间无数据 | 该区间未下载 | 先 `download` 再 `get`，`--no-download` 只取已缓存 |
| 同一 session 两次 connect 报错 | xtquant 要求间隔 >3 秒 | 每次连接换新 session 值 |

---

## 9. 与现有数据源的关系

`xt_source` 与 `ths_source`（同花顺）、`exchange_source`（交易所）、`tickplus` 等**平级**，
统一通过 `data_store.upsert_bars()` / `coverage_set()` 落库，共用 `daily_bar` 表，
不引入任何策略专用逻辑。

数据源优先级建议：

| 场景 | 首选 | 兜底 |
|---|---|---|
| ETF/股票日线历史回补 | xtquant | 同花顺 → TickPlus → 交易所 |
| 盘中实时行情 | 腾讯 + 新浪（3 秒刷新） | xtquant 快照 |
| 分钟线/tick | — | 免费源无；xtquant 需 VIP |

现有免费实时源（腾讯主源 + 新浪备源）延迟 <200ms，**已满足策略需求**，
xtquant 的增量价值集中在**长历史数据补齐**，不替换实时链路。
