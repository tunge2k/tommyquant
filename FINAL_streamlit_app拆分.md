# FINAL_streamlit_app拆分

> 6A 阶段 6（Assess）· 生成时间：2026-12-11

## 交付总结

`streamlit_app.py` 7111 行/365KB 单文件已完成机械拆分，业务逻辑零变更：

| 层 | 产物 | 规模 |
|---|---|---|
| 入口薄壳 | `streamlit_app.py` | 123 行（副作用初始化 + 侧边栏 + 路由） |
| 共享层 | `ui/`（i18n / theme / constants / data / charts / widgets） | ~3200 行 |
| 页面层 | `pages/` 10 个 render() 模块 | ~2900 行 |

## 质量结论

1. **逐字保真**：页面块、i18n、charts、theme CSS 全部脚本校验与拆分前一致；widget key / session_state 键名 / 缓存指纹零更名。
2. **测试**：拆分相关断言（test_market_cap_rebalance 两处源码检查改读 ui/constants.py）全绿；全量套件中 34 个失败均属队友在途修改的 5 个测试文件（tdx/macro/tickplus/custom_strategy/ths），与本拆分无关，待其落定复跑。
3. **部署**：GitHub 两次推送（e11f207 拆分主体 + e886b7f 部署脚本目录展开修复）；NAS 容器 `--only` 增量部署成功，重建后健康检查 ok，容器日志无本拆分相关错误（仅队友在途的 etf_adjust 缺模块警告）。
4. **回测口径**：engine/、backtest_engine.py 零 diff，不升 BACKTEST_LOGIC_VERSION，回测结果按构造不变。

## 技术决策记录

- 保持 `session_state["page"]` 路由而非 Streamlit 原生 `st.navigation`：纯机械拆分范围内的行为零漂移；原生多页路由留作后续独立任务。
- `ui/__init__.py` 用 `__all__` + 显式下划线名导入：`from ui import *` 才能把 `_metric_panel` 等共享渲染器递给页面。
- 部署用 `--only` 增量：避免把队友在途的 data_store.py 等半成品推上 NAS。

## 遗留 TODO

- [x] 队友在途测试文件（tdx/macro/tickplus/custom_strategy/ths）落定后复跑全量确认 478 项全绿。
- [x] 容器内人工过一遍 10 个页面路由（拆分后首次部署，UI 级冒烟）→ 浏览器终验 10/10 PASS。
- [ ] （可选，独立任务）评估迁移 st.navigation 原生多页的可行性。

## 拆分后回归修复（2026-12-11，补充）

拆分成 20+ 模块后暴露 7 类运行期崩溃，已在 commit b27b131 / f310462 / 4c3fe5f 全部修完，
明细见 `ACCEPTANCE_streamlit_app拆分.md`「拆分后回归修复」段。关键结论：

- 目录 `pages/` 必须改名 `views/`：Streamlit 会把同级 `pages/` 当原生 multipage 目录
  自动发现，页面模块只定义 `render()` 不调用 → 访问即白屏。
- `st.session_state` 初始化必须放主脚本：Streamlit 每进程只 import 一次模块，
  模块级初始化只跑首跑，新会话 session_state 为空 → KeyError 白屏。
- 拆出的子模块必须各自显式 import 依赖，`from ui import *` 只在页面层有效。

验收：本地 + 容器内 AppTest 渲染 10 页全 PASS、静态作用域扫描无未定义名、
`unittest discover -s tests` 478 项全绿、浏览器逐页点击 10/10 PASS。

## 附：研究循环空转修复（commit b53e834）

`zt_ml_tb.py` 拆包后 `zt_ml_auto._run()` 未同步改入口路径，循环自 16:47 起每 5 秒
失败重试、空转 5 小时无新实验。改为 `python -m research.zt_ml_tb` 后恢复训练。
