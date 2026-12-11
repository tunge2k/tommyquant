# ACCEPTANCE · zt_ml_tb 拆分 + 掘金源失效告警

## 交付物

- research/zt_ml_tb/：config.py（参数单源）/ features.py / build.py / train.py /
  sim.py / __init__.py（__getattr__ 垫片）/ __main__.py（CLI）—— 原 1886 行
  单文件按 build/features/train/sim 拆分，32 个函数全部可达，research 脚本
  （_i7_diag/_i7_cash/_i9_sim/_ladder_cmp）import 路径加 research 目录。
- 掘金健康度：db.mark_gm_source(ok)（app_settings: gm_fail_count/gm_fail_since）+
  db.gm_source_health()；埋点 downloaders.gm_update_bars +
  etf_store.gm_update_dividends/gm_update_adj_factors（成功/失败均记录）。
- streamlit_app.py 数据状态块：连续 ≥3 日零成功 → st.warning 页面提示。

## 验证

- py -3.13 -m unittest discover -s tests → 478 OK
- test_ml_auto 41 OK（开关写入改走 tb.config，函数 patch 打 tb.sim）
- GM_HEALTH_OK：3 日前起连败 → ok=False / fail_days=3
- py_compile：包 7 文件 + streamlit_app.py + db/downloaders/etf_store

## 兼容

- CLI：python -m research.zt_ml_tb build|train|sim|sweep|roll|cv|feat|all
- Dockerfile COPY research/zt_ml_tb；deploy_update FILES 同步包 + research 脚本
- ml_monitor.py 展示字符串同步更新
