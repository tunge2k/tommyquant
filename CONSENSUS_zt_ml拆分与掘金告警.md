# CONSENSUS · zt_ml_tb 拆分 + 掘金源失效告警

## 共识方案

1. research/zt_ml_tb/ 包：config（参数单源）/ features / build / train（训练+feat
   诊断）/ sim（组合模拟+sweep/roll/cv）/ __init__（__getattr__ 垫片）/
   __main__（CLI）。
2. 可变实验开关（FILL_MODE 等）测试写入走 tb.config.<NAME>，子模块动态读
   config 属性 —— 单源且测试兼容；函数级 monkeypatch 打 tb.sim.<fn>。
3. 掘金健康度：db.mark_gm_source(ok) 记 app_settings（gm_fail_count /
   gm_fail_since）；db.gm_source_health() 出 {ok, fail_count, fail_days}，
   fail_days>=3 → ok=False。
4. 埋点：gm_update_bars（downloaders）+ gm_update_dividends /
   gm_update_adj_factors（etf_store）成功/失败均记录。
5. 页面提示插在 streamlit_app.py 数据状态块（st.warning）。

## 风险

- streamlit_app.py 与前后端 #3 并发改动 → 已发消息协调，提示行放稳定锚点。
- 拆分不改口径：FEAT_CHECK 等常量随用随迁，函数清点 32/32 可达。
