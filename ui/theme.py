"""主题: 涨跌色 / 货币格式化 / 全局 CSS (拆分自 streamlit_app.py)"""
import streamlit as st
from ui.i18n import lang   # 拆分后本模块独立可导入, 必须显式引入

def fmt_money(v: float) -> str:
    """金额展示: 中文用「万」, 英文用千分位"""
    return f"{v/10000:.0f}万" if lang() == "zh" else f"{v:,.0f}"


# ==================== 涨跌颜色 (随界面语言) ====================
# 中文: 涨红跌绿 (A股习惯); 英文: 涨绿跌红 (欧美习惯)
_UP_SET = ("#dc2626", "#fef2f2", "#fecaca")     # color, bg, border —— 红
_DOWN_SET = ("#16a34a", "#f0fdf4", "#bbf7d0")   # color, bg, border —— 绿


def _hex_rgb(h: str) -> str:
    """#rrggbb -> 'r,g,b' (供 rgba 拼接)"""
    h = h.lstrip("#")
    return f"{int(h[0:2],16)},{int(h[2:4],16)},{int(h[4:6],16)}"


def market_colors() -> dict:
    """返回当前语言下的涨跌配色 (文本/背景/边框 + rgba 分量)"""
    zh = lang() != "en"
    up, down = (_UP_SET, _DOWN_SET) if zh else (_DOWN_SET, _UP_SET)
    return {
        "up": up[0], "down": down[0], "flat": "#64748b",
        "up_bg": up[1], "up_border": up[2],
        "down_bg": down[1], "down_border": down[2],
        "up_rgb": _hex_rgb(up[0]), "down_rgb": _hex_rgb(down[0]),
    }


def paint_colors(html: str, c: dict) -> str:
    """把 HTML 组件里的涨跌硬编码色替换为当前语言配色 (单次扫描, 避免链式覆盖)"""
    import re
    m = {
        "#dc2626": c["up"], "#16a34a": c["down"],
        "#ef4444": c["up"], "#22c55e": c["down"],
        "rgba(239,68,68,.5)": f"rgba({c['up_rgb']},.5)",
        "rgba(22,163,74,.5)": f"rgba({c['down_rgb']},.5)",
    }
    pat = re.compile("|".join(re.escape(k) for k in m))
    return pat.sub(lambda mo: m[mo.group(0)], html)




def inject_css():
    """注入全局 CSS (入口在 set_page_config 之后调用一次)"""
    # 自定义 CSS —— 金融量化专业版
    # 设计系统: 8px 栅格 + WCAG AA 对比度 + 金融语义化颜色 + 专业字体栈
    st.markdown("""
    <style>
        /* ============ 1. 基础字体与渲染 ============ */
        html, body, [class*="css"] {
            font-family: 'Inter', -apple-system, BlinkMacSystemFont,
                         'PingFang SC', 'Hiragino Sans GB', 'Microsoft YaHei',
                         'Noto Sans SC', 'Helvetica Neue', Arial, sans-serif;
            -webkit-font-smoothing: antialiased;
            -moz-osx-font-smoothing: grayscale;
            font-feature-settings: "cv02", "cv03", "cv04", "cv11";
            letter-spacing: 0;
        }

        /* ============ 2. 主题变量 (设计 Token) ============ */
        :root {
            /* 主色 —— 翡翠绿系 */
            --primary-50: #e6f7f2;
            --primary-100: #ccefe5;
            --primary-200: #99dfca;
            --primary-300: #66cfaf;
            --primary-400: #33bf94;
            --primary-500: #1FA879;
            --primary-600: #188661;
            --primary-700: #146549;
            /* 涨跌颜色 (A股红涨绿跌) */
            --up-color: #dc2626;
            --up-bg: #fef2f2;
            --up-border: #fecaca;
            --down-color: #16a34a;
            --down-bg: #f0fdf4;
            --down-border: #bbf7d0;
            /* 中性色阶 (满足 WCAG AA) */
            --text-primary: #1a1f2e;      /* 对比度 15:1 @ #fff */
            --text-secondary: #475569;    /* 对比度 7.3:1 @ #fff, WCAG AA+ */
            --text-tertiary: #64748b;     /* 对比度 4.6:1 @ #fff, WCAG AA */
            --text-quaternary: #94a3b8;   /* 仅用于非关键辅助信息 */
            /* 背景与边框 */
            --bg-page: #f7f8fa;
            --bg-card: #ffffff;
            --bg-elevated: #f1f5f9;
            --border-subtle: #e8ecf1;
            --border-default: #d9dee6;
            /* 阴影 (从轻到重) */
            --shadow-xs: 0 1px 2px rgba(17,24,39,0.04);
            --shadow-sm: 0 1px 3px rgba(17,24,39,0.06), 0 1px 2px rgba(17,24,39,0.04);
            --shadow-md: 0 4px 12px rgba(17,24,39,0.08), 0 2px 4px rgba(17,24,39,0.04);
            --shadow-lg: 0 10px 28px rgba(17,24,39,0.10), 0 4px 10px rgba(17,24,39,0.04);
            /* 圆角 (8px 栅格) */
            --radius-sm: 6px;
            --radius-md: 8px;
            --radius-lg: 12px;
            --radius-xl: 16px;
            --radius-2xl: 20px;
            --radius-full: 999px;
        }

        /* ============ 3. 页面背景 ============ */
        .stApp {
            background: var(--bg-page);
        }

        /* ============ 4. 标题层级 ============ */
        h1 { font-size: 1.5rem !important; font-weight: 700; color: var(--text-primary) !important;
             letter-spacing: -0.01em; line-height: 1.3; }
        h2 { font-size: 1.2rem !important; font-weight: 600; color: var(--text-primary) !important;
             margin-top: 1.5rem !important; letter-spacing: -0.005em; line-height: 1.35; }
        h3 { font-size: 1.0625rem !important; font-weight: 600; color: var(--text-secondary) !important;
             margin-top: 0.5rem !important; margin-bottom: 0.375rem !important; line-height: 1.4; }
        h4 { font-size: 0.9375rem !important; font-weight: 600; color: var(--text-secondary) !important; }
        p, span, li, label { color: var(--text-secondary); }

        /* ============ 5. 侧边栏 ============ */
        section[data-testid="stSidebar"] {
            background: #ffffff;
            border-right: 1px solid var(--border-subtle);
        }
        /* Streamlit 默认 360px 太宽, 我们收窄一点给主内容更多空间 */
        section[data-testid="stSidebar"] > div:first-child {
            padding-top: 0.75rem !important;
            padding-left: 0.75rem !important;
            padding-right: 0.75rem !important;
        }
        section[data-testid="stSidebar"] label { color: var(--text-secondary) !important; }

        /* 侧边栏导航项 —— 扁平一层, 所有功能平铺 */
        section[data-testid="stSidebar"] [data-testid="stRadioGroup"] > div {
            border-radius: 6px;
            margin: 1px 0;
            transition: background-color 0.12s ease, color 0.12s ease;
        }
        section[data-testid="stSidebar"] [data-testid="stRadioGroup"] > div:hover {
            background: var(--bg-elevated);
        }
        section[data-testid="stSidebar"] [data-testid="stRadioGroup"] > div[data-selected="true"] {
            background: var(--primary-50);
        }
        section[data-testid="stSidebar"] [data-testid="stRadioOption"] {
            /* 加大左内边距让短词 ("📰 资讯") 和长词视觉上左边对齐 */
            padding: 0.4rem 0.875rem 0.4rem 1rem !important;
        }
        section[data-testid="stSidebar"] [data-testid="stRadioOption"] > div > div:first-child {
            display: none !important;        /* 隐藏 radio 圆点 */
        }
        section[data-testid="stSidebar"] [data-testid="stRadioGroup"] > div[data-selected="true"] p {
            color: var(--primary-600) !important;
            font-weight: 600 !important;
        }
        section[data-testid="stSidebar"] [data-testid="stRadioGroup"] p {
            font-size: 0.875rem !important;
            color: var(--text-secondary);
            margin: 0 !important;
        }
        /* 分组分隔线: FLAT_NAV 里 portfolio 之后 (第 5 个 = nth-child(5))、
           news 之后 (第 6 个 = nth-child(6)) 加一条灰色 1px 分隔线 */
        section[data-testid="stSidebar"] [data-testid="stRadioGroup"] > div:nth-child(5) {
            margin-bottom: 0.5rem;
        }
        section[data-testid="stSidebar"] [data-testid="stRadioGroup"] > div:nth-child(5)::after,
        section[data-testid="stSidebar"] [data-testid="stRadioGroup"] > div:nth-child(6)::after {
            content: "";
            display: block;
            height: 1px;
            background: var(--border-subtle);
            margin-top: 0.5rem;
            margin-left: 0.25rem;
        }

        /* 侧边栏收起控件 */
        [data-testid="stSidebarCollapsedControl"],
        [data-testid="collapsedControl"] {
            background: transparent !important;
            border: none !important;
            box-shadow: none !important;
            top: 0.5rem !important;
            left: 0.5rem !important;
            z-index: 99999 !important;
        }
        [data-testid="stSidebarCollapsedControl"] button,
        [data-testid="collapsedControl"] button {
            background: transparent !important;
            border: none !important;
            width: 32px !important;
            height: 32px !important;
            padding: 0 !important;
            color: var(--text-quaternary) !important;
            display: flex !important;
            align-items: center;
            justify-content: center;
            border-radius: var(--radius-sm) !important;
            transition: all 0.15s ease;
        }
        [data-testid="stSidebarCollapsedControl"] button:hover,
        [data-testid="collapsedControl"] button:hover {
            color: var(--primary-500) !important;
            background: var(--bg-elevated) !important;
        }
        [data-testid="stSidebarCollapsedControl"] svg,
        [data-testid="collapsedControl"] svg { width: 18px !important; height: 18px !important; }

        /* 侧边栏内部收起按钮 */
        section[data-testid="stSidebar"] [data-testid="stSidebarCollapseButton"] {
            background: transparent !important;
            border: none !important;
            box-shadow: none !important;
        }
        section[data-testid="stSidebar"] [data-testid="stSidebarCollapseButton"] button {
            color: var(--text-quaternary) !important;
            min-height: 32px !important;
            min-width: 32px !important;
            padding: 0 !important;
            border-radius: var(--radius-sm) !important;
            transition: all 0.15s ease;
        }
        section[data-testid="stSidebar"] [data-testid="stSidebarCollapseButton"] button:hover {
            color: var(--primary-500) !important;
            background: var(--bg-elevated) !important;
        }

        /* 品牌按钮 */
        section[data-testid="stSidebar"] button[kind="secondary"]:first-of-type {
            background: transparent !important;
            border: none !important;
            box-shadow: none !important;
            font-size: 1.25rem !important;
            font-weight: 800 !important;
            color: var(--text-primary) !important;
            letter-spacing: -0.01em !important;
            padding: 0.375rem 0.5rem !important;
            text-align: left !important;
            border-radius: var(--radius-md) !important;
            transition: background-color 0.15s ease !important;
        }
        section[data-testid="stSidebar"] button[kind="secondary"]:first-of-type:hover {
            background: var(--bg-elevated) !important;
        }

        /* ============ 6. Metric 卡片 ============ */
        div[data-testid="stMetric"] {
            background: var(--bg-card);
            border-radius: var(--radius-lg);
            padding: 0.875rem 1rem;
            border: 1px solid var(--border-subtle);
            box-shadow: var(--shadow-xs);
            transition: box-shadow 0.2s ease, border-color 0.2s ease;
        }
        div[data-testid="stMetric"]:hover {
            box-shadow: var(--shadow-sm);
            border-color: var(--border-default);
        }
        div[data-testid="stMetric"] label {
            color: var(--text-tertiary) !important;
            font-weight: 500;
            font-size: 0.75rem !important;
            text-transform: none;
            letter-spacing: 0;
        }
        div[data-testid="stMetric"] [data-testid="stMetricValue"] {
            color: var(--text-primary) !important;
            font-weight: 700;
            font-variant-numeric: tabular-nums;
        }
        div[data-testid="stMetric"] [data-testid="stMetricDelta"] {
            font-weight: 600;
        }

        /* ============ 7. 表格优化 ============ */
        [data-testid="stDataFrame"] {
            border: 1px solid var(--border-subtle);
            border-radius: var(--radius-lg);
            overflow: hidden;
            background: var(--bg-card);
            box-shadow: var(--shadow-xs);
        }
        /* Streamlit Dataframe 内部表格样式覆盖 */
        [data-testid="stDataFrame"] table {
            border-collapse: collapse !important;
        }
        [data-testid="stDataFrame"] th {
            background: var(--bg-elevated) !important;
            color: var(--text-secondary) !important;
            font-weight: 600 !important;
            font-size: 0.75rem !important;
            padding: 0.625rem 0.75rem !important;
            border-bottom: 1px solid var(--border-subtle) !important;
            white-space: nowrap;
        }
        [data-testid="stDataFrame"] td {
            font-size: 0.8125rem !important;
            padding: 0.5rem 0.75rem !important;
            border-bottom: 1px solid var(--border-subtle) !important;
            font-variant-numeric: tabular-nums;
        }
        [data-testid="stDataFrame"] tbody tr:hover {
            background: var(--bg-elevated) !important;
        }
        /* 斑马纹 */
        [data-testid="stDataFrame"] tbody tr:nth-child(even) {
            background: rgba(248, 250, 252, 0.5);
        }

        /* ============ 8. 按钮系统 ============ */
        .stButton > button {
            background: var(--bg-card);
            border: 1px solid var(--border-default);
            border-radius: var(--radius-md);
            padding: 0.5rem 1.125rem;
            font-weight: 600;
            font-size: 0.8125rem;
            color: var(--text-secondary);
            box-shadow: var(--shadow-xs);
            transition: all 0.18s ease;
            font-family: inherit;
        }
        .stButton > button:hover:not(:disabled) {
            background: var(--bg-elevated);
            border-color: var(--primary-300);
            color: var(--primary-600);
            box-shadow: var(--shadow-sm);
            transform: translateY(-1px);
        }
        .stButton > button:active:not(:disabled) {
            transform: translateY(0);
            box-shadow: var(--shadow-xs);
        }
        .stButton > button[kind="primary"] {
            background: linear-gradient(135deg, var(--primary-400), var(--primary-500)) !important;
            border: none !important;
            color: #ffffff !important;
            box-shadow: 0 2px 6px rgba(31,168,121,0.3);
        }
        .stButton > button[kind="primary"]:hover:not(:disabled) {
            background: linear-gradient(135deg, var(--primary-500), var(--primary-600)) !important;
            box-shadow: 0 4px 12px rgba(31,168,121,0.4);
            color: #ffffff !important;
        }
        .stButton > button[kind="secondary"] {
            background: var(--bg-card);
            border: 1px solid var(--border-default);
            border-radius: var(--radius-md);
            color: var(--text-secondary);
            box-shadow: var(--shadow-xs);
        }
        .stButton > button[kind="secondary"]:hover:not(:disabled) {
            background: var(--bg-elevated);
            border-color: var(--primary-300);
            color: var(--primary-600);
        }
        .stDownloadButton > button {
            background: var(--bg-card);
            border: 1px solid var(--border-default);
            border-radius: var(--radius-md);
            color: var(--text-secondary);
            font-weight: 600;
            font-size: 0.8125rem;
            box-shadow: var(--shadow-xs);
        }

        /* ============ 9. 顶部快捷入口 ============ */
        .stHorizontalBlock .stButton > button,
        div[data-testid="stHorizontalBlock"] .st-key-tn_ .stButton > button {
            border-radius: var(--radius-md) !important;
            padding: 0.5rem 0.875rem !important;
            font-size: 0.8125rem !important;
            font-weight: 500 !important;
            background: var(--bg-card) !important;
            border: 1px solid var(--border-subtle) !important;
            color: var(--text-secondary) !important;
            box-shadow: var(--shadow-xs) !important;
            transition: all 0.2s ease !important;
        }
        .stHorizontalBlock .stButton > button:hover:not([disabled]),
        div[data-testid="stHorizontalBlock"] .st-key-tn_ .stButton > button:hover:not(:disabled) {
            border-color: var(--primary-300) !important;
            color: var(--primary-600) !important;
            background: var(--primary-50) !important;
            box-shadow: var(--shadow-sm) !important;
            transform: translateY(-1px) !important;
        }
        /* 激活态 */
        .stHorizontalBlock .stButton > button[disabled],
        .stHorizontalBlock .stButton > button:disabled,
        div[data-testid="stHorizontalBlock"] .st-key-tn_ .stButton > button:disabled {
            background: linear-gradient(135deg, var(--primary-400), var(--primary-500)) !important;
            border: none !important;
            color: #ffffff !important;
            font-weight: 600 !important;
            box-shadow: 0 4px 14px rgba(31,168,121,0.35) !important;
            opacity: 1 !important;
            cursor: default !important;
            transform: none !important;
        }

        /* ============ 10. 输入控件 ============ */
        .stNumberInput input,
        .stTextInput input,
        .stDateInput input,
        [data-baseweb="select"] > div,
        [data-baseweb="input"] > div {
            background: var(--bg-elevated) !important;
            border: 1px solid transparent !important;
            border-radius: var(--radius-md) !important;
            color: var(--text-primary) !important;
            min-height: 40px !important;
            font-family: inherit !important;
            font-size: 0.875rem !important;
            transition: border-color 0.15s ease, box-shadow 0.15s ease;
        }
        .stNumberInput input:focus,
        .stTextInput input:focus {
            border-color: var(--primary-400) !important;
            box-shadow: 0 0 0 3px rgba(31,168,121,0.12) !important;
            background: var(--bg-card) !important;
        }
        .stNumberInput label,
        .stTextInput label,
        .stDateInput label,
        .stSelectbox label,
        .stMultiSelect label,
        .stSlider label {
            color: var(--text-secondary) !important;
            font-weight: 600 !important;
            font-size: 0.8125rem !important;
        }

        /* Slider 轨道 */
        [data-testid="stSlider"] > div > div > div > div {
            background: var(--primary-500) !important;
        }

        /* ============ 11. 滚动条 ============ */
        ::-webkit-scrollbar { width: 8px; height: 8px; }
        ::-webkit-scrollbar-track { background: transparent; }
        ::-webkit-scrollbar-thumb {
            background: #cbd5e1;
            border-radius: var(--radius-full);
            border: 2px solid transparent;
            background-clip: content-box;
        }
        ::-webkit-scrollbar-thumb:hover { background: #94a3b8; background-clip: content-box; }

        /* ============ 12. 提示框 ============ */
        div.stSuccess {
            background: var(--down-bg);
            border: 1px solid var(--down-border);
            border-radius: var(--radius-lg);
            color: #14532d;
        }
        div.stError {
            background: var(--up-bg);
            border: 1px solid var(--up-border);
            border-radius: var(--radius-lg);
            color: #991b1b;
        }
        div.stInfo {
            background: #eff6ff;
            border: 1px solid #bfdbfe;
            border-radius: var(--radius-lg);
            color: #1e40af;
        }
        div.stWarning {
            background: #fffbeb;
            border: 1px solid #fde68a;
            border-radius: var(--radius-lg);
            color: #92400e;
        }

        /* ============ 13. Streamlit 原生元素隐藏 ============ */
        #MainMenu { visibility: hidden; }
        footer { visibility: hidden; }
        header [data-testid="stDecoration"] { display: none; }

        /* ============ 14. 顶部 Header 压缩 ============ */
        header[data-testid="stHeader"] {
            background: transparent !important;
            height: 2.5rem !important;
            min-height: 2.5rem !important;
        }
        [data-testid="stAppViewContainer"] .block-container {
            padding-top: 0.5rem !important;
            padding-bottom: 1.5rem !important;
            max-width: 1400px !important;
        }
        /* 压缩 Streamlit divider 上下间距 (首页/各页分隔线) */
        hr, [data-testid="stHorizontalBlock"] hr,
        [data-testid="stVerticalBlock"] hr {
            margin-top: 0.5rem !important;
            margin-bottom: 0.5rem !important;
        }
        [data-testid="stMarkdownContainer"] > hr {
            margin-top: 0.375rem !important;
            margin-bottom: 0.375rem !important;
        }

        /* ============ 15. Hero 横幅 ============ */
        .hero-banner {
            background: var(--bg-card);
            border: 1px solid var(--border-subtle);
            border-radius: var(--radius-lg);
            padding: 0.875rem 1rem;
            margin-bottom: 0.75rem;
            box-shadow: var(--shadow-xs);
        }
        .hero-banner h1 { margin: 0 0 0.125rem 0; font-size: 1.125rem !important; }
        .hero-banner p { margin: 0; color: var(--text-tertiary); font-size: 0.8125rem; }

        /* ============ 16. 新闻卡片 (class 化, 替换内联 style) ============ */
        .news-card {
            background: var(--bg-card);
            border: 1px solid var(--border-subtle);
            border-radius: var(--radius-md);
            padding: 0.875rem 1rem;
            box-shadow: var(--shadow-xs);
            height: 100%;
            display: flex;
            flex-direction: column;
            gap: 0.5rem;
        }
        .news-card-head {
            display: flex;
            align-items: center;
            gap: 0.625rem;
        }
        .news-card-icon {
            width: 32px; height: 32px;
            border-radius: 8px;
            display: flex; align-items: center; justify-content: center;
            font-size: 1rem; flex-shrink: 0;
        }
        .news-card-meta { line-height: 1.3; }
        .news-card-meta .src {
            font-size: 0.75rem; font-weight: 600;
        }
        .news-card-meta .time {
            font-size: 0.6875rem; color: var(--text-quaternary);
        }
        .news-card-title {
            font-size: 0.9375rem; font-weight: 600;
            color: var(--text-primary); line-height: 1.45;
            display: -webkit-box;
            -webkit-line-clamp: 2; -webkit-box-orient: vertical;
            overflow: hidden; text-decoration: none;
        }
        .news-card-content {
            font-size: 0.8125rem; color: var(--text-tertiary); line-height: 1.6;
            flex: 1;
            display: -webkit-box;
            -webkit-line-clamp: 3; -webkit-box-orient: vertical;
            overflow: hidden;
        }
        .sym-tag {
            background: #eef2ff; color: #4f46e5;
            padding: 1px 7px; border-radius: 6px;
            font-size: 0.6875rem; margin-left: 4px;
        }

        /* ============ 17. 帮助页卡片 ============ */
        .help-card {
            background: var(--bg-card);
            border: 1px solid var(--border-subtle);
            border-radius: var(--radius-lg);
            padding: 0.875rem 1rem;
            margin-bottom: 0.75rem;
            height: 100%;
            box-shadow: var(--shadow-xs);
            transition: box-shadow 0.2s ease, border-color 0.2s ease;
        }
        .help-card:hover {
            box-shadow: var(--shadow-sm);
            border-color: var(--border-default);
        }
        .help-card h4 {
            color: var(--primary-600);
            margin: 0 0 0.375rem 0;
            font-size: 0.875rem;
            font-weight: 600;
        }
        .help-card p { color: var(--text-secondary); font-size: 0.8125rem; margin: 0; line-height: 1.5; }

        /* ============ 17. 分割线 ============ */
        hr {
            border: none;
            height: 1px;
            background: var(--border-subtle);
            margin: 1rem 0;
        }

        /* ============ 18. Tags ============ */
        .tag {
            display: inline-block;
            padding: 0.125rem 0.5rem;
            border-radius: var(--radius-sm);
            font-size: 0.6875rem;
            font-weight: 600;
            letter-spacing: 0;
        }
        .tag-up { background: var(--up-bg); color: var(--up-color); }
        .tag-down { background: var(--down-bg); color: var(--down-color); }
        .tag-neutral { background: var(--bg-elevated); color: var(--text-tertiary); }

        /* ============ 19. 折叠面板 ============ */
        [data-testid="stExpander"] {
            border: 1px solid var(--border-subtle) !important;
            border-radius: var(--radius-lg) !important;
            background: var(--bg-card) !important;
            box-shadow: var(--shadow-xs);
            transition: box-shadow 0.2s ease, border-color 0.2s ease;
        }
        [data-testid="stExpander"]:hover {
            border-color: var(--border-default);
        }
        [data-testid="stExpander"] summary {
            padding: 0.625rem 0.875rem;
            font-weight: 600;
            color: var(--text-primary);
            font-size: 0.875rem;
        }
        [data-testid="stExpander"] summary:hover {
            background: var(--bg-elevated) !important;
            border-radius: var(--radius-md);
        }

        /* ============ 20. Tabs ============ */
        .stTabs [data-baseweb="tab-list"] { gap: 4px; }
        .stTabs [data-baseweb="tab"] {
            border-radius: var(--radius-md);
            padding: 0.375rem 0.875rem;
            color: var(--text-tertiary);
            font-weight: 500;
            font-size: 0.8125rem;
            transition: all 0.15s ease;
        }
        .stTabs [data-baseweb="tab"]:hover {
            color: var(--text-secondary);
            background: var(--bg-elevated);
        }
        .stTabs [aria-selected="true"] {
            background: var(--primary-50) !important;
            color: var(--primary-600) !important;
            font-weight: 600 !important;
        }

        /* ============ 21. Plotly 图表容器 ============ */
        .js-plotly-plot {
            border: 1px solid var(--border-subtle);
            border-radius: var(--radius-lg);
            background: var(--bg-card);
            box-shadow: var(--shadow-xs);
            padding: 4px;
        }

        /* ============ 22. Popover ============ */
        [data-testid="stPopover"] > div > div {
            border-radius: var(--radius-md) !important;
        }

        /* ============ 23. Checkbox & Radio ============ */
        label[data-baseweb="checkbox"],
        label[data-baseweb="radio"] {
            font-size: 0.8125rem !important;
            color: var(--text-secondary) !important;
        }

        /* ============ 24. Streamlit columns 移动端强制堆叠 ============ */
        @media (max-width: 768px) {
            div[data-testid="stColumn"] {
                flex: 0 0 100% !important;
                max-width: 100% !important;
                min-width: 0 !important;
            }
        }

        /* ============ 25. 响应式 —— 平板 (768-1024px) ============ */
        @media (max-width: 1024px) {
            [data-testid="stAppViewContainer"] .block-container {
                max-width: 100% !important;
                padding-left: 1rem !important;
                padding-right: 1rem !important;
            }
        }

        /* ============ 26. 响应式 —— 手机 (≤768px) ============ */
        @media (max-width: 768px) {
            /* 标题字号收缩 */
            h1 { font-size: 1.25rem !important; }
            h2 { font-size: 1.0625rem !important; }
            h3 { font-size: 0.9375rem !important; }
            h4 { font-size: 0.875rem !important; }

            /* Hero 横幅收缩 */
            .hero-banner { padding: 0.75rem 0.875rem; margin-bottom: 0.75rem; }
            .hero-banner h1 { font-size: 1.0625rem !important; }
            .hero-banner p { font-size: 0.75rem; }

            /* 侧边栏变成全屏抽屉 */
            section[data-testid="stSidebar"] {
                position: fixed !important;
                z-index: 2147483001 !important;
                width: 88vw !important;
                max-width: 360px !important;
                height: 100vh !important;
                box-shadow: 8px 0 32px rgba(0,0,0,0.12);
            }
            section[data-testid="stSidebar"] > div:first-child {
                padding-top: 3rem;
            }
            [data-testid="stAppViewContainer"] { padding-left: 0 !important; }

            /* 侧边栏收起按钮放大 (touch target) */
            [data-testid="stSidebarCollapsedControl"],
            [data-testid="collapsedControl"] {
                top: 0.25rem !important;
                left: 0.25rem !important;
            }
            [data-testid="stSidebarCollapsedControl"] button,
            [data-testid="collapsedControl"] button {
                width: 40px !important;
                height: 40px !important;
            }

            /* 品牌按钮缩小 */
            section[data-testid="stSidebar"] button[kind="secondary"]:first-of-type {
                font-size: 1.0625rem !important;
                padding: 0.25rem 0.375rem !important;
            }

            /* 导航项 touch target 放大 */
            section[data-testid="stSidebar"] [data-testid="stRadioOption"] {
                padding: 0.75rem 1rem !important;
            }
            section[data-testid="stSidebar"] [data-testid="stRadioGroup"] p {
                font-size: 0.9375rem !important;
            }

            /* Metric 卡片适配 */
            div[data-testid="stMetric"] {
                padding: 0.625rem 0.75rem !important;
                border-radius: var(--radius-md) !important;
            }
            div[data-testid="stMetric"] [data-testid="stMetricValue"] {
                font-size: 1.125rem !important;
            }
            div[data-testid="stMetric"] label {
                font-size: 0.6875rem !important;
            }

            /* 按钮全宽 + touch target */
            .stButton > button {
                width: 100% !important;
                min-height: 44px !important;
                font-size: 0.875rem !important;
                padding: 0.625rem 1rem !important;
            }
            .stDownloadButton > button {
                width: 100% !important;
                min-height: 44px !important;
            }

            /* 顶部快捷入口 — 手机端两行布局 */
            div[data-testid="stHorizontalBlock"] {
                flex-wrap: wrap !important;
                gap: 6px !important;
            }
            div[data-testid="stHorizontalBlock"] > div {
                flex: 1 1 32% !important;
                min-width: 0 !important;
            }
            .stHorizontalBlock .stButton > button,
            div[data-testid="stHorizontalBlock"] .st-key-tn_ .stButton > button {
                padding: 0.5rem 0.375rem !important;
                font-size: 0.75rem !important;
                min-height: 40px !important;
            }
            /* 分割线 */
            div[data-testid="stHorizontalBlock"] + hr,
            div[data-testid="stVerticalBlock"] > hr:last-child {
                margin-top: 0.75rem;
                margin-bottom: 0.5rem;
            }

            /* 表格横向滚动 + 字号缩小 */
            [data-testid="stDataFrame"] {
                overflow-x: auto !important;
                max-width: 100% !important;
                -webkit-overflow-scrolling: touch;
            }
            [data-testid="stDataFrame"] th {
                font-size: 0.6875rem !important;
                padding: 0.5rem 0.5rem !important;
            }
            [data-testid="stDataFrame"] td {
                font-size: 0.75rem !important;
                padding: 0.375rem 0.5rem !important;
            }

            /* 输入控件 touch target */
            .stNumberInput input,
            .stTextInput input,
            .stDateInput input,
            [data-baseweb="select"] > div {
                min-height: 44px !important;
                font-size: 0.875rem !important;
            }
            .stSelectbox label,
            .stNumberInput label,
            .stTextInput label {
                font-size: 0.75rem !important;
            }

            /* Tabs 紧凑 */
            .stTabs [data-baseweb="tab-list"] {
                gap: 2px;
                flex-wrap: wrap;
            }
            .stTabs [data-baseweb="tab"] {
                padding: 0.375rem 0.625rem !important;
                font-size: 0.75rem !important;
            }

            /* Expander 紧凑 */
            [data-testid="stExpander"] summary {
                padding: 0.75rem 0.875rem !important;
                font-size: 0.875rem !important;
            }

            /* Plotly 图表高度缩减 */
            .js-plotly-plot .plotly {
                height: auto !important;
            }
            div[data-testid="stPlotlyChart"] > div {
                height: auto !important;
            }

            /* 折叠面板内图表 */
            [data-testid="stExpander"] .js-plotly-plot {
                padding: 2px;
            }

            /* 页面主容器 */
            [data-testid="stAppViewContainer"] .block-container {
                padding-top: 0.75rem !important;
                padding-bottom: 1rem !important;
                padding-left: 0.75rem !important;
                padding-right: 0.75rem !important;
            }

            /* 提示框 touch target */
            div.stSuccess, div.stError, div.stInfo, div.stWarning {
                padding: 0.75rem 0.875rem !important;
                font-size: 0.8125rem !important;
            }
        }

        /* ============ 27. 响应式 —— 小屏手机 (≤480px) ============ */
        @media (max-width: 480px) {
            /* 顶部快捷入口 — 三列 */
            div[data-testid="stHorizontalBlock"] > div {
                flex: 1 1 31% !important;
            }

            /* 侧边栏更窄 */
            section[data-testid="stSidebar"] {
                width: 92vw !important;
            }

            /* Hero 横幅更紧凑 */
            .hero-banner { padding: 0.625rem 0.75rem; }

            /* 分割线 */
            hr { margin: 0.75rem 0; }
        }

        /* ============ 28. 响应式 —— 横屏手机 ============ */
        @media (max-height: 500px) and (orientation: landscape) {
            section[data-testid="stSidebar"] {
                width: 70vw !important;
                max-width: 320px !important;
            }
            [data-testid="stAppViewContainer"] .block-container {
                padding-top: 0.5rem !important;
            }
            header[data-testid="stHeader"] {
                height: 2rem !important;
                min-height: 2rem !important;
            }
        }

        /* ================================================================ */
        /* ============ 赛博朋克主题 (CYBERPUNK THEME OVERRIDE) ============ */
        /* ================================================================ */

        /* ---- 设计 Token: 最小色板 (霓虹青 + 电光蓝紫) ---- */
        :root {
            /* 背景色阶 (深→浅) */
            --cp-bg-0: #05050f;              /* 全局底色 深空黑 */
            --cp-bg-1: #0a0a1f;              /* 侧边栏/容器底 深紫黑 */
            --cp-bg-2: #141430;              /* 卡片/面板底 */
            --cp-bg-3: #1c1c3e;              /* 悬浮/高亮底 */
            /* 主色: 霓虹青 (统一主色调) */
            --cp-primary: #00e5ff;           /* 主霓虹青 */
            --cp-primary-dim: #00b8cc;       /* 暗青 (边框/次要) */
            --cp-primary-glow: rgba(0, 229, 255, 0.5);
            /* 强调色: 电光蓝紫 (点缀) */
            --cp-accent: #7c6cff;            /* 电光蓝紫 */
            /* 语义色 (去艳化, A股红涨绿跌) */
            --cp-up: #ff4d6d;                /* 涨: 柔红 */
            --cp-down: #3ddc84;              /* 跌: 柔绿 */
            /* 文字 (高对比) */
            --cp-text: #f5f8ff;              /* 主文字 亮冷白 */
            --cp-text-dim: #c0cbe8;          /* 次要文字 (提亮保证可读) */
            --cp-text-faint: #6b7596;        /* 辅助文字 (仅标签/说明) */
            /* 边框 */
            --cp-border: rgba(0, 229, 255, 0.22);
            --cp-border-strong: rgba(0, 229, 255, 0.5);
            /* 发光 */
            --cp-glow: 0 0 8px rgba(0, 229, 255, 0.5), 0 0 20px rgba(0, 229, 255, 0.25);

            /* ---- 覆盖 Streamlit 原生主题变量 (使 st.success/tabs/info 等走暗色) ---- */
            --primary-50: rgba(0, 229, 255, 0.10);
            --primary-100: rgba(0, 229, 255, 0.18);
            --primary-200: rgba(0, 229, 255, 0.30);
            --primary-300: rgba(0, 229, 255, 0.50);
            --primary-400: rgba(0, 229, 255, 0.70);
            --primary-500: #00e5ff;
            --primary-600: #00b8cc;
            --primary-700: #008a99;
            --bg-page: #05050f;
            --bg-card: #141430;
            --bg-elevated: #1c1c3e;
            --border-subtle: rgba(0, 229, 255, 0.22);
            --border-default: rgba(0, 229, 255, 0.35);
            --text-primary: #f5f8ff;
            --text-secondary: #c0cbe8;
            --text-tertiary: #8b95b5;
            --text-quaternary: #6b7596;
        }

        /* ---- 全局背景: 深空黑 + 淡网格 ---- */
        .stApp {
            background:
                radial-gradient(ellipse at 15% 0%, rgba(124, 108, 255, 0.12) 0%, transparent 45%),
                radial-gradient(ellipse at 85% 100%, rgba(0, 229, 255, 0.08) 0%, transparent 45%),
                linear-gradient(180deg, var(--cp-bg-0) 0%, var(--cp-bg-1) 100%) !important;
            background-attachment: fixed !important;
        }
        .stApp::before {
            content: "";
            position: fixed;
            inset: 0;
            background-image:
                linear-gradient(rgba(0, 229, 255, 0.025) 1px, transparent 1px),
                linear-gradient(90deg, rgba(0, 229, 255, 0.025) 1px, transparent 1px);
            background-size: 40px 40px;
            pointer-events: none;
            z-index: 0;
        }
        /* 扫描线: 极淡质感, 不挡字 */
        .stApp::after {
            content: "";
            position: fixed;
            inset: 0;
            background: repeating-linear-gradient(
                0deg, transparent, transparent 3px,
                rgba(0, 0, 0, 0.05) 3px, rgba(0, 0, 0, 0.05) 4px
            );
            pointer-events: none;
            z-index: 9998;
            opacity: 0.10;
        }

        /* ---- 文字 (高对比, 仅文本节点) ---- */
        html, body, p, span, li, label, td, th {
            color: var(--cp-text) !important;
        }
        h1, h2, h3, h4 {
            color: var(--cp-primary) !important;
            text-shadow: 0 0 10px var(--cp-primary-glow) !important;
            letter-spacing: 0.05em !important;
        }
        h1, h2 { font-family: 'Courier New', 'Consolas', monospace !important; }
        h2 { border-bottom: 1px solid var(--cp-border); padding-bottom: 0.3rem; }

        /* ---- 侧边栏 ---- */
        section[data-testid="stSidebar"] {
            background: linear-gradient(180deg, var(--cp-bg-1) 0%, var(--cp-bg-0) 100%) !important;
            border-right: 1px solid var(--cp-border) !important;
            box-shadow: 2px 0 20px rgba(0, 229, 255, 0.08) !important;
        }
        section[data-testid="stSidebar"] [data-testid="stRadioGroup"] > div[data-selected="true"] {
            background: rgba(0, 229, 255, 0.10) !important;
            border-left: 2px solid var(--cp-primary) !important;
        }
        section[data-testid="stSidebar"] [data-testid="stRadioGroup"] > div[data-selected="true"] p {
            color: var(--cp-primary) !important;
        }
        section[data-testid="stSidebar"] [data-testid="stRadioGroup"] p {
            color: var(--cp-text-dim) !important;
        }
        section[data-testid="stSidebar"] label { color: var(--cp-text-dim) !important; }
        /* 侧边栏品牌按钮 */
        section[data-testid="stSidebar"] button[kind="secondary"]:first-of-type {
            color: var(--cp-primary) !important;
            text-shadow: 0 0 10px var(--cp-primary-glow) !important;
            font-family: 'Courier New', monospace !important;
        }

        /* ---- Metric 卡片 ---- */
        div[data-testid="stMetric"] {
            background: linear-gradient(135deg, var(--cp-bg-2) 0%, var(--cp-bg-1) 100%) !important;
            border: 1px solid var(--cp-border) !important;
            border-radius: 8px !important;
            padding: 0.75rem 1rem !important;
            box-shadow: 0 0 10px rgba(0, 229, 255, 0.06) !important;
            transition: all 0.25s ease !important;
        }
        div[data-testid="stMetric"]:hover {
            border-color: var(--cp-primary) !important;
            box-shadow: var(--cp-glow) !important;
        }
        /* Metric 标签 (覆盖所有可能结构, 高优先级强制亮色) */
        div[data-testid="stMetric"] [data-testid="stMetricLabel"],
        div[data-testid="stMetric"] [data-testid="stMetricLabel"] *,
        div[data-testid="stMetric"] label,
        div[data-testid="stMetric"] > div:first-child,
        div[data-testid="stMetric"] div[class*="label"],
        div[data-testid="stMetric"] div[class*="Label"] {
            color: var(--cp-text) !important;
            opacity: 1 !important;
            font-size: 0.85rem !important;
        }
        /* Metric 数值 (加强发光) */
        div[data-testid="stMetric"] [data-testid="stMetricValue"],
        div[data-testid="stMetric"] [data-testid="stMetricValue"] * {
            color: var(--cp-primary) !important;
            font-family: 'Courier New', 'Consolas', monospace !important;
            font-weight: 700 !important;
            text-shadow: 0 0 12px var(--cp-primary-glow), 0 0 4px var(--cp-primary-glow) !important;
        }
        /* Metric 涨跌 (A股红涨绿跌, 去艳化) */
        div[data-testid="stMetric"] [data-testid="stMetricDelta"] {
            color: var(--cp-up) !important;
        }
        [data-testid="stMetricDelta"] svg { display: none; }

        /* ---- 表格 (st.dataframe) ---- */
        .stDataFrame, [data-testid="stDataFrame"] {
            border: 1px solid var(--cp-border) !important;
            border-radius: 8px !important;
            overflow: hidden !important;
            background: var(--cp-bg-2) !important;
        }
        /* streamlit 已切换 dark 主题, dataframe canvas 自带暗色, 此处仅统一容器色 */
        [data-testid="stDataFrame"] div[role="grid"],
        [data-testid="stDataFrame"] [data-testid="stDataFrameGlideDataEditor"] {
            background: var(--cp-bg-2) !important;
        }
        [data-testid="stDataFrame"] table { background: var(--cp-bg-2) !important; }
        [data-testid="stDataFrame"] th,
        [data-testid="stDataFrame"] [role="columnheader"] {
            background: linear-gradient(180deg, rgba(0, 229, 255, 0.12) 0%, rgba(0, 229, 255, 0.04) 100%) !important;
            color: var(--cp-primary) !important;
            border-bottom: 1px solid var(--cp-border-strong) !important;
            font-family: 'Courier New', monospace !important;
        }
        [data-testid="stDataFrame"] td,
        [data-testid="stDataFrame"] [role="gridcell"] {
            border-bottom: 1px solid rgba(0, 229, 255, 0.06) !important;
            color: var(--cp-text) !important;
        }
        [data-testid="stDataFrame"] tr:hover td,
        [data-testid="stDataFrame"] [role="row"]:hover [role="gridcell"] {
            background: rgba(0, 229, 255, 0.05) !important;
        }

        /* ---- 按钮 (兼容 .stButton 与 [data-testid="stButton"]) ---- */
        .stButton > button,
        [data-testid="stButton"] > button,
        button[kind="primary"],
        button[kind="secondary"] {
            background: linear-gradient(135deg, rgba(0, 229, 255, 0.12) 0%, rgba(124, 108, 255, 0.12) 100%) !important;
            border: 1px solid var(--cp-primary) !important;
            color: var(--cp-primary) !important;
            border-radius: 4px !important;
            font-family: 'Courier New', monospace !important;
            letter-spacing: 0.05em !important;
            font-size: 0.8rem !important;
            transition: all 0.2s ease !important;
            box-shadow: 0 0 6px rgba(0, 229, 255, 0.15) !important;
        }
        .stButton > button:hover,
        [data-testid="stButton"] > button:hover,
        button[kind="primary"]:hover,
        button[kind="secondary"]:hover {
            background: linear-gradient(135deg, rgba(0, 229, 255, 0.25) 0%, rgba(124, 108, 255, 0.25) 100%) !important;
            box-shadow: var(--cp-glow) !important;
        }
        /* 选中/禁用态的策略胶囊 */
        .stButton > button:disabled,
        [data-testid="stButton"] > button:disabled,
        button[kind="primary"]:disabled,
        button[kind="secondary"]:disabled {
            background: linear-gradient(135deg, rgba(0, 229, 255, 0.25) 0%, rgba(124, 108, 255, 0.25) 100%) !important;
            color: var(--cp-primary) !important;
            border-color: var(--cp-primary) !important;
            opacity: 1 !important;
        }

        /* ---- 输入框 / 选择器 ---- */
        .stTextInput input, .stNumberInput input, .stTextArea textarea,
        .stSelectbox [data-baseweb="select"], .stMultiSelect [data-baseweb="select"] {
            background: var(--cp-bg-2) !important;
            border: 1px solid var(--cp-border) !important;
            color: var(--cp-text) !important;
            border-radius: 4px !important;
        }
        .stTextInput input:focus, .stNumberInput input:focus, .stTextArea textarea:focus {
            border-color: var(--cp-primary) !important;
            box-shadow: var(--cp-glow) !important;
        }
        /* 数字输入框的 +/- 按钮 */
        .stNumberInput button {
            background: var(--cp-bg-3) !important;
            color: var(--cp-primary) !important;
            border-color: var(--cp-border) !important;
        }
        .stNumberInput button:hover {
            background: rgba(0, 229, 255, 0.15) !important;
        }
        /* 日期输入框 */
        .stDateInput input {
            background: var(--cp-bg-2) !important;
            border: 1px solid var(--cp-border) !important;
            color: var(--cp-text) !important;
            border-radius: 4px !important;
        }
        /* 滑块 (range input) —— 原生控件需要单独覆盖 */
        input[type="range"] {
            background: var(--cp-bg-3) !important;
            border-radius: 4px !important;
        }
        input[type="range"]::-webkit-slider-runnable-track {
            background: linear-gradient(90deg, var(--cp-primary), var(--cp-accent)) !important;
            border-radius: 4px !important;
            height: 6px !important;
        }
        input[type="range"]::-webkit-slider-thumb {
            background: var(--cp-primary) !important;
            border: 2px solid var(--cp-bg-0) !important;
            border-radius: 50% !important;
            box-shadow: 0 0 6px var(--cp-primary) !important;
            margin-top: -5px !important;
        }
        input[type="range"]::-moz-range-track {
            background: linear-gradient(90deg, var(--cp-primary), var(--cp-accent)) !important;
            border-radius: 4px !important;
            height: 6px !important;
        }
        input[type="range"]::-moz-range-thumb {
            background: var(--cp-primary) !important;
            border: 2px solid var(--cp-bg-0) !important;
            border-radius: 50% !important;
            box-shadow: 0 0 6px var(--cp-primary) !important;
        }
        /* 弹窗 (st.dialog) 暗色 */
        [data-testid="stDialog"] {
            background: var(--cp-bg-1) !important;
            border: 1px solid var(--cp-border) !important;
        }
        /* 弹窗内所有 DIV 默认透明 (避免 Streamlit 内部白底透出) */
        [data-testid="stDialog"] div {
            background: transparent !important;
        }
        [data-testid="stDialog"] [data-testid="stVerticalBlock"] {
            background: transparent !important;
        }
        [data-testid="stDialog"] header,
        [data-testid="stDialogTitle"] {
            color: var(--cp-primary) !important;
            background: var(--cp-bg-1) !important;
        }
        /* 弹窗关闭按钮 (X) */
        [data-testid="stDialog"] button[aria-label="Close"] {
            background: var(--cp-bg-3) !important;
            color: var(--cp-text-dim) !important;
        }
        [data-testid="stDialog"] button[aria-label="Close"]:hover {
            background: rgba(0, 229, 255, 0.15) !important;
            color: var(--cp-primary) !important;
        }
        /* 下拉选项 */
        [data-baseweb="popover"] ul {
            background: var(--cp-bg-2) !important;
            border: 1px solid var(--cp-border) !important;
        }
        [data-baseweb="popover"] li {
            color: var(--cp-text) !important;
        }
        [data-baseweb="popover"] li[aria-selected="true"],
        [data-baseweb="popover"] li:hover {
            background: rgba(0, 229, 255, 0.12) !important;
            color: var(--cp-primary) !important;
        }

        /* ---- 滑块 ---- */
        [data-testid="stSlider"] [role="slider"] {
            background: var(--cp-primary) !important;
            box-shadow: 0 0 8px var(--cp-primary) !important;
        }
        [data-testid="stSlider"] > div > div > div > div {
            background: linear-gradient(90deg, var(--cp-primary), var(--cp-accent)) !important;
        }

        /* ---- 选项卡 (Tabs) ---- */
        .stTabs [data-baseweb="tab-list"] {
            background: var(--cp-bg-2) !important;
            border-bottom: 1px solid var(--cp-border) !important;
        }
        .stTabs [data-baseweb="tab"] {
            color: var(--cp-text-dim) !important;
            font-family: 'Courier New', monospace !important;
        }
        .stTabs [aria-selected="true"] {
            color: var(--cp-primary) !important;
            border-bottom: 2px solid var(--cp-primary) !important;
        }

        /* ---- 展开器 / 容器 ---- */
        .streamlit-expanderHeader, [data-testid="stExpander"] {
            background: var(--cp-bg-2) !important;
            border: 1px solid var(--cp-border) !important;
            border-radius: 6px !important;
        }
        .streamlit-expanderHeader:hover {
            border-color: var(--cp-primary) !important;
        }

        /* ---- 原生提示框 (success/info/warning/error) ---- */
        [data-testid="stAlert"] {
            background: var(--cp-bg-2) !important;
            border: 1px solid var(--cp-border) !important;
            border-radius: 6px !important;
        }
        [data-testid="stAlert"] p, [data-testid="stAlert"] div {
            color: var(--cp-text) !important;
        }
        /* success 绿框 */
        [data-testid="stAlert"][data-testid*="success"],
        .stAlert[data-testid*="success"] {
            border-color: rgba(61, 220, 132, 0.4) !important;
        }

        /* ---- 列容器 (防止 st.columns 透出白底) ---- */
        [data-testid="column"], [data-testid="stColumn"] {
            background: transparent !important;
        }
        [data-testid="stHorizontalBlock"] {
            gap: 1rem !important;
        }

        /* ---- 代码块 ---- */
        /* 中文语境绿=亏损: 代码芯片不用绿色文字/边框, 改主题冷青色中性标识 */
        code, pre {
            font-family: 'Courier New', 'Consolas', monospace !important;
            background: var(--cp-bg-2) !important;
            color: var(--cp-text) !important;
            border: 1px solid rgba(0, 229, 255, 0.25) !important;
            border-radius: 4px !important;
        }

        /* ---- 顶部 Header ---- */
        header[data-testid="stHeader"] {
            background: rgba(5, 5, 15, 0.8) !important;
            backdrop-filter: blur(8px);
            border-bottom: 1px solid var(--cp-border) !important;
        }

        /* ---- 滚动条 ---- */
        ::-webkit-scrollbar { width: 8px; height: 8px; }
        ::-webkit-scrollbar-track { background: var(--cp-bg-1); }
        ::-webkit-scrollbar-thumb {
            background: linear-gradient(180deg, var(--cp-primary), var(--cp-accent));
            border-radius: 4px;
        }
        ::-webkit-scrollbar-thumb:hover {
            background: var(--cp-primary);
            box-shadow: 0 0 8px var(--cp-primary);
        }

        /* ---- 主内容区 ---- */
        .block-container, [data-testid="stAppViewContainer"] {
            background: transparent !important;
        }

        /* ---- Markdown 表格 ---- */
        .stMarkdown table {
            background: var(--cp-bg-2) !important;
            border: 1px solid var(--cp-border) !important;
            border-radius: 6px !important;
            overflow: hidden !important;
        }
        .stMarkdown th {
            background: rgba(0, 229, 255, 0.10) !important;
            color: var(--cp-primary) !important;
            border-bottom: 1px solid var(--cp-border-strong) !important;
        }
        .stMarkdown td {
            border-bottom: 1px solid rgba(0, 229, 255, 0.08) !important;
            color: var(--cp-text) !important;
        }

        /* ---- 进度条 ---- */
        [data-testid="stProgress"] > div > div > div {
            background: linear-gradient(90deg, var(--cp-primary), var(--cp-accent)) !important;
            box-shadow: 0 0 8px var(--cp-primary) !important;
        }

        /* ---- Spinner ---- */
        [data-testid="stSpinner"] svg circle {
            stroke: var(--cp-primary) !important;
        }

        /* ---- 图表文字 (Plotly/Altair SVG) 提亮 ---- */
        [data-testid="stPlotlyChart"] svg text,
        [data-testid="stVegaLiteChart"] svg text,
        [data-testid="stArrowVegaLiteChart"] svg text {
            fill: var(--cp-text) !important;
            font-weight: 500 !important;
        }
        /* 图表坐标轴/网格线 (只作用于轴与网格, 绝不能碰数据线 trace) */
        [data-testid="stPlotlyChart"] svg .gridlayer path,
        [data-testid="stPlotlyChart"] svg .axislayer-above path,
        [data-testid="stPlotlyChart"] svg .zerolinelayer path {
            stroke: rgba(168, 180, 212, 0.22) !important;
        }
        /* 图表容器背景 */
        [data-testid="stPlotlyChart"], [data-testid="stArrowVegaLiteChart"],
        [data-testid="stVegaLiteChart"] {
            background: var(--cp-bg-2) !important;
            border-radius: 8px !important;
        }
        /* Plotly 内部白底覆盖 (SVG rect fill) */
        .js-plotly-plot .bg,
        .js-plotly-plot .bgplot,
        .js-plotly-plot rect[fill="white"],
        .js-plotly-plot rect[fill="#fff"],
        .js-plotly-plot rect[fill="#ffffff"],
        .js-plotly-plot rect[fill="rgb(255,255,255)"] {
            fill: var(--cp-bg-2) !important;
        }
        .js-plotly-plot .plot-container,
        .js-plotly-plot .svg-container {
            background: var(--cp-bg-2) !important;
        }

        /* ---- 覆盖内联白底卡片组件 (市场卡片/新闻/稳健性等) ---- */
        .card, .m, .news-card {
            background: var(--cp-bg-2) !important;
            border: 1px solid var(--cp-border) !important;
            color: var(--cp-text) !important;
        }
        .card .nm, .card .gp, .card .meta,
        .m .nm, .m .gp, .m .meta {
            color: var(--cp-text-dim) !important;
        }
        .card .px, .m .px {
            color: var(--cp-primary) !important;
        }
        /* 新闻卡片文字 */
        .news-card-title { color: var(--cp-text) !important; }
        .news-card-content { color: var(--cp-text-dim) !important; }
        .news-card-meta .src { color: var(--cp-primary) !important; }
        .news-card-meta .time { color: var(--cp-text-faint) !important; }
        .chart {
            background: var(--cp-bg-2) !important;
            border: 1px solid var(--cp-border) !important;
        }
        /* 内联表格白底覆盖 */
        table[style*="background:#fff"], table[style*="background: #fff"] {
            background: var(--cp-bg-2) !important;
        }

    </style>
    """, unsafe_allow_html=True)

    # 涨跌色随界面语言覆盖 (中文涨红跌绿 / 英文涨绿跌红) —— 同 :root 后者胜出
    _mc = market_colors()
    st.markdown(f"""
    <style>
        :root {{
            --up-color: {_mc['up']}; --up-bg: {_mc['up_bg']}; --up-border: {_mc['up_border']};
            --down-color: {_mc['down']}; --down-bg: {_mc['down_bg']}; --down-border: {_mc['down_border']};
        }}
    </style>
    """, unsafe_allow_html=True)
