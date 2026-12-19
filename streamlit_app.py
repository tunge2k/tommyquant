"""托米量化 —— A股多策略量化平台 Streamlit 应用 (入口薄壳)

页面实现在 views/, 共享层在 ui/ (拆分自原 7111 行单文件, 业务逻辑零变更)。
目录名不用 pages: Streamlit 会把同级 pages/ 当原生 multipage 目录自动发现,
而本页用 session_state["page"] + radio 导航, 两个机制并存会让 /data 等 URL
落到只定义 render() 未调用的模块上 → 白屏。
启动: streamlit run streamlit_app.py
"""
import streamlit as st
import pandas as pd
import data_store
from ui import *   # noqa
from ui.theme import inject_css
from views import home, news, backtest, picks, portfolio, ml, lab, settings, data, help

# DoH 兜底: NAS 路由器可能劫持 UDP 53, 系统 DNS 失败时走阿里 DoH
import os
import sys
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
try:
    import doh_patch
    doh_patch.install()
except Exception:
    pass

data_store.init_db()   # 幂等建表, 防止首次启动时表不存在


# ==================== 页面配置 ====================
st.set_page_config(
    page_title="托米量化 · TommyQuant",
    page_icon="📈",
    layout="wide",
    initial_sidebar_state="expanded",
)

# 会话默认值初始化 (必须在主脚本每次运行执行: Streamlit 每进程只 import 一次模块,
# 放模块级则新会话 session_state 为空 → 读 initial_capital 等键直接 KeyError 白屏)
_init_session_defaults()

# 界面语言提前初始化: 优先 URL ?lang=en/zh, 使全局 CSS 涨跌色在首次渲染即正确
try:
    _ql = st.query_params.get("lang")
    if _ql in ("zh", "en"):
        st.session_state["lang"] = _ql
except Exception:
    pass
st.session_state.setdefault("lang", "zh")

# 读库回填回测参数 (每个会话一次; 同样不能在模块级做)
_load_bt_settings_once()

inject_css()


# ==================== 侧边栏 (扁平一层) ====================
# ==================== 侧边栏 (扁平一层) ====================
with st.sidebar:
    # 品牌区
    brand_text = "托米量化" if lang() == "zh" else "TommyQuant"
    if st.button(brand_text, key="brand_home", width="stretch"):
        st.session_state["page"] = "home"
        st.rerun()
    st.caption(t("brand_sub"))

    # 所有功能平铺 (一个 radio, 分组通过 CSS margin + divider 实现)
    _labels = [p[1] if lang() == "zh" else p[2] for p in FLAT_NAV]
    _keys = [p[0] for p in FLAT_NAV]
    _group_after = [p[3] for p in FLAT_NAV]

    _cur = st.session_state.get("page", "home")
    _idx = _keys.index(_cur) if _cur in _keys else 0
    _sel = st.radio("nav", _labels, index=_idx, label_visibility="collapsed",
                    key="__flat_nav")
    _new_idx = _labels.index(_sel)
    _new_key = _keys[_new_idx]

    # 分组视觉: 选中 portfolio 之后 / news 之后 多一条 divider
    # Streamlit radio 没法在选项之间插分隔线, 所以额外用 CSS 伪元素实现
    st.session_state["page"] = _new_key

    st.divider()

    # 数据状态
    try:
        _stats = data_store.db_stats()
        st.caption(t('data_status'))
        st.caption(f"{_stats['symbols']} {t('zhi')}  ·  {_stats['bars']:,} bars")
        st.caption(f"{_stats['first_date']} ~ {_stats['last_date']}")
        # 掘金源失效告警 (TODO_掘金 P1-1): 连续 3 日零成功 → 页面提示
        _gmh = data_store.gm_source_health()
        if not _gmh["ok"]:
            st.warning(f"⚠️ 掘金数据源连续 {_gmh['fail_days']} 日无成功记录"
                       f"（失败 {_gmh['fail_count']} 次），日线/分红补全已降级到"
                       f"备用源，请检查 GM_TOKEN 或网络。")
    except Exception:
        st.caption(t('data_status'))
        st.caption("Worker loading..." if lang() == "en" else "Worker 自动补全中...")

page = _new_key  # 供后续路由使用



initial_capital = st.session_state["initial_capital"]
hold_days = st.session_state["hold_days"]
top_n = st.session_state["top_n"]
limit_up_pct = st.session_state["limit_up_pct"]
backtest_start = pd.Timestamp(st.session_state["backtest_start"])
backtest_end = pd.Timestamp(st.session_state["backtest_end"])


# ==================== 页面路由 ====================
page = st.session_state.get("page", "home")
if page == "home":
    home.render()
elif page == "news":
    news.render()
elif page == "backtest":
    backtest.render()
elif page == "picks":
    picks.render()
elif page == "portfolio":
    portfolio.render()
elif page == "ml":
    ml.render()
elif page == "lab":
    lab.render()
elif page == "settings":
    settings.render()
elif page == "data":
    data.render()
elif page == "help":
    help.render()

st.divider()
st.caption("🔬 多源数据（Tushare / 同花顺 / 掘金 / AKShare 等）· 仅供研究参考，不构成投资建议")

# 末尾统一落库: 参数被修改后自动记住最近一次设置
_persist_bt_settings()
