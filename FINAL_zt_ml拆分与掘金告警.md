# FINAL · zt_ml_tb 拆分 + 掘金源失效告警

## 结论

两项均交付：zt_ml_tb 1886 行 → research/zt_ml_tb 七文件包（口径零变更）；
掘金源失效从静默降级变为「计数 + 3 日零成功页面提示」（TODO_掘金 P1-1 闭环）。
478 测试全绿，commit + push + deploy 双同步。

## 关键决策

1. 可变实验开关单源 config：子模块动态读 config.<NAME>（非静态导入），
   测试写 tb.config.<NAME> —— 避免垫片写入不传播的兼容坑（data_store
   拆分同款教训复用）。
2. 掘金埋点放在三个 gm 入口的成功/失败分支，含「拉取成功但 0 行」也记失败
   （数据源实际不可用）。
3. 页面提示与数据状态块同位，streamlit_app.py 改动已与前后端 #3 协调。

## TODO

- 无遗留。
