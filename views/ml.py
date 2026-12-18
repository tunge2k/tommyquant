"""页面: ml (拆分自 streamlit_app.py, 块内容逐字搬运)"""
from ui import *   # noqa


def render():
    # issue #23 P1: 主评估已是 walk-forward 年度 OOS, 75/25 文案过时
    _render_top_nav("ml", subtitle="walk-forward 年度样本外 · 连续标签 VER=4 · 滚动重训 · 实时进度")
    import ml_monitor
    ml_monitor.render(lang=lang())

# --- 🧩 策略实验室 (自定义策略: 编辑 / 回测 / 接入模拟交易) ---
