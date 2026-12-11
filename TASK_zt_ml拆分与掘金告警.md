# TASK · zt_ml_tb 拆分 + 掘金源失效告警

| # | 任务 | 验证 |
|---|---|---|
| 1 | research/zt_ml_tb/ 包（config/features/build/train/sim/__init__/__main__） | 32 defs 清点 |
| 2 | 调用点更新（research 脚本 sys.path、_i8_run CLI、ml_monitor 字符串、Dockerfile、deploy FILES、test import） | py_compile |
| 3 | 可变开关走 tb.config 动态读（sim/build） | test_ml_auto 41 绿 |
| 4 | db.mark_gm_source / gm_source_health + 3 个 gm 调用点埋点 | GM_HEALTH_OK |
| 5 | streamlit_app.py 数据状态块告警行 | py_compile |
| 6 | 全量测试 + commit + push + deploy | 478 绿 |
