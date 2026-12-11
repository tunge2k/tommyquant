# ALIGNMENT · zt_ml_tb 拆分 + 掘金源失效告警

## 需求

1. zt_ml_tb.py（1886 行）按 build/features/train/sim 拆分并移入 research/（5S 规则：
   研究脚本不落仓库根目录）。
2. 掘金数据源失效当前静默降级、界面无感知（TODO_掘金 P1-1）：app_settings 记连续
   失败计数，3 日零成功 → 页面提示（用户已拍板阈值）。

## 边界

- zt_ml_tb 是研究脚本：拆分不改任何训练/模拟口径，只搬家。
- 掘金告警只加「记录 + 提示」，不改降级链本身（tickplus/tdx/akshare 回退逻辑不动）。
- streamlit_app.py 的提示行由数据工程插入（数据状态锚点），与前后端 #3 页面拆分
  需协调，避免覆盖。

## 验收

- research/zt_ml_tb 包 import 全函数可达（32 defs 清点）；
- `python -m research.zt_ml_tb <cmd>` CLI 可用；
- gm_source_health：3 日前起连败 → ok=False；
- 全量测试绿；commit + push + deploy_update 双同步。
