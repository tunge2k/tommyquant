"""页面: ml (拆分自 streamlit_app.py, 块内容逐字搬运)"""
from ui import *   # noqa


def render():
    _render_top_nav("ml", subtitle="75/25 时间切分 · 三重障碍标签 · 滚动重训 · 实时进度")
    import ml_monitor
    ml_monitor.render(lang=lang())

# --- 🧩 策略实验室 (自定义策略: 编辑 / 回测 / 接入模拟交易) ---
