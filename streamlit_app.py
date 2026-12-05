"""
托米量化 —— A股多策略量化平台 Streamlit 应用
启动: streamlit run streamlit_app.py
"""
import streamlit as st
import pandas as pd
import numpy as np
import plotly.graph_objects as go
from plotly.subplots import make_subplots
from datetime import datetime, timedelta
import os
import json
import sys
import time
import threading

# DoH 兜底: NAS 路由器可能劫持 UDP 53, 系统 DNS 失败时走阿里 DoH
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
try:
    import doh_patch
    doh_patch.install()
except Exception:
    pass

# 导入本地回测引擎
from backtest_engine import (
    STRATEGIES, run_backtest, get_today_picks,
    serialize_result, deserialize_result,
    MarketCapStrategy,
)
import data_store
import news_fetcher
import perf_report
import price_limits
import robust_backtest as rb
import bt_best_state as bbs
from world_map_countries import COUNTRY_PATHS, TRACKED_COUNTRIES   # 国家轮廓 (equirectangular)

try:
    import fast_backtest as fastbt
except Exception:      # 向量化内核缺失时自动退回旧引擎
    fastbt = None


def run_backtest_auto(feat, select_fn, strategy_params=None, **kwargs):
    """向量化引擎优先 (约 70x), 不支持时回退到事件驱动引擎"""
    if fastbt is not None and fastbt.supports_fast(select_fn):
        try:
            return fastbt.run_fast(feat, select_fn, strategy_params, **kwargs)
        except Exception:
            pass
    return run_backtest(feat, select_fn, strategy_params, **kwargs)


data_store.init_db()   # 幂等建表, 防止首次启动时表不存在


# feat 后台预热 + 指纹变更监听: feat_cache.pkl 约 1.2GB / 6476 标的, 冷读约 6~9s,
# 重算 (load_all_bars 38s + compute_factors 97s) 约 2 分钟。
# 放常驻守护线程在开机阶段就加载进 data_store._feat_memo; 每日盘后数据更新→指纹变化时
# 也自动后台重载, 用户点进计算页始终命中进程 memo。
# 盘后补全会把当日 K 线一条条写进来, 指纹每隔几十秒就变; 此时重算因子纯属浪费
# (算一次约 2 分钟, 没算完数据又变了), 因此等指纹稳定 FEAT_SETTLE_SEC 秒后再加载。
# 用 @st.cache_resource 包裹: Streamlit 每次 rerun 都会重跑本模块, 须保证线程只启动一次。
def _feat_watch_loop():
    last_fp = None
    changed_at = time.time()
    first_run = True
    while True:
        try:
            fp = data_store.data_fingerprint()
            if fp != last_fp:
                last_fp = fp
                changed_at = time.time()
                # 开机第一次无条件预热: 磁盘缓存命中约 6~9s; 未命中才重算一次 (~2 分钟)
                if first_run or data_store.feat_cache_matches(fp):
                    data_store.load_feat_cached(fp)
                first_run = False
            elif time.time() - changed_at >= data_store.FEAT_SETTLE_SEC:
                data_store.load_feat_cached(fp)   # 数据已稳定, 后台重算一次
        except Exception:
            pass
        time.sleep(30)


@st.cache_resource(show_spinner=False)
def _start_feat_watcher() -> bool:
    threading.Thread(target=_feat_watch_loop, name="feat-watcher", daemon=True).start()
    return True


_start_feat_watcher()


# 模拟交易调度: 由常驻 update_worker 进程每 60 秒推进一次 (不放在网页线程里,
# 否则没人打开页面就不会运行, 容器重启后也要等首次访问才启动)。
# 账户完全自动运行, 网页端不提供手动推进/暂停; 不需要的账户可在卡片右上角删除。

# 研究阶段: 界面暴露「ETF策略」与「市值策略(股票)」两个入口, 共用 MarketCapStrategy 引擎
# 顺序即界面顺序, 第一项为默认选中: ETF 在前 (2026-11-24 用户要求)
VISIBLE_STRATEGIES = ("ETF策略", "ETF调仓策略", "ETF网格策略", "市值策略")
# 走 MarketCapStrategy 类的策略: 参数由 _bt_params 组装, 不依赖 STRATEGIES 函数表
CLASS_STRATEGIES = ("市值策略", "ETF策略")
STRATEGY_NAMES = ([k for k in STRATEGIES if k in VISIBLE_STRATEGIES]
                  + [k for k in VISIBLE_STRATEGIES if k not in STRATEGIES])

# 首页「策略绩效概览」并排对比的策略 (ETF调仓策略回测较慢, 不放进首页对比)
DASH_STRATEGIES = ["ETF策略", "市值策略"]

# 参数寻优: 每个策略可扫描的数值参数
SWEEP_TUNABLES = {
    "小市值轮动·戴维斯双击": {
        "cap_max": "市值上限(亿)", "ret_20_min": "20日涨幅下限(%)",
        "ret_60_min": "60日涨幅下限(%)", "turn_min": "换手率下限(%)",
        "turn_max": "换手率上限(%)", "volume_ratio_min": "量比下限",
    },
    "动量+均线+小市值": {
        "ret_20_min": "20日涨幅下限(%)", "cap_max": "市值上限(亿)",
        "turn_min": "换手率下限(%)", "turn_max": "换手率上限(%)",
    },
}


def _parse_series(txt: str) -> list:
    """'3,5,8' / '3 5 8' -> [3, 5, 8]"""
    out = []
    for tok in str(txt).replace(",", " ").replace("，", " ").split():
        try:
            v = float(tok)
        except ValueError:
            continue
        out.append(int(v) if v.is_integer() else v)
    return out

CLOSE_TIME_DISPLAY = f"{os.environ.get('CLOSE_HOUR', '15')}:{os.environ.get('CLOSE_MINUTE', '35')}"

# 成交流水「原因」的中文展示 (引擎内部代号 → 用户可读说明)
FILL_REASON_LABELS = {
    "mc_new_entry": "市值建仓",
    "mc_rebalance": "市值调仓",
    "rebalance": "调仓换股",
    "ma30_exit": "MA30走弱清仓",
    "abs_mom_exit": "绝对动量清仓",
    "rank_drop": "排名跌出换股",
    "hold_expire": "持有到期",
    "limit_up": "涨停卖出",
    "现金安全垫补足": "现金保护加卖",
}


def _parse_codes(txt: str) -> list:
    """'159509, 600719' -> ['sz159509', 'sh600719'] (6位数字自动补交易所前缀)"""
    out = []
    for tok in str(txt).replace(",", " ").replace("，", " ").split():
        c = tok.strip().lower()
        if c[:2] in ("sh", "sz") and len(c) >= 8:
            out.append(c)
            continue
        if len(c) == 6 and c.isdigit():
            out.append(("sh" if c[0] in "569" else "sz") + c)
    return out


# ==================== 国际化 (i18n) ====================
# 界面语言在「参数设置」里切换, 全站只显示一种语言
# 参考「量化大师」的导航结构: 一级菜单 + 子菜单
# 扁平导航: 所有功能直接平铺在侧边栏, 用空行 / st.divider 分组
# 元组: (page_key, zh_label, en_label, group_after)
#   group_after: 若 True, 该项下方会多一条分隔线 (视觉分组)
FLAT_NAV = [
    ("home",       "🏠 量化大师",   "🏠 Home",        False),
    ("backtest",   "🔬 策略回测",   "🔬 Backtest",    False),
    ("picks",      "🎯 今日选股",   "🎯 Daily Picks", False),
    ("lab",        "🧩 策略实验室",   "🧩 Strategy Lab",  False),
    ("ml",         "🧪 ML 训练",     "🧪 ML Training",   False),
    ("portfolio",  "💼 模拟交易",   "💼 Sim Trade",   True),   # 空一行, 策略区结束
    ("news",       "📰 财经资讯",   "📰 News",        True),   # 空一行
    ("data",       "💾 数据管理",   "💾 Data Center", False),
    ("settings",   "⚙️ 参数设置",   "⚙️ Settings",    False),
    ("help",       "❓ 帮助",       "❓ Help",        False),
]
_PAGE_LABEL = {}
for k, zh, en, _ in FLAT_NAV:
    _PAGE_LABEL[k] = (zh, en)

# 保留 MAIN_PAGES / STRATEGY_SUBPAGES / MORE_SUBPAGES 仅为文档 / 回退用途
MAIN_PAGES = [("home", "🏠 量化大师", "🏠 Home")]
STRATEGY_SUBPAGES = [
    ("backtest", "🔬 策略回测", "🔬 Backtest"),
    ("picks", "🎯 今日选股", "🎯 Daily Picks"),
    ("portfolio", "💼 模拟交易", "💼 Sim Trade"),
]
MORE_SUBPAGES = [
    ("settings", "⚙️ 参数设置", "⚙️ Settings"),
    ("data", "💾 数据管理", "💾 Data Center"),
    ("help", "❓ 帮助", "❓ Help"),
]

I18N = {
    "brand": ("📈 托米量化", "📈 TommyQuant"),
    "brand_sub": ("A股多策略量化平台", "A-Share Quant Platform"),
    "nav": ("导航", "Navigation"),
    "data_status": ("📈 数据状态", "📈 Data Status"),
    "symbols": ("库内股票", "Symbols"),
    "bars": ("K线", "Bars"),
    "range": ("区间", "Range"),
    "cur_params": ("📐 当前参数", "📐 Current Parameters"),
    "initial_capital": ("初始资金", "Capital"),
    "hold_days": ("持有天数", "Hold Days"),
    "top_n": ("选股数量", "Positions"),
    "limit_up_pct": ("涨停阈值", "Limit-up"),
    # 首页 (量化大师)
    "home_title": ("量化大师", "Quant Master"),
    "home_sub": ("策略研究 · 模拟交易 · 全球市场", "Strategy Research · Paper Trading · Global Markets"),
    "quick_actions": ("快捷入口", "Quick Actions"),
    "global_markets": ("🌍 全球主要市场", "🌍 Global Markets"),
    "macro_env": ("🏛️ 宏观环境（AKShare 主源 · 中债备份 · whatsid 三参）",
                  "🏛️ Macro Environment (AKShare primary · ChinaBond backup · whatsid ref)"),
    "news_summary": ("📰 资讯摘要", "📰 News Summary"),
    "strat_perf": ("💎 策略绩效概览", "💎 Strategy Performance"),
    "dash_range": ("回测区间", "Backtest range"),
    "dash_sample": ("样本", "Universe"),
    "dash_sample_unit": ("只主板非ST股", "main-board stocks"),
    "perf_compare": ("核心绩效对比", "Performance Comparison"),
    "total_return": ("总收益", "Total Return"),
    "max_drawdown": ("最大回撤", "Max Drawdown"),
    "sharpe": ("夏普比率", "Sharpe"),
    "final_value": ("期末资金", "Final Equity"),
    "hit_rate": ("涨停命中", "Limit-up Hit"),
    "equity_curve": ("📈 资金曲线对比", "📈 Equity Curves"),
    "equity_axis": ("净值 (基准=100)", "Net Value (base=100)"),
    "drawdown_curve": ("📉 回撤对比", "📉 Drawdown"),
    "drawdown_axis": ("回撤 (%)", "Drawdown (%)"),
    "monthly_ret": ("🗓️ 动量策略月度收益分布", "🗓️ Monthly Returns (Momentum)"),
    "running_bt": ("🔄 运行回测...", "🔄 Running backtest..."),
    "news_flash": ("📰 市场快讯", "📰 Market News"),
    "news_flash_sub": ("多源实时滚动 · 最早来源优先保留 · 点击下方按钮查看详情",
                       "Multi-source live feed · earliest source kept · click for details"),
    "news_list": ("🔍 最新资讯列表", "🔍 Latest News"),
    # 子菜单分组
    "group_strategy": ("量化策略", "Strategies"),
    "group_more": ("更多", "More"),
    # 其他页
    "news_title": ("📰 资讯中心", "📰 News Center"),
    "news_sub": ("多源聚合 · 最早来源保留 · 点击查看完整内容",
                 "Multi-source aggregation · earliest source kept · click to read"),
    "bt_title": ("🔬 策略回测", "🔬 Strategy Backtest"),
    "bt_sub": ("选择策略与参数 · 完整资金曲线模拟 · 交易明细 · 交易日历",
               "Pick strategy & params · full equity simulation · trades · calendar"),
    "picks_title": ("🎯 今日涨停潜力股", "🎯 Today's Picks"),
    "picks_sub": ("基于最新交易日因子 · 涨停潜力 Top 15 · 选股记录自动入库跟踪",
                  "Based on latest factors · Top 15 · picks auto-recorded"),
    "settings_title": ("⚙️ 参数设置", "⚙️ Settings"),
    "settings_sub": ("所有参数实时生效 · 切换页面后自动应用",
                     "All parameters apply immediately"),
    "lang_label": ("界面语言", "Interface Language"),
    "lang_help": ("仅显示所选语言", "Only the selected language is shown"),
    "data_title": ("💾 数据管理", "💾 Data Center"),
    "data_sub": ("后台自动补全 · 策略按需触发 · 日线/财务/实时三层数据",
                 "Auto backfill · strategy-driven · daily/fundamental/realtime layers"),
    "help_title": ("❓ 帮助中心", "❓ Help Center"),
    "help_sub": ("快速上手 · 功能说明 · 策略原理 · 常见问题",
                 "Quick start · features · strategy logic · FAQ"),
    # 设置页
    "capital_pos": ("💰 资金与持仓", "💰 Capital & Holding"),
    "pick_threshold": ("📈 选股与阈值", "📈 Picks & Threshold"),
    "bt_range": ("🗓️ 回测区间", "🗓️ Backtest Range"),
    "pick_range": ("选择回测日期范围", "Select backtest date range"),
    "param_preview": ("🔍 当前参数预览", "🔍 Current Parameters"),
    "restore_default": ("↩️ 恢复默认参数", "↩️ Restore Defaults"),
    "wan": ("万", "×10k"),
    "tian": ("天", "d"),
    "zhi": ("只", ""),
}


def lang() -> str:
    return st.session_state.get("lang", "zh")


def t(key: str, **kw) -> str:
    pair = I18N.get(key)
    if pair is None:
        return key
    s = pair[1] if lang() == "en" else pair[0]
    return s.format(**kw) if kw else s


def page_label(key: str) -> str:
    zh, en = _PAGE_LABEL.get(key, (key, key))
    return en if lang() == "en" else zh


def hero(title_key: str, sub_key: str):
    st.markdown(
        f'<div class="hero-banner"><h1>{t(title_key)}</h1><p>{t(sub_key)}</p></div>',
        unsafe_allow_html=True)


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

# ==================== 页面配置 ====================
st.set_page_config(
    page_title="托米量化 · TommyQuant",
    page_icon="📈",
    layout="wide",
    initial_sidebar_state="expanded",
)

# 界面语言提前初始化: 优先 URL ?lang=en/zh, 使全局 CSS 涨跌色在首次渲染即正确
try:
    _ql = st.query_params.get("lang")
    if _ql in ("zh", "en"):
        st.session_state["lang"] = _ql
except Exception:
    pass
st.session_state.setdefault("lang", "zh")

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

# ==================== session_state 默认参数 ====================
# 回测结束日默认取「全市场有数据的最后交易日」(而不是 MAX(date)):
# 个别标的先补了单根K线会把 MAX(date) 抬高, 用它当终点会让持仓取不到行情。
try:
    _db_last = data_store.db_stats().get("coverage_last_date") or ""
except Exception:
    _db_last = ""
DEFAULT_END = _db_last if _db_last not in ("", "-") else datetime.now().strftime("%Y-%m-%d")
# 各策略回测起点默认值: ETF 历史数据充足, 给 10 年; 股票/选股策略保持较短区间避免冷启动慢
DEFAULT_START_MC = "2023-01-01"
DEFAULT_START_ETF = (datetime.now() - pd.DateOffset(years=10)).strftime("%Y-%m-%d")
# ETF调仓策略要求「回测年限≥10年」: 多留 1 个月, 避免起点落在周末/节假日导致
# 实际交易日跨度不足 10 年而被内置校验判红
DEFAULT_START_ERC = (datetime.now() - pd.DateOffset(years=10, days=30)).strftime("%Y-%m-%d")

DEFAULTS = {
    "initial_capital": 1_000_000,   # 100万
    "hold_days": 5,
    "top_n": 5,
    "limit_up_pct": 9.5,
    "backtest_start": DEFAULT_START_ETF,  # 默认策略为 ETF → 默认 10 年区间;
                                          # 切到市值策略时按策略默认自动替换 (见回测页)
    "backtest_end": DEFAULT_END,
    "lang": "zh",                   # zh / en
}
for k, v in DEFAULTS.items():
    if k not in st.session_state:
        st.session_state[k] = v

# 回测策略参数默认值 (全局初始化: 首页「策略绩效概览」与回测页共用同一套参数)
BT_PARAM_DEFAULTS = {
    "sd_cap_max": 30, "sd_ret20": 5, "sd_ma20": True, "sd_ma60": True,
    "sd_turn_min": 3, "sd_turn_max": 20,
    "ret_20_min": 5, "cap_max": 200, "require_ma20": True,
    "mc_cap_min": 15, "mc_cap_max": 200, "mc_weight_frac": 0.75,
    "mc_cap_chg_th": 0.04, "mc_rebal_th": 0.05, "mc_listed_yrs": 3.0,
    "mc_ma30_lookback": 5, "mc_ma30_exit": True,
    "mc_entry_weeks": 2,
    "mc_ex_st": True, "mc_ex_ocf": True, "mc_ex_nonop": True,
    "mc_ex_nodiv": True, "mc_div_years": 3,
    "mc_rank_buffer": 2, "mc_rebal_mode": "topk_drop", "mc_rank_swap": False,
    # 机器学习排序 (阶段 5): 用涨停概率模型重排候选池, 默认关闭; 门槛单位亿元
    "mc_ml_rank": False, "mc_ml_min_amount": 0.5,
    # ETF 策略 (池选品: 动量排名 + 流动性/趋势门槛, 无财务/分红参数)
    "etf_top_n": 1,
    "etf_mom_days": 60, "etf_min_amount": 0.01, "etf_min_history": 120,
    "etf_weight_frac": 1.0, "etf_cap_chg_th": 0.04, "etf_rebal_th": 0.05,
    "etf_ma30_lookback": 10, "etf_ma30_exit": True, "etf_entry_weeks": 2,
    # MA30 止损确认周数: 连续 N 周走弱才清仓, 过滤长牛单周假摔 (1=旧行为)
    "etf_ma30_exit_confirm": 3,
    # v16: 止损还要求收盘跌破周 MA30 (价格未失守趋势线不清仓)
    "etf_ma30_exit_below": True,
    # v16: 止损后只回补原标的, 原标的未修复前该槽位留现金 (不买替代标的)
    "etf_standin": False,
    "etf_rank_buffer": 5, "etf_rebal_mode": "topk_drop", "etf_rank_swap": False,
    "etf_check_freq": "weekly",
    # 换股/补位复核周期: weekly/monthly/quarterly/yearly/off (默认每年, 降低换手)
    "etf_rank_check_freq": "yearly",
    # ETF 风控因子 (华泰柏瑞增强数据: 溢价率 / 资金流 / 全市场资金流)
    "etf_premium_cap": 0.0, "etf_flow_on": True, "etf_flow_min": -3.0,
    "etf_mkt_flow_guard": False, "etf_mkt_flow_days": 5,
    # 绝对动量过滤 (池选品时的强弱过滤): 60日涨幅 < 阈值则不买/强制卖出
    "etf_abs_mom_days": 60, "etf_abs_mom_min": 0.0,
    # ETF 优质标的过滤 (中长期向上趋势 + 低回撤, 对标纳指科技ETF 159509 周K形态)
    "etf_max_dd_th": 30, "etf_ma60_up": True,
    "etf_ret20_min": 0, "etf_ret60_min": 0,
    # 选品范围: 只做跨境(外盘)ETF, 剔除港股系 (恒生/港股通/H股/中概)
    "etf_overseas_only": True,
    # ETF 调仓策略 (独立策略: 可配置排序指标 + 偏差网格调仓 + 可配换股 + 目标仓位再平衡)
    # 与「ETF策略」的区别: 无趋势止损(用户 2026-11-28 确认的口径), 纯规则化调仓
    # 2026-11-28 参数包: 对比「513100 买入持有」后收紧默认值——
    # 仓位 75%→95% 减少现金拖累, 偏差 4%→15% 减少噪声交易, 关闭年度换股避免追高;
    # 后续 95%→90%: 对照回测 85/90/95% 补仓放弃 0/1/76 次, 90% 为收益与现金垫折中
    "erc_metric": "momentum", "erc_top_n": 2, "erc_weight_pct": 90,
    "erc_dev_pct": 15, "erc_dev_basis": "center",
    "erc_rank_freq": "off", "erc_rebal_period": "1y",
    "erc_min_amount": 0.01, "erc_min_history": 250,
    # 现金安全垫保护: 余额低于「倍数 × 单次偏差调仓所需资金」时, 卖出调仓额外加卖
    "erc_cash_guard": True, "erc_guard_mult": 4.0, "erc_guard_max_extra": 50,
    # ETF 网格策略 (研究独立策略, 2026-11-29): 只由价格触发, 无指标信号/止损/换股;
    # 与「ETF调仓策略」互不影响, 默认参数取 513100 单标的对照的中性值
    "eg_top_n": 2, "eg_base_weight_pct": 50, "eg_grid_pct": 4,
    "eg_safety_k": 2.0, "eg_n0": 3, "eg_min_amount": 0.01, "eg_min_history": 250,
}
for _k, _v in BT_PARAM_DEFAULTS.items():
    st.session_state.setdefault(_k, _v)

# ===== 回测设置持久化: 记住最近一次「确定」的设置, 重启/新会话不再回到默认值 =====
_BT_PERSIST_KEYS = ("initial_capital", "hold_days", "top_n", "limit_up_pct",
                    "backtest_start", "backtest_end") + tuple(BT_PARAM_DEFAULTS)


def _bt_settings_snapshot() -> dict:
    """当前生效的回测设置 (只含需要持久化的键, 不含草稿键)"""
    out = {}
    for k in _BT_PERSIST_KEYS:
        v = st.session_state.get(k)
        if isinstance(v, (pd.Timestamp, datetime)):
            v = v.strftime("%Y-%m-%d")
        out[k] = v
    return out


# 迁移版本号: 一次性迁移守卫。
# 旧实现每次会话都按「值 == 旧默认值」改写, 用户手动选成旧默认值(如 MA30回看=8、
# 持仓数=2)会被静默改回, 表现为「改了设置没用」——必须只迁移一次。
_BT_MIG_VER = "v21"


def _load_bt_settings():
    raw = data_store.get_setting("bt_settings")
    if not raw:
        return
    try:
        saved = json.loads(raw)
    except Exception:
        return
    if not isinstance(saved, dict):
        return
    for k in ("backtest_start", "backtest_end"):
        if saved.get(k):
            try:
                saved[k] = pd.to_datetime(saved[k])
            except Exception:
                saved.pop(k, None)
    try:
        _mig_done = data_store.get_setting("bt_settings_mig") or ""
    except Exception:
        _mig_done = ""
    if _mig_done != _BT_MIG_VER:
        # v17 及以前的历史迁移只在跨版本升级时执行, 避免每次升版把用户手改值再改回去
        if _mig_done not in ("v17", "v18", _BT_MIG_VER):
            # 2026-11-20 迁移: etf_max_dd_th 上一版误存为小数(0.30), 现统一为百分比整数(30)
            _mdd = saved.get("etf_max_dd_th")
            if isinstance(_mdd, (int, float)) and _mdd < 1:
                saved["etf_max_dd_th"] = int(round(_mdd * 100))
            # 2026-11-26 均衡方案默认值迁移
            if "etf_top_n" not in saved:
                saved["etf_top_n"] = 2
                if saved.get("etf_abs_mom_min", 3.0) == 3.0:
                    saved["etf_abs_mom_min"] = 0.0
                if saved.get("etf_weight_frac", 0.75) == 0.75:
                    saved["etf_weight_frac"] = 0.95
            # v16 迁移: 把上一版默认值 (2只/95%/回看5或8周/确认1或2周) 升到新默认
            if saved.get("etf_top_n") == 2:
                saved["etf_top_n"] = 1
            if saved.get("etf_weight_frac") == 0.95:
                saved["etf_weight_frac"] = 1.0
            if saved.get("etf_ma30_lookback") in (5, 8):
                saved["etf_ma30_lookback"] = 10
            if saved.get("etf_ma30_exit_confirm") in (1, 2):
                saved["etf_ma30_exit_confirm"] = 3
            # v14: 仅迁移旧默认流动性门槛; 早期跨境 ETF 成交额远低于 0.5 亿
            if saved.get("etf_min_amount", 0.01) == 0.5:
                saved["etf_min_amount"] = 0.01
        # 2026-11-29 基准回退迁移: v18 曾把 erc_dev_basis 默认设为 dynamic, 但小阈值
        # 配置下网格会被钝化(用户参数 375.18% → 359.66%), 已回退默认; 被动存下的
        # dynamic 一并改回 center, 用户后续手动选择不再被覆盖(迁移只跑一次)
        # 2026-11-29: 「ETF网格策略」首次注册, eg_* 必须从默认值起步;
        # 旧版本反推曾把调仓策略参数写成 eg_*(1只/80%底仓/N0=1), 一次性清掉
        for _egk in [k for k in saved if k.startswith("eg_")]:
            saved.pop(_egk)
        if saved.get("erc_dev_basis") == "dynamic":
            saved["erc_dev_basis"] = "center"
        # 2026-11-28 参数包迁移: 「ETF调仓策略」旧默认 (3只/75%/4%/每年换股)
        # 升级为 (2只/95%/15%/不换股); 只迁移仍等于旧默认的值, 用户自定义值不动
        if saved.get("erc_top_n") == 3:
            saved["erc_top_n"] = 2
        if saved.get("erc_weight_pct") == 75:
            saved["erc_weight_pct"] = 95
        if saved.get("erc_dev_pct") == 4:
            saved["erc_dev_pct"] = 15
        if saved.get("erc_rank_freq") in ("1y", "yearly"):
            saved["erc_rank_freq"] = "off"
        # 2026-11-28 目标仓位迁移: 95%→90% (85/90/95% 对照: 补仓放弃 0/1/76 次)
        if saved.get("erc_weight_pct") == 95:
            saved["erc_weight_pct"] = 90
        try:
            data_store.set_setting("bt_settings_mig", _BT_MIG_VER)
        except Exception:
            pass
    for k in _BT_PERSIST_KEYS:
        if k in saved:
            st.session_state[k] = saved[k]


def _persist_bt_settings():
    """设置变化时写库 (每次 rerun 末尾调用, 任何页面的改动都能记住)"""
    raw = json.dumps(_bt_settings_snapshot(), sort_keys=True,
                     ensure_ascii=False, default=str)
    if st.session_state.get("_bt_settings_raw") == raw:
        return
    st.session_state["_bt_settings_raw"] = raw
    try:
        data_store.set_setting("bt_settings", raw)
    except Exception:
        pass


# ===== 最优结果参数快照的恢复 / 核对 =====
_COST_KEYS = ("commission_rate", "commission_min", "etf_commission_rate",
              "etf_commission_min", "stamp_tax_rate", "transfer_fee_rate",
              "slippage_rate")


def _restore_bt_settings(snap: dict) -> list[dict]:
    """把最优结果的完整设置快照逐项写回会话, 返回核对明细 (只读最优记录, 不改动它)"""
    rows = []
    for k, v in (snap or {}).items():
        if k not in _BT_PERSIST_KEYS:
            continue
        if k in ("backtest_start", "backtest_end"):
            try:
                v = pd.to_datetime(v)
            except Exception:
                continue
        before = st.session_state.get(k)
        same = (str(before) == str(v))
        st.session_state[k] = v
        rows.append({"参数项": k, "最优值": str(v)[:19], "恢复前": str(before)[:19],
                     "状态": "原本一致" if same else "已恢复"})
    _persist_bt_settings()
    return rows


def _settings_from_params(strategy_key: str, p: dict) -> dict:
    """旧最优记录(无 settings 快照)兜底: 由规范化参数反推设置键"""
    out = {}
    if p.get("start"):
        out["backtest_start"] = p["start"]
    if p.get("end"):
        out["backtest_end"] = p["end"]
    if p.get("initial_capital"):
        out["initial_capital"] = p["initial_capital"]
    if strategy_key == "ETF调仓策略":
        if p.get("top_n") is not None:
            out["erc_top_n"] = int(p["top_n"])
        if p.get("weight_fraction") is not None:
            out["erc_weight_pct"] = int(round(float(p["weight_fraction"]) * 100))
        if p.get("deviation_threshold") is not None:
            out["erc_dev_pct"] = int(round(float(p["deviation_threshold"]) * 100))
        if p.get("rank_metric"):
            out["erc_metric"] = p["rank_metric"]
        if p.get("rank_check_freq"):
            out["erc_rank_freq"] = p["rank_check_freq"]
        if p.get("rebalance_period"):
            out["erc_rebal_period"] = p["rebalance_period"]
        if p.get("min_amount") is not None:
            out["erc_min_amount"] = p["min_amount"]
        if p.get("min_history") is not None:
            out["erc_min_history"] = int(p["min_history"])
        if p.get("cash_guard_enabled") is not None:
            out["erc_cash_guard"] = bool(p["cash_guard_enabled"])
        if p.get("cash_guard_mult") is not None:
            out["erc_guard_mult"] = float(p["cash_guard_mult"])
        if p.get("cash_guard_max_extra") is not None:
            out["erc_guard_max_extra"] = int(round(float(p["cash_guard_max_extra"]) * 100))
    # 「ETF网格策略」不做参数反推: 它没有历史最优记录, 且反推会把调仓策略的
    # 参数(如 1只/80%底仓)误写成网格默认值, 2026-11-29 已确认排除
    return out


def _restore_cost_settings(cost: dict) -> list[dict]:
    """还原交易成本设置 (佣金/印花税/过户费/滑点), 返回核对明细"""
    rows = []
    for k in _COST_KEYS:
        if k not in (cost or {}):
            continue
        v = cost[k]
        key = f"cost_{k}"
        before = data_store.get_setting(key)
        data_store.set_setting(key, str(v))
        rows.append({"参数项": key, "最优值": str(v), "恢复前": str(before),
                     "状态": "原本一致" if str(before) == str(v) else "已恢复"})
    return rows


# 只在会话首次运行读库回填; 后续 rerun 若再回填会用旧值覆盖刚改的新值
if not st.session_state.get("_bt_settings_loaded"):
    _load_bt_settings()
    st.session_state["_bt_settings_loaded"] = True

# 设置弹窗点「确定」时, 各策略从草稿键回写到生效键的列表
_APPLY_KEYS = {
    "小市值轮动·戴维斯双击": ("sd_cap_max", "sd_ret20", "sd_ma20", "sd_ma60",
                               "sd_turn_min", "sd_turn_max"),
    "动量+均线+小市值": ("ret_20_min", "cap_max", "require_ma20"),
    "市值策略": ("mc_cap_min", "mc_cap_max", "mc_listed_yrs",
                 "mc_div_years", "mc_ex_st", "mc_ex_ocf", "mc_ex_nonop",
                 "mc_ex_nodiv", "mc_ma30_exit", "mc_ma30_lookback",
                 "mc_entry_weeks",
                 "mc_weight_frac", "mc_rank_buffer", "mc_rank_swap",
                 "mc_rebal_mode", "mc_ml_rank", "mc_ml_min_amount",
                 "mc_cap_chg_th", "mc_rebal_th"),
    "ETF策略": ("etf_mom_days", "etf_min_amount", "etf_min_history",
                 "etf_weight_frac", "etf_rank_buffer", "etf_rank_swap",
                 "etf_rebal_mode",
                 "etf_check_freq", "etf_rank_check_freq",
                 "etf_cap_chg_th", "etf_rebal_th", "etf_ma30_exit",
                 "etf_ma30_lookback", "etf_entry_weeks", "etf_ma30_exit_confirm",
                 "etf_ma30_exit_below", "etf_standin",
                 "etf_premium_cap", "etf_flow_on", "etf_flow_min",
                 "etf_mkt_flow_guard", "etf_mkt_flow_days",
                 "etf_max_dd_th", "etf_ma60_up",
                 "etf_ret20_min", "etf_ret60_min", "etf_overseas_only",
                 "etf_abs_mom_days", "etf_abs_mom_min"),
    "ETF调仓策略": ("erc_metric", "erc_top_n", "erc_weight_pct", "erc_dev_pct",
                    "erc_dev_basis",
                    "erc_rank_freq", "erc_rebal_period", "erc_min_amount",
                    "erc_min_history", "erc_cash_guard", "erc_guard_mult",
                    "erc_guard_max_extra"),
    "ETF网格策略": ("eg_top_n", "eg_base_weight_pct", "eg_grid_pct",
                    "eg_safety_k", "eg_n0", "eg_min_amount", "eg_min_history"),
}

# 函数式策略: 引擎参数名 -> 界面 session_state 键
_FN_PARAM_MAP = {
    "小市值轮动·戴维斯双击": {
        "cap_max": "sd_cap_max", "ret_20_min": "sd_ret20",
        "require_ma20": "sd_ma20", "require_ma60": "sd_ma60",
        "turn_min": "sd_turn_min", "turn_max": "sd_turn_max",
    },
    "动量+均线+小市值": {
        "ret_20_min": "ret_20_min", "cap_max": "cap_max",
        "require_ma20": "require_ma20",
    },
}

# 语言选择写入 URL (?lang=en), 刷新页面后仍然保持
try:
    _q_lang = st.query_params.get("lang")
    if _q_lang in ("zh", "en"):
        st.session_state["lang"] = _q_lang
except Exception:
    pass

# ==================== 侧边栏 (扁平一层) ====================
with st.sidebar:
    # 品牌区
    brand_text = "托米量化" if lang() == "zh" else "TommyQuant"
    if st.button(brand_text, key="brand_home", use_container_width=True):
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
    except Exception:
        st.caption(t('data_status'))
        st.caption("Worker loading..." if lang() == "en" else "Worker 自动补全中...")

page = _new_key  # 供后续路由使用

# 从 session_state 取出参数 (供页面使用)
initial_capital = st.session_state["initial_capital"]
hold_days = st.session_state["hold_days"]
top_n = st.session_state["top_n"]
limit_up_pct = st.session_state["limit_up_pct"]
backtest_start = pd.Timestamp(st.session_state["backtest_start"])
backtest_end = pd.Timestamp(st.session_state["backtest_end"])

# ==================== 数据加载 (惰性: 只在需要计算的页面加载) ====================
# 数据指纹: 用于缓存失效判断 (数据更新→指纹变→重新加载/重算)
DATA_FINGERPRINT = data_store.data_fingerprint()


def get_feat_data(fingerprint: str = "", allow_stale: bool = False):
    """行情 + 因子。磁盘缓存命中直接读 (数秒), 未命中才重算 (~2 分钟)。

    不加 @st.cache_resource: data_store._feat_memo 已是进程级 memo, 而 cache_resource
    会把「数据更新期间返回的旧因子」按新指纹缓存住, 数据稳定后也一直吐旧数据。
    """
    return data_store.load_feat_cached(fingerprint, allow_stale=allow_stale)


def require_data() -> dict:
    """需要计算的页面调用: 首次加载时提示, 无数据则中止"""
    # 同一会话内已加载过 → 直接走 memo, 不再闪 spinner
    if st.session_state.get("_feat_ready"):
        feat = get_feat_data(DATA_FINGERPRINT, allow_stale=True)
    else:
        with st.spinner("📚 加载行情与因子..." if lang() == "zh" else "📚 Loading bars & factors..."):
            feat = get_feat_data(DATA_FINGERPRINT, allow_stale=True)
        if feat:
            st.session_state["_feat_ready"] = True
    # 盘后补全正在写数据时先复用上一次的因子, 明确告知, 避免用户以为回测用了当天数据
    _memo_fp = data_store.memo_fingerprint()
    if feat and _memo_fp and _memo_fp != DATA_FINGERPRINT:
        st.info("⏳ 行情数据正在更新（盘后补全/因子重算中），当前复用最近一次已算好的因子。"
                "回测结果只含更新前的数据，更新完成后刷新页面即可用最新行情。"
                if lang() == "zh" else
                "⏳ Market data is updating; showing factors from the last completed build. "
                "Refresh after the update finishes to backtest on the newest data.")
        if feat:
            st.session_state["_feat_ready"] = True
    if not feat:
        st.warning("📭 数据库正在初始化，Worker 已在后台自动自举全A股 + ETF 日线（首次约 20-40 分钟）。请稍后刷新页面，或到「💾 数据管理」页查看任务进度。"
                   if lang() == "zh" else
                   "📭 Database is initializing. The worker is bootstrapping all A-share + ETF daily bars (20-40 min on first run). Please refresh later.")
        st.stop()
    return feat

# ==================== 页面路由 ====================
def request_strategy_data(strategy_key: str, symbols: list, start, end) -> dict:
    """
    策略触发数据补全:
      只把"该策略声明需要 + 库内缺失"的区间写成后台任务, 由 update_worker 消费。
      不在请求线程里下载, 避免阻塞页面。
    """
    import data_manager
    out = {"bars": 0, "fundamental": False, "ranges": 0}
    try:
        p = data_manager.plan_bars(list(symbols), str(start)[:10], str(end)[:10])
        # Worker 侧 ensure_bars 会再按标的算一次缺口, 所以合并成一个任务即可
        need = sorted({s for syms in p["plan"].values() for s in syms})
        if p["plan"] and not any(
                t["dataset"] == "daily_bar"
                for t in data_store.task_list(limit=20, status="pending")):
            data_store.task_create(
                "daily_bar",
                {"symbols": need,
                 "start": str(start)[:10].replace("-", ""),
                 "end": str(end)[:10].replace("-", "")},
                f"{strategy_key} 需要补 {len(need)} 只标的的缺失区间")
            out["bars"] = len(need)
            out["ranges"] = len(p["plan"])
    except Exception:
        pass
    try:
        req = data_manager.requirements_for(strategy_key)
        if "fundamental" in req["datasets"]:
            fst = data_store.fundamental_stats()
            if fst["symbols"] < len(symbols) * 0.5:
                data_store.task_create("fundamental", {"quarters": 4},
                                       f"{strategy_key} 需要财务季报回填")
                out["fundamental"] = True
    except Exception:
        pass
    return out


def get_cost_params() -> dict:
    """从 app_settings 读取交易成本参数 (佣金/印花税/过户费/滑点)"""
    import paper_trading
    return paper_trading.get_current_fee()


def get_limit_rules() -> dict:
    """涨跌停撮合规则 (可在系统设置中关闭, 关闭后回到旧口径)"""
    return {
        "enforce": bool(int(data_store.get_setting("limit_fill_enforce", 1))),
        "strict_open": bool(int(data_store.get_setting("limit_fill_strict_open", 1))),
        "use_st": True,
    }


def _cost_str() -> str:
    """成本/撮合参数的指纹串, 参与缓存键"""
    cp = get_cost_params()
    lr = get_limit_rules()
    return (f"{cp['commission_rate']}|{cp['commission_min']}"
            f"|{cp['etf_commission_rate']}|{cp['etf_commission_min']}"
            f"|{cp['stamp_tax_rate']}"
            f"|{cp['transfer_fee_rate']}|{cp['slippage_rate']}"
            f"|limit:{int(lr['enforce'])}{int(lr['strict_open'])}{int(lr['use_st'])}")


BACKTEST_LOGIC_VERSION = 23  # 回测/调仓逻辑有实质变更时 +1, 使旧缓存失效
# v23: ETF 分红事件补入掘金权威数据 (GetDividendsSnapshot 批量同步, 只补不覆盖) →
#      分红后复权因子口径变化; 份额折算校验告警落 gm_split_alert (只告警不改推断逻辑)
# v19: 偏差基准默认回退为 center。v18 的 dynamic 在小阈值配置下会把偏离按总资产
#      稀释(5% 阈值≈价格涨 31% 才触发), 实测用户参数 375.18% → 359.66%;
#      仅 top_n=2/15%/年再平衡的大阈值配置下 dynamic 更优。default_params 同步回退。
# v18: 「ETF调仓策略」偏差基准默认改为 dynamic(当日总资产×仓位/持仓数, 跟随净值),
#      替代会持续削仓的固定市值中枢; 同时修复 _rank_swap 沿用旧 center_mv 导致
#      换股后仓位衰减; 验收清单的偏差校验改为按实际阈值匹配(原先硬编码 4% 已失效)
# v15: ETF 趋势止损加确认周数 (etf_ma30_exit_confirm 默认 2): MA30 走弱需连续 2 个
#      已完成周成立才清仓, 过滤长牛中的单周假摔; 1 = 原 v14 行为
# v7: 取消「标的列表」，改由「持仓数」决定仓位数；清仓当日即按当日排名补位
# v8: ETF 启用 Topk-Drop 排名换出；ETF 上涨不再因 +4% 削赢（仅下跌补仓 / 权重偏离≥5%）
# v9: ETF 绝对动量阈值默认 0% → 3%（top_n=5, 2024-01~2026-11: 收益 +22.0%→+53.8%,
#     最大回撤 -14.7%→-13.3%, 夏普 0.74→1.19; K=4 稳健分 0.17→0.45）
# v10: 买入按 T+1 实际开盘价重算股数, 建仓不再因跳空超配（跌 4% 触发后可正常补仓而非减仓）
# v11: ETF 数据改后复权（份额折算+分红）；ETF 选品池限定跨境(外盘)并剔除港股系
# v12: 排名跌出换股默认关闭 (rank_swap=False): 仅持仓数 < top_n 时补位, 不再频繁换股;
#      关闭时股票仍走偏离度调仓 (低买高卖 ±4% / ≥5% 权重)
# v13: ETF 多周期动量排名 + 止损后趋势修复快速再入场; 默认关闭绝对动量、95%仓位、持有2只
# v14: ETF 止损/再入场改用完整周K (周五确认本周); 再入场同时豁免 MA60/回撤/动量等新建仓过滤;
#      补位目标市值覆盖存量与候选 (等权); 历史周数不足按放行处理; ETF 流动性门槛默认 0.01 亿


def _bt_params(strategy_key, initial, hold, top, lu_pct, start_d, end_d) -> dict:
    """当前回测参数 (含成本/撮合指纹)。参数不变 → 直接复用库内最近结果"""
    ss = st.session_state
    p = {
        "logic_v": BACKTEST_LOGIC_VERSION,
        "initial_capital": int(float(initial)),
        "hold_days": int(hold),
        "top_n": int(top),
        "limit_up_pct": round(float(lu_pct), 4),
        "start": str(start_d)[:10],
        "end": str(end_d)[:10],
        "cost": _cost_str(),
    }
    if strategy_key == "市值策略":
        p.update({
            "universe": None,
            "top_n": int(top),
            "cap_min": float(ss["mc_cap_min"]),
            "cap_max": float(ss["mc_cap_max"]),
            "weight_fraction": float(ss["mc_weight_frac"]),
            "cap_change_threshold": float(ss["mc_cap_chg_th"]),
            "rebalance_threshold": float(ss["mc_rebal_th"]),
            "min_listed_years": float(ss["mc_listed_yrs"]),
            "exclude_st": bool(ss["mc_ex_st"]),
            "exclude_ocf_diverge": bool(ss["mc_ex_ocf"]),
            "exclude_nonop_profit": bool(ss["mc_ex_nonop"]),
            "exclude_no_dividend": bool(ss["mc_ex_nodiv"]),
            "dividend_years": int(ss["mc_div_years"]),
            "ma30_lookback": int(ss["mc_ma30_lookback"]),
            "ma30_exit": bool(ss["mc_ma30_exit"]),
            "ma30_entry_weeks": int(ss["mc_entry_weeks"]),
            "rebalance_mode": str(ss["mc_rebal_mode"]),
            "rank_buffer": int(ss["mc_rank_buffer"]),
            "rank_swap": bool(ss.get("mc_rank_swap", False)),
            "ml_rank": bool(ss.get("mc_ml_rank", False)),
            "ml_min_amount": float(ss.get("mc_ml_min_amount", 0.5) or 0),
        })
    elif strategy_key == "ETF策略":
        p.update({
            "pool_type": "etf",
            "universe": None,
            "top_n": int(ss.get("etf_top_n", 2)),
            "etf_mom_days": int(ss["etf_mom_days"]),
            "etf_min_amount": float(ss["etf_min_amount"]),
            "etf_min_history": int(ss["etf_min_history"]),
            "weight_fraction": float(ss["etf_weight_frac"]),
            "cap_change_threshold": float(ss["etf_cap_chg_th"]),
            "rebalance_threshold": float(ss["etf_rebal_th"]),
            "ma30_lookback": int(ss["etf_ma30_lookback"]),
            "ma30_exit": bool(ss["etf_ma30_exit"]),
            "ma30_entry_weeks": int(ss["etf_entry_weeks"]),
            "ma30_exit_confirm_weeks": int(ss.get("etf_ma30_exit_confirm", 3)),
            "ma30_exit_below": bool(ss.get("etf_ma30_exit_below", True)),
            "etf_standin": bool(ss.get("etf_standin", False)),
            "rebalance_mode": str(ss["etf_rebal_mode"]),
            "rank_buffer": int(ss["etf_rank_buffer"]),
            "rank_swap": bool(ss.get("etf_rank_swap", False)),
            "check_freq": str(ss["etf_check_freq"]),
            "rank_check_freq": str(ss.get("etf_rank_check_freq", "yearly")),
            "etf_premium_cap": float(ss["etf_premium_cap"]),
            "etf_flow_min": float(ss["etf_flow_min"]) if ss["etf_flow_on"] else None,
            "etf_mkt_flow_guard": bool(ss["etf_mkt_flow_guard"]),
            "etf_mkt_flow_days": int(ss["etf_mkt_flow_days"]),
            "etf_abs_mom_days": int(ss.get("etf_abs_mom_days", 60)),
            "etf_abs_mom_min": float(ss.get("etf_abs_mom_min", 0.0)),
            "etf_max_dd_threshold": float(ss.get("etf_max_dd_th", 30)) / 100.0,
            "etf_require_ma60_up": bool(ss.get("etf_ma60_up", True)),
            "etf_ret20_min": float(ss.get("etf_ret20_min", 0)),
            "etf_ret60_min": float(ss.get("etf_ret60_min", 0)),
            "etf_overseas_only": bool(ss.get("etf_overseas_only", True)),
        })
    elif strategy_key == "ETF调仓策略":
        p.update({
            "initial_capital": int(float(initial)),
            "start": str(start_d)[:10],
            "end": str(end_d)[:10],
            "top_n": int(ss.get("erc_top_n", 2)),
            "weight_fraction": float(ss.get("erc_weight_pct", 90)) / 100.0,
            "deviation_threshold": float(ss.get("erc_dev_pct", 15)) / 100.0,
            # 偏差基准: center = 固定市值中枢(默认); dynamic = 当日总资产×仓位/持仓数
            # (不削仓, 但会把偏离按总资产稀释, 小阈值下网格近乎失效, 仅大阈值更优)
            "deviation_basis": str(ss.get("erc_dev_basis", "center")),
            "rank_metric": str(ss.get("erc_metric", "momentum")),
            "rank_check_freq": str(ss.get("erc_rank_freq", "off")),
            "rebalance_period": str(ss.get("erc_rebal_period", "1y")),
            "min_amount": float(ss.get("erc_min_amount", 0.01)),
            "min_history": int(ss.get("erc_min_history", 250)),
            "overseas_only": True,
            "cash_guard_enabled": bool(ss.get("erc_cash_guard", True)),
            "cash_guard_mult": float(ss.get("erc_guard_mult", 4.0)),
            "cash_guard_max_extra": float(ss.get("erc_guard_max_extra", 50)) / 100.0,
        })
    elif strategy_key == "ETF网格策略":
        p.update({
            "initial_capital": int(float(initial)),
            "start": str(start_d)[:10],
            "end": str(end_d)[:10],
            "top_n": int(ss.get("eg_top_n", 2)),
            "base_weight": float(ss.get("eg_base_weight_pct", 50)) / 100.0,
            "grid_size": float(ss.get("eg_grid_pct", 4)) / 100.0,
            "safety_k": float(ss.get("eg_safety_k", 2.0)),
            "n0": int(ss.get("eg_n0", 3)),
            "min_amount": float(ss.get("eg_min_amount", 0.01)),
            "min_history": int(ss.get("eg_min_history", 250)),
            "overseas_only": True,
        })
    elif strategy_key in _FN_PARAM_MAP:
        p["params"] = {k: ss.get(v) for k, v in _FN_PARAM_MAP[strategy_key].items()}
    return p


def _bt_sig(params: dict) -> str:
    """参数签名: 参数/成本任一变化即换签名, 用于取「最近一次回测结果」"""
    import hashlib
    raw = json.dumps(params, sort_keys=True, ensure_ascii=False, default=str)
    return hashlib.sha1(raw.encode()).hexdigest()


def _run_backtest_params(strategy_key, params, feat_data):
    """按参数跑回测 (市值/ETF 策略走同一个 MarketCapStrategy, 只是 pool_type 不同)"""
    if strategy_key == "ETF调仓策略":
        # 独立引擎: 可配置排序指标 + 偏差网格调仓 + 定期换股 + 目标仓位再平衡 (无止损)
        import etf_rebalance
        _p = dict(params)
        _p["cost"] = get_cost_params()   # params["cost"] 只是缓存指纹串, 这里换成真实成本参数
        return etf_rebalance.run_etf_rebalance(feat_data, _p)
    if strategy_key == "ETF网格策略":
        # 独立研究引擎: 纯价格网格, 无指标信号/止损/换股/定期再平衡
        import etf_grid
        _p = dict(params)
        _p["cost"] = get_cost_params()
        return etf_grid.run_etf_grid(feat_data, _p)
    if strategy_key in CLASS_STRATEGIES:
        from backtest_engine import market_cap_from_params
        mc = market_cap_from_params(params)
        return run_backtest(
            feat_data, mc, strategy_params={},
            initial_capital=params["initial_capital"], top_n=mc.n_slots,
            hold_days=params["hold_days"], limit_up_pct=params["limit_up_pct"],
            start_date=params["start"], end_date=params["end"],
            cost_params=get_cost_params(), use_strategy_class=True,
            limit_rules=get_limit_rules())
    return run_backtest_auto(
        feat_data, STRATEGIES[strategy_key], strategy_params=dict(params.get("params") or {}),
        initial_capital=params["initial_capital"], hold_days=params["hold_days"],
        top_n=params["top_n"], limit_up_pct=params["limit_up_pct"],
        start_date=params["start"], end_date=params["end"],
        cost_params=get_cost_params(), limit_rules=get_limit_rules())


def _bt_result_from_rec(rec, stale_params=False):
    """库内记录 → 结果 dict (带展示用的 _meta)"""
    result = deserialize_result(rec["payload"])
    result["_meta"] = {
        "created_at": str(rec["created_at"]).replace("T", " "),
        "stale": rec["fingerprint"] != DATA_FINGERPRINT,
        "stale_params": stale_params,
        "origin": "cache",
        # 记录自身的参数/指纹: 参数已变时自动保存为最优也要用它, 不能用当前值
        "params": rec.get("params") or None,
        "fingerprint": rec.get("fingerprint"),
    }
    return result


def load_or_run_backtest(strategy_key, feat_data, initial, hold, top, lu_pct,
                         start_d, end_d, force=False, allow_run=True):
    """参数不变 → 回显库内最近一次回测 (含成交/持仓明细);
    参数变 → 先回显上次结果并标记 stale_params, 点「开始回测」(force=True) 才重跑覆盖。"""
    params = _bt_params(strategy_key, initial, hold, top, lu_pct, start_d, end_d)
    sig = _bt_sig(params)
    if not force:
        rec = data_store.get_backtest_result(strategy_key, sig)
        if rec:
            return _bt_result_from_rec(rec)
        rec = data_store.get_latest_backtest_result(strategy_key)
        if rec:
            return _bt_result_from_rec(rec, stale_params=True)
        if not allow_run:
            return None
    result = _run_backtest_params(strategy_key, params, feat_data)
    curve = result.get("curve")
    if curve is not None and len(curve) > 0:
        try:
            data_store.save_backtest_result(strategy_key, sig, params,
                                            DATA_FINGERPRINT, serialize_result(result))
        except Exception:
            pass
        result["_meta"] = {"created_at": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
                           "stale": False, "stale_params": False,
                           "origin": "fresh"}
    return result


def _goto(main_key: str, sub_key: str = None):
    """通过设置 session_state 下标跳转到指定页 (用于快捷入口按钮)"""
    for i, p in enumerate(MAIN_PAGES):
        if p[0] == main_key:
            st.session_state["main_idx"] = i
            break
    if sub_key is not None:
        subs = STRATEGY_SUBPAGES if main_key == "strategy" else MORE_SUBPAGES
        for i, p in enumerate(subs):
            if p[0] == sub_key:
                st.session_state["sub_idx"] = i
                break
    st.rerun()


# --- 🏠 量化大师 (首页) ---
# 回测页策略参数键 (收起/展开时用于快照与恢复)
_CFG_KEYS = ("sd_cap_max", "sd_ret20", "sd_ma20", "sd_ma60",
             "sd_turn_min", "sd_turn_max",
             "ret_20_min", "cap_max", "require_ma20",
             "mc_cap_min", "mc_cap_max", "mc_weight_frac", "mc_cap_chg_th",
             "mc_rebal_th", "mc_listed_yrs", "mc_ma30_lookback",
             "mc_ma30_exit", "mc_entry_weeks",
             "mc_ex_st", "mc_ex_ocf", "mc_ex_nonop", "mc_ex_nodiv", "mc_div_years")


def _render_etf_rebalance_validation(result: dict, params: dict):
    """「ETF调仓策略」内置校验: 回测年限 / 初始仓位 / 调仓规则 逐项判定 + meta 摘要"""
    try:
        import etf_rebalance as _erc
    except Exception:
        return
    meta = result.get("meta") or {}
    if meta:
        _eff = meta.get("rank_metric_effective", params.get("rank_metric", ""))
        _fb = meta.get("rank_metric_fallback_reason")
        st.caption(
            f"排序指标：{_eff}" + (f"（自动回退：{_fb}）" if _fb else "")
            + f" · 回测年限 {float(meta.get('years', 0)):.1f} 年"
            + f" · 定期换股 {meta.get('annual_swaps', 0)} 次"
            + f" · 偏差调仓 {meta.get('deviation_trades', 0)} 笔"
            + (f" · 资金不足跳过 {meta['cash_short_skips']} 次"
               if meta.get("cash_short_skips") else "")
            + f" · 初始仓位 {float(meta.get('initial_position_ratio', 0)) * 100:.1f}%"
            + f" · 标的池 {meta.get('universe_size', 0)} 只")
        # 现金安全垫保护: 参数 + 触发统计 + 逐次审计记录
        _cg = meta.get("cash_guard") or {}
        _cg_log = meta.get("cash_guard_log") or []
        if _cg.get("enabled"):
            st.caption(
                f"🛡 现金安全垫保护：预警 {float(_cg.get('mult', 0)):.1f}×单次偏差调仓需求"
                f"（阈值 {float(_cg.get('threshold', 0)):,.0f} 元）"
                f" · 触发 {int(_cg.get('triggers', 0) or 0)} 次"
                + (f" · 额外卖出 {float(_cg.get('extra_sell_amount', 0)):,.0f} 元"
                   if _cg_log else "")
                + f" · 单次额外上限 {float(_cg.get('max_extra', 0)):.0%}")
            if _cg_log:
                with st.expander(f"🛡 现金保护触发记录（{len(_cg_log)} 次）", expanded=False):
                    _cg_df = pd.DataFrame(_cg_log).rename(columns={
                        "date": "日期", "code": "标的", "trigger_cash": "触发时余额",
                        "threshold": "预警阈值", "planned_qty": "原计划卖出(股)",
                        "extra_qty": "额外卖出(股)", "actual_qty": "实际卖出(股)",
                        "extra_ratio": "额外比例", "extra_value": "补足现金",
                        "target_position": "目标仓位", "position_pct_after": "执行后仓位",
                        "cash_after": "执行后余额", "cash_ratio_after": "执行后现金比例",
                        "unit_need": "单次调仓需求", "mult": "预警倍数",
                    })
                    _cols = [c for c in ("日期", "标的", "触发时余额", "预警阈值",
                                         "原计划卖出(股)", "额外卖出(股)", "实际卖出(股)",
                                         "额外比例", "补足现金", "目标仓位", "执行后仓位",
                                         "执行后余额") if c in _cg_df.columns]
                    _show = _cg_df[_cols].copy()
                    if "额外比例" in _show.columns:
                        _show["额外比例"] = _show["额外比例"].apply(
                            lambda v: f"{float(v):.0%}")
                    if "目标仓位" in _show.columns:
                        _show["目标仓位"] = _show["目标仓位"].apply(
                            lambda v: f"{float(v):.0%}")
                    if "执行后仓位" in _show.columns:
                        _show["执行后仓位"] = _show["执行后仓位"].apply(
                            lambda v: f"{float(v):.0%}")
                    st.dataframe(_show, use_container_width=True, hide_index=True)
    try:
        checks = _erc.validate_result(result, params)
    except Exception as _e:
        st.warning(f"校验模块执行失败：{_e}")
        return
    if not checks:
        return
    with st.expander("✅ 内置校验（回测年限 / 仓位 / 调仓规则）", expanded=True):
        rows = [{"校验项": c.get("name", ""),
                 "结果": "✅ 通过" if c.get("passed") else "❌ 未通过",
                 "详情": c.get("detail", "")} for c in checks]
        st.dataframe(pd.DataFrame(rows), use_container_width=True, hide_index=True)


def _render_etf_grid_validation(result: dict, params: dict):
    """「ETF网格策略」内置校验: 回测年限 / 底仓 / 价格触发 / 整数成交 逐项判定 + meta 摘要"""
    try:
        import etf_grid
    except Exception:
        return
    meta = result.get("meta") or {}
    if meta:
        st.caption(
            f"固定标的 {', '.join(meta.get('selected_codes') or []) or '无'}"
            + f" · 回测年限 {float(meta.get('years', 0)):.1f} 年"
            + f" · 网格买入 {meta.get('grid_buys', 0)} 笔 / 卖出 {meta.get('grid_sells', 0)} 笔"
            + (f" · 分母非正跳过 {meta['denominator_skips']} 次"
               if meta.get("denominator_skips") else "")
            + (f" · 现金不足跳过 {meta['cash_short_skips']} 次"
               if meta.get("cash_short_skips") else "")
            + f" · 初始底仓 {float(meta.get('initial_position_ratio', 0)) * 100:.1f}%"
            + f" · 标的池 {meta.get('universe_size', 0)} 只")
    try:
        checks = etf_grid.validate_grid_result(result, params)
    except Exception as _e:
        st.warning(f"校验模块执行失败：{_e}")
        return
    if not checks:
        return
    with st.expander("✅ 内置校验（回测年限 / 底仓 / 网格规则）", expanded=True):
        rows = [{"校验项": c.get("name", ""),
                 "结果": "✅ 通过" if c.get("passed") else "❌ 未通过",
                 "详情": c.get("detail", "")} for c in checks]
        st.dataframe(pd.DataFrame(rows), use_container_width=True, hide_index=True)


def _render_top_nav(cur_page: str, subtitle: str = None, cfg_toggle=None):
    """页面顶部: 页面标题 h3 + (可选) subtitle caption + (可选) 工具按钮 + 分隔线.

    所有页面用同一套头部, 取代之前「_render_top_nav 胶囊 + hero-banner」双重头部。
    """
    page_title_map = {}
    for k, zh, _ in MAIN_PAGES:
        page_title_map[k] = zh
    for k, zh, _ in STRATEGY_SUBPAGES + MORE_SUBPAGES:
        page_title_map[k] = zh
    title = page_title_map.get(cur_page, page_label(cur_page))

    cols = st.columns([1, 1]) if cfg_toggle else st.columns([1])
    with cols[0]:
        st.markdown(f"### {title}")
        if subtitle:
            st.caption(subtitle)
    if cfg_toggle:
        with cols[1]:
            if st.button("⚙️ 设置", key="top_cfg", use_container_width=False):
                cfg_toggle()
    st.markdown("---")


# ==================== 各页面渲染 ====================

_MARKET_CARDS_HTML = r"""
<!DOCTYPE html><html><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1"><style>
  * { box-sizing: border-box; }
  body { margin:0; background:#0a0a1f; font-family:'Inter',-apple-system,BlinkMacSystemFont,
                   'PingFang SC','Hiragino Sans GB','Microsoft YaHei',sans-serif;
         display:flex; flex-direction:column; }
  /* ---- 世界地图: 横向填满容器, 纵向按 viewBox 比例 (1000:500=2:1) 等比缩放 ---- */
  .mapwrap { position:relative; border:1px solid rgba(0,229,255,.16);
             border-radius:12px; background:linear-gradient(180deg,#0c0c24,#0a0a1f); padding:2px 4px;
             container-type: inline-size;
             /* flex 列容器里 margin:auto 会放弃拉伸按内容收缩, 必须显式 width:100%,
                否则容器塌缩到 padding 宽度 (曾实测 9.6px), 地图 0×0 不可见 */
             width:100%; max-width:960px; margin:0 auto; }
  .mapinner { position:relative; }
  svg.ww { width:100%; height:auto; display:block; }
  .ctx path { fill:#131a30; stroke:#1e2942; stroke-width:.45; stroke-linejoin:round; }
  .cty { fill:#2a3050; stroke:#41507a; stroke-width:.7; stroke-linejoin:round; cursor:pointer;
         transition:fill .3s ease, stroke .3s ease; }
  .cty:hover { filter:brightness(1.6) !important; }
  /* 开盘中: 整块国家明暗脉冲呼吸 (只调明度不调色相, 保留涨跌底色) */
  .cty.live { animation:breathe 1.9s ease-in-out infinite alternate; }
  @keyframes breathe { from { filter:brightness(.72); } to { filter:brightness(1.5); } }
  .mk { cursor:pointer; }
  .mk circle { stroke:#ffc53d; fill:rgba(255,197,61,.45); stroke-width:1.2; transition:fill .25s; }
  .mk:hover circle { filter:brightness(1.5) !important; }
  .mk.live circle { animation:breathe 1.9s ease-in-out infinite alternate; }
  /* 国名随地图容器宽度等比缩放: 手机窄屏不再只看到国名看不到地图
     (cqw=容器宽度百分比, 不支持时退回 vw) */
  .cname { position:absolute; transform:translate(-50%,-50%);
           font-size: clamp(5px, 1.35vw, 12px);
           font-size: clamp(5px, 1.35cqw, 12px); font-weight:600;
           color:#a9b8dc; pointer-events:none; text-shadow:0 1px 3px #000; letter-spacing:.2px; }
  /* ---- 悬停浮层: 该国全部指数实时行情 ---- */
  .tipbox { position:absolute; z-index:20; min-width:200px; display:none;
            background:rgba(12,14,34,.97); border:1px solid rgba(0,229,255,.42);
            border-radius:10px; padding:8px 10px; box-shadow:0 8px 24px rgba(0,0,0,.55);
            pointer-events:none; font-variant-numeric:tabular-nums; }
  .tbh { font-size:12px; font-weight:700; color:#7fe9ff; margin-bottom:5px;
         display:flex; justify-content:space-between; gap:10px; }
  .tbh span:last-child { font-weight:400; color:#6b7596; font-size:10px; }
  .tbr { display:flex; justify-content:space-between; gap:14px; font-size:11.5px; line-height:1.7; }
  .tbr .n { color:#c0cbe8; }
  .hint { position:absolute; right:9px; bottom:4px; font-size:10px; color:#6b7596; }
  /* ---- 商品/汇率/加密 胶囊 ---- */
  /* 胶囊单行横向滚动: 手机窄屏不换行, 避免堆叠 5 行挤高组件 */
  .chips { display:flex; flex-wrap:nowrap; gap:6px; margin-top:8px; flex:none;
           overflow-x:auto; scrollbar-width:thin; -webkit-overflow-scrolling:touch;
           touch-action:pan-x; overscroll-behavior-x:contain; }
  .chip { display:flex; align-items:center; gap:6px; background:#141430; cursor:pointer;
          white-space:nowrap; flex:0 0 auto;
          border:1px solid rgba(0,229,255,.2); border-radius:999px; padding:4px 10px;
          font-size:11.5px; color:#c0cbe8; font-variant-numeric:tabular-nums;
          transition:border-color .15s, box-shadow .15s; }
  .chip:hover { border-color:#00e5ff; box-shadow:0 0 10px rgba(0,229,255,.18); }
  .chip b { font-weight:600; }
  .foot { margin-top:6px; font-size:10.5px; color:#6b7596; flex:none; }
  /* ---- K线面板 (点击国家后就地展开, 不占额外高度) ---- */
  .chartwrap { display:none; border:1px solid rgba(0,229,255,.3); border-radius:12px;
               background:linear-gradient(180deg,#0c0c24,#0a0a1f); padding:6px 10px 2px;
               flex:1; min-height:0; }
  .chartwrap.on { display:flex; flex-direction:column; }
  .chead { display:flex; align-items:center; justify-content:space-between; margin-bottom:4px; }
  .chead .t { font-size:13px; font-weight:700; color:#7fe9ff; }
  .mx { cursor:pointer; color:#8b95b5; font-size:13px; padding:1px 7px; border-radius:6px; }
  .mx:hover { background:#1b2140; color:#fff; }
  .mbar { display:flex; flex-wrap:wrap; gap:6px; margin-bottom:4px; }
  .tg { font-size:11px; padding:2px 9px; border-radius:999px; cursor:pointer;
        border:1px solid #2c3c66; color:#c0cbe8; user-select:none; }
  .tg.on { background:rgba(0,229,255,.14); border-color:#00e5ff; color:#7fe9ff; }
  canvas { width:100%; flex:1; min-height:0; display:block; }
  .mfoot { font-size:10px; color:#5c6688; text-align:right; }
  /* 窄屏: 地图保持按屏宽等比缩放、整幅可见 (不放大、不横向滑动);
     组件下方空白由 fitFrame 按内容高度自适应 iframe 消除,
     胶囊行本身单行横向滚动 (见 .chips) */
  @media (max-width:700px){
    .hint { display:none; }   /* 触屏无悬停, 省掉右下角提示 */
    /* 手机组件高度有限: 打开 K 线时收起地图, 高度让给图表 */
    body:has(.chartwrap.on) .mapwrap { display:none; }
  }
</style></head><body>
<div class="mapwrap" id="mapwrap">
  <div class="mapinner" id="mapinner">
  <svg class="ww" viewBox="0 0 1000 500" preserveAspectRatio="xMidYMid meet" aria-label="世界主要市场国家分布图">
    <g class="ctx">__CTX_PATHS__</g>
    <g class="trk">__TRK_PATHS__</g>
    <g class="mk" data-c="香港"><circle cx="817" cy="192" r="4.2"/></g>
    <g class="mk" data-c="新加坡"><circle cx="788" cy="246" r="4.2"/></g>
  </svg>
__LABELS__
  <div class="hint">悬停查看 · 点击看 K 线</div>
  <div class="tipbox" id="tipbox"></div>
  </div>
</div>
<div class="chips" id="chips"></div>
<div class="foot" id="meta">连接行情中...</div>
<div class="chartwrap" id="chartwrap">
  <div class="chead"><span class="t" id="mtitle">K 线</span><span class="mx" id="mclose">✕ 关闭</span></div>
  <div class="mbar" id="mbar"></div>
  <canvas id="mcv" width="1480" height="476"></canvas>
  <div class="mfoot" id="mfoot"></div>
</div>
<script>
const ITEMS = __ITEMS__;
const PALETTE = __PALETTE__;
const UP="#dc2626", DOWN="#16a34a", FLAT="#64748b";
const STATE = {};
/* 用后端兜底行情预填, 首屏即可按涨跌着色, 不必等 2 秒刷新 */
ITEMS.forEach(function(it){ if(it.price) STATE[it.code]={price:it.price,pct:it.pct}; });
function fmtPrice(v){ return v>=10000 ? v.toLocaleString('en-US',{minimumFractionDigits:2,maximumFractionDigits:2}) : v.toFixed(2); }
function arrow(p){ return p>0?"▲":(p<0?"▼":"—"); }
function colorOf(p){ return p>0?UP:(p<0?DOWN:FLAT); }
function itemsOf(c){ return ITEMS.filter(function(it){ return it.group === c; }); }
/* ---- 国家按实时涨跌着色: 色系内各国色阶不同 (PALETTE 由后端按语言注入) ---- */
function shadeColor(hex, amt){
  var c = String(hex).replace('#',''); if(c.length !== 6) return hex;
  var num = parseInt(c, 16);
  var r = Math.max(0, Math.min(255, (num >> 16) + amt));
  var g = Math.max(0, Math.min(255, ((num >> 8) & 0xff) + amt));
  var b = Math.max(0, Math.min(255, (num & 0xff) + amt));
  return '#' + ((1 << 24) | (r << 16) | (g << 8) | b).toString(16).slice(1);
}
function countryPct(c){
  var its = itemsOf(c), s = 0, n = 0;
  its.forEach(function(it){ var st = STATE[it.code]; if(st && st.price){ s += st.pct; n++; } });
  return n ? s / n : null;
}
function paintCountries(){
  document.querySelectorAll('.cty[data-c],.mk').forEach(function(el){
    var c = el.getAttribute('data-c'); if(!c) return;
    var p = countryPct(c), col;
    if(p === null){ col = PALETTE.flat; }
    else if(p > 0.001){ col = PALETTE.up[c] || PALETTE.flat; }
    else if(p < -0.001){ col = PALETTE.down[c] || PALETTE.flat; }
    else { col = PALETTE.flat; }
    var circ = (el.tagName === 'g') ? el.querySelector('circle') : null;
    if(circ){ circ.style.fill = col; circ.style.stroke = shadeColor(col, 55); }
    else { el.style.fill = col; el.style.stroke = shadeColor(col, 45); }
  });
}
/* ---- 悬停浮层: 国家 -> 该国全部指数 ---- */
function buildTip(c){
  const rows = itemsOf(c).map(function(it){
    const s = STATE[it.code];
    const px = (s && s.price) ? fmtPrice(s.price) : '--';
    const pct = (s && s.price) ? (arrow(s.pct)+Math.abs(s.pct).toFixed(2)+'%') : '--';
    const col = (s && s.price) ? colorOf(s.pct) : '#5c6688';
    return '<div class="tbr"><span class="n">'+it.name+'</span>'+
           '<span><span style="color:#9fb0d6">'+px+'</span> '+
           '<span style="color:'+col+';font-weight:600">'+pct+'</span></span></div>';
  }).join('');
  const t = new Date().toLocaleTimeString('zh-CN',{hour12:false});
  return '<div class="tbh"><span>'+c+'</span><span>'+t+'</span></div>'+
         (rows || '<div class="tbr"><span class="n">暂无行情</span></div>');
}
function showTip(c, ev){
  const box = document.getElementById('tipbox');
  if(!itemsOf(c).length) return;
  box.dataset.c = c;
  box.innerHTML = buildTip(c);
  box.style.display = 'block';
  const wrap = document.getElementById('mapinner').getBoundingClientRect();
  let x = ev.clientX - wrap.left + 14, y = ev.clientY - wrap.top + 10;
  const bw = box.offsetWidth, bh = box.offsetHeight;
  if(x + bw > wrap.width - 4) x = ev.clientX - wrap.left - bw - 12;
  if(y + bh > wrap.height - 4) y = Math.max(2, wrap.height - bh - 6);
  box.style.left = Math.max(2, x) + 'px';
  box.style.top = Math.max(2, y) + 'px';
}
function hideTip(){ document.getElementById('tipbox').style.display = 'none'; }
/* ---- K线面板 ---- */
let CH = { code:'', name:'', group:'', klt:101, bars:[], view:null, hov:-1 };   // view: 滚轮缩放可视窗口 {i0,i1}, null=全量; hov: 悬停K线索引
function barHtml(){
  const ps = [['日K',101],['周K',102],['月K',103]];
  let html = itemsOf(CH.group).map(function(x){
    return '<span class="tg'+(x.code===CH.code?' on':'')+'" data-code="'+x.code+'">'+x.name+'</span>';
  }).join('');
  html += '<span style="width:8px"></span>';
  html += ps.map(function(p){
    return '<span class="tg'+(p[1]===CH.klt?' on':'')+'" data-klt="'+p[1]+'">'+p[0]+'</span>';
  }).join('');
  const box = document.getElementById('mbar');
  box.innerHTML = html;
  box.querySelectorAll('[data-code]').forEach(function(el){
    el.onclick = function(){
      const it = ITEMS.find(function(x){ return x.code === el.dataset.code; });
      if(it) openChart(it.group, it);
    };
  });
  box.querySelectorAll('[data-klt]').forEach(function(el){
    el.onclick = function(){ CH.klt = Number(el.dataset.klt); CH.view = null; CH.hov = -1; barHtml(); loadK(); };
  });
}
function openChart(group, it){
  CH = {code:it.code, name:it.name, group:group, klt:CH.klt||101, bars:[], view:null, hov:-1};
  document.getElementById('mtitle').textContent = group + ' · ' + it.name;
  document.getElementById('mfoot').textContent = '加载中...';
  document.getElementById('mapwrap').style.display = 'none';
  document.getElementById('chips').style.display = 'none';
  document.getElementById('chartwrap').classList.add('on');
  barHtml(); loadK(); fitFrame();
}
function closeChart(){
  document.getElementById('chartwrap').classList.remove('on');
  document.getElementById('mapwrap').style.display = '';
  document.getElementById('chips').style.display = '';
  fitFrame();
}
function loadK(){
  const it = ITEMS.find(function(x){ return x.code === CH.code; });
  if(!it) return;
  if(it.btc){ loadCryptoK(); return; }
  const url = 'https://push2his.eastmoney.com/api/qt/stock/kline/get?secid='+it.code+
              '&fields1=f1,f2,f3,f4,f5&fields2=f51,f52,f53,f54,f55,f56,f57'+
              '&klt='+CH.klt+'&fqt=1&end=20500101&lmt=180';
  emLoad(url).then(function(j){
    const kl = (j && j.data && j.data.klines) || [];
    if(!kl.length){ document.getElementById('mfoot').textContent = '⚠️ K线数据获取失败'; return; }
    CH.bars = kl.map(function(s){
      const a = s.split(',');
      return {d:a[0], o:+a[1], c:+a[2], h:+a[3], l:+a[4], v:+a[5]};
    });
    drawK();
  });
}
function loadCryptoK(){
  const inst = CH.code === 'BTC' ? 'BTC-USDT' : 'ETH-USDT';
  const bar = CH.klt===103 ? '1M' : (CH.klt===102 ? '1W' : '1D');
  fetch('https://www.okx.com/api/v5/market/candles?instId='+inst+'&bar='+bar+'&limit=180')
    .then(function(r){ return r.json(); })
    .then(function(j){
      const rows = (j && j.data) || [];
      CH.bars = rows.map(function(a){
        return {d:new Date(Number(a[0])).toISOString().slice(0,10),
                o:+a[1], h:+a[2], l:+a[3], c:+a[4], v:+a[5]};
      }).reverse();
      drawK();
    })
    .catch(function(){ document.getElementById('mfoot').textContent = '⚠️ K线数据获取失败'; });
}
function drawK(){
  const cv = document.getElementById('mcv'), ctx = cv.getContext('2d');
  const W = cv.width, H = cv.height, PL = 62, PR = 8, PT = 10, PB = 26;
  ctx.clearRect(0,0,W,H);
  const bars = CH.bars;
  if(!bars.length) return;
  /* 可视窗口 [i0,i1): 滚轮缩放后只画这段, CH.view=null 时为全量 */
  let i0 = 0, i1 = bars.length;
  if(CH.view){
    i0 = Math.max(0, Math.min(bars.length-1, CH.view.i0));
    i1 = Math.max(i0+1, Math.min(bars.length, CH.view.i1));
  }
  const vn = i1 - i0;
  let hi = -Infinity, lo = Infinity;
  for(let i=i0;i<i1;i++){ const b = bars[i]; if(b.h>hi)hi=b.h; if(b.l<lo)lo=b.l; }
  const pad = (hi-lo)*0.06 || 1;
  hi += pad; lo -= pad;
  const y = function(v){ return PT + (hi-v)/(hi-lo)*(H-PT-PB); };
  const cw = (W-PL-PR)/vn;
  const xOf = function(i){ return PL + (i-i0)*cw + cw/2; };
  ctx.font = '19px Inter,"PingFang SC",sans-serif';
  ctx.lineWidth = 1;
  for(let i=0;i<=4;i++){
    const v = lo + (hi-lo)*i/4, yy = y(v);
    ctx.strokeStyle = 'rgba(120,140,180,.16)';
    ctx.beginPath(); ctx.moveTo(PL, yy); ctx.lineTo(W-PR, yy); ctx.stroke();
    ctx.fillStyle = '#5c6688'; ctx.fillText(v.toFixed(2), 5, yy+6);
  }
  const dstep = Math.max(1, Math.floor(vn/6));
  for(let i=i0;i<i1;i++){
    if((i-i0)%dstep===0){ ctx.fillStyle = '#5c6688'; ctx.fillText(bars[i].d.slice(2), PL+(i-i0)*cw-16, H-6); }
  }
  for(let i=i0;i<i1;i++){
    const b = bars[i], cx = xOf(i);
    const col = b.c >= b.o ? UP : DOWN;
    ctx.strokeStyle = col; ctx.fillStyle = col;
    ctx.beginPath(); ctx.moveTo(cx, y(b.h)); ctx.lineTo(cx, y(b.l)); ctx.stroke();
    const top = y(Math.max(b.o,b.c)), bot = y(Math.min(b.o,b.c));
    const bw = Math.max(1.5, cw*0.62);
    if(bot-top < 1){ ctx.fillRect(cx-bw/2, top, bw, 1); }
    else if(b.c >= b.o){ ctx.strokeRect(cx-bw/2, top, bw, bot-top); }
    else { ctx.fillRect(cx-bw/2, top, bw, bot-top); }
  }
  /* 悬停十字光标 + OHLC 信息框 (光标所在K线的当日数据) */
  if(CH.hov >= i0 && CH.hov < i1){
    const b = bars[CH.hov], cx = xOf(CH.hov);
    ctx.save();
    ctx.strokeStyle = 'rgba(150,170,210,.7)'; ctx.setLineDash([4,4]); ctx.lineWidth = 1;
    ctx.beginPath(); ctx.moveTo(cx, PT); ctx.lineTo(cx, H-PB); ctx.stroke();
    ctx.restore();
    const pc = CH.hov > 0 ? bars[CH.hov-1].c : b.o;
    const pct = pc ? (b.c/pc - 1)*100 : 0;
    const lines = [b.d,
      '开 '+b.o.toFixed(2)+'   收 '+b.c.toFixed(2),
      '高 '+b.h.toFixed(2)+'   低 '+b.l.toFixed(2),
      '涨跌 '+(pct>0?'+':'')+pct.toFixed(2)+'%   量 '+(b.v/10000).toFixed(2)+'万手'];
    const boxW = 250, boxH = 4*24 + 12;
    let bx = cx + 16;
    if(bx + boxW > W - 4) bx = cx - 16 - boxW;
    const by = PT + 8;
    ctx.fillStyle = 'rgba(10,14,34,.94)';
    ctx.strokeStyle = 'rgba(120,140,180,.4)';
    ctx.beginPath();
    if(ctx.roundRect){ ctx.roundRect(bx, by, boxW, boxH, 8); } else { ctx.rect(bx, by, boxW, boxH); }
    ctx.fill(); ctx.stroke();
    ctx.font = '16px Inter,"PingFang SC",sans-serif';
    ctx.textAlign = 'left'; ctx.textBaseline = 'top';
    lines.forEach(function(s, i){
      ctx.fillStyle = i === 0 ? '#9fb0d6' : (i === 3 ? (pct>=0?'#f87171':'#4ade80') : '#e8edf8');
      ctx.fillText(s, bx + 12, by + 8 + i*24);
    });
  }
  const last = bars[bars.length-1];
  document.getElementById('mfoot').textContent =
    last.d+'  开 '+last.o.toFixed(2)+'  高 '+last.h.toFixed(2)+
    '  低 '+last.l.toFixed(2)+'  收 '+last.c.toFixed(2)+
    '  (共 '+bars.length+' 根'+(vn < bars.length ? ' · 可视 '+vn+' 根' : '')+')';
}
document.getElementById('mclose').onclick = closeChart;
/* 滚轮横向缩放: 以光标所在K线为锚点; mcv 固定1480px画布被CSS拉伸, 客户端坐标按比例换算 */
document.getElementById('mcv').addEventListener('wheel', function(e){
  const bars = CH.bars;
  if(!bars.length) return;
  e.preventDefault();
  const n = bars.length;
  const rect = this.getBoundingClientRect();
  const scale = this.width / (rect.width || this.width);   // 画布坐标 / CSS坐标
  const PL = 62, PR = 8;
  let i0 = 0, i1 = n;
  if(CH.view){
    i0 = Math.max(0, Math.min(n-1, CH.view.i0));
    i1 = Math.max(i0+1, Math.min(n, CH.view.i1));
  }
  const cnt = i1 - i0;
  const dy = e.deltaMode === 1 ? e.deltaY * 16 : (e.deltaMode === 2 ? e.deltaY * 400 : e.deltaY);
  const factor = Math.exp(dy * 0.005);   // 上滚放大看细节, 下滚缩小看全局
  const px = (e.clientX - rect.left) * scale;
  const anchor = i0 + (px - PL) / ((this.width - PL - PR) / cnt);   // 光标锚点(连续索引)
  const frac = (anchor - i0) / cnt;
  let nc = Math.round(cnt * factor);
  nc = Math.max(20, Math.min(n, nc));
  if(nc >= n){ CH.view = null; }
  else {
    let ni0 = Math.round(anchor - frac * nc);
    if(ni0 < 0) ni0 = 0;
    if(ni0 + nc > n) ni0 = n - nc;
    CH.view = {i0: ni0, i1: ni0 + nc};
    if(CH.hov >= 0){ CH.hov = Math.max(ni0, Math.min(ni0 + nc - 1, CH.hov)); }
  }
  drawK();
}, {passive:false});
/* 悬停十字光标: 光标所在K线显示当日 OHLC/涨跌/量 (mcv 固定1480px画布, 客户端坐标按比例换算) */
document.getElementById('mcv').addEventListener('mousemove', function(e){
  const bars = CH.bars;
  if(!bars.length) return;
  const n = bars.length;
  const rect = this.getBoundingClientRect();
  const scale = this.width / (rect.width || this.width);
  const PL = 62, PR = 8;
  let i0 = 0, i1 = n;
  if(CH.view){
    i0 = Math.max(0, Math.min(n-1, CH.view.i0));
    i1 = Math.max(i0+1, Math.min(n, CH.view.i1));
  }
  const cw = (this.width - PL - PR) / (i1 - i0);
  const px = (e.clientX - rect.left) * scale;
  let idx = i0 + Math.floor((px - PL) / cw);
  if(idx < i0) idx = i0;
  if(idx > i1 - 1) idx = i1 - 1;
  if(idx !== CH.hov){ CH.hov = idx; drawK(); }
});
document.getElementById('mcv').addEventListener('mouseleave', function(){
  if(CH.hov !== -1){ CH.hov = -1; drawK(); }
});
/* ---- 实时行情 ---- */
function setMeta(txt){ document.getElementById('meta').textContent = txt; }
function emLoad(url){
  return new Promise(function(res){
    var n='__emcb'+((emLoad._i=(emLoad._i||0)+1));
    var s=document.createElement('script');
    window[n]=function(d){res(d);try{delete window[n];}catch(e){}s.remove();};
    s.onerror=function(){res(null);try{delete window[n];}catch(e){}s.remove();};
    s.src=url+(url.indexOf('?')>=0?'&':'?')+'cb='+n;
    document.head.appendChild(s);
    setTimeout(function(){if(window[n]){res(null);try{delete window[n];}catch(e){}s.remove();}},6000);
  });
}
function paintChip(it){
  /* 服务端预填兜底: 手机网络直连东财/OKX 可能失败, 先渲染缓存值 */
  var st = STATE[it.code];
  if(!st || !st.price) return;
  var v = document.getElementById('cp_'+it.code), c = document.getElementById('cc_'+it.code);
  if(v){ v.textContent = fmtPrice(st.price); v.style.color = colorOf(st.pct); }
  if(c){ c.textContent = arrow(st.pct)+Math.abs(st.pct).toFixed(2)+'%'; c.style.color = colorOf(st.pct); }
}
function renderChips(){
  const others = ITEMS.filter(function(it){ return it.group === '其他'; });
  const box = document.getElementById('chips');
  box.innerHTML = others.map(function(it){
    return '<div class="chip" data-code="'+it.code+'"><span>'+it.flag+' '+it.name+'</span>'+
           '<b id="cp_'+it.code+'">--</b><span id="cc_'+it.code+'" style="color:#5c6688">--</span></div>';
  }).join('');
  others.forEach(paintChip);
  box.querySelectorAll('.chip').forEach(function(el){
    el.onclick = function(){
      const it = ITEMS.find(function(x){ return x.code === el.dataset.code; });
      if(it) openChart('其他', it);
    };
  });
}
function apply(code, price, pct){
  STATE[code] = {price:price, pct:pct};
  const v = document.getElementById('cp_'+code), c = document.getElementById('cc_'+code);
  if(v){ v.textContent = fmtPrice(price); v.style.color = colorOf(pct); }
  if(c){ c.textContent = arrow(pct)+Math.abs(pct).toFixed(2)+'%'; c.style.color = colorOf(pct); }
  const tb = document.getElementById('tipbox');
  if(tb.style.display === 'block' && tb.dataset.c) tb.innerHTML = buildTip(tb.dataset.c);
  paintCountries();
}
/* 腾讯行情兜底: 东财被风控/断连时用 qt.gtimg.cn 覆盖 A股/美股/港股 (9 个核心标的)。
   脚本执行后直接在 window 上挂 v_s_xxx 变量, 无需 JSONP 回调 */
const TX_MAP = {
  '1.000001':'s_sh000001', '0.399001':'s_sz399001', '0.399006':'s_sz399006',
  '1.000300':'s_sh000300', '100.DJIA':'s_usDJI', '100.SPX':'s_usINX',
  '100.NDX':'s_usNDX', '100.HSI':'s_hkHSI', '124.HSTECH':'s_hkHSTECH'
};
function loadTx(done){
  const codes = Object.keys(TX_MAP).filter(function(c){
    return ITEMS.some(function(i){ return i.code === c; }); });
  if(!codes.length){ done(false); return; }
  let got = false;
  const s = document.createElement('script');
  s.src = 'https://qt.gtimg.cn/q=' + codes.map(function(c){ return TX_MAP[c]; }).join(',') +
          '&_=' + Date.now();
  s.onload = function(){
    codes.forEach(function(c){
      const v = window['v_' + TX_MAP[c]];
      if(!v) return;
      const f = v.split('~');
      const p = parseFloat(f[3]), pct = parseFloat(f[5]);
      if(p > 0 && !isNaN(pct)){ apply(c, p, pct); got = true; }
    });
    done(got);
  };
  s.onerror = function(){ done(false); };
  document.body.appendChild(s);
}
let _em_cool_until = 0;   /* 全部失败后退避 60s, 避免每 2 秒硬撞风控越撞越黑 */
function pull(){
  if(Date.now() < _em_cool_until) return;
  const ids = ITEMS.filter(function(i){ return i.code.indexOf('.') > 0; })
                   .map(function(i){ return i.code; }).join(',');
  if(!ids) return;
  const q = '/api/qt/ulist.np/get?secids='+ids+
            '&fields=f1,f2,f3,f12,f13,f14&_='+Date.now();
  /* 多个东财 CDN 节点轮换: 手机网络/风控可能对单个节点返回空数据 */
  const hosts = ['https://push2.eastmoney.com',
                 'https://19.push2.eastmoney.com',
                 'https://60.push2.eastmoney.com'];
  let hi = 0;
  function failAll(){
    loadTx(function(ok){
      if(ok){
        const t = new Date().toLocaleTimeString('zh-CN',{hour12:false});
        setMeta('🕒 '+t+' 更新 · 腾讯行情兜底 (A股/美股/港股) · 点击看 K 线');
      } else {
        _em_cool_until = Date.now() + 60000;
        setMeta('📡 浏览器直连行情不可用，正在显示服务端缓存（刷新页面自动更新）');
      }
    });
  }
  function attempt(){
    emLoad(hosts[hi] + q).then(function(j){
      const rows = (j && j.data && j.data.diff) || [];
      if(!rows.length){
        if(++hi < hosts.length){ attempt(); return; }
        failAll();
        return;
      }
      rows.forEach(function(qq){
        if(qq.f2 === '-' || qq.f2 === undefined) return;
        const dec = Number(qq.f1) || 2;
        const p = Number(qq.f2) / Math.pow(10, dec);
        apply(qq.f13 + '.' + qq.f12, p, (Number(qq.f3) || 0) / 100);
      });
      const t = new Date().toLocaleTimeString('zh-CN',{hour12:false});
      setMeta('🕒 '+t+' 更新 · 悬停国家看行情 · 点击看 K 线 · 2 秒刷新（东方财富 / OKX）');
    }).catch(function(){
      if(++hi < hosts.length){ attempt(); return; }
      failAll();
    });
  }
  attempt();
}
function pullCrypto(inst, code){
  fetch('https://www.okx.com/api/v5/market/ticker?instId='+inst)
    .then(function(r){ return r.json(); })
    .then(function(j){
      const d = j && j.data && j.data[0];
      if(!d) return;
      const p = Number(d.last), o = Number(d.open24h);
      if(p && o) apply(code, p, (p / o - 1) * 100);
    })
    .catch(function(){});
}
/* 各国交易时段 (北京时间, 分钟; 夏令时近似取夏季口径, 与既有欧洲口径一致) */
const SESSIONS = {
  "中国":     [[570,690],[780,900]],
  "香港":     [[570,720],[780,960]],
  "台湾":     [[540,810]],
  "新加坡":   [[540,720],[780,1020]],
  "日本":     [[480,690],[750,900]],
  "韩国":     [[480,930]],
  "澳大利亚": [[480,840]],
  "泰国":     [[660,810],[900,1050]],
  "印尼":     [[600,750],[870,1010]],
  "马来西亚": [[540,750],[870,1020]],
  "越南":     [[600,750],[840,960]],
  "德国":     [[900,1410]],
  "法国":     [[900,1410]],
  "瑞士":     [[900,1410]],
  "荷兰":     [[900,1410]],
  "西班牙":   [[900,1410]],
  "英国":     [[960,1470]],
  "美国":     [[1290,1440],[0,240]],
  "巴西":     [[1260,1440],[0,270]],
  "墨西哥":   [[1350,1440],[0,300]]
};
function bjClock(){
  const d = new Date(Date.now() + 8*3600*1000);
  return {dow:d.getUTCDay(), min:d.getUTCHours()*60+d.getUTCMinutes()};
}
function isOpen(c){
  const s = SESSIONS[c];
  if(!s) return false;
  const k = bjClock();
  if(k.dow === 0 || k.dow === 6) return false;
  return s.some(function(w){ return k.min >= w[0] && k.min < w[1]; });
}
function paintSessions(){
  document.querySelectorAll('.cty,.mk').forEach(function(el){
    if(isOpen(el.dataset.c)) el.classList.add('live'); else el.classList.remove('live');
  });
}
/* 绑定交互 */
document.querySelectorAll('.cty,.mk').forEach(function(el){
  el.addEventListener('mouseenter', function(e){ showTip(el.dataset.c, e); });
  el.addEventListener('mousemove', function(e){ showTip(el.dataset.c, e); });
  el.addEventListener('mouseleave', hideTip);
  el.addEventListener('click', function(){
    hideTip();
    const its = itemsOf(el.dataset.c);
    if(its.length) openChart(el.dataset.c, its[0]);
  });
});
renderChips(); paintCountries(); pull(); pullCrypto('BTC-USDT','BTC'); pullCrypto('ETH-USDT','ETH'); paintSessions();
setInterval(pull, 2000);
setInterval(function(){ pullCrypto('BTC-USDT','BTC'); pullCrypto('ETH-USDT','ETH'); }, 5000);
setInterval(paintSessions, 30000);
/* ---- iframe 高度自适应: 内容(地图+胶囊+脚注/开K线面板)始终完整可见 ----
   Streamlit 组件协议 setFrameHeight。必须测量**实际内容底部**:
   document.scrollHeight 在 body 被撑高时(如 620 兜底)会虚报, 造成手机端大片空白 */
function fitFrame(){
  try{
    var b = 0;
    var cw = document.getElementById('chartwrap');
    if(cw && cw.classList.contains('on')) b = cw.getBoundingClientRect().bottom;
    else{
      var ch = document.getElementById('chips'), f = document.getElementById('meta');
      b = Math.max(ch ? ch.getBoundingClientRect().bottom : 0,
                   f ? f.getBoundingClientRect().bottom : 0);
    }
    var h = Math.ceil(b + 12);
    /* 合理性保护: 布局自反馈时测量值会暴涨到上万像素, 直接放弃调整,
       否则 iframe 会被撑到几万像素 (曾实测 21025px) */
    if (h < 200 || h > 720) return;
    /* Streamlit 的 html() 是静态帧, 会忽略 setFrameHeight 消息;
       同源 iframe 可直接改 frameElement 高度, 两路都试 */
    try{ if(window.frameElement) window.frameElement.style.height = h + 'px'; }catch(e){}
    window.parent.postMessage({isStreamlitMessage:true, type:'streamlit:setFrameHeight', height:h}, '*');
  }catch(e){}
}
window.addEventListener('load', function(){ fitFrame(); setTimeout(fitFrame, 300); setTimeout(fitFrame, 1200); });
window.addEventListener('resize', fitFrame);
/* ---- 胶囊行缓慢自动往返滚动 ----
   一行放不下时自动左右巡游 (约 18px/s, 单程十几秒); 手动触摸/悬停暂停 8s/3s */
(function(){
  const el = document.getElementById('chips');
  if(!el) return;
  let dir = 1, paused = 0;
  el.addEventListener('touchstart', function(){ paused = Date.now() + 8000; }, {passive:true});
  el.addEventListener('mouseenter', function(){ paused = Date.now() + 3000; });
  function step(){
    const max = el.scrollWidth - el.clientWidth;
    if(max > 10 && Date.now() > paused){
      el.scrollLeft += dir * 0.3;
      if(el.scrollLeft >= max - 1) dir = -1;
      if(el.scrollLeft <= 1) dir = 1;
    }
    requestAnimationFrame(step);
  }
  requestAnimationFrame(step);
})();
</script></body></html>
"""


def _auto_height(n_rows: int, row_px: int = 35, header_px: int = 38,
                 min_h: int = 140, max_h: int = 520) -> int:
    """表格高度随内容自适应

    少量数据时不留大片空白, 超出上限后才出现内部滚动条。
    row_px 为单行高度(含分隔线), header_px 为表头高度。
    """
    return int(max(min_h, min(header_px + row_px * max(int(n_rows), 1), max_h)))


_POSITIONS_HTML = r"""
<!DOCTYPE html><html><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1"><style>
  * { box-sizing: border-box; }
  body { margin:0; font-family:'Inter',-apple-system,BlinkMacSystemFont,'PingFang SC','Hiragino Sans GB','Microsoft YaHei',sans-serif; color:#1a1f2e; }
  .sum { display:grid; grid-template-columns:repeat(4,1fr); gap:10px; margin-bottom:10px; }
  .m { background:#fff; border:1px solid #e8ecf1; border-radius:12px; padding:8px 14px;
       box-shadow:0 1px 2px rgba(17,24,39,.04); }
  .m .l { font-size:11px; color:#64748b; font-weight:500; text-transform:none; }
  .m .v { font-size:17px; font-weight:700; font-variant-numeric:tabular-nums; letter-spacing:-0.01em; }
  table { width:100%; border-collapse:collapse; font-size:12.5px; background:#fff;
          border-radius:12px; overflow:hidden; box-shadow:0 1px 2px rgba(17,24,39,.04); }
  th { background:#f1f5f9; color:#475569; font-weight:600; font-size:11px;
       padding:8px 10px; border-bottom:1px solid #e8ecf1; text-align:right; white-space:nowrap; }
  th:nth-child(-n+2), td:nth-child(-n+2) { text-align:left; }
  td { padding:7px 10px; border-bottom:1px solid #f1f5f9; text-align:right;
       font-variant-numeric:tabular-nums; font-size:12.5px; }
  tr:nth-child(even) { background:#f8fafc; }
  tr:hover { background:#f1f5f9; }
  .meta { font-size:11px; color:#94a3b8; margin-top:8px; font-variant-numeric:tabular-nums; }
  /* 响应式 */
  @media (max-width: 768px) {
    .sum { grid-template-columns:repeat(2,1fr); gap:6px; margin-bottom:8px; }
    .m { padding:6px 8px; border-radius:10px; }
    .m .l { font-size:10.5px; }
    .m .v { font-size:15px; }
    table { font-size:11px; display:block; overflow-x:auto; -webkit-overflow-scrolling:touch;
            border-radius:10px; }
    th, td { padding:5px 6px; font-size:10.5px; }
  }
  @media (max-width: 480px) {
    .sum { gap:5px; }
    .m .v { font-size:14px; }
  }
</style></head><body>
<div class="sum" id="sum"></div>
<table id="tbl"></table>
<div class="meta" id="meta"></div>
<script>
const ROWS = __ROWS__;
const RT = {};
const UP="#dc2626", DOWN="#16a34a", FLAT="#64748b";
function money(v){ return v.toLocaleString('en-US',{minimumFractionDigits:2,maximumFractionDigits:2}); }
/* ETF 场内基金价格惯例保留 3 位小数 (如 1.928), 股票 2 位 */
function isEtf(c){ var s=String(c||'').toLowerCase(); if(s.indexOf('sh')===0||s.indexOf('sz')===0||s.indexOf('bj')===0) s=s.slice(2); return /^(15|16|50|51|52|56|58)/.test(s); }
function px(v, c){ return (v==null||!isFinite(v)) ? '-' : (isEtf(c) ? v.toFixed(3) : v.toFixed(2)); }
function colorOf(v){ return v>0?UP:(v<0?DOWN:FLAT); }
function build(){
  let cost=0, mv=0, rt=0;
  const hdr='<thead><tr><th>代码</th><th>选股日</th><th>买入价</th><th>最新价</th>'+
            '<th>股数</th><th>市值</th><th>浮盈</th><th>浮盈%</th></tr></thead>';
  const body = ROWS.map(function(r){
    const p = RT[r.q] || r.last;
    if(RT[r.q]) rt++;
    const c = r.shares*r.buy, m = r.shares*p, pnl = m-c, pct = (p/r.buy-1)*100;
    cost += c; mv += m;
    const col = colorOf(pnl);
    return '<tr><td>'+r.c+'</td><td>'+r.date+'</td><td>'+px(r.buy, r.c)+'</td>'+
           '<td style="font-weight:600;color:'+col+'">'+px(p, r.c)+'</td>'+
           '<td>'+r.shares+'</td><td>'+money(m)+'</td>'+
           '<td style="color:'+col+'">'+money(pnl)+'</td>'+
           '<td style="color:'+col+'">'+pct.toFixed(2)+'%</td></tr>';
  }).join('');
  document.getElementById('tbl').innerHTML = hdr+'<tbody>'+body+'</tbody>';

  const totalPnl = mv-cost, totalPct = cost ? totalPnl/cost*100 : 0;
  document.getElementById('sum').innerHTML =
    '<div class="m"><div class="l">持仓数量</div><div class="v">'+ROWS.length+' 只</div></div>'+
    '<div class="m"><div class="l">投入成本</div><div class="v">'+money(cost)+'</div></div>'+
    '<div class="m"><div class="l">当前市值</div><div class="v">'+money(mv)+'</div></div>'+
    '<div class="m"><div class="l">总浮盈 (未含费)</div><div class="v" style="color:'+colorOf(totalPnl)+'">'+
    money(totalPnl)+' <span style="font-size:12px">'+totalPct.toFixed(2)+'%</span></div></div>';

  const t = new Date().toLocaleTimeString('zh-CN',{hour12:false});
  document.getElementById('meta').textContent = rt
    ? '🔵 '+rt+' 只实时行情 · '+t+' 更新 · 每 2 秒自动刷新（与东方财富同一数据源）'
    : '⚪ 非交易时段或行情未连接 · 显示最新收盘价';
}
/* 东财 push2 接口用 JSONP 方式请求: 绕过浏览器 CORS 限制(fetch 会报 net::ERR_FAILED) */
function emLoad(url){
  return new Promise(function(res){
    var n='__emcb'+((emLoad._i=(emLoad._i||0)+1));
    var s=document.createElement('script');
    window[n]=function(d){res(d);try{delete window[n];}catch(e){}s.remove();};
    s.onerror=function(){res(null);try{delete window[n];}catch(e){}s.remove();};
    s.src=url+(url.indexOf('?')>=0?'&':'?')+'cb='+n;
    document.head.appendChild(s);
    setTimeout(function(){if(window[n]){res(null);try{delete window[n];}catch(e){}s.remove();}},6000);
  });
}
function pull(){
  var ids = ROWS.map(function(r){return r.q;});
  if(!ids.length) return;
  // 分片请求: 每片最多 50 个 secid, 避免 URL 过长
  var chunks = [];
  for(var i=0;i<ids.length;i+=50) chunks.push(ids.slice(i,i+50));
  Promise.all(chunks.map(function(g){
    return emLoad('https://push2.eastmoney.com/api/qt/ulist.np/get?secids='+g.join(',')+
      '&fields=f1,f2,f3,f12,f13,f14&_='+Date.now())
      .then(function(j){ return (j && j.data && j.data.diff) || []; })
      .catch(function(){ return []; });
  })).then(function(groups){
    groups.forEach(function(rows){
      rows.forEach(function(q){
        if(q.f2 === '-' || q.f2 === undefined) return;
        var dec = Number(q.f1) || 2;
        RT[q.f13 + '.' + q.f12] = Number(q.f2) / Math.pow(10, dec);
      });
    });
    try { build(); } catch(e) {}
  });
}
build(); pull(); setInterval(pull, 2000);
</script></body></html>
"""


_PICKS_HTML = r"""
<!DOCTYPE html><html><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1"><style>
  * { box-sizing: border-box; }
  body { margin:0; font-family:'Inter',-apple-system,BlinkMacSystemFont,'PingFang SC','Hiragino Sans GB','Microsoft YaHei',sans-serif; color:#1a1f2e; }
  table { width:100%; border-collapse:collapse; font-size:12.5px; background:#fff;
          border-radius:12px; overflow:hidden; box-shadow:0 1px 2px rgba(17,24,39,.04); }
  th { background:#f1f5f9; color:#475569; font-weight:600; font-size:11px;
       padding:8px 10px; border-bottom:1px solid #e8ecf1; text-align:right; white-space:nowrap; }
  th:nth-child(-n+2), td:nth-child(-n+2), th:nth-last-child(-n+2), td:nth-last-child(-n+2) { text-align:left; }
  td { padding:7px 10px; border-bottom:1px solid #f1f5f9; text-align:right;
       font-variant-numeric:tabular-nums; white-space:nowrap; font-size:12.5px; }
  tr:nth-child(even) { background:#f8fafc; }
  tr:hover { background:#f1f5f9; }
  .pos { color:#dc2626; font-weight:600; } .neg { color:#16a34a; font-weight:600; } .flat { color:#64748b; }
  .meta { font-size:11px; color:#94a3b8; margin-top:8px; font-variant-numeric:tabular-nums; }
  tbody tr[data-q] { cursor:pointer; }
  tbody tr.sel { background:#e0edff !important; box-shadow:inset 3px 0 0 #2563eb; }
  /* K线面板 */
  .chart { margin-top:10px; background:#fff; border:1px solid #eef2f7; border-radius:12px;
           padding:8px 10px 4px; box-shadow:0 1px 2px rgba(17,24,39,.04); }
  .chart-head { display:flex; align-items:center; justify-content:space-between;
                gap:8px; margin-bottom:2px; }
  .chart-title { font-size:12.5px; font-weight:600; color:#334155;
                 white-space:nowrap; overflow:hidden; text-overflow:ellipsis; }
  .tabs { display:flex; gap:4px; flex:0 0 auto; }
  .tabs button { border:1px solid #e2e8f0; background:#f8fafc; color:#475569;
                 font-size:11px; padding:3px 9px; border-radius:6px; cursor:pointer;
                 font-family:inherit; }
  .tabs button.on { background:#2563eb; border-color:#2563eb; color:#fff; }
  canvas { display:block; width:100%; }
  /* 响应式 */
  @media (max-width: 768px) {
    table { display:block; overflow-x:auto; -webkit-overflow-scrolling:touch;
            border-radius:10px; font-size:11px; }
    th, td { padding:5px 6px; font-size:10.5px; white-space:nowrap; }
  }
</style></head><body>
<table id="tbl"></table>
<div class="meta" id="meta"></div>
<div class="chart">
  <div class="chart-head">
    <div class="chart-title" id="chart-title">📈 点击上方任意标的，查看其K线走势</div>
    <div class="tabs">
      <button data-klt="101" class="on">日线</button>
      <button data-klt="102">周线</button>
      <button data-klt="103">月线</button>
    </div>
  </div>
  <canvas id="cv" style="height:330px"></canvas>
</div>
<script>
const ROWS = __ROWS__;
const RT = {};
const KL = {};                 // K线缓存: secid|klt -> {name, arr}
const PRELOAD = __KLINES__;    // 预置 K 线 (来自本地库, 避免东财 push2his 在 iframe 内被拒)
let SEL = null, KLT = 101, CUR = null, HOV = -1;
/* 滚轮缩放的可视窗口 {i0,i1} (左闭右开), null=全量显示; 以光标位置为锚点横向缩放 */
let VIEW = null;
const ZOOM_MIN = 20;   // 放大后至少保留的K线根数

function money(v){ return (v==null||!isFinite(v)) ? '-' : v.toFixed(2); }
/* ETF 价格惯例 3 位小数 (如 1.928), 股票 2 位 */
function isEtf(c){ var s=String(c||'').toLowerCase(); if(s.indexOf('sh')===0||s.indexOf('sz')===0||s.indexOf('bj')===0) s=s.slice(2); return /^(15|16|50|51|52|56|58)/.test(s); }
function px2(v, c){ return (v==null||!isFinite(v)) ? '-' : (isEtf(c) ? v.toFixed(3) : v.toFixed(2)); }
function cls(v){ return v>0?'pos':(v<0?'neg':'flat'); }

function build(){
  const hdr = '<thead><tr><th>代码</th><th>选股价</th><th>现价</th><th>涨跌%</th>'+
              '<th>5日%</th><th>20日%</th><th>换手%</th><th>市值(亿)</th>'+
              '<th>PE</th><th>ROE%</th><th>行业</th><th>信号</th></tr></thead>';
  let rt = 0;
  const body = ROWS.map(function(r){
    const q = RT[r.q];
    if(q !== undefined) rt++;
    const px = q !== undefined ? q : r.c0;
    const chg = q !== undefined && r.c0 ? (q/r.c0-1)*100 : null;
    const selCls = (SEL && SEL.q === r.q) ? ' class="sel"' : '';
    return '<tr data-q="'+r.q+'" data-c="'+r.c+'"'+selCls+'>'+
      '<td>'+r.c+'</td><td>'+px2(r.c0, r.c)+'</td>'+
      '<td class="'+(chg===null?'flat':cls(chg))+'" style="font-weight:600">'+px2(px, r.c)+'</td>'+
      '<td class="'+(chg===null?'flat':cls(chg))+'">'+(chg===null?'-':(chg>0?'+':'')+chg.toFixed(2)+'%')+'</td>'+
      '<td class="'+cls(r.r5)+'">'+(r.r5==null?'-':r.r5.toFixed(2)+'%')+'</td>'+
      '<td class="'+cls(r.r20)+'">'+(r.r20==null?'-':r.r20.toFixed(2)+'%')+'</td>'+
      '<td>'+money(r.to)+'</td><td>'+money(r.cap)+'</td><td>'+money(r.pe)+'</td>'+
      '<td>'+money(r.roe)+'</td><td>'+r.ind+'</td><td>'+r.sig+'</td></tr>';
  }).join('');
  document.getElementById('tbl').innerHTML = hdr+'<tbody>'+body+'</tbody>';
  const t = new Date().toLocaleTimeString('zh-CN',{hour12:false});
  document.getElementById('meta').textContent = (rt
    ? '🔵 '+rt+' 只实时报价 · '+t+' 更新 · 每 2 秒自动刷新（与东方财富同一数据源）'
    : '⚪ 非交易时段或行情未连接 · 现价显示选股日收盘价') + ' · 点击行看K线';
}

/* 东财 push2 接口用 JSONP 方式请求: 绕过浏览器 CORS 限制(fetch 会报 net::ERR_FAILED) */
function emLoad(url){
  return new Promise(function(res){
    var n='__emcb'+((emLoad._i=(emLoad._i||0)+1));
    var s=document.createElement('script');
    window[n]=function(d){res(d);try{delete window[n];}catch(e){}s.remove();};
    s.onerror=function(){res(null);try{delete window[n];}catch(e){}s.remove();};
    s.src=url+(url.indexOf('?')>=0?'&':'?')+'cb='+n;
    document.head.appendChild(s);
    setTimeout(function(){if(window[n]){res(null);try{delete window[n];}catch(e){}s.remove();}},6000);
  });
}
function pull(){
  const ids = ROWS.map(function(r){return r.q;}).join(',');
  if(!ids) return;
  emLoad('https://push2.eastmoney.com/api/qt/ulist.np/get?secids='+ids+
        '&fields=f1,f2,f3,f12,f13,f14&_='+Date.now())
    .then(function(j){
      const rows = (j && j.data && j.data.diff) || [];
      rows.forEach(function(q){
        if(q.f2 === '-' || q.f2 === undefined) return;
        const dec = Number(q.f1) || 2;
        RT[q.f13 + '.' + q.f12] = Number(q.f2) / Math.pow(10, dec);
      });
      try { build(); } catch(e) {}
    })
    .catch(function(){});
}

/* ---------- K线 ---------- */
const PERIODS = {101:'日线', 102:'周线', 103:'月线'};

function setTitle(txt){ document.getElementById('chart-title').textContent = txt; }

function select(q, c){
  if(SEL && SEL.q === q && CUR){ return; }   // 已选中同一标的
  SEL = {q:q, c:c}; HOV = -1; CUR = null; VIEW = null;
  build(); draw();
  loadKline();
}

function loadKline(){
  if(!SEL) return;
  const key = SEL.q + '|' + KLT;
  if(KL[key]){ CUR = KL[key]; renderTitle(); draw(); return; }
  // 优先使用本地预置 K 线 (东财 push2his 接口在 Streamlit iframe 内会被拒)
  if(PRELOAD[key] && PRELOAD[key].arr && PRELOAD[key].arr.length){
    KL[key] = PRELOAD[key];
    CUR = KL[key]; renderTitle(); draw();
    return;
  }
  setTitle('⏳ ' + PERIODS[KLT] + ' K线加载中 · ' + SEL.c + ' ...');
  const url = 'https://push2his.eastmoney.com/api/qt/stock/kline/get?secid='+SEL.q+
    '&fields1=f1,f2,f3,f4,f5,f6&fields2=f51,f52,f53,f54,f55,f56,f57&klt='+KLT+
    '&fqt=1&end=20500101&lmt=260&_='+Date.now();
  emLoad(url)
    .then(function(j){
      const d = j && j.data;
      if(!d || !d.klines || !d.klines.length){
        if(SEL && SEL.q+'|'+KLT === key){ CUR = null; setTitle('⚠️ ' + SEL.c + ' 暂无K线数据'); draw(); }
        return;
      }
      const arr = d.klines.map(function(s){
        const p = s.split(',');
        return {d:p[0], o:+p[1], c:+p[2], h:+p[3], l:+p[4], v:+p[5]};
      });
      KL[key] = {name:d.name || '', arr:arr};
      if(!SEL || SEL.q+'|'+KLT !== key) return;   // 用户已切换标的/周期
      CUR = KL[key]; renderTitle(); draw();
    })
    .catch(function(){
      if(SEL && SEL.q+'|'+KLT === key){ setTitle('⚠️ ' + SEL.c + ' K线加载失败，请稍后重试'); }
    });
}

function renderTitle(){
  if(!CUR || !SEL) return;
  setTitle('📈 ' + (CUR.name ? CUR.name : '') + ' ' + SEL.c + ' · ' + PERIODS[KLT] +
           ' · 前复权 · 共 ' + CUR.arr.length + ' 根');
}

function maOf(a, n){
  const out = new Array(a.length).fill(null);
  let s = 0;
  for(let i=0;i<a.length;i++){
    s += a[i];
    if(i>=n) s -= a[i-n];
    if(i>=n-1) out[i] = s/n;
  }
  return out;
}

/* 可视窗口换算: 返回 [i0,i1) 左闭右开区间, VIEW=null 时为全量 */
function visRange(n){
  if(!VIEW) return [0, n];
  const a = Math.max(0, Math.min(n-1, VIEW.i0));
  const b = Math.max(a+1, Math.min(n, VIEW.i1));
  return [a, b];
}

function draw(){
  const cv = document.getElementById('cv');
  if(!cv) return;
  const W = cv.clientWidth || 760, H = 330;
  const dpr = window.devicePixelRatio || 1;
  cv.width = Math.round(W*dpr); cv.height = Math.round(H*dpr);
  const g = cv.getContext('2d');
  g.setTransform(dpr,0,0,dpr,0,0);
  g.clearRect(0,0,W,H);
  g.font = '11px Inter,-apple-system,"PingFang SC","Microsoft YaHei",sans-serif';

  if(!CUR || !CUR.arr || CUR.arr.length < 2){
    g.fillStyle = '#94a3b8'; g.textAlign = 'center'; g.textBaseline = 'middle';
    g.fillText(SEL ? '暂无K线数据' : '👆 点击上方任一标的，查看其K线走势', W/2, H/2);
    return;
  }

  const arr = CUR.arr, n = arr.length;
  const vr = visRange(n), i0 = vr[0], i1 = vr[1], vn = i1 - i0;
  /* 当前标的为 ETF 时价格保留 3 位小数 (场内基金惯例) */
  const isEtfSel = SEL ? isEtf(SEL.c) : false;
  const fp = function(v){ return isEtfSel ? v.toFixed(3) : v.toFixed(2); };
  const PL = 6, PR = 52, PT = 22, PB = 18;
  const volH = Math.round((H - PT - PB) * 0.20);
  const priceH = H - PT - PB - volH - 10;
  const plotW = W - PL - PR;
  const step = plotW / vn;
  const bw = Math.max(1, Math.min(step * 0.64, 26));
  const xOf = function(i){ return PL + (i-i0)*step + step/2; };

  let hi = -Infinity, lo = Infinity;
  for(let i=i0;i<i1;i++){ if(arr[i].h > hi) hi = arr[i].h; if(arr[i].l < lo) lo = arr[i].l; }
  const padP = (hi-lo)*0.06 || Math.max(hi*0.01, 0.01);
  hi += padP; lo -= padP;
  const yOf = function(p){ return PT + (hi-p)/(hi-lo)*priceH; };

  /* 网格 + 右侧价格刻度 */
  g.strokeStyle = '#eef2f7';
  g.fillStyle = '#94a3b8'; g.textAlign = 'left'; g.textBaseline = 'middle';
  for(let i=0;i<=4;i++){
    const y = PT + priceH*i/4;
    g.beginPath(); g.moveTo(PL,y); g.lineTo(PL+plotW,y); g.stroke();
    g.fillText(fp(hi - (hi-lo)*i/4), PL+plotW+6, y);
  }

  /* 蜡烛 (红涨绿跌) */
  for(let i=i0;i<i1;i++){
    const k = arr[i], x = xOf(i);
    const col = k.c >= k.o ? '#ef4444' : '#16a34a';
    g.strokeStyle = col; g.fillStyle = col;
    g.beginPath(); g.moveTo(x, yOf(k.h)); g.lineTo(x, yOf(k.l)); g.lineWidth = 1; g.stroke();
    const y1 = yOf(Math.max(k.o, k.c)), y2 = yOf(Math.min(k.o, k.c));
    g.fillRect(x - bw/2, y1, bw, Math.max(1, y2-y1));
  }

  /* 成交量 */
  let maxV = 0;
  for(let i=i0;i<i1;i++) if(arr[i].v > maxV) maxV = arr[i].v;
  const yV = function(v){ return H - PB - (maxV ? v/maxV*volH : 0); };
  for(let i=i0;i<i1;i++){
    const k = arr[i], x = xOf(i);
    g.fillStyle = k.c >= k.o ? 'rgba(239,68,68,.5)' : 'rgba(22,163,74,.5)';
    g.fillRect(x - bw/2, yV(k.v), bw, (H-PB) - yV(k.v));
  }

  /* 均线 */
  const closes = arr.map(function(k){ return k.c; });
  const MAS = [[5,'#f59e0b'],[10,'#3b82f6'],[20,'#a855f7'],[60,'#0f766e']];
  const maData = MAS.map(function(m){ return {n:m[0], col:m[1], v:maOf(closes, m[0])}; });
  maData.forEach(function(item){
    g.strokeStyle = item.col; g.lineWidth = 1.2;
    g.beginPath();
    let started = false;
    for(let i=i0;i<i1;i++){
      if(item.v[i] == null) continue;
      const y = yOf(item.v[i]);
      if(!started){ g.moveTo(xOf(i), y); started = true; } else { g.lineTo(xOf(i), y); }
    }
    g.stroke();
  });
  g.lineWidth = 1;

  /* 均线图例 */
  let lx = PL + 2;
  g.textAlign = 'left'; g.textBaseline = 'top';
  maData.forEach(function(item){
    const last = item.v[i1-1];
    const txt = 'MA' + item.n + ' ' + (last==null ? '-' : fp(last));
    g.fillStyle = item.col;
    g.fillText(txt, lx, 4);
    lx += g.measureText(txt).width + 12;
  });

  /* 底部日期 (按可视区间均分) */
  g.fillStyle = '#94a3b8'; g.textBaseline = 'top';
  const cnt = Math.min(6, vn);
  for(let i=0;i<cnt;i++){
    const idx = cnt > 1 ? i0 + Math.round(i*(vn-1)/(cnt-1)) : i0;
    g.textAlign = i === 0 ? 'left' : (i === cnt-1 ? 'right' : 'center');
    const x = Math.max(PL, Math.min(xOf(idx), PL+plotW));
    g.fillText(arr[idx].d, x, H-PB+4);
  }

  /* 最新价标签 (仅当末根在可视窗口内) */
  if(n-1 >= i0 && n-1 < i1){
    const lk = arr[n-1], ly = yOf(lk.c);
    g.fillStyle = lk.c >= lk.o ? '#ef4444' : '#16a34a';
    g.fillRect(PL+plotW+2, ly-8, PR-4, 16);
    g.fillStyle = '#fff'; g.textAlign = 'left'; g.textBaseline = 'middle';
    g.fillText(fp(lk.c), PL+plotW+6, ly);
  }

  /* 十字光标 + 信息框 */
  if(HOV >= i0 && HOV < i1){
    const k = arr[HOV], x = xOf(HOV);
    g.save();
    g.strokeStyle = '#94a3b8'; g.setLineDash([3,3]);
    g.beginPath(); g.moveTo(x, PT); g.lineTo(x, H-PB); g.stroke();
    g.restore();
    const pc = HOV > 0 ? arr[HOV-1].c : k.o;
    const pct = pc ? (k.c/pc - 1)*100 : 0;
    const lines = [k.d,
      '开 ' + fp(k.o) + '   收 ' + fp(k.c),
      '高 ' + fp(k.h) + '   低 ' + fp(k.l),
      '涨跌 ' + (pct>0?'+':'') + pct.toFixed(2) + '%   量 ' + (k.v/10000).toFixed(2) + '万手'];
    const boxW = 148, boxH = 4*15 + 8;
    let bx = x + 12;
    if(bx + boxW > W - 4) bx = x - 12 - boxW;
    let by = PT + 6;
    g.fillStyle = 'rgba(15,23,42,.88)';
    g.beginPath();
    if(g.roundRect){ g.roundRect(bx, by, boxW, boxH, 6); } else { g.rect(bx, by, boxW, boxH); }
    g.fill();
    g.fillStyle = '#fff'; g.textAlign = 'left'; g.textBaseline = 'top';
    lines.forEach(function(s, i){
      g.fillStyle = i === 0 ? '#cbd5e1' : (i === 3 ? (pct>=0?'#f87171':'#4ade80') : '#e2e8f0');
      g.fillText(s, bx + 8, by + 5 + i*15);
    });
  }
}

/* ---------- 交互 ---------- */
document.getElementById('tbl').addEventListener('click', function(e){
  const tr = e.target && e.target.closest ? e.target.closest('tr[data-q]') : null;
  if(!tr) return;
  select(tr.getAttribute('data-q'), tr.getAttribute('data-c'));
});

Array.prototype.forEach.call(document.querySelectorAll('.tabs button'), function(b){
  b.addEventListener('click', function(){
    const v = Number(b.getAttribute('data-klt'));
    if(v === KLT) return;
    KLT = v;
    Array.prototype.forEach.call(document.querySelectorAll('.tabs button'), function(x){
      if(x === b){ x.classList.add('on'); } else { x.classList.remove('on'); }
    });
    HOV = -1; VIEW = null;
    if(SEL){ CUR = null; loadKline(); } else { draw(); }
  });
});

const cvEl = document.getElementById('cv');
cvEl.addEventListener('mousemove', function(e){
  if(!CUR || !CUR.arr || CUR.arr.length < 2) return;
  const rect = this.getBoundingClientRect();
  const W = this.clientWidth, PL = 6, PR = 52, n = CUR.arr.length;
  const vr = visRange(n), i0 = vr[0];
  const step = (W - PL - PR) / (vr[1] - i0);
  let idx = i0 + Math.floor((e.clientX - rect.left - PL) / step);
  if(idx < 0) idx = 0;
  if(idx > n-1) idx = n-1;
  if(idx !== HOV){ HOV = idx; draw(); }
});
cvEl.addEventListener('mouseleave', function(){ if(HOV !== -1){ HOV = -1; draw(); } });
/* 滚轮横向缩放: 以光标所在K线为锚点放大/缩小可视区间 (阻止页面随之滚动) */
cvEl.addEventListener('wheel', function(e){
  if(!CUR || !CUR.arr || CUR.arr.length < 2) return;
  e.preventDefault();
  const n = CUR.arr.length;
  const rect = this.getBoundingClientRect();
  const W = this.clientWidth, PL = 6, PR = 52;
  const vr = visRange(n), r0 = vr[0], cnt = vr[1] - r0;
  const dy = e.deltaMode === 1 ? e.deltaY * 16 : (e.deltaMode === 2 ? e.deltaY * 400 : e.deltaY);
  const factor = Math.exp(dy * 0.005);   // 上滚(deltaY<0)放大看细节, 下滚缩小看全局
  // 光标对应的连续K线索引(锚点)及其在窗口中的相对位置, 缩放后保持不变
  const anchor = r0 + (e.clientX - rect.left - PL) / ((W - PL - PR) / cnt);
  const frac = (anchor - r0) / cnt;
  let nc = Math.round(cnt * factor);
  nc = Math.max(ZOOM_MIN, Math.min(n, nc));
  if(nc >= n){ VIEW = null; }
  else {
    let ni0 = Math.round(anchor - frac * nc);
    if(ni0 < 0) ni0 = 0;
    if(ni0 + nc > n) ni0 = n - nc;
    VIEW = {i0: ni0, i1: ni0 + nc};
    if(HOV >= 0){ HOV = Math.max(ni0, Math.min(ni0 + nc - 1, HOV)); }
  }
  draw();
}, {passive:false});
window.addEventListener('resize', function(){ draw(); });

build(); pull(); setInterval(pull, 1000);
/* 默认选中第一个标的, 避免K线面板长期显示空白占位; 无标的时整块收起 */
if(ROWS.length){ select(ROWS[0].q, ROWS[0].c); }
else { var _ch = document.querySelector('.chart'); if(_ch){ _ch.style.display = 'none'; } }
draw();
</script></body></html>
"""


_LIVE_HOLDINGS_HTML = r"""
<!DOCTYPE html><html><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1"><style>
  * { box-sizing: border-box; }
  body { margin:0; font-family:'Inter',-apple-system,BlinkMacSystemFont,'PingFang SC','Hiragino Sans GB','Microsoft YaHei',sans-serif; color:#1a1f2e; }
  table { width:100%; border-collapse:collapse; font-size:12.5px; background:#fff;
          border-radius:12px; overflow:hidden; box-shadow:0 1px 2px rgba(17,24,39,.04); }
  th { background:#f1f5f9; color:#475569; font-weight:600; font-size:11px;
       padding:8px 10px; border-bottom:1px solid #e8ecf1; text-align:right; }
  th:nth-child(-n+2), td:nth-child(-n+2) { text-align:left; }
  td { padding:7px 10px; border-bottom:1px solid #f1f5f9; text-align:right;
       font-variant-numeric:tabular-nums; font-size:12.5px; }
  tr:nth-child(even) { background:#f8fafc; }
  tr:hover { background:#f1f5f9; }
  .pos { color:#dc2626; font-weight:600; } .neg { color:#16a34a; font-weight:600; } .flat { color:#64748b; }
  .meta { font-size:11px; color:#94a3b8; margin-top:8px; font-variant-numeric:tabular-nums; }
  /* 响应式 */
  @media (max-width: 768px) {
    table { display:block; overflow-x:auto; -webkit-overflow-scrolling:touch;
            border-radius:10px; font-size:11px; }
    th, td { padding:5px 6px; font-size:10.5px; white-space:nowrap; }
  }
</style></head><body>
<table id="tbl"></table>
<div class="meta" id="meta"></div>
<script>
const ROWS = __ROWS__;
const RT = {};
function money(v){ return (v==null||!isFinite(v)) ? '-' : v.toFixed(2); }
/* ETF 价格惯例 3 位小数 (如 1.928), 股票 2 位 */
function isEtf(c){ var s=String(c||'').toLowerCase(); if(s.indexOf('sh')===0||s.indexOf('sz')===0||s.indexOf('bj')===0) s=s.slice(2); return /^(15|16|50|51|52|56|58)/.test(s); }
function px2(v, c){ return (v==null||!isFinite(v)) ? '-' : (isEtf(c) ? v.toFixed(3) : v.toFixed(2)); }
function cls(v){ return v>0?'pos':(v<0?'neg':'flat'); }
function build(){
  const hdr='<thead><tr><th>代码</th><th>选股日</th><th>买入价</th><th>现价</th><th>涨跌%</th></tr></thead>';
  let rt=0;
  const body = ROWS.map(function(r){
    const q = RT[r.q];
    if(q !== undefined) rt++;
    const px = q !== undefined ? q : r.buy;
    const chg = r.buy ? (px/r.buy-1)*100 : 0;
    return '<tr><td>'+r.c+'</td><td>'+r.date+'</td><td>'+px2(r.buy, r.c)+'</td>'+
      '<td class="'+cls(chg)+'" style="font-weight:600">'+px2(px, r.c)+'</td>'+
      '<td class="'+cls(chg)+'">'+(chg>0?'+':'')+chg.toFixed(2)+'%</td></tr>';
  }).join('');
  document.getElementById('tbl').innerHTML = hdr+'<tbody>'+body+'</tbody>';
  const t = new Date().toLocaleTimeString('zh-CN',{hour12:false});
  document.getElementById('meta').textContent = rt
    ? '🔵 '+rt+' 只实时报价 · '+t+' 更新 · 每 2 秒自动刷新（与东方财富同一数据源）'
    : '⚪ 非交易时段或行情未连接 · 显示选股日收盘价';
}
/* 东财 push2 接口用 JSONP 方式请求: 绕过浏览器 CORS 限制(fetch 会报 net::ERR_FAILED) */
function emLoad(url){
  return new Promise(function(res){
    var n='__emcb'+((emLoad._i=(emLoad._i||0)+1));
    var s=document.createElement('script');
    window[n]=function(d){res(d);try{delete window[n];}catch(e){}s.remove();};
    s.onerror=function(){res(null);try{delete window[n];}catch(e){}s.remove();};
    s.src=url+(url.indexOf('?')>=0?'&':'?')+'cb='+n;
    document.head.appendChild(s);
    setTimeout(function(){if(window[n]){res(null);try{delete window[n];}catch(e){}s.remove();}},6000);
  });
}
function pull(){
  var ids = ROWS.map(function(r){return r.q;});
  if(!ids.length) return;
  // 分片请求: 每片最多 50 个 secid, 避免 URL 过长
  var chunks = [];
  for(var i=0;i<ids.length;i+=50) chunks.push(ids.slice(i,i+50));
  Promise.all(chunks.map(function(g){
    return emLoad('https://push2.eastmoney.com/api/qt/ulist.np/get?secids='+g.join(',')+
      '&fields=f1,f2,f3,f12,f13,f14&_='+Date.now())
      .then(function(j){ return (j && j.data && j.data.diff) || []; })
      .catch(function(){ return []; });
  })).then(function(groups){
    groups.forEach(function(rows){
      rows.forEach(function(q){
        if(q.f2 === '-' || q.f2 === undefined) return;
        var dec = Number(q.f1) || 2;
        RT[q.f13 + '.' + q.f12] = Number(q.f2) / Math.pow(10, dec);
      });
    });
    try { build(); } catch(e) {}
  });
}
build(); pull(); setInterval(pull, 2000);
</script></body></html>
"""


def _em_secid(code) -> str:
    """代码 → 东方财富 secid (沪 1. / 深与北 0.), 与东财网页数据源一致

    A股市场代码前缀:
      沪市(1.): 6xxxxx(主板) / 9xxxxx(B股) / 5xxxxx(ETF·基金, 含510/511/512/513/515/518/56/588)
      深市(0.): 0xxxxx(主板) / 3xxxxx(创业板) / 1xxxxx(ETF·LOF, 含15/16/18) / 2xxxxx(B股)
      北市(0.): 4xxxxx / 8xxxxx
    """
    c = str(code).strip().lower()
    if "." in c:
        return c
    if c.startswith("sh"):
        return "1." + c[2:]
    if c.startswith(("sz", "bj")):
        return "0." + c[2:]
    if c.startswith(("6", "9", "5")):        # 5xxxxx = 沪市 ETF/基金
        return "1." + c
    return "0." + c


def _fmt_px(v, code) -> str:
    """价格格式化: ETF 场内基金保留 3 位小数 (行业惯例, 如 1.928), 股票 2 位"""
    if v is None or (isinstance(v, float) and (v != v)):
        return "-"
    try:
        fv = float(v)
    except (TypeError, ValueError):
        return str(v)
    if price_limits.is_etf(str(code)):
        return f"{fv:,.3f}"
    return f"{fv:,.2f}"


# ==================== 回测结果展示 (参考掘金量化: 左图右指标 + 双 Tab) ====================

def _pc(v):
    """涨红跌绿 (赛博朋克去艳化)"""
    if v is None:
        return "#8b95b5"
    return "#ff4d6d" if v > 0 else ("#3ddc84" if v < 0 else "#8b95b5")


def _benchmark_align(curve):
    """策略净值 与 沪深300 对齐, 统一以起始日 = 100"""
    import data_manager
    c = curve[["date", "value"]].copy()
    c["date"] = pd.to_datetime(c["date"])
    c["strat"] = c["value"] / float(c["value"].iloc[0]) * 100
    try:
        bm = data_manager.get_benchmark_curve()
    except Exception:
        bm = None
    if bm is None or len(bm) == 0:
        return c, None
    b = bm.copy()
    b["date"] = pd.to_datetime(b["date"])
    m = c.merge(b[["date", "close"]], on="date", how="left")
    m["close"] = m["close"].ffill().bfill()
    if pd.isna(m["close"].iloc[0]) or float(m["close"].iloc[0]) == 0:
        return c, None
    m["bench"] = m["close"] / float(m["close"].iloc[0]) * 100
    return m, b


def _bench_extra(m):
    """基准相关指标: 基准收益/年化/波动/回撤/Beta/信息比率"""
    out = {}
    if m is None or "bench" not in getattr(m, "columns", []):
        return out
    if len(m) < 5:
        return out
    rs = m["strat"].pct_change().dropna().reset_index(drop=True)
    rb = m["bench"].pct_change().dropna().reset_index(drop=True)
    n = int(min(len(rs), len(rb)))
    if n < 5:
        return out
    rs, rb = rs.iloc[:n], rb.iloc[:n]
    last = float(m["bench"].iloc[-1]) / 100
    years = max(n / 252.0, 1e-6)
    out["bench_return"] = (last - 1) * 100
    out["bench_cagr"] = (last ** (1 / years) - 1) * 100
    var_b = rb.var()
    if var_b and var_b > 0:
        out["beta"] = float(rs.cov(rb) / var_b)
    diff = rs - rb
    sd = diff.std()
    out["ir"] = float(diff.mean() / sd * (252 ** 0.5)) if sd and sd > 0 else None
    out["vol"] = float(rs.std() * (252 ** 0.5) * 100)
    bn = m["bench"] / 100
    out["bench_mdd"] = float((bn / bn.cummax() - 1).min() * 100)
    return out


def _metric_panel(p, e):
    """掘金风格指标面板 (22 项, 单栏紧凑)"""
    def _m(v):
        return "-" if v is None else f"{float(v):,.2f}"

    def _p(v):
        return "-" if v is None else f"{float(v):+.2f}%"

    init_v = float(p.get("initial_capital", 0) or 0)
    final_v = float(p.get("final_value", 0) or 0)
    pnl = final_v - init_v
    ret = p.get("total_return")
    cagr = p.get("cagr")
    bench_ret = e.get("bench_return")
    beta = e.get("beta")
    alpha = None
    treynor = None
    if beta is not None and e.get("bench_cagr") is not None and cagr is not None:
        alpha = cagr - beta * e["bench_cagr"]
    if beta not in (None, 0) and cagr is not None:
        treynor = cagr / beta
    excess = None if (ret is None or bench_ret is None) else ret - bench_ret

    # 赛博朋克暗色面板: 深空黑底 + 霓虹青数值 + 次要文字提亮
    rows = [
        ("期初资产", _m(init_v), "#f5f8ff"),
        ("期末资金", _m(final_v), "#f5f8ff"),
        ("累计盈亏", _m(pnl), _pc(pnl)),
        ("累计手续费", _m(p.get("total_cost", 0)), "#c0cbe8"),
        ("基准收益率", _p(bench_ret), _pc(bench_ret)),
        ("策略收益率", _p(ret), _pc(ret)),
        ("年化收益率", _p(cagr), _pc(cagr)),
        ("超额收益率", _p(excess), _pc(excess)),
        ("最大回撤", _p(p.get("max_drawdown")), "#3ddc84"),
        ("基准最大回撤", _p(e.get("bench_mdd")), "#3ddc84"),
        ("胜率", "-" if p.get("win_rate") is None else f"{float(p['win_rate']):.2f}%", "#f5f8ff"),
        ("盈亏比", "-" if not p.get("profit_factor") else f"{float(p['profit_factor']):.2f}", "#f5f8ff"),
        ("夏普比率", "-" if p.get("sharpe") is None else f"{float(p['sharpe']):.2f}", "#f5f8ff"),
        ("索提诺比率", "-" if p.get("sortino") is None else f"{float(p['sortino']):.2f}", "#f5f8ff"),
        ("卡玛比率", "-" if p.get("calmar") is None else f"{float(p['calmar']):.2f}", "#f5f8ff"),
        ("收益波动率", _p(e.get("vol")), "#f5f8ff"),
        ("贝塔 Beta", "-" if beta is None else f"{beta:.2f}", "#f5f8ff"),
        ("阿尔法 Alpha", _p(alpha), _pc(alpha)),
        ("信息比率", "-" if e.get("ir") is None else f"{e['ir']:.2f}", "#f5f8ff"),
        ("特雷诺比率", _p(treynor), _pc(treynor)),
        ("交易天数", f"{int(p.get('days', 0) or 0)}", "#f5f8ff"),
        ("成交笔数", f"{int(p.get('trades_count', 0) or 0)}", "#f5f8ff"),
    ]
    html = "".join(
        '<div style="display:flex;justify-content:space-between;align-items:baseline;'
        'padding:5px 4px;border-bottom:1px solid rgba(0,229,255,0.10);font-size:12.5px;'
        'font-family:Inter,-apple-system,"PingFang SC","Microsoft YaHei",sans-serif">'
        f'<span style="color:#c0cbe8;font-weight:500">{k}</span>'
        f'<span style="font-weight:600;color:{c};font-variant-numeric:tabular-nums;'
        f'letter-spacing:-0.005em">{v}</span></div>'
        for k, v, c in rows)
    st.markdown(
        '<div style="background:linear-gradient(135deg,#141430 0%,#0a0a1f 100%);'
        'border:1px solid rgba(0,229,255,0.22);border-radius:12px;'
        'padding:10px 14px;box-shadow:0 0 10px rgba(0,229,255,0.06)">' + html + '</div>',
        unsafe_allow_html=True)


def _chart_equity(m):
    fig = go.Figure()
    fig.add_trace(go.Scatter(x=m["date"], y=m["strat"], name="策略收益",
                             line=dict(width=2.8, color="#00e5ff")))
    if "bench" in m.columns:
        fig.add_trace(go.Scatter(x=m["date"], y=m["bench"], name="沪深300",
                                 line=dict(width=1.7, color="#ffb020")))
        fig.add_trace(go.Scatter(x=m["date"], y=m["strat"] - m["bench"], name="超额收益",
                                 line=dict(width=1.4, color="#a78bfa", dash="dot")))
    fig.update_layout(
        height=260, margin=dict(l=10, r=10, t=30, b=10),
        paper_bgcolor="#141430", plot_bgcolor="#141430",
        yaxis_title=dict(text="累计收益 (起点=100)", font=dict(size=11, color="#c0cbe8")),
        font=dict(family="Inter,-apple-system,'PingFang SC','Microsoft YaHei',sans-serif",
                  size=11, color="#f5f8ff"),
        hovermode="x unified",
        hoverlabel=dict(bgcolor="#1a1f2e", font_size=12, font_family="Inter,-apple-system,'PingFang SC','Microsoft YaHei',sans-serif"),
        legend=dict(orientation="h", y=1.18, x=0, font=dict(size=11, color="#c0cbe8")),
        xaxis=dict(showgrid=False, showline=True, linecolor="rgba(0,229,255,0.22)",
                   tickfont=dict(size=10, color="#c0cbe8")),
        yaxis=dict(showgrid=True, gridcolor="rgba(0,229,255,0.08)", showline=False, zeroline=False,
                   tickfont=dict(size=10, color="#c0cbe8")),
    )
    st.plotly_chart(fig, use_container_width=True, config={"scrollZoom": True})


def _chart_drawdown(m):
    fig = go.Figure()
    ds = (m["strat"] / m["strat"].cummax() - 1) * 100
    fig.add_trace(go.Scatter(x=m["date"], y=ds, name="策略回撤",
                             line=dict(width=2.0, color="#ff4d6d"),
                             fill="tozeroy", fillcolor="rgba(255,77,109,0.12)"))
    if "bench" in m.columns:
        db = (m["bench"] / m["bench"].cummax() - 1) * 100
        fig.add_trace(go.Scatter(x=m["date"], y=db, name="沪深300回撤",
                                 line=dict(width=1.5, color="#ffb020")))
    fig.update_layout(
        height=200, margin=dict(l=10, r=10, t=30, b=10),
        paper_bgcolor="#141430", plot_bgcolor="#141430",
        yaxis_title=dict(text="回撤 %", font=dict(size=11, color="#c0cbe8")),
        font=dict(family="Inter,-apple-system,'PingFang SC','Microsoft YaHei',sans-serif",
                  size=11, color="#f5f8ff"),
        hovermode="x unified",
        hoverlabel=dict(bgcolor="#1a1f2e", font_size=12, font_family="Inter,-apple-system,'PingFang SC','Microsoft YaHei',sans-serif"),
        legend=dict(orientation="h", y=1.22, x=0, font=dict(size=11, color="#c0cbe8")),
        xaxis=dict(showgrid=False, showline=True, linecolor="rgba(0,229,255,0.22)",
                   tickfont=dict(size=10, color="#c0cbe8")),
        yaxis=dict(showgrid=True, gridcolor="rgba(0,229,255,0.08)", showline=False, zeroline=False,
                   tickfont=dict(size=10, color="#c0cbe8"), tickformat=".1f"),
    )
    st.plotly_chart(fig, use_container_width=True, config={"scrollZoom": True})


def _chart_daily(m):
    rs = m["strat"].pct_change() * 100
    fig = go.Figure()
    fig.add_trace(go.Bar(x=m["date"], y=rs, name="策略日收益",
                         marker_color=["#ff4d6d" if v > 0 else "#3ddc84" for v in rs.fillna(0)],
                         marker_line_width=0))
    if "bench" in m.columns:
        rb = m["bench"].pct_change() * 100
        fig.add_trace(go.Scatter(x=m["date"], y=rb, name="沪深300日收益",
                                 line=dict(width=1.5, color="#ffb020")))
    fig.update_layout(
        height=200, margin=dict(l=10, r=10, t=30, b=10),
        paper_bgcolor="#141430", plot_bgcolor="#141430",
        yaxis_title=dict(text="日收益 %", font=dict(size=11, color="#c0cbe8")),
        font=dict(family="Inter,-apple-system,'PingFang SC','Microsoft YaHei',sans-serif",
                  size=11, color="#f5f8ff"),
        hovermode="x unified",
        hoverlabel=dict(bgcolor="#1a1f2e", font_size=12, font_family="Inter,-apple-system,'PingFang SC','Microsoft YaHei',sans-serif"),
        bargap=0.15,
        legend=dict(orientation="h", y=1.22, x=0, font=dict(size=11, color="#c0cbe8")),
        xaxis=dict(showgrid=False, showline=True, linecolor="rgba(0,229,255,0.22)",
                   tickfont=dict(size=10, color="#c0cbe8")),
        yaxis=dict(showgrid=True, gridcolor="#f1f5f9", showline=False, zeroline=True,
                   zerolinecolor="#e8ecf1", zerolinewidth=1,
                   tickfont=dict(size=10, color="#94a3b8"), tickformat=".1f"),
    )
    st.plotly_chart(fig, use_container_width=True, config={"scrollZoom": True})


# ==================== 参数稳健性 / 滚动样本外 ====================

ROBUST_SCAN_PARAMS = {
    "小市值轮动·戴维斯双击": [
        ("cap_max", "市值上限(亿)", 10, 100, 1, int, "sd_cap_max"),
        ("ret_20_min", "20日涨幅下限(%)", 2, 15, 0.5, float, "sd_ret20"),
        ("turn_min", "换手率下限(%)", 1, 10, 0.5, float, "sd_turn_min"),
        ("turn_max", "换手率上限(%)", 5, 40, 0.5, float, "sd_turn_max"),
    ],
    "动量+均线+小市值": [
        ("ret_20_min", "20日涨幅下限(%)", 1, 20, 0.5, float, "ret_20_min"),
        ("cap_max", "市值上限(亿)", 50, 500, 10, int, "cap_max"),
    ],
    "市值策略": [
        ("cap_max", "市值上限(亿)", 100, 500, 10, int, "mc_cap_max"),
        ("weight_fraction", "资金比例", 0.50, 1.00, 0.05, float, "mc_weight_frac"),
        ("rank_buffer", "排名缓冲", 0, 10, 1, int, "mc_rank_buffer"),
    ],
    "ETF策略": [
        ("etf_min_amount", "成交额下限(亿)", 0.01, 3.0, 0.01, float, "etf_min_amount"),
        ("weight_fraction", "资金比例", 0.50, 1.00, 0.05, float, "etf_weight_frac"),
        ("rank_buffer", "排名缓冲", 0, 10, 1, int, "etf_rank_buffer"),
    ],
}


def _class_strategy_from_state(strategy_key, ss, overrides: dict | None = None):
    """按当前界面参数 + 扫描覆盖值重建市值/ETF 策略"""
    o = dict(overrides or {})
    if strategy_key == "ETF策略":
        return MarketCapStrategy(
            top_n=int(o.pop("top_n", 0)) or int(ss.get("etf_top_n", 2)),
            pool_type="etf",
            universe=None,
            etf_mom_days=int(ss.get("etf_mom_days", 60)),
            etf_min_amount=o.get("etf_min_amount", ss.get("etf_min_amount", 0.01)),
            etf_min_history=int(ss.get("etf_min_history", 120)),
            weight_fraction=o.get("weight_fraction", ss.get("etf_weight_frac", 0.95)),
            cap_change_threshold=ss.get("etf_cap_chg_th", 0.04),
            rebalance_threshold=ss.get("etf_rebal_th", 0.05),
            ma30_lookback=ss.get("etf_ma30_lookback", 10),
            ma30_exit=ss.get("etf_ma30_exit", True),
            ma30_entry_weeks=ss.get("etf_entry_weeks", 2),
            ma30_exit_confirm_weeks=int(ss.get("etf_ma30_exit_confirm", 3)),
            ma30_exit_below=bool(ss.get("etf_ma30_exit_below", True)),
            etf_standin=bool(ss.get("etf_standin", False)),
            rebalance_mode=ss.get("etf_rebal_mode", "topk_drop"),
            rank_buffer=o.get("rank_buffer", ss.get("etf_rank_buffer", 5)),
            rank_swap=bool(ss.get("etf_rank_swap", False)),
            check_freq=ss.get("etf_check_freq", "weekly"),
            rank_check_freq=ss.get("etf_rank_check_freq", "yearly"),
            etf_premium_cap=float(ss.get("etf_premium_cap", 0.0) or 0.0),
            etf_flow_min=(float(ss.get("etf_flow_min", -3.0))
                          if ss.get("etf_flow_on") else None),
            etf_mkt_flow_guard=bool(ss.get("etf_mkt_flow_guard", False)),
            etf_mkt_flow_days=int(ss.get("etf_mkt_flow_days", 5)),
            etf_abs_mom_days=int(ss.get("etf_abs_mom_days", 60)),
            etf_abs_mom_min=float(ss.get("etf_abs_mom_min", 0.0)),
            etf_max_dd_threshold=float(ss.get("etf_max_dd_th", 30)) / 100.0,
            etf_require_ma60_up=bool(ss.get("etf_ma60_up", True)),
            etf_ret20_min=float(ss.get("etf_ret20_min", 0)),
            etf_ret60_min=float(ss.get("etf_ret60_min", 0)),
            etf_overseas_only=bool(ss.get("etf_overseas_only", True)),
        )
    top = int(o.pop("top_n", 0)) or int(ss.get("top_n", 3))
    return MarketCapStrategy(
        top_n=top, universe=None,
        cap_min=ss["mc_cap_min"], cap_max=o.get("cap_max", ss["mc_cap_max"]),
        weight_fraction=o.get("weight_fraction", ss["mc_weight_frac"]),
        cap_change_threshold=ss["mc_cap_chg_th"],
        rebalance_threshold=ss["mc_rebal_th"],
        min_listed_years=ss["mc_listed_yrs"],
        exclude_st=ss["mc_ex_st"], exclude_ocf_diverge=ss["mc_ex_ocf"],
        exclude_nonop_profit=ss["mc_ex_nonop"],
        exclude_no_dividend=ss["mc_ex_nodiv"],
        dividend_years=ss["mc_div_years"],
        ma30_lookback=ss.get("mc_ma30_lookback", 5),
        ma30_exit=ss.get("mc_ma30_exit", True),
        ma30_entry_weeks=ss.get("mc_entry_weeks", 2),
        rebalance_mode=ss.get("mc_rebal_mode", "topk_drop"),
        rank_buffer=o.get("rank_buffer", ss.get("mc_rank_buffer", 2)),
        rank_swap=bool(ss.get("mc_rank_swap", False)),
        ml_rank=bool(ss.get("mc_ml_rank", False)),
        ml_min_amount=float(ss.get("mc_ml_min_amount", 0.5) or 0),
    )


def _make_segment_runner(strategy_choice, feat_data, sp, ss, initial, hold, top,
                         lu_pct, use_class):
    cost, rules = get_cost_params(), get_limit_rules()

    def run_one(params, start, end):
        if use_class:
            strat = _class_strategy_from_state(strategy_choice, ss, params)
            return run_backtest(
                feat_data, strat, strategy_params={},
                initial_capital=initial, top_n=strat.n_slots, hold_days=hold,
                limit_up_pct=lu_pct, start_date=start, end_date=end,
                cost_params=cost, use_strategy_class=True, limit_rules=rules)
        p = dict(sp)
        p.update(params)
        return run_backtest_auto(
            feat_data, STRATEGIES[strategy_choice], strategy_params=p,
            initial_capital=initial, hold_days=hold, top_n=top,
            limit_up_pct=lu_pct, start_date=start, end_date=end,
            cost_params=cost, limit_rules=rules)

    return run_one


def _scan_values(center, lo, hi, step, cast, n: int = 5):
    """以当前值为中心生成 n 档 (约 ±30%), 并按上下界裁剪、去重"""
    span = max(abs(float(center)) * 0.30, float(step) * 2)
    raw = [center + span * x for x in np.linspace(-1.0, 1.0, int(n))]
    vals, seen = [], set()
    for v in raw:
        v = min(max(float(v), float(lo)), float(hi))
        v = round(round(v / step) * step, 4)
        v = cast(v)
        if v not in seen:
            seen.add(v)
            vals.append(v)
    return sorted(vals)


def _render_robust_panel(strategy_choice, feat_data, sp, ss, initial, hold, top,
                         lu_pct, use_class, start_date, end_date):
    cfg = ROBUST_SCAN_PARAMS.get(strategy_choice) or []
    if not cfg:
        return
    st.markdown("**参数稳健性检验**")
    st.caption("把回测区间等分为 K 段互不重叠的验证段，用 0.6×中位数 + 0.4×最差段选参；"
               "滚动样本外则在训练窗选参、在紧随其后的测试窗验证。两者都比单段区间冠军更抗过拟合。")

    c1, c2, c3, c4, c5 = st.columns([1.6, 1, 1, 1, 0.9])
    labels = [f"{c[1]}（当前 {ss.get(c[6], '-')}）" for c in cfg]
    if st.session_state.get("rb_param") not in labels:
        st.session_state["rb_param"] = labels[0]
    sel = c1.selectbox("扫描参数", labels, key="rb_param")
    idx = labels.index(sel)
    key, label, lo, hi, step, cast, sskey = cfg[idx]
    n_vals = c5.selectbox("扫描档位", [3, 5, 7], index=1, key="rb_grid_n",
                          help="档位越多结果越细，但回测次数线性增加")
    k = c2.number_input("验证段数 K", min_value=2, max_value=6, value=3, step=1,
                        format="%d", key="rb_k",
                        help="K 越大越严格，但每段交易日变少；区间过短会自动降 K")
    min_trades = c3.number_input("最小交易数", 5, 300, 30, 5, key="rb_min_trades",
                                 help="全部验证段累计交易数不足则直接判为不合格")
    # 主目标: 值保持英文键 (引擎按白名单匹配), 界面按语言显示中文/英文名
    _obj_labels = {
        "calmar": ("卡玛比率", "Calmar"),
        "sharpe": ("夏普比率", "Sharpe"),
        "sortino": ("索提诺比率", "Sortino"),
        "total_return": ("总收益率", "Total Return"),
        "max_drawdown": ("最大回撤", "Max Drawdown"),
    }
    objective = c4.selectbox(
        "主目标", list(_obj_labels), key="rb_objective",
        format_func=lambda v: _obj_labels[v][1] if lang() == "en" else _obj_labels[v][0])

    values = _scan_values(ss.get(sskey, lo), lo, hi, step, cast, n=n_vals)
    combos = [{key: v} for v in values]
    sig = (f"{strategy_choice}|{key}|{values}|{k}|{min_trades}|{objective}"
           f"|{start_date}|{end_date}|{initial}|{hold}|{top}|{use_class}")
    runner = _make_segment_runner(strategy_choice, feat_data, sp, ss, initial,
                                  hold, top, lu_pct, use_class)

    tab_k, tab_wf = st.tabs(["K 段稳健评估", "滚动样本外"])
    with tab_k:
        try:
            windows = rb.split_windows(start_date, end_date, k)
        except ValueError as e:
            st.error(str(e))
            return
        runs = len(combos) * len(windows)
        st.caption(f"扫描取值 {values} · {len(combos)} 组 × {len(windows)} 段 = {runs} 次分段回测")
        if st.button("▶ 运行 K 段稳健评估", key="rb_run_k", use_container_width=True):
            prog = st.progress(0.0)
            ph = st.empty()

            def _cb(done, total, msg):
                prog.progress(min(done / max(total, 1), 1.0))
                ph.caption(msg)

            with st.spinner("稳健评估中..."):
                out = rb.run_robust_sweep(runner, combos, windows,
                                          objective=objective,
                                          min_trades=int(min_trades),
                                          on_progress=_cb)
            prog.empty()
            ph.empty()
            st.session_state["_rb_k"] = {"sig": sig, "out": out}

        cached = st.session_state.get("_rb_k")
        if cached and cached["sig"] == sig:
            out = cached["out"]
            champ = next((r for r in out["rows"] if not r["disqualified"]), None)
            if champ is None:
                st.warning("所有参数组合均不合格（交易数不足或有效段不足）")
            else:
                conv = rb.champion_convergence(out["rows"], len(out["windows"]))
                m1, m2, m3, m4 = st.columns(4)
                m1.metric("稳健分", f"{champ['score']:.3f}")
                m2.metric("中位数 / 最差段", f"{champ['median']:.2f} / {champ['worst']:.2f}")
                m3.metric("累计交易数", f"{champ['trades']}")
                m4.metric("各段冠军一致性",
                          {"unanimous": "完全一致", "majority": "多数一致",
                           "scattered": "分散"}.get(conv["label"], "-"))
                show = []
                for r in out["rows"][:10]:
                    row = {"参数": ", ".join(f"{k}={v}" for k, v in r["params"].items()),
                           "稳健分": None if r["score"] is None else round(r["score"], 3),
                           "中位数": None if r["median"] is None else round(r["median"], 3),
                           "最差段": None if r["worst"] is None else round(r["worst"], 3),
                           "交易数": r["trades"], "结论": r["reason"] or "合格"}
                    for i, seg in enumerate(r["segments"]):
                        row[f"段{i + 1}"] = (None if seg["value"] is None
                                             else round(seg["value"], 3))
                    show.append(row)
                st.dataframe(pd.DataFrame(show), use_container_width=True, hide_index=True)
                st.caption(f"验证段: {', '.join(w['start'] + '~' + w['end'] for w in out['windows'])}")

    with tab_wf:
        f1, f2, f3 = st.columns(3)
        train_days = f1.selectbox("训练窗(天)", [365, 730, 1095], index=1, key="wf_train")
        test_days = f2.selectbox("测试窗(天)", [60, 90, 180], index=1, key="wf_test")
        folds = rb.generate_folds(start_date, end_date, train_days=train_days,
                                  test_days=test_days)
        runs = len(folds) * (len(combos) + 1)
        st.caption(f"{len(folds)} 折 × ({len(combos)} 组训练选参 + 1 次测试) = {runs} 次回测"
                   + ("，预计耗时较长，建议缩小日期范围或扫描档位" if runs > 60 else ""))
        if folds:
            st.dataframe(pd.DataFrame([{
                "折": i + 1,
                "训练窗": f"{f['train'][0].date()} ~ {f['train'][1].date()}",
                "测试窗": f"{f['test'][0].date()} ~ {f['test'][1].date()}",
            } for i, f in enumerate(folds)]), use_container_width=True, hide_index=True)
        if st.button("▶ 运行滚动样本外", key="rb_run_wf", use_container_width=True,
                     disabled=not folds):
            prog = st.progress(0.0)
            ph = st.empty()

            def _cb(done, total, msg):
                prog.progress(min(done / max(total, 1), 1.0))
                ph.caption(msg)

            with st.spinner("滚动样本外验证中..."):
                out = rb.run_walkforward(runner, combos, folds,
                                         objective=objective,
                                         min_trades=int(min_trades),
                                         on_progress=_cb)
            prog.empty()
            ph.empty()
            st.session_state["_rb_wf"] = {"sig": sig + f"|wf{train_days}|{test_days}", "out": out}

        cached_wf = st.session_state.get("_rb_wf")
        wf_sig = sig + f"|wf{train_days}|{test_days}"
        if cached_wf and cached_wf["sig"] == wf_sig:
            out = cached_wf["out"]
            n1, n2, n3, n4 = st.columns(4)
            n1.metric("样本外复利收益",
                      "-" if out["compounded_return"] is None
                      else f"{out['compounded_return']:+.2f}%")
            n2.metric("胜折占比",
                      "-" if out["consistency"] is None else f"{out['consistency'] * 100:.0f}%")
            n3.metric("IS→OOS 退化",
                      "-" if out["degradation_pct"] is None
                      else f"{out['degradation_pct']:.1f}%")
            n4.metric("有效折数", f"{out['valid_folds']}/{out['total_folds']}")
            rows = []
            for r in out["folds"]:
                rows.append({
                    "折": r["fold"],
                    "训练窗": " ~ ".join(r["train"]),
                    "测试窗": " ~ ".join(r["test"]),
                    "选中参数": (" - " if not r["params"]
                                else ", ".join(f"{k}={v}" for k, v in r["params"].items())),
                    "训练目标": None if r["is_value"] is None else round(r["is_value"], 3),
                    "样本外目标": None if r["oos_value"] is None else round(r["oos_value"], 3),
                    "样本外收益%": None if r["oos_return"] is None else round(r["oos_return"], 2),
                    "说明": r["reason"] or ("样本外" if not r["skipped"] else "跳过"),
                })
            st.dataframe(pd.DataFrame(rows), use_container_width=True, hide_index=True)
            st.caption("退化率 > 50% 通常说明参数过拟合训练窗；胜折占比低于 50% 说明策略不稳定。")


if page == "home":
    # ---- 紧凑 hero 行 (取代旧的 _render_top_nav: 侧边栏已有品牌按钮, 首页不需重复) ----
    _hero_sub = t("home_sub")
    st.markdown(f"""
<div style="display:flex;align-items:center;gap:0.75rem;padding:0.5rem 0 0.25rem 0;">
  <div style="font-size:1.25rem;font-weight:700;color:var(--text-primary);">📈 托米量化</div>
  <div style="color:var(--text-tertiary);font-size:0.8125rem;">{_hero_sub}</div>
</div>
""", unsafe_allow_html=True)

    # ---- 全球主要市场: 浏览器端直连腾讯行情 (2 秒刷新, 不经 Streamlit 重绘) ----
    import data_manager
    import streamlit.components.v1 as _comp

    _JS_MARKETS = [
        ("上证指数", "中国", "🇨🇳", "1.000001"),
        ("深证成指", "中国", "🇨🇳", "0.399001"),
        ("沪深300", "中国", "🇨🇳", "1.000300"),
        ("创业板指", "中国", "🇨🇳", "0.399006"),
        ("标普500", "美国", "🇺🇸", "100.SPX"),
        ("纳斯达克", "美国", "🇺🇸", "100.NDX"),
        ("道琼斯", "美国", "🇺🇸", "100.DJIA"),
        ("德国DAX", "德国", "🇩🇪", "100.GDAXI"),
        ("英国富时100", "英国", "🇬🇧", "100.FTSE"),
        ("法国CAC40", "法国", "🇫🇷", "100.FCHI"),
        ("日经225", "日本", "🇯🇵", "100.N225"),
        ("韩国KOSPI", "韩国", "🇰🇷", "100.KS11"),
        ("澳洲标普200", "澳大利亚", "🇦🇺", "100.AS51"),
        ("恒生指数", "香港", "🇭🇰", "100.HSI"),
        ("恒生科技", "香港", "🇭🇰", "124.HSTECH"),
        ("台湾加权", "台湾", "🇨🇳", "100.TWII"),
        ("新加坡海峡指数", "新加坡", "🇸🇬", "100.STI"),
        ("泰国SET", "泰国", "🇹🇭", "100.SET"),
        ("印尼雅加达综合", "印尼", "🇮🇩", "100.JKSE"),
        ("马来西亚KLCI", "马来西亚", "🇲🇾", "100.KLSE"),
        ("越南胡志明", "越南", "🇻🇳", "100.VNINDEX"),
        ("瑞士SMI", "瑞士", "🇨🇭", "100.SSMI"),
        ("荷兰AEX", "荷兰", "🇳🇱", "100.AEX"),
        ("西班牙IBEX35", "西班牙", "🇪🇸", "100.IBEX"),
        ("巴西BOVESPA", "巴西", "🇧🇷", "100.BVSP"),
        ("墨西哥BOLSA", "墨西哥", "🇲🇽", "100.MXX"),
        ("COMEX黄金", "其他", "🥇", "101.GC00Y"),
        ("WTI原油", "其他", "🛢️", "102.CL00Y"),
        ("美元/人民币", "其他", "💱", "133.USDCNH"),
        ("比特币", "其他", "₿", "BTC"),
        ("以太坊", "其他", "Ξ", "ETH"),
    ]
    _fb_map = {}
    try:
        for _m in (data_manager.get_global_markets() or []):
            _fb_map[_m["name"]] = _m
    except Exception:
        pass
    _items = []
    for _nm, _gp, _fl, _secid in _JS_MARKETS:
        _fb = _fb_map.get(_nm) or {}
        _items.append({
            "name": _nm, "group": _gp, "flag": _fl, "code": _secid,
            "btc": _secid in ("BTC", "ETH"),
            "price": _fb.get("price") or 0,
            "pct": _fb.get("pct") if _fb.get("pct") is not None else 0,
        })

    # 世界地图: 国家轮廓 (无行情的国家用中性色, 有行情的按国家分色)
    _ctx_paths, _trk_paths = [], []
    for _cn, _d in COUNTRY_PATHS.items():
        _zh = TRACKED_COUNTRIES.get(_cn)
        if _zh:
            _trk_paths.append(f'<path class="cty" data-c="{_zh}" d="{_d}"/>')
        else:
            _ctx_paths.append(f'<path d="{_d}"/>')
    # 国家名标签用 HTML 绝对定位 (SVG 被拉伸时文字不会变形)
    _LABEL_POS = {
        "美国": (20.5, 30.0), "英国": (46.8, 21.5), "法国": (50.2, 25.0),
        "德国": (54.0, 20.0), "中国": (78.5, 33.0), "日本": (86.0, 30.5),
        "韩国": (83.2, 26.8), "澳大利亚": (84.5, 66.0), "香港": (81.7, 41.5),
        "台湾": (83.8, 36.6), "新加坡": (78.8, 49.3), "泰国": (77.6, 43.4),
        "印尼": (81.6, 50.4), "马来西亚": (78.3, 47.4), "越南": (79.9, 38.9),
        "瑞士": (52.4, 23.7), "荷兰": (51.5, 21.0), "西班牙": (49.0, 27.6),
        "巴西": (35.3, 55.6), "墨西哥": (21.5, 36.9),
    }
    _labels = "".join(
        f'<div class="cname" style="left:{_x}%;top:{_y}%">{_c}</div>'
        for _c, (_x, _y) in _LABEL_POS.items())

    # 各国涨跌色系: 中文 涨=红系/跌=绿系, 英文 涨=绿系/跌=红系
    # 色系内每个国家用不同色阶, 保证相邻国家可区分 (东亚 中/韩/日, 欧洲 英/法/德)
    _RED_SHADES = {
        "中国": "#d32f2f", "美国": "#e64a19", "日本": "#c2185b", "韩国": "#b71c1c",
        "澳大利亚": "#f4511e", "德国": "#d81b60", "英国": "#bf360c", "法国": "#ad1457",
        "香港": "#ef5350", "台湾": "#c62828", "新加坡": "#fb8c00", "泰国": "#e53935",
        "印尼": "#dd2c00", "马来西亚": "#ff7043", "越南": "#e91e63",
        "瑞士": "#ff5252", "荷兰": "#ffab91", "西班牙": "#f06292",
        "巴西": "#d84315", "墨西哥": "#ef9a9a",
    }
    _GREEN_SHADES = {
        "中国": "#2e7d32", "美国": "#00897b", "日本": "#558b2f", "韩国": "#1b5e20",
        "澳大利亚": "#33691e", "德国": "#00695c", "英国": "#689f38", "法国": "#004d40",
        "香港": "#66bb6a", "台湾": "#388e3c", "新加坡": "#7cb342", "泰国": "#43a047",
        "印尼": "#4caf50", "马来西亚": "#9ccc65", "越南": "#26a69a",
        "瑞士": "#a5d6a7", "荷兰": "#c5e1a5", "西班牙": "#81c784",
        "巴西": "#4db6ac", "墨西哥": "#b2dfdb",
    }
    _zh = lang() != "en"
    _palette = {
        "up": _RED_SHADES if _zh else _GREEN_SHADES,
        "down": _GREEN_SHADES if _zh else _RED_SHADES,
        "flat": "#3a4168",
    }

    st.markdown(f"### {t('global_markets')}")
    _mc = market_colors()
    # 高度兜底按设备区分: 手机 WebView 会屏蔽 JS 调 iframe 高度
    # (frameElement/postMessage 均失效), 600 固定值在手机端留下大片空白。
    # 手机内容约 320 (地图按屏宽 2:1 约 190 + 胶囊 + 两行脚注), 桌面约 580。
    _ua = ""
    try:
        _ua = str(st.context.headers.get("User-Agent", ""))
    except Exception:
        pass
    _is_mobile = any(k in _ua for k in ("Android", "iPhone", "iPad", "Mobile"))
    _comp.html(
        paint_colors(
            _MARKET_CARDS_HTML
                .replace("__ITEMS__", json.dumps(_items, ensure_ascii=False))
                .replace("__PALETTE__", json.dumps(_palette, ensure_ascii=False))
                .replace("__CTX_PATHS__", "".join(_ctx_paths))
                .replace("__TRK_PATHS__", "".join(_trk_paths))
                .replace("__LABELS__", _labels),
            _mc),
        # JS fitFrame 仍会按内容微调 (桌面生效); 此处仅为握手失效时的兜底
        height=340 if _is_mobile else 600, scrolling=False)

    st.divider()

    # ---- 宏观环境 (AKShare 主源 + 中债备份 + whatsid 三参, Worker 盘后同步; 仅展示) ----
    with st.expander(t("macro_env"), expanded=False):
        try:
            _ml = data_store.macro_latest()
        except Exception:
            _ml = {}
        if not _ml:
            st.caption("暂无数据，Worker 盘后补全时自动同步（AKShare/中债/whatsid 三源）。"
                       if lang() == "zh"
                       else "No data yet. Worker syncs after close (AKShare/ChinaBond/whatsid).")
        else:
            def _mv(series, source=None):
                """取序列最新 (date, value); source 指定时只看该源"""
                seg = _ml.get(series) or {}
                cands = [seg[source]] if source and source in seg else list(seg.values())
                return max(cands, key=lambda p: p[0]) if cands else (None, None)

            _cards = [
                ("GDP 同比", "gdp_yoy", "%", "akshare"),
                ("CPI 同比", "cpi_yoy", "%", "akshare"),
                ("PPI 同比", "ppi_yoy", "%", "akshare"),
                ("M2 同比", "m2_yoy", "%", "akshare"),
                ("中10Y国债", "treasury_10y", "%", None),
                ("美10Y国债", "us_treasury_10y", "%", None),
                ("中美利差", "cn_us_spread_10y", "pp", "akshare"),
                ("全市场PE", "all_market_pe", "×", "whatsid"),
                ("红利股息率", "csi_dividend_yield", "%", "whatsid"),
                ("融资余额", "margin_balance", "亿", "whatsid"),
            ]
            _cols = st.columns(5)
            for i, (_name, _s, _unit, _src) in enumerate(_cards):
                _d, _v = _mv(_s, _src)
                with _cols[i % 5]:
                    if _v is None:
                        st.metric(_name, "—")
                    else:
                        st.metric(_name, f"{_v:.2f}{_unit}",
                                  help=f"{_d} · {_src or '多源'}")
            # 三源互验: 10Y 国债各源最新值 (口径/时点差异, 仅供交叉核对)
            _tr = _ml.get("treasury_10y") or {}
            if len(_tr) >= 2:
                _tri = " · ".join(f"{s} {v[1]:.3f}%({v[0][5:]})"
                                  for s, v in sorted(_tr.items()))
                st.caption(f"🔍 10Y 国债三源互验: {_tri}")
            _pe_d, _pe_v = _mv("all_market_pe", "whatsid")
            if _pe_v:
                st.caption("ℹ️ 全市场 PE 为 whatsid 自算正值中位数口径，与蛋卷指数估值并列参考；"
                           "宏观数据仅展示，不参与策略触发。" if lang() == "zh"
                           else "All-market PE is whatsid's own median caliber; macro data is display-only.")
    st.divider()

    # ---- 新闻摘要 (默认折叠, 进「📰 资讯中心」看全部) ----
    with st.expander(t('news_summary'), expanded=False):
        try:
            all_news = news_fetcher.get_recent_news(limit=10)
            _perr = news_fetcher.last_proxy_error()
            if _perr:
                st.warning(f"⚠️ {_perr}（可在「⚙️ 参数设置 → 网络/代理」修改）")
            if all_news:
                # 来源配色 & 图标 (卡片圆形标识)
                _src_meta = {
                    "东方财富": ("📰", "#dc2626"),
                    "财联社": ("🔔", "#0ea5e9"),
                    "新浪财经": ("📊", "#ca8a04"),
                    "同花顺": ("💡", "#16a34a"),
                    "百度财经": ("💡", "#16a34a"),
                    "百度财经日历": ("💡", "#16a34a"),
                }
                _default_icon, _default_color = ("📌", "#64748b")

                def _rel_time(tm: str) -> str:
                    try:
                        from datetime import datetime
                        dt = datetime.strptime(tm[:19], "%Y-%m-%d %H:%M:%S")
                        delta = datetime.now() - dt
                        mins = int(delta.total_seconds() / 60)
                        if mins < 1:
                            return "刚刚"
                        if mins < 60:
                            return f"{mins}分钟前"
                        hrs = mins // 60
                        if hrs < 24:
                            return f"{hrs}小时前"
                        days = hrs // 24
                        return f"{days}天前"
                    except Exception:
                        return tm[:16] if tm else ""

                news_items = all_news[:6]

                # 中文模式下, 把英文新闻的标题+正文翻译成中文 (并发, 带缓存)
                if lang() == "zh":
                    try:
                        from news_fetcher import translate_to_zh
                        from concurrent.futures import ThreadPoolExecutor

                        def _trans_one(n):
                            n["title"] = translate_to_zh(n.get("title", ""))
                            n["content"] = translate_to_zh(n.get("content", ""))
                            return n

                        with ThreadPoolExecutor(max_workers=6) as ex:
                            news_items = list(ex.map(_trans_one, news_items))
                    except Exception:
                        pass

                n_cols = 2
                cols = st.columns(n_cols)
                for i, n in enumerate(news_items):
                    title = " ".join((n.get("title") or "").strip().split())
                    src = n.get("source") or ""
                    tm = n.get("source_time") or ""
                    content = " ".join((n.get("content") or "").split())
                    if len(content) > 110:
                        content = content[:110] + "…"
                    symbol = (n.get("symbol") or "").strip()
                    link = (n.get("link") or "").strip()
                    icon, color = _src_meta.get(src, (_default_icon, _default_color))
                    rel = _rel_time(tm)

                    sym_tag = f'<span class="sym-tag">{symbol}</span>' if symbol else ""

                    title_class = "news-card-title"
                    if link:
                        title_html = (f'<a href="{link}" target="_blank" rel="noopener noreferrer"'
                                      f' class="{title_class}">{title}</a>')
                    else:
                        title_html = f'<div class="{title_class}">{title}</div>'

                    card = f'''
<div class="news-card">
  <div class="news-card-head">
    <div class="news-card-icon" style="background:{color}15;color:{color};">{icon}</div>
    <div class="news-card-meta">
      <div class="src" style="color:{color};">{src}{sym_tag}</div>
      <div class="time">{rel}</div>
    </div>
  </div>
  {title_html}
  <div class="news-card-content">{content}</div>
</div>'''
                    with cols[i % n_cols]:
                        st.markdown(card, unsafe_allow_html=True)
            else:
                st.caption("暂无新闻，Worker 每 2 小时抓取一次。" if lang() == "zh"
                           else "No news yet. Worker fetches every 2 hours.")
        except Exception:
            pass

    st.divider()

    # ---- 策略绩效概览 (参数未变时直接回显最近一次回测) ----
    with st.expander(t('strat_perf'), expanded=False):
        st.caption(f"{t('dash_range')}: {backtest_start.strftime('%Y-%m-%d')} ~ "
                   f"{backtest_end.strftime('%Y-%m-%d')}")

        _dash_params = {
            k: _bt_params(k, initial_capital, hold_days, top_n, limit_up_pct,
                          backtest_start, backtest_end)
            for k in DASH_STRATEGIES}
        _need_run = [k for k in DASH_STRATEGIES
                     if not (data_store.get_backtest_result(k, _bt_sig(_dash_params[k]))
                             or data_store.get_latest_backtest_result(k))]
        feat_data = require_data() if _need_run else {}

        with st.spinner(t("running_bt")):
            results = {}
            for key in DASH_STRATEGIES:
                try:
                    results[key] = load_or_run_backtest(
                        key, feat_data, initial_capital, hold_days, top_n,
                        limit_up_pct, backtest_start, backtest_end)
                except Exception as e:
                    st.error(f"{key} 回测失败: {e}")

        _metas = [r.get("_meta") or {} for r in results.values()]
        if _metas and all(m.get("created_at") for m in _metas):
            _ts = max(m["created_at"] for m in _metas)
            if any(m.get("stale_params") for m in _metas):
                _hint = "参数/区间已调整，可到「策略回测」点「开始回测」生成新结果"
            elif any(m.get("stale") for m in _metas):
                _hint = "行情数据已更新，可到「策略回测」点「开始回测」刷新"
            else:
                _hint = "参数未变更，直接展示已保存结果"
            st.caption(f"📌 最近回测：{_ts} · {_hint}")

        st.subheader(t("perf_compare"))
        col_perf = st.columns(len(results))
        for i, (name, r) in enumerate(results.items()):
            p = r["performance"]
            with col_perf[i]:
                st.markdown(f"**{name}**")
                m1, m2 = st.columns(2)
                m1.metric(t("total_return"), f"{p['total_return']:+.1f}%")
                m2.metric("CAGR", f"{p['cagr']:+.1f}%")
                m3, m4 = st.columns(2)
                m3.metric(t("max_drawdown"), f"{p['max_drawdown']:.1f}%")
                m4.metric(t("sharpe"), f"{p['sharpe']:.2f}")
                m5, m6 = st.columns(2)
                m5.metric(t("final_value"), fmt_money(p['final_value']))
                m6.metric(t("hit_rate"), f"{p['hit_rate']:.1f}%")

        # 资金曲线
        st.subheader(t("equity_curve"))
        fig = go.Figure()
        for name, r in results.items():
            curve = r["curve"]
            init_val = curve["value"].iloc[0]
            curve_norm = curve["value"] / init_val * 100
            fig.add_trace(go.Scatter(
                x=curve["date"], y=curve_norm, mode="lines", name=name, line=dict(width=2)))
        fig.update_layout(paper_bgcolor="#141430", plot_bgcolor="#141430",
                          height=350, margin=dict(l=0, r=20, t=20, b=0),
                          yaxis_title=t("equity_axis"), xaxis_title="", hovermode="x unified",
                          font=dict(color="#f5f8ff"), legend=dict(font=dict(color="#c0cbe8")))
        fig.update_xaxes(showgrid=False, tickfont=dict(color="#c0cbe8"))
        fig.update_yaxes(showgrid=True, gridcolor="rgba(0,229,255,0.08)", tickfont=dict(color="#c0cbe8"))
        st.plotly_chart(fig, use_container_width=True, config={"scrollZoom": True})


# --- 📰 资讯详情页 (独立页面) ---
elif page == "news":
    _render_top_nav("news", subtitle=t("news_sub"))

    try:
        all_news = news_fetcher.get_recent_news(limit=200)
    except Exception:
        all_news = []

    if not all_news:
        st.info("暂无新闻数据。Worker 每 120 分钟抓取一次，首次使用请稍等。")
    else:
        # 侧边筛选
        sources = sorted(set(n.get("source", "") for n in all_news))
        with st.sidebar:
            src_filter = st.multiselect("来源筛选", sources, default=sources)
        filtered = [n for n in all_news if n.get("source", "") in src_filter] if src_filter else all_news

        st.caption(f"共 {len(filtered)} 条资讯 · 来自 {len(set(n.get('source','') for n in filtered))} 个源")

        # 中文模式下, 翻译英文新闻标题 (仅标题, 避免每日翻译额度超限; 正文保留原文)
        if lang() == "zh" and filtered:
            try:
                from news_fetcher import translate_to_zh
                from concurrent.futures import ThreadPoolExecutor
                # 只翻译前 60 条英文标题, 兼顾速度与额度
                to_trans = [n for n in filtered[:60]
                            if n.get("title") and sum(1 for c in n["title"] if '\u4e00' <= c <= '\u9fff') == 0]
                with ThreadPoolExecutor(max_workers=8) as ex:
                    list(ex.map(lambda n: n.update(title=translate_to_zh(n["title"])), to_trans))
            except Exception:
                pass

        # 列表 + 展开详情
        for i, n in enumerate(filtered):
            title = n.get("title", "(无标题)")
            src = n.get("source", "")
            tm = (n.get("source_time") or n.get("date") or "")[:16]
            with st.expander(f"**{title}**  \n  `{src}` · {tm}"):
                c1, c2 = st.columns([3, 1])
                with c1:
                    content = n.get("content") or "(无正文)"
                    st.markdown(content)
                    link = (n.get("link") or "").strip()
                    if link:
                        st.link_button("🔗 查看原文", link, use_container_width=True)
                with c2:
                    st.markdown(f"🗂️ **来源**: {src}")
                    st.markdown(f"🕐 **时间**: {tm}")
                    if n.get("symbol"):
                        st.markdown(f"📈 **关联标的**: {n['symbol']}")
                    st.markdown(f"🆔 **ID**: {n.get('id')}")


# --- 🔬 策略回测 ---
elif page == "backtest":
    _render_top_nav("backtest", subtitle=t("bt_sub"))
    feat_data = require_data()

    # ---------- session_state 初始化 (参数默认值已在全局初始化) ----------
    if st.session_state.get("bt_strategy_choice") not in STRATEGY_NAMES:
        st.session_state["bt_strategy_choice"] = STRATEGY_NAMES[0]
    if "bt_open_settings" not in st.session_state:
        st.session_state["bt_open_settings"] = False

    if "_pending_pick" in st.session_state:
        st.session_state["bt_strategy_choice"] = st.session_state.pop("_pending_pick")
    if st.session_state.get("bt_strategy_choice") not in STRATEGY_NAMES:
        st.session_state["bt_strategy_choice"] = STRATEGY_NAMES[0]

    strategy_choice = st.session_state["bt_strategy_choice"]

    # ---------- 策略专属回测起点自动适配 ----------
    # ETF 策略默认 10 年, 市值/选股策略默认较短区间 (避免冷启动慢)。
    # 关键: 只在「用户真正切换策略」且当前起点仍是旧策略默认值时才替换,
    #       绝不覆盖用户已保存/手动设置的起点 (否则每次新会话都会被重置)。
    _last_auto = st.session_state.get("_auto_start_strategy")
    _etf_default = DEFAULT_START_ETF
    _cur_start_str = str(st.session_state.get("backtest_start"))[:10]

    def _default_of(name):
        # ETF 系策略统一默认 10 年区间 (ETF调仓策略额外多留 1 个月保证≥10年)
        if name in ("ETF调仓策略", "ETF网格策略"):
            return DEFAULT_START_ERC
        return _etf_default if name == "ETF策略" else DEFAULT_START_MC

    if _last_auto is None:
        # 首次运行: 仅记录当前策略, 不动已持久化的起点
        st.session_state["_auto_start_strategy"] = strategy_choice
    elif _last_auto != strategy_choice:
        # 策略真正切换: 若起点仍等于「旧策略默认值」才自动换成新策略默认
        if _cur_start_str == _default_of(_last_auto):
            st.session_state["backtest_start"] = _default_of(strategy_choice)
        st.session_state["_auto_start_strategy"] = strategy_choice

    # ETF 独立引擎策略硬性要求: 回测年限不得低于 10 年 → 起点不足时自动前移(多留 30 天)
    if strategy_choice in ("ETF调仓策略", "ETF网格策略"):
        _need_start = pd.Timestamp(backtest_end) - pd.DateOffset(years=10, days=30)
        if pd.Timestamp(st.session_state["backtest_start"]) > _need_start:
            st.session_state["backtest_start"] = _need_start.strftime("%Y-%m-%d")
            backtest_start = _need_start.normalize()
            st.info(f"{strategy_choice}要求回测年限≥10年，回测起点已自动前移到 {_need_start:%Y-%m-%d}")

    # ---------- 实时行情 expander (保留) ----------
    try:
        _pk = data_store.get_recent_picks(limit=200)
        if not _pk.empty:
            _ld = _pk["pick_date"].iloc[0]
            _h = _pk[_pk["pick_date"] == _ld]
            # 同一交易日多个策略会重复记录同一标的 → 按代码去重, 避免行情请求 URL 过长
            _h = _h.drop_duplicates(subset=["symbol"], keep="first")
            _rows = [{"c": str(_r["symbol"]), "q": _em_secid(_r["symbol"]),
                      "date": str(_r["pick_date"])[:10],
                      "buy": round(float(_r["close"]), 2)} for _, _r in _h.iterrows()]
            import streamlit.components.v1 as _comp
            with st.expander(f"📈 当前持仓实时行情（{len(_rows)} 只 · 2 秒刷新）", expanded=False):
                _comp.html(paint_colors(_LIVE_HOLDINGS_HTML.replace(
                    "__ROWS__", json.dumps(_rows, ensure_ascii=False)), market_colors()),
                    height=44 + 29 * len(_rows), scrolling=False)
    except Exception:
        pass

    # ---------- 策略概览: 参数未变 → 直接用库内最近一次结果 (只查库, 不重算) ----------
    _all_names = list(STRATEGY_NAMES)
    _cached = {}
    for name in _all_names:
        try:
            _cached[name] = load_or_run_backtest(
                name, feat_data, initial_capital, hold_days, top_n,
                limit_up_pct, backtest_start, backtest_end, allow_run=False)
        except Exception:
            _cached[name] = None

    # ---------- 扁平 toolbar (一行: 策略胶囊 + 摘要chip + ⚙️设置 + 🚀开始回测) ----------
    _pill_cols = st.columns(len(_all_names) + 3)
    for i, name in enumerate(_all_names):
        with _pill_cols[i]:
            p = (_cached.get(name) or {}).get("performance", {})
            ret = p.get("total_return", 0) if p else 0
            dd = p.get("max_drawdown", 0) if p else 0
            _label = f"{name} · {ret:+.1f}%  回撤{dd:.1f}%"
            if name == strategy_choice:
                st.button(_label, use_container_width=True,
                          key=f"pill_{i}_{name}", disabled=True)
            else:
                if st.button(_label, use_container_width=True,
                             key=f"pill_{i}_{name}"):
                    st.session_state["bt_strategy_choice"] = name
                    st.rerun()

    _summary_parts = [f"{initial_capital // 10000}万"]
    if strategy_choice == "ETF策略":
        _summary_parts.append(f"{st.session_state.get('etf_top_n', 2)}只ETF")
        _summary_parts.append(
            f"多周期动量({st.session_state.get('etf_mom_days', 60)}/120/250日)"
            f"·成交额≥{st.session_state.get('etf_min_amount', 0.5)}亿")
        _cap = float(st.session_state.get("etf_premium_cap", 0) or 0)
        if _cap > 0:
            _summary_parts.append(f"溢价≤{_cap:.1f}%")
        if st.session_state.get("etf_flow_on"):
            _summary_parts.append(f"净申购≥{st.session_state.get('etf_flow_min', -3)}%")
        _am_days = int(st.session_state.get("etf_abs_mom_days", 60))
        _am_min = float(st.session_state.get("etf_abs_mom_min", 0.0))
        if _am_min != 0.0:
            _summary_parts.append(f"绝对动量{_am_days}日{'≥' if _am_min >= 0 else '<'}{_am_min:.1f}%")
        if st.session_state.get("etf_mkt_flow_guard"):
            _summary_parts.append("全市场资金流风控")
    elif strategy_choice == "ETF调仓策略":
        import etf_rebalance as _erc
        _mlabel = dict(_erc.list_metrics()).get(
            st.session_state.get("erc_metric", "momentum"), "综合动量")
        _summary_parts.append(f"{st.session_state.get('erc_top_n', 2)}只外盘ETF")
        _summary_parts.append(f"排序:{_mlabel}")
        _summary_parts.append(f"仓位{int(st.session_state.get('erc_weight_pct', 90))}%")
        _summary_parts.append(f"±{int(st.session_state.get('erc_dev_pct', 15))}%调仓")
        if st.session_state.get("erc_dev_basis", "center") == "dynamic":
            _summary_parts.append("偏差基准:跟随净值")
        _rk_lbl = {"1y": "每年换股", "6m": "每半年换股", "3m": "每季换股",
                   "1m": "每月换股", "off": "不换股",
                   "yearly": "每年换股", "quarterly": "每季换股",
                   "monthly": "每月换股"}.get(
                       st.session_state.get("erc_rank_freq", "off"), "不换股")
        _summary_parts.append(_rk_lbl)
    elif strategy_choice == "ETF网格策略":
        _summary_parts.append(f"{st.session_state.get('eg_top_n', 2)}只外盘ETF")
        _summary_parts.append(f"底仓{int(st.session_state.get('eg_base_weight_pct', 50))}%")
        _summary_parts.append(f"格子±{int(st.session_state.get('eg_grid_pct', 4))}%")
        _summary_parts.append(f"k={float(st.session_state.get('eg_safety_k', 2.0)):.1f}")
        _summary_parts.append(f"N0={int(st.session_state.get('eg_n0', 3))}")
    elif strategy_choice != "市值策略":
        _summary_parts.append(f"{top_n}只")
        _summary_parts.append(f"持有{hold_days}天·涨停{limit_up_pct:.1f}%")
    else:
        _summary_parts.append("全市场选股")
    _summary_parts.append(
        f"{pd.Timestamp(backtest_start):%Y/%m/%d}~{pd.Timestamp(backtest_end):%Y/%m/%d}")
    _param_summary = " · ".join(_summary_parts)

    with _pill_cols[len(_all_names)]:
        st.markdown(
            f'<div style="background:linear-gradient(135deg,rgba(0,229,255,0.08) 0%,rgba(124,108,255,0.08) 100%);'
            f'border:1px solid rgba(0,229,255,0.22);'
            f'border-radius:6px;padding:6px 10px;font-size:.78rem;'
            f'color:#c0cbe8;white-space:nowrap;overflow:hidden;text-overflow:ellipsis;'
            f'height:36px;display:flex;align-items:center;">🛠️ {_param_summary}</div>',
            unsafe_allow_html=True)

    with _pill_cols[len(_all_names) + 1]:
        if st.button("⚙️ 设置", use_container_width=True, key="bt_open_dlg"):
            st.session_state["bt_open_settings"] = True
            st.rerun()

    with _pill_cols[len(_all_names) + 2]:
        run_btn = st.button("🚀 开始回测", type="primary",
                            use_container_width=True, key="bt_run")
    # 弹窗点「确定」后自动重跑一次, 否则用户改了参数看不到结果变化(误以为设置没生效)
    if st.session_state.pop("bt_auto_run", False):
        run_btn = True

    # ---------- 设置弹窗 (st.dialog: 原生 modal, 点确定关闭) ----------
    # 弹窗内会重新赋值同名变量, 因此先把当前值存到 _cur_* 里当默认值,
    # 否则 value=_cur_initial 这类引用会命中未赋值的本地变量 (UnboundLocalError)
    _cur_initial = initial_capital
    _cur_top_n = (st.session_state.get("etf_top_n", 2)
                  if strategy_choice == "ETF策略"
                  else st.session_state.get("eg_top_n", 2)
                  if strategy_choice == "ETF网格策略" else top_n)
    _cur_hold = hold_days
    _cur_lup = limit_up_pct

    # ---------- 参数草稿机制 ----------
    # st.dialog 里的控件在弹窗关闭后会被 Streamlit 回收 (控件状态自动清理),
    # 所以控件不能直接绑「已生效」键: 那样关闭弹窗参数就丢了。
    # 约定: 控件一律用 di_ 前缀的草稿键, 生效值存在不带前缀的平键上,
    # 只有点「确定」才把草稿回写; 关闭/取消保持上一次生效的设置。
    def _draft(key: str, default=None) -> str:
        """返回草稿键; 草稿首次出现时用当前生效值初始化"""
        dk = f"di_{key}"
        if dk not in st.session_state:
            st.session_state[dk] = st.session_state.get(key, default)
        return dk

    def _bt_settings_dismissed():
        """弹窗被 Esc / 点外部关闭时清掉打开标记, 否则下一次任何交互都会把它重新弹出来"""
        st.session_state["bt_open_settings"] = False

    @st.dialog("⚙️ 回测设置", width="large", on_dismiss=_bt_settings_dismissed)
    def _bt_settings_dialog():
        st.markdown("<style>"
                    'div[data-testid="stDialog"] div[data-testid="stVerticalBlock"]{gap:.28rem}'
                    'div[data-testid="stDialog"] hr{margin:.35rem 0}'
                    'div[data-testid="stDialog"] label p{font-size:.82rem}'
                    'div[data-testid="stDialog"] [data-testid="stWidgetLabel"]{min-height:0}'
                    'div[data-testid="stDialog"] .stNumberInput,'
                    'div[data-testid="stDialog"] .stDateInput{max-width:100%}'
                    'div[data-testid="stDialog"] [data-baseweb="tab-panel"]{padding-top:.45rem}'
                    'div[data-testid="stDialog"] [data-testid="stCaptionContainer"] p{font-size:.75rem}'
                    "</style>", unsafe_allow_html=True)

        # 移动端友好: 数值一律用 number_input (可精确输入/点 +-), 不用 slider 避免误触
        def _num(label, lo, hi, key, step=1, fmt="%d", help=None, col=None):
            tgt = col if col is not None else st
            return tgt.number_input(label, min_value=lo, max_value=hi, step=step,
                                    format=fmt, key=_draft(key), help=help)

        # ---------------- 回测参数 (一行 4 列) ----------------
        _r = st.columns(4)
        initial_capital = _r[0].number_input(
            "初始资金(万)", min_value=10, max_value=10000,
            value=int(_cur_initial // 10000), step=10,
            format="%d", key="di_initial") * 10000
        if strategy_choice == "ETF调仓策略":
            # 持仓数在下方「① 标的池与排序」里以 erc_top_n 设置, 这里不重复出现
            top_n = int(st.session_state.get("erc_top_n", 2))
        elif strategy_choice == "ETF网格策略":
            # 持仓数在下方「① 底仓与流动性」里以 eg_top_n 设置, 这里不重复出现
            top_n = int(st.session_state.get("eg_top_n", 2))
        elif strategy_choice == "ETF策略":
            top_n = _r[1].number_input(
                "ETF持仓数", min_value=1, max_value=30, value=int(_cur_top_n),
                step=1, format="%d", key="di_etf_topn",
                help="ETF 专用目标仓位数；止损后趋势修复可快速回补，不影响股票策略持仓数")
        elif strategy_choice in CLASS_STRATEGIES:
            top_n = _r[1].number_input(
                "持仓数", min_value=1, max_value=30, value=int(_cur_top_n),
                step=1, format="%d", key="di_topn",
                help="目标仓位数；清仓后自动在该日标的池中买入排名第一的标的，不会留空仓")
        else:
            top_n = _r[1].number_input(
                "持仓数", min_value=1, max_value=30, value=int(_cur_top_n),
                step=1, format="%d", key="di_topn")
        _min_s = pd.Timestamp("2013-05-15")
        if strategy_choice in ("ETF调仓策略", "ETF网格策略"):
            # 独立引擎策略硬性要求回测年限 ≥10 年, 起点选择器下限锁定 (终点 - 10 年 - 30 天)
            _min_s = max(_min_s, pd.Timestamp(backtest_end) - pd.DateOffset(years=10, days=30))
        _dr = _r[2].date_input(
            "回测起点", value=backtest_start,
            min_value=_min_s.date(),
            max_value=datetime.now().date(), key="di_start",
            help="最早 2013-05-15（境内首批跨境 ETF 上市起点）；ETF 独立引擎策略自动锁定≥10年")
        _de = _r[3].date_input(
            "回测终点", value=backtest_end,
            min_value=pd.Timestamp("2013-05-15").date(),
            max_value=datetime.now().date(), key="di_end")
        if (strategy_choice not in CLASS_STRATEGIES
                and strategy_choice not in ("ETF调仓策略", "ETF网格策略")):
            _r2 = st.columns(4)
            hold_days = _r2[0].number_input(
                "持有天数", min_value=1, max_value=30, value=int(_cur_hold),
                step=1, format="%d", key="di_hold")
            limit_up_pct = _r2[1].number_input(
                "涨停阈值(%)", min_value=5.0, max_value=15.0,
                value=float(_cur_lup), step=0.1, format="%.1f", key="di_limitup")
        st.divider()
        st.caption("改完点「确定」生效并自动重跑回测；直接关闭弹窗则保留上一次的设置。")

        if strategy_choice == "小市值轮动·戴维斯双击":
            _a = st.columns(4)
            _num("市值上限(亿)", 10, 100, "sd_cap_max", col=_a[0])
            _num("20日涨幅下限(%)", 2, 15, "sd_ret20", col=_a[1])
            _num("换手率下限(%)", 1, 10, "sd_turn_min", col=_a[2])
            _num("换手率上限(%)", 5, 40, "sd_turn_max", col=_a[3])
            _b = st.columns(4)
            _b[0].checkbox("MA20 确认", key=_draft("sd_ma20", True))
            _b[1].checkbox("MA60 确认", key=_draft("sd_ma60", True))
        elif strategy_choice == "动量+均线+小市值":
            _a = st.columns(4)
            _num("20日涨幅下限(%)", 1, 20, "ret_20_min", col=_a[0])
            _num("市值上限(亿)", 50, 500, "cap_max", step=10, col=_a[1])
            _a[2].checkbox("MA20 以上", key=_draft("require_ma20", True))
        elif strategy_choice == "ETF策略":
            _t1, _t2, _t3 = st.tabs(["① 选品", "② 趋势与止损", "③ 换股与调仓"])
            with _t1:
                st.caption("多周期动量 + 成交额流动性 + 周K MA30 趋势选品；新标的走四重建仓门槛，止损标的在 MA30 修复后可快速回补。")
                _a = st.columns([1.4, 1, 1, 1])
                _a[0].radio("短期动量窗口", options=[20, 60], horizontal=True,
                            format_func=lambda v: f"近{v}日",
                            key=_draft("etf_mom_days", 60),
                            help="排名 = 短期(权重20%) + 120日(30%) + 250日(50%)；缺失因子按可得权重归一化")
                _num("最少K线(根)", 60, 500, "etf_min_history", step=10, col=_a[1],
                     help="次新 ETF 数据不足时不参与排名。设太大会把早期上市的标的全部排除"
                          "（例如 500 根 ≈ 要求上市满 2 年，2016-2022 年多数跨境 ETF 无法入选）")
                _num("成交额下限(亿)", 0.01, 5.0, "etf_min_amount", step=0.01, fmt="%.2f",
                     col=_a[2], help="近20日日均成交额，低于该值的 ETF 不参与排名。"
                                     "跨境 ETF 在 2019 年前日均成交额普遍仅 0.01-0.5 亿，"
                                     "设太高（如 >1 亿）会让早年长期空仓")
                _num("资金比例", 0.50, 1.00, "etf_weight_frac", step=0.05, fmt="%.2f",
                     col=_a[3], help="买入金额占总市值比例")
                st.checkbox("仅外盘 ETF（剔除港股系）", key=_draft("etf_overseas_only", True),
                            help="选品池只保留跨境 ETF（纳指/标普/日经/欧洲/东南亚等），"
                                 "剔除恒生、港股通、H股、中概互联等港股相关标的")

            with _t2:
                _c = st.columns(4)
                _c[0].checkbox("MA30 拐头清仓", key=_draft("etf_ma30_exit", True),
                               help="周K MA30 走弱即清仓（趋势止损，优先级最高）")
                _num("MA30 回看(周)", 2, 15, "etf_ma30_lookback", col=_c[1])
                _num("建仓确认(周)", 0, 4, "etf_entry_weeks", col=_c[2],
                     help="周K MA30 需连续 N 周上升才建仓；0=关闭确认")
                _num("止损确认(周)", 1, 6, "etf_ma30_exit_confirm", col=_c[3],
                     help="MA30 走弱需连续 N 周成立才清仓；3=过滤长牛中的单周假摔，1=原行为（单周即卖）")
                _d = st.columns(4)
                _d[0].checkbox("止损需跌破 MA30", key=_draft("etf_ma30_exit_below", True),
                               help="除 MA30 走弱外还要求收盘跌破周 MA30 才清仓："
                                    "价格未失守趋势线时不清仓，过滤牛市浅回撤假摔")
                _d[1].checkbox("止损后只回补原标的", key=_draft("etf_standin", False),
                               help="开启(默认)：原标的趋势修复前该仓位留现金，不买入替代标的，"
                                    "避免「止损换成次优标的、原标的修复后无槽位可回」；"
                                    "关闭则按当日排名补位买入替代标的")

            with _t3:
                _e = st.columns(4)
                _e[0].checkbox("排名跌出换股", key=_draft("etf_rank_swap", False),
                               help="关闭(默认)：不因排名跌出而换股，仅在持仓数 < 目标时补位；"
                                    "止损(MA30走弱/绝对动量)仍会清仓并当日补位。开启则恢复排名换股。")
                _num("排名缓冲(名)", 0, 10, "etf_rank_buffer", col=_e[1],
                     help="排名跌出 持仓数+缓冲 才换出（仅开启「排名跌出换股」时生效）")
                _num("价格变化阈值", 0.01, 0.15, "etf_cap_chg_th", step=0.01, fmt="%.2f",
                     col=_e[2], help="相对建仓价偏离该比例才调仓，0.04 = 4%")
                _num("持仓偏离阈值", 0.02, 0.15, "etf_rebal_th", step=0.01, fmt="%.2f",
                     col=_e[3], help="权重偏离达到该比例触发低买高卖，0.05 = 5%")
                st.radio("调仓方式", options=["topk_drop", "deviation"],
                         format_func=lambda v: {"topk_drop": "排名缓冲（Topk-Drop，低换手）",
                                                "deviation": "偏离度再平衡（旧逻辑，高换手）"}[v],
                         key=_draft("etf_rebal_mode", "topk_drop"), horizontal=True)
                st.radio("换股周期",
                         options=["weekly", "monthly", "quarterly", "yearly", "off"],
                         format_func=lambda v: {"weekly": "每周", "monthly": "每月",
                                                "quarterly": "每季", "yearly": "每年(默认)",
                                                "off": "关闭换股(只调仓)"}[v],
                         key=_draft("etf_rank_check_freq", "yearly"), horizontal=True,
                         help="仅控制「换入新标的/补位」的复核频率；持仓内部的调仓(低买高卖)"
                              "由价格/权重偏离触发，与本周期无关。"
                              "关闭后：初始建仓后不再换入新标的，止损清出的仓位留现金，更接近长期持有。")

            with st.expander("④ 风控因子与绝对动量（高级；需先同步华泰柏瑞增强数据）", expanded=False):
                st.caption("无增强数据时自动不拦截。绝对动量：近 N 日涨幅低于阈值则不买/强制卖出（0=关闭，默认关闭；周K MA30 止损始终保留）。")
                _f = st.columns(4)
                _num("溢价率上限(%)", 0.0, 3.0, "etf_premium_cap", step=0.1, fmt="%.1f",
                     col=_f[0], help="当日溢价率超过该值则剔除，0=关闭；QDII 建议 1.5~2")
                _num("净申购下限(%)", -10.0, 0.0, "etf_flow_min", step=0.5, fmt="%.1f",
                     col=_f[1], help="近5日净申购额占规模比例低于该值则剔除")
                _num("市场资金流窗口(日)", 2, 10, "etf_mkt_flow_days", col=_f[2],
                     help="窗口内净流入均值 < 0 视为风险")
                _num("最大回撤上限(%)", 10, 50, "etf_max_dd_th", step=5, col=_f[3],
                     help="近250日高点回撤超过该值则剔除")
                _f2 = st.columns(4)
                _f2[0].checkbox("资金流过滤", key=_draft("etf_flow_on", True),
                                help="按「近5日净申购/规模」剔除持续净赎回的 ETF")
                _f2[1].checkbox("市场资金流风控", key=_draft("etf_mkt_flow_guard", False),
                                help="全市场股票型 ETF 资金持续净流出时清仓/不开新仓")
                _f2[2].checkbox("MA60 上行确认", key=_draft("etf_ma60_up", True),
                                help="要求收盘价站上 MA60 且 MA60 斜率为正（中长期趋势向上）")
                _f3 = st.columns(4)
                _num("动量窗口(日)", 5, 120, "etf_abs_mom_days", step=5, col=_f3[0], help="推荐 20/60/120")
                _num("动量阈值(%)", -10.0, 10.0, "etf_abs_mom_min", step=0.5, fmt="%.1f", col=_f3[1],
                     help="近 N 日涨幅低于该值则不买/强制卖出")
                _num("20日涨幅下限(%)", -10, 20, "etf_ret20_min", col=_f3[2], help="低于该值则剔除，0=仅要求不跌")
                _num("60日涨幅下限(%)", -10, 20, "etf_ret60_min", col=_f3[3], help="低于该值则剔除，0=仅要求不跌")
        elif strategy_choice == "ETF调仓策略":
            import etf_rebalance as _erc
            _mopts = _erc.list_metrics()
            _mkeys = [k for k, _ in _mopts]
            _mlabels = dict(_mopts)
            _specs = _erc.METRIC_SPECS
            _v1, _v2 = st.tabs(["① 标的池与排序", "② 调仓与再平衡"])
            with _v1:
                _a = st.columns([1.6, 1, 1, 1])
                _a[0].selectbox(
                    "排序指标", options=_mkeys,
                    format_func=lambda k: _mlabels.get(k, k) + (
                        "" if _specs.get(k, {}).get("available", True)
                        else "（无历史，自动回退）"),
                    key=_draft("erc_metric", "momentum"),
                    help="回测按该指标排序后取前 N 只；历史覆盖率不足会自动回退到综合动量，"
                         "并在回测报告里标注实际使用的指标。PE/PB 为「跟踪指数」估值口径。")
                _num("持仓数(只)", 1, 10, "erc_top_n", col=_a[1])
                _num("成交额下限(亿)", 0.01, 5.0, "erc_min_amount", step=0.01, fmt="%.2f",
                     col=_a[2], help="近20日日均成交额，低于该值不入池")
                _num("最少K线(根)", 60, 500, "erc_min_history", step=10, col=_a[3],
                     help="数据不足的次新 ETF 不参与排序")
                st.caption("标的池固定为「仅外盘 ETF」，自动剔除恒生/港股/港股通/H股/中概等相关标的。")
                st.caption("PE/PB/百分位来自蛋卷指数估值，是「跟踪指数」口径而非 ETF 净值；"
                           "未匹配到指数的 ETF 不参与该指标排序，估值类覆盖率 < 40% 时自动回退动量。")
                _notef = [f"· {v['label']}：{v.get('note', '')}"
                          for k, v in _specs.items() if not v.get("available", True)]
                if _notef:
                    st.caption("以下指标暂无历史数据，选中后回测自动回退到综合动量：\n"
                               + "\n".join(_notef))
            with _v2:
                _b = st.columns(4)
                _num("目标仓位(%)", 10, 100, "erc_weight_pct", step=5, col=_b[0],
                     help="初始建仓与定期再平衡的目标总仓位，默认 90%；仓位越高现金垫越薄，"
                          "95% 时深跌补仓失败率显著上升")
                _num("偏差阈值(%)", 1, 30, "erc_dev_pct", step=1, col=_b[1],
                     help="持仓市值相对市值中枢的偏离超过该值即调回中枢，默认 15%；"
                          "阈值越小交易越频繁、摩擦成本越高")
                # 换股周期 / 再平衡周期: 下拉单选（周期按实际持有时间计算）
                _rk = {"yearly": "1y", "quarterly": "3m", "monthly": "1m"}.get(
                    st.session_state.get("erc_rank_freq", "off"),
                    st.session_state.get("erc_rank_freq", "off"))
                _rd = _draft("erc_rank_freq", "off")
                if st.session_state.get(_rd) not in ("1y", "6m", "3m", "1m", "off"):
                    st.session_state[_rd] = _rk if _rk in ("1y", "6m", "3m", "1m", "off") else "off"
                _b[2].selectbox("换股周期", options=["1y", "6m", "3m", "1m", "off"],
                                format_func=lambda v: {"1y": "每年", "6m": "每半年",
                                                       "3m": "每季度", "1m": "每月",
                                                       "off": "不换股"}[v],
                                key=_rd, help="距上次换股满一个周期后按选定指标重排全池，"
                                              "周期按实际持有时间计算")
                _rb = {"yearly": "1y"}.get(
                    st.session_state.get("erc_rebal_period", "1y"),
                    st.session_state.get("erc_rebal_period", "1y"))
                _rbd = _draft("erc_rebal_period", "1y")
                if st.session_state.get(_rbd) not in ("1y", "6m", "3m", "1m", "2y", "off"):
                    st.session_state[_rbd] = _rb if _rb in ("1y", "6m", "3m", "1m", "2y", "off") else "1y"
                _b[3].selectbox("再平衡周期", options=["1y", "6m", "3m", "1m", "2y", "off"],
                                format_func=lambda v: {"1y": "每年", "6m": "每半年",
                                                       "3m": "每季度", "1m": "每月",
                                                       "2y": "每两年", "off": "不强制"}[v],
                                key=_rbd, help="距上次再平衡满一个周期后把持仓占比拉回目标仓位，"
                                               "周期按实际持有时间计算")
                _bs = st.columns([1.4, 2.6])
                _bs[0].selectbox(
                    "偏差基准", options=["center", "dynamic"],
                    format_func=lambda v: {"center": "固定市值中枢（默认）",
                                           "dynamic": "跟随总资产（仅大阈值）"}[v],
                    key=_draft("erc_dev_basis", "center"),
                    help="center: 基准固定在建仓/换股/再平衡时的市值, 卖出金额 = 市值 - "
                         "中枢, 网格振幅大; 不换股也不再平衡时仓位会被削薄。"
                         "dynamic: 基准 = 当日总资产 × 仓位 / 持仓数, 不削仓, 但偏离被"
                         "总资产稀释(90%仓位/2只时 15% 阈值要涨约 30%), 小阈值(5%)下"
                         "基本不触发。实测: 大阈值 dynamic 高 35.9pp, 小阈值低 15.5pp。")
                _bs[1].caption("本策略不设趋势止损（用户确认口径），仅靠偏差调仓 + 定期换股 + 定期再平衡控制风险。")
                _g = st.columns([1.2, 1, 1, 1.6])
                _g[0].checkbox("现金安全垫保护", key=_draft("erc_cash_guard", True),
                               help="可用余额低于预警值时，卖出调仓会自动多卖一部分补足现金垫；"
                                    "默认开启，关闭后回到纯规则调仓")
                _num("预警倍数", 1.0, 10.0, "erc_guard_mult", step=0.5, fmt="%.1f",
                     col=_g[1],
                     help="预警值 = 倍数 × 单次偏差调仓所需资金（默认 4 倍）；"
                          "可用余额低于该值时触发加卖")
                _num("额外卖出上限(%)", 5, 100, "erc_guard_max_extra", step=5, col=_g[2],
                     help="单次额外卖出量 ≤ 原计划卖出量 × 该比例（默认 50%），防止过度卖出")
                _g[3].caption("触发后自动加卖并写入审计日志（时间/余额/原计划量/实际量），无需人工干预。")
        elif strategy_choice == "ETF网格策略":
            _w1, _w2 = st.tabs(["① 底仓与流动性", "② 纯价格网格"])
            with _w1:
                st.caption("首个可建仓日按近 20 日成交额取前 N 只外盘 ETF 一次性建立底仓；"
                           "之后标的固定（永不换股），各标的独立维护网格状态、共享现金。")
                _a = st.columns(4)
                _num("持仓数(只)", 1, 10, "eg_top_n", col=_a[0])
                _num("底仓占初始资金(%)", 10, 100, "eg_base_weight_pct", step=5, col=_a[1],
                     help="只在首个可建仓日一次性买入该比例的底仓，后续不再补足底仓")
                _num("成交额下限(亿)", 0.01, 5.0, "eg_min_amount", step=0.01, fmt="%.2f",
                     col=_a[2], help="近20日日均成交额，低于该值不入池")
                _num("最少K线(根)", 60, 500, "eg_min_history", step=10, col=_a[3],
                     help="数据不足的次新 ETF 不参与选品")
                st.caption("标的池固定为「仅外盘 ETF」，自动剔除恒生/港股/港股通/H股/中概等相关标的。")
            with _w2:
                st.caption("只由价格触发：相对上一次成交价涨达格子卖出、跌达格子买入；"
                           "均线/动量等派生指标不作信号，无止损、换股、定期再平衡。")
                _b = st.columns(4)
                _num("格子大小(%)", 1, 30, "eg_grid_pct", step=1, col=_b[0],
                     help="相邻触发的涨跌幅阈值，涨跌共用，默认 4%")
                _num("安全系数 k", 1.1, 5.0, "eg_safety_k", step=0.1, fmt="%.1f", col=_b[1],
                     help="放大仓位分母、减小单次仓位；必须 >1，推荐 1.5~3")
                _num("冷启动 N0(调仓分母兜底)", 1, 10, "eg_n0", col=_b[2],
                     help="只影响仓位不为 0 时的网格调仓，建仓与重建仓不使用；"
                          "分母取 max(历史最长同向段, N0)，默认 3")
                st.caption("卖出股数 = ceil(持仓 / (ns·k − (ms−1)))；"
                           "买入金额 = 可用现金 / (nb·k − (mb−1))，按 100 股整手向上取整，"
                           "含费超现金则逐手递减；分母 ≤ 0 时跳过本次交易。"
                           "仓位为 0 时改走建仓逻辑：可用现金 × 底仓比例。")
        elif strategy_choice == "市值策略":
            _u1, _u2, _u3 = st.tabs(["① 选股与剔除", "② 趋势与止损", "③ 换股与调仓"])
            with _u1:
                _a = st.columns(4)
                _num("市值下限(亿)", 5, 50, "mc_cap_min", col=_a[0])
                _num("市值上限(亿)", 100, 500, "mc_cap_max", step=10, col=_a[1])
                _num("上市年限(年)", 1.0, 10.0, "mc_listed_yrs", step=0.5, fmt="%.1f", col=_a[2])
                _num("分红回看年数", 1, 5, "mc_div_years", col=_a[3])
                _e = st.columns(4)
                _e[0].checkbox("剔除 ST", key=_draft("mc_ex_st", True), help="ST / *ST / 退市整理")
                _e[1].checkbox("现金流背离", key=_draft("mc_ex_ocf", True),
                               help="EPS>0 但每股经营现金流<0")
                _e[2].checkbox("营业外盈利", key=_draft("mc_ex_nonop", True),
                               help="净利>0 但营业利润≤0")
                _e[3].checkbox("长期不分红", key=_draft("mc_ex_nodiv", True),
                               help="回看年内无现金分红")
                _m = st.columns(4)
                _m[0].checkbox("涨停概率排序(ML)", key=_draft("mc_ml_rank", False),
                               help="用首板涨停概率模型对候选池重排(高概率优先)；"
                                    "仅替换排序，市值/财务/MA30 等过滤不变。")
                _num("ML流动性门槛(亿)", 0.0, 5.0, "mc_ml_min_amount", step=0.1,
                     fmt="%.1f", col=_m[1],
                     help="20日均成交额低于该值(亿元)的标的剔除；0=关闭")
            with _u2:
                _g = st.columns(4)
                _g[0].checkbox("MA30 拐头清仓", key=_draft("mc_ma30_exit", True), help="趋势止损")
                _num("MA30 回看(周)", 2, 15, "mc_ma30_lookback", col=_g[1])
                _num("建仓确认(周)", 0, 4, "mc_entry_weeks", col=_g[2],
                     help="周K MA30 需连续 N 周上升才建仓；0=关闭确认")
            with _u3:
                _c = st.columns(4)
                _c[0].checkbox("排名跌出换股", key=_draft("mc_rank_swap", False),
                               help="关闭(默认)：不因排名跌出而换股，仅在持仓数 < 目标时补位；"
                                    "止损仍会清仓并当日补位，低买高卖(±4%/≥5%权重)调仓照常。开启则恢复排名换股。")
                _num("排名缓冲(名)", 0, 10, "mc_rank_buffer", col=_c[1],
                     help="排名跌出 持仓数+缓冲 才换出（仅开启「排名跌出换股」时生效）")
                _num("资金比例", 0.50, 1.00, "mc_weight_frac", step=0.05, fmt="%.2f",
                     col=_c[2], help="买入金额占总市值比例")
                _d = st.columns(4)
                _num("市值变化阈值", 0.01, 0.15, "mc_cap_chg_th", step=0.01, fmt="%.2f",
                     col=_d[0], help="相对建仓成本偏离该比例才调仓，0.04 = 4%")
                _num("持仓偏离阈值", 0.02, 0.15, "mc_rebal_th", step=0.01, fmt="%.2f",
                     col=_d[1], help="权重偏离达到该比例触发低买高卖，0.05 = 5%")
                st.radio("调仓方式", options=["topk_drop", "deviation"],
                         format_func=lambda v: {"topk_drop": "排名缓冲（Topk-Drop，低换手）",
                                                "deviation": "偏离度再平衡（旧逻辑，高换手）"}[v],
                         key=_draft("mc_rebal_mode", "topk_drop"), horizontal=True)
        # 底部按钮行
        dlg_c1, dlg_c2, dlg_c3 = st.columns([1, 1, 1])
        with dlg_c2:
            if st.button("取消", use_container_width=True, key="bt_dlg_cancel"):
                st.session_state["bt_open_settings"] = False
                st.rerun()
        with dlg_c3:
            if st.button("✅ 确定", type="primary", use_container_width=True,
                         key="bt_dlg_ok"):
                st.session_state["initial_capital"] = initial_capital
                if (strategy_choice not in CLASS_STRATEGIES
                        and strategy_choice not in ("ETF调仓策略", "ETF网格策略")):
                    st.session_state["hold_days"] = hold_days
                    st.session_state["limit_up_pct"] = limit_up_pct
                if strategy_choice == "ETF策略":
                    st.session_state["etf_top_n"] = top_n
                elif strategy_choice not in ("ETF调仓策略", "ETF网格策略"):
                    st.session_state["top_n"] = top_n
                st.session_state["backtest_start"] = pd.Timestamp(_dr)
                st.session_state["backtest_end"] = pd.Timestamp(_de)
                for _pk in _APPLY_KEYS.get(strategy_choice, ()):
                    _pv = f"di_{_pk}"
                    if _pv in st.session_state:
                        st.session_state[_pk] = st.session_state[_pv]
                _persist_bt_settings()   # 立即落库: 下面 st.rerun() 会中断脚本
                st.session_state["bt_open_settings"] = False
                st.session_state["bt_auto_run"] = True   # 确定后自动重跑回测
                st.rerun()

    if st.session_state.get("bt_open_settings"):
        _bt_settings_dialog()

    # ---------- 结果区 (FULL WIDTH) ----------
    st.divider()

    _ss = st.session_state
    _use_strategy_class = False
    if strategy_choice == "小市值轮动·戴维斯双击":
        sp = {"cap_max": _ss["sd_cap_max"], "ret_20_min": _ss["sd_ret20"],
              "require_ma20": _ss["sd_ma20"], "require_ma60": _ss["sd_ma60"],
              "turn_min": _ss["sd_turn_min"], "turn_max": _ss["sd_turn_max"]}
    elif strategy_choice == "动量+均线+小市值":
        sp = {"ret_20_min": _ss["ret_20_min"], "cap_max": _ss["cap_max"],
              "require_ma20": _ss["require_ma20"]}
    elif strategy_choice in CLASS_STRATEGIES:
        sp = {}
        _use_strategy_class = True
    else:
        sp = {"top_n": top_n}

    if run_btn:
        # 主动重跑: 清掉上一次的「放弃本次」标记, 让新结果重新参与最优比较
        st.session_state.pop("_bt_best_discard", None)
        # 参数 + 行情指纹都未变 → 直接调出最近一次结果, 不重算 (避免无谓转圈)
        _params_now = _bt_params(strategy_choice, initial_capital, hold_days,
                                 top_n, limit_up_pct, backtest_start, backtest_end)
        _sig_now = _bt_sig(_params_now)
        _rec_now = data_store.get_backtest_result(strategy_choice, _sig_now)
        if _rec_now is not None and str(_rec_now["fingerprint"]) == DATA_FINGERPRINT:
            result = _bt_result_from_rec(_rec_now)
        else:
            with st.spinner("🔄 运行回测..."):
                _t_bt = time.perf_counter()
                result = load_or_run_backtest(
                    strategy_choice, feat_data, initial_capital, hold_days, top_n,
                    limit_up_pct, backtest_start, backtest_end, force=True)
            _elapsed = time.perf_counter() - _t_bt
            _n_tr = result["performance"].get("trades_count", 0)
            if _elapsed >= 60:
                _t_str = f"{int(_elapsed // 60)} 分 {_elapsed % 60:.0f} 秒"
            else:
                _t_str = f"{_elapsed:.1f} 秒"
            st.success(f"✅ 本次回测完成！{_n_tr} 笔交易 · 耗时 {_t_str}")
            try:
                data_store.save_run("backtest", strategy_choice, sp, result["performance"])
            except Exception:
                pass
    else:
        result = _cached.get(strategy_choice)

    # ---------- 当前结果 vs 历史最优: 统一状态机 ----------
    # 所有结果 (本次计算 / 库内载入 / 上次结果) 都经过这里:
    #   1) 更优或尚无最优 → 自动落库 (唯一入口, 幂等, 不重复不遗漏)
    #   2) 始终展示「当前值 vs 已保存最优」的对应关系
    #   3) 劣于最优且用户未选择 → 弹「放弃本次 / 保留本次」
    _bs = None
    if result:
        _p_now = _bt_params(strategy_choice, initial_capital, hold_days,
                            top_n, limit_up_pct, backtest_start, backtest_end)
        _sig_now = _bt_sig(_p_now)
        _meta_now = result.get("_meta") or {}
        _discarded = st.session_state.get("_bt_best_discard") == _sig_now
        # 自动保存要落「结果自身」的参数/指纹/配置: 参数已变时展示的是上次结果,
        # 不能拿当前参数冒充, 否则最优记录无法复现 (settings 缺失时恢复流程会按参数反推)
        _origin_now = bbs.origin_of(_meta_now)
        _is_history = _origin_now == bbs.ORIGIN_HISTORY
        _params_best = (_meta_now.get("params") or _p_now) if _is_history else _p_now
        _fp_best = (_meta_now.get("fingerprint") or DATA_FINGERPRINT) if _is_history else DATA_FINGERPRINT
        _settings_best = {} if _is_history else _bt_settings_snapshot()
        _bs = bbs.build_state(result.get("performance"),
                              data_store.get_best_backtest(strategy_choice),
                              _meta_now, _discarded)
        if _bs["autosave"]:
            _saved, _prev_best = bbs.ensure_best_saved(
                data_store, strategy_choice, result.get("performance"), _params_best,
                _fp_best, _settings_best, serialize_result(result),
                _bs["metric_name"])
            if _saved:
                # 用保存前的记录重建文案, 说明「优于原最优」
                _bs = bbs.build_state(result.get("performance"), _prev_best,
                                      _meta_now, _discarded, _bs["metric_name"])
                _bs["saved"] = True
        _bs_summary = "🏁 " + _bs["summary"] + (" · 已自动保存" if _bs.get("saved") else "")
        st.caption(_bs_summary)
        if _bs["relation"] == bbs.WORSE:
            st.warning(_bs["message"])
        elif _bs["relation"] == bbs.DISCARDED:
            st.info(_bs["message"])
        elif _bs["relation"] == bbs.NEW_BEST and _bs["origin"] != bbs.ORIGIN_FRESH:
            st.success(_bs["message"])
        if _bs["prompt"]:
            _bc1, _bc2 = st.columns(2)
            if _bc1.button("↩️ 放弃本次，查看最优结果", key="bt_keep_best"):
                st.session_state["_bt_best_discard"] = _sig_now
                st.rerun()
            if _bc2.button("✅ 保留本次并更新最优", key="bt_use_new"):
                data_store.save_best_backtest(
                    strategy_choice, _bs["metric_name"],
                    float(result["performance"].get(_bs["metric_name"], 0) or 0),
                    _params_best, _fp_best, serialize_result(result),
                    settings=_settings_best)
                st.session_state.pop("_bt_best_discard", None)
                st.rerun()
        if _bs["display"] == "best":
            result = _bt_result_from_rec(data_store.get_best_backtest(strategy_choice))

    # ---------- 最优参数快照: 一键恢复 + 复现验证 + 确认记录 ----------
    # 只读取最优记录, 不修改/删除其数据; 恢复动作仅写当前会话设置与成本参数
    _best_snap = data_store.get_best_backtest(strategy_choice)
    _rst_rep = st.session_state.pop("_bt_restore_report", None)
    if _rst_rep and _rst_rep.get("strategy") == strategy_choice:
        _ok = _rst_rep.get("matched")
        st.success(f"✅ 已恢复到最优参数（保存于 {_rst_rep.get('created_at', '')}），"
                   f"复现验证：{'指标一致' if _ok else '指标不一致'}")
        if not _rst_rep.get("fingerprint_same", True):
            st.warning("注意：行情数据指纹与最优结果生成时不同，指标可能有差异。")
        st.markdown("**逐项参数核对**")
        st.dataframe(pd.DataFrame(_rst_rep["rows"]),
                     use_container_width=True, hide_index=True)
        st.markdown("**指标复现验证**")
        st.dataframe(pd.DataFrame(_rst_rep["metrics"]),
                     use_container_width=True, hide_index=True)
        st.download_button("⬇️ 下载参数恢复确认记录",
                           data=json.dumps(_rst_rep, ensure_ascii=False, indent=2),
                           file_name=f"restore_{strategy_choice}.json",
                           mime="application/json", key="bt_restore_dl")
    # 恢复入口只在「当前结果低于历史最优」时出现 (平时不占版面);
    # 恢复后的确认报告不受此限制, 恢复重跑通常变为一致/更优, 报告仍需可见
    _need_restore = _bs is not None and _bs["relation"] == bbs.WORSE
    if _best_snap and _need_restore:
        st.caption("当前结果低于历史最优，可一键恢复最优参数并重跑验证。")
        if st.button("🔧 恢复最优参数并验证复现", key="bt_restore_best",
                     help="把全部回测设置与成本参数还原到最优结果时的状态，并重跑核对指标"):
            with st.spinner("正在恢复参数并重跑验证..."):
                _snap = _best_snap.get("settings") or {}
                try:
                    _pp = json.loads(_best_snap.get("params") or "{}")
                except Exception:
                    _pp = {}
                if not _snap:
                    _snap = _settings_from_params(strategy_choice, _pp)
                _rows = _restore_bt_settings(_snap)
                _rows += _restore_cost_settings((_pp or {}).get("cost") or {})
                # 用恢复后的设置重跑: force=True 仅写入本次结果缓存, 不改动最优记录
                _res_v = load_or_run_backtest(
                    strategy_choice, feat_data,
                    st.session_state.get("initial_capital", 1_000_000),
                    st.session_state.get("hold_days", 5),
                    st.session_state.get("top_n", 1),
                    st.session_state.get("limit_up_pct", 9.8),
                    st.session_state.get("backtest_start"),
                    st.session_state.get("backtest_end"), force=True)
                _pf_new = (_res_v or {}).get("performance", {})
                _pf_best = (_best_snap.get("payload") or {}).get("performance", {})
                _metrics = []
                for _k, _lbl in (("total_return", "总收益(%)"),
                                 ("max_drawdown", "最大回撤(%)"),
                                 ("sharpe", "夏普比率"),
                                 ("final_value", "期末资金"),
                                 ("trades_count", "成交笔数")):
                    if _k not in _pf_best and _k not in _pf_new:
                        continue
                    _a = float(_pf_best.get(_k, 0) or 0)
                    _b2 = float(_pf_new.get(_k, 0) or 0)
                    _eq = abs(_a - _b2) <= max(1e-6, abs(_a) * 1e-6)
                    _metrics.append({"指标": _lbl, "最优结果": round(_a, 4),
                                     "恢复后复现": round(_b2, 4),
                                     "一致": "✅" if _eq else "❌"})
                _matched = bool(_metrics) and all(m["一致"] == "✅" for m in _metrics)
                _fp_same = str(_best_snap.get("fingerprint") or "") == DATA_FINGERPRINT
                _detail = {"参数核对": _rows, "指标对比": _metrics,
                           "数据指纹一致": _fp_same,
                           "最优保存时间": _best_snap.get("created_at", ""),
                           "最优指标": _best_snap.get("metric_name", "total_return"),
                           "最优指标值": _best_snap.get("metric_value")}
                try:
                    data_store.log_param_restore(
                        strategy_choice, _best_snap.get("metric_name", "total_return"),
                        float(_best_snap["metric_value"]),
                        float(_pf_new.get("total_return", 0) or 0), _matched,
                        _detail, _pp, _snap)
                except Exception:
                    pass
                st.session_state["_bt_restore_report"] = {
                    "strategy": strategy_choice,
                    "created_at": str(_best_snap.get("created_at", "")).replace("T", " "),
                    "matched": _matched, "fingerprint_same": _fp_same,
                    "rows": _rows, "metrics": _metrics,
                    "params": _pp, "settings": _snap}
            st.rerun()

    if result:
        _meta = result.get("_meta") or {}
        # 仅对「载入的历史结果」提示来源; 本次刚算完的不再重复说明 (上方已有状态行)
        _origin_cap = bbs.origin_caption(_meta)
        if _meta.get("created_at") and _origin_cap:
            st.caption(f"📌 {_meta['created_at']} · {_origin_cap}")
        p = result["performance"]
        _fb = result.get("fill_blocks") or {}
        if any(_fb.values()):
            st.caption(
                f"撮合拦截统计：涨停放弃买入 {_fb.get('buy_limit_up', 0)} 笔 · "
                f"跌停顺延卖出 {_fb.get('sell_limit_down', 0)} 笔 · "
                f"停牌顺延 {_fb.get('buy_suspended', 0) + _fb.get('sell_suspended', 0)} 笔"
            )
        curve = result.get("curve")
        if curve is None or len(curve) == 0:
            st.info("回测没有产生净值曲线")
        else:
            m, _bm = _benchmark_align(curve)
            e = _bench_extra(m)
            if strategy_choice == "ETF调仓策略":
                _render_etf_rebalance_validation(
                    result, _bt_params(strategy_choice, initial_capital, hold_days,
                                       top_n, limit_up_pct, backtest_start, backtest_end))
            elif strategy_choice == "ETF网格策略":
                _render_etf_grid_validation(
                    result, _bt_params(strategy_choice, initial_capital, hold_days,
                                       top_n, limit_up_pct, backtest_start, backtest_end))
            tab_perf, tab_trade, tab_hold, tab_report = st.tabs(
                ["📈 策略绩效", "📋 交易明细", "📅 持仓明细", "📑 研究报告"])
            with tab_perf:
                c_left, c_right = st.columns([2.3, 1])
                with c_left:
                    _chart_equity(m)
                    _chart_drawdown(m)
                    _chart_daily(m)
                with c_right:
                    _metric_panel(p, e)
                if _bm is None:
                    st.caption("⚠️ 基准指数暂不可用（沪深300 未取到），超额/Alpha/Beta 等指标留空")
            with tab_trade:
                fills = result.get("fills") or []
                if not fills:
                    st.info("本次回测没有成交记录")
                else:
                    fills_df = pd.DataFrame(fills)
                    # 总资产 = 该笔成交后的现金 + 该时点的持仓市值
                    # 不能直接用「当日收盘持仓市值」: 同一天"先卖后买"时, cash_after 里还留着
                    # 卖出回款(尚未买入), 而收盘持仓已包含用这笔钱买的新仓 → 会重复计算,
                    # 出现"卖出那行 310 万、买入那行 177 万"的跳变.
                    # 做法: 以当日收盘持仓为基准, 逆序撤销当天更晚的成交, 还原每笔成交刚完成时的持仓.
                    _holds = result.get("holdings_log") or []
                    fills_df["date"] = pd.to_datetime(fills_df["date"]).dt.normalize()
                    fills_df = fills_df.reset_index(drop=True)
                    _eod_qty, _eod_px, _fill_px = {}, {}, {}
                    if _holds:
                        for _h in _holds:
                            _d = pd.Timestamp(_h["date"]).normalize()
                            _c = _h["code"]
                            _eod_qty.setdefault(_d, {})[_c] = int(round(_h["qty"]))
                            _eod_px[(_d, _c)] = float(_h["close"])
                    for _i, _r in fills_df.iterrows():
                        _fill_px[(_r["date"], _r["code"])] = float(_r["price"])
                    _total = [0.0] * len(fills_df)
                    for _d, _idx in fills_df.groupby("date", sort=False).groups.items():
                        _qty = dict(_eod_qty.get(_d, {}))
                        _after = {}
                        for _i in reversed(list(_idx)):
                            _after[_i] = dict(_qty)          # 这笔成交完成后的持仓
                            _q = int(round(fills_df.at[_i, "qty"]))
                            _c = fills_df.at[_i, "code"]
                            if fills_df.at[_i, "direction"] == "buy":
                                _qty[_c] = _qty.get(_c, 0) - _q
                            else:
                                _qty[_c] = _qty.get(_c, 0) + _q
                        for _i in _idx:
                            _mv = 0.0
                            for _c, _q in _after[_i].items():
                                if _q <= 0:
                                    continue
                                _px = _eod_px.get((_d, _c)) or _fill_px.get((_d, _c)) or 0.0
                                _mv += _px * _q
                            _total[_i] = float(fills_df.at[_i, "cash_after"]) + _mv
                    fills_df["_total_assets"] = pd.Series(_total).round(2)
                    col_order = ["date", "time", "code", "direction", "price", "qty",
                                 "amount", "cost", "pnl", "cash_after",
                                 "_total_assets", "reason"]
                    col_order = [c for c in col_order if c in fills_df.columns]
                    _col_names = {
                        "date": "日期", "time": "时间", "code": "代码",
                        "direction": "操作", "price": "价格", "qty": "数量",
                        "amount": "金额", "cost": "成本", "pnl": "盈亏",
                        "cash_after": "账户余额", "_total_assets": "总资产",
                        "reason": "原因",
                    }
                    fills_show = fills_df[col_order].rename(columns=_col_names)
                    fills_show["操作"] = fills_show["操作"].apply(
                        lambda d: f"{'买入' if d=='buy' else '卖出'}")
                    fills_show["原因"] = fills_show["原因"].apply(
                        lambda r: FILL_REASON_LABELS.get(r, r or "-"))
                    fills_show["价格"] = [_fmt_px(_v, _c) for _v, _c in
                                        zip(fills_show["价格"], fills_show["代码"])]
                    fills_show["数量"] = fills_show["数量"].apply(lambda v: f"{v:,}")
                    fills_show["金额"] = fills_show["金额"].apply(lambda v: f"{v:,.2f}")
                    fills_show["成本"] = fills_show["成本"].apply(lambda v: f"{v:,.2f}")
                    fills_show["盈亏"] = fills_show["盈亏"].apply(
                        lambda v: f"{v:+,.2f}" if v != 0 else "-")
                    fills_show["账户余额"] = fills_show["账户余额"].apply(lambda v: f"{v:,.2f}")
                    fills_show["总资产"] = fills_show["总资产"].apply(lambda v: f"{v:,.2f}")
                    # 日期只显示年月日 (去掉 00:00:00); 时间全为 0 点则整列隐藏
                    fills_show["日期"] = pd.to_datetime(fills_show["日期"]).dt.strftime("%Y-%m-%d")
                    if "时间" in fills_show.columns:
                        _tcol = fills_show["时间"].astype(str)
                        if _tcol.str.startswith("00:00").all():
                            fills_show = fills_show.drop(columns=["时间"])
                    fills_show = fills_show.sort_values("日期").reset_index(drop=True)
                    st.dataframe(fills_show, use_container_width=True,
                                 hide_index=True,
                                 height=_auto_height(len(fills_show), max_h=440))
                    st.caption(f"共 {len(fills_show)} 笔成交 · 按时间顺序排列")
            with tab_hold:
                holds = result.get("holdings_log") or []
                if not holds:
                    st.info("本次回测没有持仓记录")
                else:
                    holds_df = pd.DataFrame(holds)
                    holds_df["date"] = pd.to_datetime(holds_df["date"]).dt.normalize()
                    # 总资产 = 当日现金 (curve) + 当日全部持仓市值
                    if curve is not None and len(curve) > 0:
                        # 兼容历史缓存: 旧 payload 可能没有 cash/market_value 列
                        _cur = curve[["date"]].copy()
                        _cur["cash"] = (pd.to_numeric(curve["cash"], errors="coerce").fillna(0.0)
                                        if "cash" in curve.columns else 0.0)
                        _cur["date"] = pd.to_datetime(_cur["date"]).dt.normalize()
                        holds_df = holds_df.merge(_cur, on="date", how="left")
                        holds_df["cash"] = holds_df["cash"].fillna(0.0)
                    else:
                        holds_df["cash"] = 0.0
                    _mv_sum = holds_df.groupby("date")["market_value"].sum().rename("_mv_sum")
                    holds_df = holds_df.merge(_mv_sum.reset_index(), on="date", how="left")
                    holds_df["总资产"] = (holds_df["cash"] + holds_df["_mv_sum"]).round(2)
                    holds_df = holds_df.sort_values(
                        ["date", "market_value"], ascending=[False, False])
                    holds_df = holds_df.rename(columns={
                        "date": "日期", "code": "代码", "qty": "持股量",
                        "cost_price": "成本价", "close": "收盘价",
                        "market_value": "市值", "pnl": "浮盈"})
                    if "浮盈" not in holds_df.columns:
                        holds_df["浮盈"] = 0.0   # 兼容历史缓存缺失 pnl 列
                    holds_df["浮盈"] = holds_df["浮盈"].apply(lambda v: f"{v:+,.2f}")
                    holds_df["总资产"] = holds_df["总资产"].apply(lambda v: f"{v:,.2f}")
                    holds_df["日期"] = pd.to_datetime(holds_df["日期"]).dt.strftime("%Y-%m-%d")
                    # 展示列: 日期 / 代码 / 持股量 / 成本价 / 收盘价 / 市值 / 浮盈 / 总资产
                    _show_cols = ["日期", "代码", "持股量", "成本价", "收盘价",
                                  "市值", "浮盈", "总资产"]
                    holds_df = holds_df[[c for c in _show_cols
                                         if c in holds_df.columns]]
                    # 成本价/收盘价: ETF 3 位小数, 股票 2 位 (行业惯例)
                    for _pc in ("成本价", "收盘价"):
                        if _pc in holds_df.columns:
                            holds_df[_pc] = [_fmt_px(_v, _c) for _v, _c in
                                            zip(holds_df[_pc], holds_df["代码"])]
                    st.dataframe(holds_df, use_container_width=True,
                                 hide_index=True,
                                 height=_auto_height(len(holds_df), max_h=500))
                    st.caption(f"共 {len(holds_df)} 条持仓快照 · 按日期倒序排列")
            with tab_report:
                if not perf_report.available():
                    st.info("未安装 QuantStats，需重建镜像后可用："
                            "`docker compose up -d --build`")
                else:
                    st.caption("QuantStats tearsheet：收益/风险指标、月度收益热力图、"
                               "滚动夏普、回撤区间、VaR 等完整绩效画像。"
                               if lang() == "zh" else
                               "QuantStats tearsheet: returns/risk metrics, monthly "
                               "heatmap, rolling Sharpe, drawdowns, VaR, etc.")
                    _sig = (f"{pd.Timestamp(curve['date'].iloc[0]):%Y%m%d}_"
                            f"{pd.Timestamp(curve['date'].iloc[-1]):%Y%m%d}_"
                            f"{len(curve)}_{float(curve['value'].iloc[-1]):.0f}")
                    _out = os.path.join("cache", "reports",
                                        f"report_{_sig.replace('.', '')}_{lang()}.html")
                    _rp_key = "_report_path"
                    if st.button("📄 生成绩效报告" if lang() == "zh"
                                 else "📄 Generate report",
                                 type="primary", key="gen_report"):
                        with st.spinner("生成中，约 5–15 秒..." if lang() == "zh"
                                        else "Generating, ~5–15s..."):
                            _ok, _msg = perf_report.build_tearsheet(
                                m, _out, lang=lang(),
                                title=("托米量化 · 策略绩效报告" if lang() == "zh"
                                       else "TommyQuant · Strategy Report"))
                        st.session_state[_rp_key] = _out if _ok else None
                        st.session_state["_report_err"] = None if _ok else _msg
                        st.rerun()
                    if st.session_state.get("_report_err"):
                        st.warning(st.session_state["_report_err"])
                    _rp = st.session_state.get(_rp_key)
                    if _rp and os.path.exists(_rp):
                        with open(_rp, "rb") as _f:
                            _html = _f.read()
                        st.download_button("⬇️ 下载 HTML 报告", _html,
                                           file_name=os.path.basename(_rp),
                                           mime="text/html",
                                           key="dl_report")
                        import streamlit.components.v1 as _comp2
                        _comp2.html(_html.decode("utf-8"), height=2600, scrolling=True)
    else:
        st.info("👈 选好策略、点 ⚙️ 设置调参数，然后点 🚀 开始回测")

    st.divider()
    with st.expander("🔬 参数稳健性检验（K 段 / 滚动样本外）", expanded=False):
        _render_robust_panel(
            strategy_choice, feat_data, sp, st.session_state,
            initial_capital, hold_days, top_n, limit_up_pct,
            _use_strategy_class, backtest_start, backtest_end)

# --- 🎯 今日选股 ---
elif page == "picks":
    _render_top_nav("picks", subtitle=t("picks_sub"))
    feat_data = require_data()

    # 今日选股支持函数式策略 (含 ETF 策略, 复用 _filter_etf_universe 全套过滤)
    _pick_strategies = [k for k in STRATEGY_NAMES if k in STRATEGIES]
    if st.session_state.get("today_strategy") not in _pick_strategies:
        st.session_state["today_strategy"] = _pick_strategies[0]
    strategy_choice = st.selectbox("选择选股策略", _pick_strategies, index=0, key="today_strategy")
    select_fn = STRATEGIES[strategy_choice]
    _is_etf = (strategy_choice == "ETF策略")

    # 策略触发: 该策略需要但库内缺失的数据, 交给后台 Worker 补
    _need = request_strategy_data(strategy_choice, list(feat_data.keys()),
                                 backtest_start, datetime.now())
    if _need["bars"] or _need["fundamental"]:
        st.caption(
            f"🧩 已向后台提交数据任务: K线 {_need['bars']} 只"
            + (" · 财务季报回填" if _need["fundamental"] else "")
            + " —— Worker 补完后刷新页面生效")

    # ETF 策略传入优质标的过滤参数 (与回测默认一致)
    if _is_etf:
        _pick_params = {
            "top_n": 50,
            "mom_days": int(st.session_state.get("etf_mom_days", 60)),
            "min_amount": float(st.session_state.get("etf_min_amount", 0.01)),
            "min_history": int(st.session_state.get("etf_min_history", 120)),
            "max_dd_threshold": float(st.session_state.get("etf_max_dd_th", 30)) / 100.0,
            "require_ma60_up": bool(st.session_state.get("etf_ma60_up", True)),
            "ret20_min": float(st.session_state.get("etf_ret20_min", 0)),
            "ret60_min": float(st.session_state.get("etf_ret60_min", 0)),
        }
    else:
        _pick_params = {"top_n": 50}

    with st.spinner("🔍 筛选中..."):
        picks = get_today_picks(feat_data, select_fn, strategy_params=_pick_params, top_n=15)

    # 选股记录落库 (SQLite pick_record, 供后续跟踪胜率)
    if not picks.empty:
        try:
            _pid = data_store.save_run("pick", strategy_choice,
                                       {"top_n": 15}, {"count": len(picks)})
            data_store.save_picks(_pid, picks)
        except Exception:
            pass

    if picks.empty:
        _hint = "ETF" if _is_etf else "股票"
        st.warning(f"⚠️ 当前条件下没有找到符合要求的{_hint}。试试调整策略参数或策略类型。")
    else:
        latest_date = picks["date"].iloc[0]
        st.info(f"📅 数据截止: {latest_date}  |  共找到 {len(picks)} 只候选")

        # 带样式的表格 (ETF 无财务/市值字段, 只展示行情相关列)
        display = picks.copy()
        if _is_etf:
            display = display[["code", "close", "ret_5", "ret_20",
                               "turnover_pct", "above_ma20", "vol_expand"]]
            display.columns = ["代码", "收盘", "5日涨幅%", "20日涨幅%",
                               "换手%", "MA20上方", "量能放大"]
            _fmt_cols = ["5日涨幅%", "20日涨幅%", "换手%"]
        else:
            display = display[["code", "close", "ret_5", "ret_20", "turnover_pct", "cap_yi",
                              "above_ma20", "vol_expand", "industry", "pe_ttm",
                              "profit_yoy", "roe"]]
            display.columns = ["代码", "收盘", "5日涨幅%", "20日涨幅%", "换手%", "市值(亿)",
                              "MA20上方", "量能放大", "行业", "PE", "净利同比%", "ROE%"]
            _fmt_cols = ["5日涨幅%", "20日涨幅%", "换手%", "PE", "净利同比%", "ROE%"]
            display["市值(亿)"] = display["市值(亿)"].round(1)

        # 格式化数值
        for col in _fmt_cols:
            display[col] = pd.to_numeric(display[col], errors="coerce").round(2)
        display["MA20上方"] = display["MA20上方"].map({1: "✅", 0: "—"})
        display["量能放大"] = display["量能放大"].map({1: "🔥", 0: "—"})

        # 实时行情表 (浏览器直连腾讯行情, 2 秒刷新; 涨红跌绿)
        _rows = []
        _kl = {}  # 预置 K 线数据: {secid|klt: {name, arr}}, 避免浏览器直连东财 K 线接口被拒
        for _, _r in display.iterrows():
            def _num(_v):
                return None if pd.isna(_v) else float(_v)
            _row = {
                "c": str(_r["代码"]), "q": _em_secid(_r["代码"]), "c0": _num(_r["收盘"]),
                "r5": _num(_r["5日涨幅%"]), "r20": _num(_r["20日涨幅%"]),
                "to": _num(_r["换手%"]),
                "cap": None, "pe": None, "roe": None, "ind": "-",
                "sig": (str(_r["MA20上方"]) + str(_r["量能放大"])).strip(),
            }
            if not _is_etf:
                _row.update({
                    "cap": _num(_r["市值(亿)"]), "pe": _num(_r["PE"]),
                    "roe": _num(_r["ROE%"]),
                    "ind": str(_r["行业"]) if pd.notna(_r["行业"]) else "-",
                })
            _rows.append(_row)
            # 从本地 feat_data 预置日/周/月 K 线 (东财 push2his 接口在 iframe 内会被拒)
            _sc = picks.loc[picks["code"] == str(_r["代码"]), "sina_code"]
            if len(_sc):
                _df = feat_data.get(_sc.iloc[0])
                if _df is not None and len(_df) >= 2:
                    _q = _row["q"]
                    for _klt, _tail, _rule in [(101, 260, None), (102, 120, "W-FRI"), (103, 60, "ME")]:
                        if _rule:
                            _sub = _df.set_index("date").resample(_rule).agg({
                                "open": "first", "close": "last", "high": "max",
                                "low": "min", "volume": "sum"
                            }).dropna(subset=["close"]).tail(_tail)
                            _arr = [{"d": _t.strftime("%Y-%m-%d"), "o": float(b["open"]),
                                     "c": float(b["close"]), "h": float(b["high"]),
                                     "l": float(b["low"]), "v": float(b["volume"])}
                                    for _t, b in _sub.iterrows()]
                        else:
                            _sub = _df.tail(_tail)
                            _arr = [{"d": b["date"].strftime("%Y-%m-%d"), "o": float(b["open"]),
                                     "c": float(b["close"]), "h": float(b["high"]),
                                     "l": float(b["low"]), "v": float(b["volume"])}
                                    for _, b in _sub.iterrows()]
                        if _arr:
                            _kl[f"{_q}|{_klt}"] = {"name": "", "arr": _arr}
        import streamlit.components.v1 as _comp
        # 表格 + K线面板 (点击行在下方就地显示K线)
        _html = _PICKS_HTML.replace("__ROWS__", json.dumps(_rows, ensure_ascii=False))
        _html = _html.replace("__KLINES__", json.dumps(_kl, ensure_ascii=False))
        _comp.html(paint_colors(_html, market_colors()),
                   height=48 + 29 * len(_rows) + (390 if _rows else 0), scrolling=False)

        # 可视化: ETF 只画动量分布; 股票额外画市值分布
        _mc = market_colors()
        if not _is_etf:
            col1, col2 = st.columns(2)
            with col1:
                st.subheader("📊 市值分布")
                fig_cap = go.Figure(go.Bar(
                    x=display["代码"], y=display["市值(亿)"],
                    marker_color="#3b82f6",
                ))
                fig_cap.update_layout(paper_bgcolor="#141430", plot_bgcolor="#141430",
                                      height=300, margin=dict(l=0, r=20, t=20, b=0),
                                      font=dict(color="#f5f8ff"))
                st.plotly_chart(fig_cap, use_container_width=True, config={"scrollZoom": True})
            with col2:
                st.subheader("📊 动量分布 (20日涨幅)")
                colors = [_mc["up"] if v > 20 else "#f59e0b" if v > 0 else _mc["down"] for v in display["20日涨幅%"]]
                fig_ret = go.Figure(go.Bar(
                    x=display["代码"], y=display["20日涨幅%"],
                    marker_color=colors, text=[f"{v:.1f}%" for v in display["20日涨幅%"]],
                    textposition="outside",
                ))
                fig_ret.update_layout(paper_bgcolor="#141430", plot_bgcolor="#141430",
                                      height=300, margin=dict(l=0, r=20, t=20, b=0),
                                      font=dict(color="#f5f8ff"))
                st.plotly_chart(fig_ret, use_container_width=True, config={"scrollZoom": True})
        else:
            st.subheader("📊 动量分布 (20日涨幅)")
            colors = [_mc["up"] if v > 20 else "#f59e0b" if v > 0 else _mc["down"] for v in display["20日涨幅%"]]
            fig_ret = go.Figure(go.Bar(
                x=display["代码"], y=display["20日涨幅%"],
                marker_color=colors, text=[f"{v:.1f}%" for v in display["20日涨幅%"]],
                textposition="outside",
            ))
            fig_ret.update_layout(paper_bgcolor="#141430", plot_bgcolor="#141430",
                                  height=300, margin=dict(l=0, r=20, t=20, b=0),
                                  font=dict(color="#f5f8ff"))
            st.plotly_chart(fig_ret, use_container_width=True, config={"scrollZoom": True})


# --- 💼 投资组合 (模拟交易) ---
elif page == "portfolio":
    _render_top_nav("portfolio",
                    subtitle="模拟交易 · 按策略自动运行 · 继承交易费率 · 逐笔记录成交")
    import paper_trading as pt
    import streamlit.components.v1 as _comp

    _accounts = pt.list_accounts()
    _fee = pt.get_current_fee()

    with st.expander("➕ 新建模拟交易", expanded=not _accounts):
        import custom_strategy as _cs
        # 策略下拉 = 内置四类 + 自定义策略 (custom:<name>)
        _opts = [(s, s) for s in VISIBLE_STRATEGIES]
        _opts += [(f"🧩 {s['name']} (自定义)", f"custom:{s['name']}")
                  for s in _cs.list_strategies()]
        _labels = [d for d, _ in _opts]
        _c1, _c2, _c3 = st.columns([2, 2, 2])
        with _c1:
            _p_disp = st.selectbox("策略", _labels, key="paper_strategy_disp")
            _p_strategy = dict(_opts)[_p_disp]
        with _c2:
            _p_name = st.text_input("账户名称", value=_p_disp.replace(" (自定义)", "") + "模拟",
                                    key="paper_name")
        with _c3:
            _p_cap = st.number_input("初始资金 (元)", min_value=10000,
                                     max_value=500_000_000, value=int(initial_capital),
                                     step=10000, key="paper_cap")
        st.caption(
            "费率继承自「⚙️ 参数设置 · 交易成本」(账户内只读快照)："
            f"股票佣金 {_fee['commission_rate'] * 10000:.3f}‱ (最低 {_fee['commission_min']:.1f} 元) · "
            f"ETF 佣金 {_fee['etf_commission_rate'] * 10000:.3f}‱ (最低 {_fee['etf_commission_min']:.1f} 元) · "
            f"印花税 {_fee['stamp_tax_rate'] * 100:.3f}% (仅卖出) · "
            f"过户费 {_fee['transfer_fee_rate'] * 100:.4f}% · 滑点 {_fee['slippage_rate'] * 100:.2f}%")

        _params = {}
        if _p_strategy.startswith("custom:"):
            _cname = _p_strategy.split("custom:", 1)[1]
            _crow = _cs.get_strategy(_cname) or {}
            _decl = _crow.get("params", {}) or {}
            st.caption("⏱️ 自定义策略：日线 `on_bar` 每日一次；若实现 `on_tick`，"
                       "交易时段按实时快照节拍推进（盘中止损等）。")
            if _decl:
                _gc = st.columns(min(len(_decl), 4) or 1)
                for _i, (_pk, _pv) in enumerate(_decl.items()):
                    with _gc[_i % len(_gc)]:
                        if isinstance(_pv, bool):
                            _params[_pk] = st.checkbox(_pk, value=_pv, key=f"cp_{_pk}")
                        elif isinstance(_pv, int):
                            _params[_pk] = st.number_input(_pk, value=int(_pv),
                                                           min_value=0, step=1,
                                                           key=f"cp_{_pk}")
                        elif isinstance(_pv, float):
                            _params[_pk] = st.number_input(_pk, value=float(_pv),
                                                           step=0.01, format="%.4f",
                                                           key=f"cp_{_pk}")
                        else:
                            _params[_pk] = st.text_input(_pk, value=str(_pv),
                                                          key=f"cp_{_pk}")
            else:
                st.caption("（该策略未声明 params，参数写死在代码中）")
            # 缺口检查 (不阻塞创建)
            _gap = _cs.check_data_needs(_crow.get("data_needs"))
            if not _gap["ok"]:
                st.info("📥 " + _gap["message"])
        elif _p_strategy in ("ETF网格策略", "ETF调仓策略"):
            st.caption("⏱️ 该策略只由价格触发：交易时段按实时价逐笔判断买卖。")
        else:
            st.caption("⏱️ 交易时段按实时价成交；选品信号取最近一个已完成日线（盘中即昨日收盘），"
                       "不会用当日尚未产生的收盘价决策。")

        if st.button("🚀 创建模拟账户", type="primary", use_container_width=True):
            if _p_strategy.startswith("custom:"):
                _params.setdefault("weight_fraction", 0.75)
            else:
                _params = _bt_params(_p_strategy, _p_cap, hold_days, top_n, limit_up_pct,
                                     backtest_start, backtest_end)
                for _k in ("cost", "logic_v", "start", "end"):
                    _params.pop(_k, None)
            _aid = pt.create_account(_p_name, _p_strategy, _p_cap, _params)
            if _p_strategy in ("ETF网格策略", "ETF调仓策略"):
                try:
                    _r0 = pt.tick_account(_aid)     # 仅交易时段会真正建仓
                except Exception:
                    _r0 = {"trades": 0, "reason": "等待下一次自动推进"}
                if _r0.get("trades"):
                    st.success(f"✅ 已创建「{_p_name}」并建仓 {_r0['trades']} 笔")
                else:
                    st.warning(f"✅ 已创建「{_p_name}」：{_r0.get('reason', '')}，"
                               "到交易时段后自动建仓")
            else:
                # 选股类/自定义策略首次选品要加载全市场因子, 放后台, 不阻塞页面
                threading.Thread(target=lambda: pt.tick_account(_aid), daemon=True).start()
                st.success(f"✅ 已创建「{_p_name}」，正在后台按最近日线信号建仓")
            st.rerun()

    if not _accounts:
        st.info("📭 还没有模拟账户。在上方选择策略、填写初始资金后创建，账户会按策略自动运行并记录每笔成交。")

    # 多个账户以可折叠卡片展示(不再平铺占满页面): 收起时只占一行标题,
    # 标题行直接汇总总资产与累计收益; 只有 1 个账户时默认展开, 免得多点一次。
    # 模拟盘完全自动运行(像时间一样不可人工干预), 因此不提供手动推进/暂停;
    # 不想要的账户直接删除即可。
    for _acc in _accounts:
        _aid = _acc["id"]
        _summary = pt.account_summary(_aid)
        _active = _acc.get("status") == "active"
        _pnl = float(_summary.get("pnl", 0) or 0)
        _pct = float(_summary.get("return_pct", 0) or 0)
        # 中文语境绿=亏损, 运行状态不用绿点: ▶️ 运行 / ⏸️ 暂停;
        # 策略名不加反引号 (代码芯片被全局 CSS 染绿, 同样违反中文红涨绿跌习惯)
        _strat_disp = ("🧩 " + _acc["strategy"].split("custom:", 1)[1]) \
            if _acc["strategy"].startswith("custom:") else _acc["strategy"]
        _label = (f"{'▶️' if _active else '⏸️'} {_acc['name']} · {_strat_disp} · "
                  f"总资产 {float(_summary.get('total', 0) or 0):,.2f} · "
                  f"累计收益 {_pnl:+,.2f}（{_pct:+.2f}%）")
        with st.expander(_label, expanded=len(_accounts) == 1):
            # 首行: 创建/最近推进信息 + 右上角删除
            _hc1, _hc2 = st.columns([9, 1])
            with _hc1:
                st.caption(f"创建于 {str(_acc.get('created_at') or '')[:16]} · "
                           f"初始资金 {float(_acc.get('initial_capital') or 0):,.2f} · "
                           f"费率已在账户内固化")
                # 最近一次自动推进的时间与结果: 直接告诉用户"为什么没成交"
                st.caption(f"🕒 最近推进：{str(_acc.get('last_tick') or '—')[:19]} · "
                           f"{_acc.get('last_tick_msg') or '尚未推进（每分钟自动重试）'}")
            with _hc2:
                with st.popover("🗑️", help="删除该模拟账户"):
                    st.caption("删除后不可恢复：持仓与成交记录一并清空")
                    if st.button("确认删除", key=f"paper_del_{_aid}", use_container_width=True):
                        pt.delete_account(_aid)
                        st.rerun()
            _m1, _m2, _m3, _m4 = st.columns(4)
            _m1.metric("总资产", f"{_summary.get('total', 0):,.2f}")
            _m2.metric("可用现金", f"{_summary.get('cash', 0):,.2f}")
            _m3.metric("持仓市值", f"{_summary.get('market_value', 0):,.2f}")
            _m4.metric("累计收益", f"{_summary.get('pnl', 0):,.2f}",
                       f"{_summary.get('return_pct', 0):.2f}%",
                       help="总资产 − 初始资金, 含已发生的手续费。"
                            "下方持仓卡片的浮盈是价差口径（未含手续费），两者本就略有差异；"
                            "持仓市值与现价已统一为当日最新快照/收盘价。")

            # 持仓: 浏览器端直连行情, 2 秒刷新 (不经 Streamlit 重绘)
            # 注意: buy/last 不舍入到 2 位 —— ETF 是三位小数价, round 会虚增/虚减
            # 投入成本与浮盈; JS 端仅在显示时 toFixed(2)
            _rows = [{
                "c": p["code"], "q": _em_secid(p["code"]),
                "date": str(p["entry_date"])[:10],
                "buy": round(float(p["cost"]), 4),
                "last": round(float(_summary["prices"].get(p["code"], p["cost"])), 4),
                "shares": int(p["qty"]),
            } for p in _summary.get("positions", [])]
            if _rows:
                # 高度按持仓数量自适应 (汇总卡 65 + 表头 33 + 每行 32 + meta 25)
                _pos_h = int(max(150, 123 + 32 * len(_rows)))
                _comp.html(
                    paint_colors(_POSITIONS_HTML.replace("__ROWS__", json.dumps(_rows, ensure_ascii=False)),
                                 market_colors()),
                    height=_pos_h, scrolling=False)
            else:
                st.caption("暂无持仓（策略尚未出现建仓信号）")

            _trades = pt.get_trades(_aid, limit=100)
            if _trades:
                _tdf = pd.DataFrame(_trades)
                _tdf["side"] = _tdf["side"].map({"buy": "买入", "sell": "卖出"}).fillna(_tdf["side"])
                _tdf = _tdf[["ts", "code", "name", "side", "price", "qty", "amount",
                             "fee", "pnl", "reason"]]
                _tdf.columns = ["成交时间", "代码", "名称", "方向", "价格", "数量",
                                "成交额", "费用", "已实现盈亏", "原因"]
                # 价格: ETF 3 位小数, 股票 2 位 (行业惯例)
                _tdf["价格"] = [_fmt_px(_v, _c) for _v, _c in
                                zip(_tdf["价格"], _tdf["代码"])]
                st.dataframe(_tdf, use_container_width=True, hide_index=True,
                             height=_auto_height(len(_tdf), max_h=420))
            else:
                st.caption("暂无成交记录")


# --- 🧪 ML 训练监控 (75/25 训练 · 三重障碍 · 进度可观察) ---
elif page == "ml":
    _render_top_nav("ml", subtitle="75/25 时间切分 · 三重障碍标签 · 滚动重训 · 实时进度")
    import ml_monitor
    ml_monitor.render(lang=lang())

# --- 🧩 策略实验室 (自定义策略: 编辑 / 回测 / 接入模拟交易) ---
elif page == "lab":
    _render_top_nav("lab",
                    subtitle="自定义策略 · 函数式/类式 · 一键回测 · 可建模拟账户 · 按需补数")
    import custom_strategy

    # 编辑器缓冲: 按钮改写 session_state, 组件按 key 绑定 (避免 value 与 key 冲突)
    st.session_state.setdefault("lab_code", custom_strategy.TEMPLATE_FUNC)
    st.session_state.setdefault("lab_name", "")

    _names = [s["name"] for s in custom_strategy.list_strategies()]
    _tpl_labels = [n for n, _, _ in custom_strategy.TEMPLATES]

    c_new, c_mine = st.columns(2)
    col_edit = st.container()
    with c_new:
        # ---- 新建策略: 下拉选空白/模板, 一键载入 ----
        st.markdown("**🆕 新建策略**")
        _new_opts = ["✍️ 空白骨架"] + _tpl_labels
        _sel = st.selectbox("起始内容", _new_opts, key="lab_newtpl")
        if st.button("📥 载入并编辑", use_container_width=True, key="lab_loadnew"):
            if _sel == "✍️ 空白骨架":
                _code = custom_strategy.TEMPLATE_BLANK
            else:
                _code = dict((n, c) for n, k, c in custom_strategy.TEMPLATES)[_sel]
            st.session_state["lab_code"] = _code
            st.session_state["lab_name"] = ""
            st.rerun()
    with c_mine:
        # ---- 我的策略: 编辑 / 复制 / 删除 ----
        st.markdown("**📚 我的策略**")
        if _names:
            _pick = st.selectbox("选择已有策略", ["—"] + _names, key="lab_pick")
            _can = _pick != "—"
            _b_edit, _b_copy, _b_del = st.columns(3)
            with _b_edit:
                if st.button("✏️ 编辑", use_container_width=True, disabled=not _can,
                             key="lab_load"):
                    _row = custom_strategy.get_strategy(_pick)
                    st.session_state["lab_code"] = _row["code"]
                    st.session_state["lab_name"] = _pick
                    st.rerun()
            with _b_copy:
                if st.button("📄 复制", use_container_width=True, disabled=not _can,
                             key="lab_copy"):
                    _row = custom_strategy.get_strategy(_pick)
                    st.session_state["lab_code"] = _row["code"]
                    st.session_state["lab_name"] = _pick + " 副本"
                    st.rerun()
            with _b_del:
                if st.button("🗑️ 删除", use_container_width=True, disabled=not _can,
                             key="lab_delete"):
                    _r = custom_strategy.delete_strategy(_pick)
                    if _r["ok"]:
                        st.success(f"已删除 {_pick}")
                        if st.session_state.get("lab_name") == _pick:
                            st.session_state["lab_name"] = ""
                        st.rerun()
                    else:
                        st.error(_r["error"])
        else:
            st.caption("暂无已保存策略")

    with col_edit:
        st.markdown("**📝 策略代码**")
        try:
            from streamlit_ace import st_ace
            _code = st_ace(value=st.session_state["lab_code"], language="python",
                           theme="tomorrow_night", height=420, key="lab_ace",
                           font_size=13, show_gutter=True, wrap=True,
                           set_options={"indented_soft_wrap": True})
        except Exception:
            _code = st.text_area("策略代码", value=st.session_state["lab_code"],
                                 height=420, key="lab_ta")
        st.session_state["lab_code"] = _code

        _nm = st.text_input("策略名", value=st.session_state.get("lab_name", ""),
                            placeholder="用于账户下拉显示", key="lab_name_in")
        st.session_state["lab_name"] = _nm

        b1, b2, b3 = st.columns(3)
        with b1:
            save_it = st.button("💾 保存", type="primary", use_container_width=True,
                                key="lab_save")
        with b2:
            bt_it = st.button("▶️ 验证并回测", use_container_width=True, key="lab_bt")
        with b3:
            st.caption("保存=校验+入库+推送NAS；回测用编辑器当前代码")

        if save_it:
            if not _nm.strip():
                st.error("❌ 请先填写策略名")
            else:
                with st.spinner("校验并保存..."):
                    _r = custom_strategy.save_strategy(_nm, _code)
                if _r["ok"]:
                    st.success(f"✅ 已保存「{_nm}」v{_r['version']}（{_r['kind']}）")
                    _sync = _r.get("sync", {})
                    if _sync.get("ok"):
                        st.caption("☁️ " + _sync.get("msg", ""))
                    else:
                        st.warning("⚠️ " + _sync.get("msg", "NAS 同步失败"))
                    _gap = custom_strategy.check_data_needs(_r.get("data_needs"))
                    if not _gap["ok"]:
                        st.info("📥 " + _gap["message"])
                        if st.button("排队补数", key="lab_gapfill"):
                            _n = custom_strategy.report_to_tasks(_gap["gaps"])
                            st.success(f"已提交 {_n} 条补数任务，由后台 Worker 执行")
                else:
                    st.error("❌ " + _r["error"])

        if bt_it:
            _v = custom_strategy.validate(_code)
            if not _v["ok"]:
                st.error("❌ " + _v["error"])
            else:
                _gap = custom_strategy.check_data_needs(_v["data_needs"])
                if not _gap["ok"]:
                    st.warning("📥 " + _gap["message"] + "（可先保存后点「排队补数」）")
                _p = dict(_v["params"])
                _p.setdefault("top_n", top_n)
                _p.setdefault("weight_fraction", 0.75)
                try:
                    _feat = require_data()
                    _entry, _kind = custom_strategy.entry_from_code(_code)
                    with st.spinner("🔄 运行回测..."):
                        if _kind == "class":
                            _inst = _entry(**_p)
                            _res = run_backtest(
                                _feat, _inst, strategy_params={},
                                initial_capital=initial_capital,
                                top_n=int(_p.get("top_n", top_n)),
                                hold_days=hold_days, limit_up_pct=limit_up_pct,
                                start_date=backtest_start, end_date=backtest_end,
                                cost_params=get_cost_params(),
                                use_strategy_class=True, limit_rules=get_limit_rules())
                        else:
                            _res = run_backtest_auto(
                                _feat, _entry, strategy_params=_p,
                                initial_capital=initial_capital, hold_days=hold_days,
                                top_n=int(_p.get("top_n", top_n)),
                                limit_up_pct=limit_up_pct,
                                start_date=backtest_start, end_date=backtest_end,
                                cost_params=get_cost_params(),
                                limit_rules=get_limit_rules())
                    st.success("✅ 回测完成")
                    _m = _res.get("performance", {})
                    mc1, mc2, mc3, mc4 = st.columns(4)
                    mc1.metric("总收益", f"{_m.get('total_return', 0):.2f}%")
                    mc2.metric("年化收益", f"{_m.get('cagr', 0):.2f}%")
                    mc3.metric("最大回撤", f"{_m.get('max_drawdown', 0):.2f}%")
                    mc4.metric("夏普比率", f"{_m.get('sharpe', 0):.2f}")
                    _curve = _res.get("curve")
                    if _curve is not None and len(_curve):
                        st.line_chart(pd.DataFrame(_curve).set_index("date")["value"],
                                      height=300)
                except Exception as _e:
                    st.error(f"❌ 回测失败: {_e}")
                    st.exception(_e)

    st.divider()
    with st.expander("📖 策略编写指南（接口 / 可用因子 / SignalEvent / 示例 / 报错速查）",
                     expanded=False):
        st.markdown(
            "### 一、两套契约\n\n"
            "**函数式**（只决定选哪几只）：\n\n"
            "```python\n"
            "def select(snap: dict, **params) -> list[str]:\n"
            "    ...\n"
            "```\n\n"
            "**类式**（完整建仓/调仓/止损）：\n\n"
            "```python\n"
            "from backtest_engine import BaseStrategy, SignalEvent\n"
            "class MyStrategy(BaseStrategy):\n"
            "    name = \"我的策略\"\n"
            "    params = {\"top_n\": 3, \"weight_fraction\": 0.75}   # 账户表单来源\n"
            "    DATA_NEEDS = {\"datasets\": [\"daily_bar\"], \"lookback_days\": 300}\n"
            "    def on_bar(self, event) -> SignalEvent | None:     # 每交易日一次\n"
            "        snap = event.snapshot\n"
            "        ...\n"
            "        return SignalEvent(date=event.date, buys=[...], sells=[...],\n"
            "                           sell_reasons={code: \"原因\"})\n"
            "    def on_tick(self, event):                           # 可选, 仅模拟盘中\n"
            "        for p in event.positions:\n"
            "            px = event.prices.get(p.code)\n"
            "        ...\n"
            "```\n\n"
            "### 二、`snap` 可用因子全表\n\n"
            "| 类别 | 字段 |\n|---|---|\n"
            "| 价量 | `open high low close volume amount pct` |\n"
            "| 均线 | `ma5 ma10 ma20 ma60` |\n"
            "| 趋势 | `above_ma20 above_ma60 ma60_slope` |\n"
            "| 动量 | `ret_5 ret_20 ret_60 ret_120 ret_250`（N 日涨幅 %） |\n"
            "| 规模 | `cap_yi`（市值·亿） `turnover_pct`（换手 %） `amount_ma20` |\n"
            "| 形态 | `limit_up vol_expand max_dd_250`（近250日高点回撤） |\n"
            "| 财务 | `_f`（pe_ttm/pb/roe/profit_yoy… as-of） `_fmed` `_sel_date` |\n\n"
            "### 三、SignalEvent 语义\n\n"
            "| 字段 | 含义 | 平台执行 |\n|---|---|---|\n"
            "| `buys` | 目标买入代码 | 等权建仓到 `weight_fraction`，整手/扣成本/涨跌停拦截 |\n"
            "| `sells` | 整仓卖出代码 | 全部清仓 |\n"
            "| `sell_reasons` | `{code: 原因}` | 写入成交流水「原因」 |\n\n"
            "> 持仓中不在 `buys` 的标的会被自动视为换股清出；`rebalance_orders` 是引擎内部字段，自定义策略不要填。\n\n"
            "### 四、持仓与历史访问\n\n"
            "- 持仓：`self.portfolio.positions`，每项含 `.code / .qty / .cost`（回测与模拟同构）\n"
            "- 历史：`self.feat` → `{code: DataFrame}`，每行 `date/open/high/low/close/volume` + 因子列\n\n"
            "### 五、DATA_NEEDS 按需补数\n\n"
            "```python\n"
            "DATA_NEEDS = {\"datasets\": [\"daily_bar\", \"fundamental\"], \"lookback_days\": 300}\n"
            "```\n"
            "- `datasets` 白名单：`daily_bar / fundamental / dividend / etf_quote_ext / etf_capital / etf_margin / etf_index_val / macro_series`\n"
            "- `lookback_days`：日线历史深度（`ret_250`≈250、周 MA120≈580）；因子列全市场预计算，无需声明\n"
            "- 平台在「保存/回测/建账户/每日推进」检查缺口，缺数自动进队列由后台 Worker 补全\n\n"
            "### 六、推进时点与回测边界\n\n"
            "- 回测只跑 `on_bar`（库内仅日线，无分钟/tick 数据）；`on_tick` 只在模拟实盘盘中调用\n"
            "- 因此含盘中止损的策略，回测结果不含该止损，评估时注意口径\n\n"
            "### 七、禁止事项\n\n"
            "- ❌ 未来函数（只能用 `_sel_date` 及之前可见数据）\n"
            "- ❌ 在策略里写库/联网/起线程做交易（策略只返回信号）\n"
            "- ❌ 顶层死循环/超长 import（加载 30s 超时、回调 30s 超时会报错跳过）\n"
            "- ⚠️ 策略代码等同本机 Python 代码，勿引入来路不明代码\n\n"
            "### 八、常见报错速查\n\n"
            "| 报错 | 处理 |\n|---|---|\n"
            "| `未找到策略入口` | 检查是否定义 `select` 或 `BaseStrategy` 子类 |\n"
            "| `类式策略必须重写 on_bar` | 子类需 `def on_bar(self, event)` |\n"
            "| `数据源不支持: xxx` | `DATA_NEEDS.datasets` 用白名单内名称 |\n"
            "| `执行超时` | 把重活放进 `on_bar` 并保证返回，避免全市场重算 |\n\n"
            "📚 **完整文档**：[docs/05-strategy-api.md（GitHub）]"
            "(https://github.com/tunge2k/tommyquant/blob/main/docs/05-strategy-api.md)")


# --- ⚙️ 参数设置 ---
elif page == "settings":
    _render_top_nav("settings", subtitle=t("settings_sub"))

    # ---- 界面语言 (全站只显示所选语言) ----
    st.subheader(f"🌐 {t('lang_label')}")
    _lang_options = {"zh": "中文", "en": "English"}
    _cur = lang()
    _pick = st.radio(t("lang_label"), list(_lang_options.keys()),
                     index=list(_lang_options.keys()).index(_cur),
                     format_func=lambda k: _lang_options[k],
                     horizontal=True, label_visibility="collapsed",
                     key="lang_radio")
    st.caption(t("lang_help"))
    if _pick != _cur:
        st.session_state["lang"] = _pick
        try:
            st.query_params["lang"] = _pick
        except Exception:
            pass
        st.rerun()

    st.divider()

    # ---- 交易成本 (全局, 影响所有策略回测) ----
    st.subheader("💰 交易成本")
    st.caption("A 股真实交易成本模型, 所有策略回测统一使用。调整后缓存自动失效。")

    # 读取当前值
    _cr = float(data_store.get_setting("cost_commission_rate", 0.0001154))
    _cmin = float(data_store.get_setting("cost_commission_min", 1.0))
    _ecr = float(data_store.get_setting("cost_etf_commission_rate", 0.0001))
    _ecmin = float(data_store.get_setting("cost_etf_commission_min", 0.2))
    _sr = float(data_store.get_setting("cost_stamp_tax_rate", 0.0005))
    _tr = float(data_store.get_setting("cost_transfer_fee_rate", 0.00001))
    _sl = float(data_store.get_setting("cost_slippage_rate", 0.001))

    _tc1, _tc2, _tc3 = st.columns(3)
    with _tc1:
        new_cr = st.number_input("股票佣金费率", value=_cr, min_value=0.0, max_value=0.01,
                                  step=0.000001, format="%.6f",
                                  help="默认 0.0001154 (万1.154), 双向收取")
        new_cmin = st.number_input("股票佣金最低(元)", value=_cmin, min_value=0.0, max_value=50.0,
                                    step=0.1, help="默认 1 元, 单笔佣金不足此值按此值收")
    with _tc2:
        new_ecr = st.number_input("ETF/LOF 佣金费率", value=_ecr, min_value=0.0, max_value=0.01,
                                   step=0.00001, format="%.5f",
                                   help="默认 0.0001 (万1), 双向收取")
        new_ecmin = st.number_input("ETF/LOF 佣金最低(元)", value=_ecmin, min_value=0.0, max_value=10.0,
                                     step=0.1, help="默认 0.2 元, 单笔佣金不足此值按此值收")
    with _tc3:
        new_sr = st.number_input("印花税率", value=_sr, min_value=0.0, max_value=0.01,
                                  step=0.0001, format="%.5f",
                                  help="默认 0.0005 (0.05%), 仅卖出; ETF/LOF 免征")
        new_tr = st.number_input("过户费率", value=_tr, min_value=0.0, max_value=0.001,
                                  step=0.00001, format="%.6f",
                                  help="默认 0.00001 (0.001%), 双向收取")
        new_sl = st.number_input("滑点率", value=_sl, min_value=0.0, max_value=0.05,
                                  step=0.0005, format="%.5f",
                                  help="默认 0.001 (0.1%), 单边滑点")

    # 保存 (任一变化)
    _cost_changed = any([
        new_cr != _cr, new_cmin != _cmin, new_ecr != _ecr, new_ecmin != _ecmin,
        new_sr != _sr, new_tr != _tr, new_sl != _sl,
    ])
    if _cost_changed:
        data_store.set_setting("cost_commission_rate", new_cr)
        data_store.set_setting("cost_commission_min", new_cmin)
        data_store.set_setting("cost_etf_commission_rate", new_ecr)
        data_store.set_setting("cost_etf_commission_min", new_ecmin)
        data_store.set_setting("cost_stamp_tax_rate", new_sr)
        data_store.set_setting("cost_transfer_fee_rate", new_tr)
        data_store.set_setting("cost_slippage_rate", new_sl)
        st.success("✅ 交易成本已保存, 回测将使用新参数")

    st.divider()
    st.subheader("🧱 撮合规则")
    st.caption("按板块识别涨跌停（主板 10% / 创业板·科创板 20% / 北交所 30%，ST 按日期分段），"
               "封板时买不进、跌停时卖不出，避免回测虚高。")
    _lf = bool(int(data_store.get_setting("limit_fill_enforce", 1)))
    _ls = bool(int(data_store.get_setting("limit_fill_strict_open", 1)))
    _lc1, _lc2 = st.columns(2)
    new_lf = _lc1.checkbox("涨跌停不可成交", value=_lf, key="set_limit_fill",
                           help="关闭后回到旧口径：T+1 开盘无条件成交（收益偏乐观）")
    new_ls = _lc2.checkbox("开盘触板即拦截", value=_ls, key="set_limit_strict",
                           disabled=not new_lf,
                           help="开启：开盘价触及涨/跌停即视为排队不成交；"
                                "关闭：仅拦一字板（与 tick-stock-panel 的 open_t+1 口径一致）")
    if (new_lf, new_ls) != (_lf, _ls):
        data_store.set_setting("limit_fill_enforce", int(new_lf))
        data_store.set_setting("limit_fill_strict_open", int(new_ls))
        st.success("✅ 撮合规则已保存, 回测缓存已失效")

    st.divider()
    st.subheader(t("bt_range"))
    st.caption("与回测页「⚙️ 回测设置」弹窗中的回测起点/终点同步，二者修改等效。")
    # 双向同步: 若别处（回测设置弹窗）改了日期, 先重置本控件的状态, 避免旧值反写覆盖
    _s_ts = pd.Timestamp(st.session_state["backtest_start"]).date()
    _e_ts = pd.Timestamp(st.session_state["backtest_end"]).date()
    _dr_cur = (str(_s_ts), str(_e_ts))
    if st.session_state.get("_dr_sig") != _dr_cur:
        st.session_state["date_range_picker"] = (_s_ts, _e_ts)
        st.session_state["_dr_sig"] = _dr_cur
    date_range = st.date_input(
        t("pick_range"),
        min_value=pd.Timestamp("2013-05-15").date(),
        max_value=datetime.now().date(),
        key="date_range_picker",
        help="最早 2013-05-15（境内首批跨境 ETF 上市起点）",
    )
    if isinstance(date_range, tuple) and len(date_range) == 2:
        _new = (str(date_range[0]), str(date_range[1]))
        if _new != _dr_cur:
            st.session_state["backtest_start"] = _new[0]
            st.session_state["backtest_end"] = _new[1]
            st.session_state["_dr_sig"] = _new

    # ---- 网络 / 代理 ----
    st.divider()
    st.subheader("🌐 网络 / 代理")
    cur_proxy = data_store.get_setting("http_proxy", "") or ""
    _mode_now = news_fetcher.get_proxy_mode()
    _mode_opts = ["auto", "always", "off"]
    _mode_label = {
        "auto": "🔄 自动（推荐）· 境内直连 / 仅境外走代理",
        "always": "🌍 全部走代理",
        "off": "⚪ 全部直连（不用代理）",
    }
    proxy_mode = st.radio(
        "代理模式", options=_mode_opts,
        format_func=lambda k: _mode_label[k],
        index=_mode_opts.index(_mode_now), horizontal=True, key="proxy_mode_input",
    )
    if proxy_mode != _mode_now:
        data_store.set_setting("proxy_mode", proxy_mode)
        st.success(f"代理模式已切换：{_mode_label[proxy_mode]}")
    st.caption(
        "自动模式下：东方财富/新浪/腾讯/同花顺/财联社等境内源（含 A 股行情与资讯）"
        "始终直连，不占用代理带宽；BBC/CNN/Reuters 等境外源才走代理。"
        "代理只作用于新闻抓取，内置行情与回测数据从不经过代理。"
    )
    _pc1, _pc2 = st.columns([5, 1])
    proxy_input = _pc1.text_input(
        "HTTP 代理 (仅在「自动」的境外源 或「全部走代理」时生效, 留空=直连)",
        value=cur_proxy, placeholder="http://192.168.1.100:7890",
        help="示例: http://127.0.0.1:7890 或 socks5://user:pass@proxy:1080",
        key="proxy_input",
    )
    if _pc2.button("测试连通", key="proxy_test"):
        try:
            from news_fetcher import proxy_alive, proxy_works
            _ok, _msg = proxy_alive(proxy_input, timeout=3.0)
            if not _ok:
                st.warning(f"⚠️ {_msg}")
            else:
                _ok2, _msg2 = proxy_works(proxy_input, timeout=6.0)
                st.success(_msg2) if _ok2 else st.warning(f"⚠️ {_msg2}")
        except Exception as e:
            st.warning(f"⚠️ 检测失败: {e}")
    if proxy_input != cur_proxy:
        data_store.set_setting("http_proxy", proxy_input.strip())
        try:
            from news_fetcher import proxy_works
            ok, msg = proxy_works(proxy_input.strip(), timeout=6.0)
        except Exception as e:
            ok, msg = True, f"代理已保存: {proxy_input or '(直连)'}（未能检测: {e}）"
        if ok:
            st.success(msg)
        else:
            st.warning(f"⚠️ {msg} —— 已保存但当前不可用，境外新闻会自动回退直连")

    # ---- 新闻源开关 ----
    st.divider()
    st.subheader("📰 新闻源管理")
    try:
        from news_fetcher import ALL_SOURCES, _load_enabled_sources, fetch_all_news
        enabled = _load_enabled_sources()

        st.caption("勾选启用的源, 点击「立即抓取」可测试。新增源只需在 news_fetcher.GLOBAL_RSS_SOURCES 添加一行。")

        # 国内源
        st.markdown("**🇨🇳 国内源**")
        dom_cols = st.columns(4)
        dom_keys = []
        for i, src in enumerate([s for s in ALL_SOURCES if s["type"].startswith("ak_")]):
            key = src["key"]
            val = dom_cols[i % 4].checkbox(
                src["name"], value=enabled.get(key, True),
                key=f"ns_{key}")
            dom_keys.append((key, val))

        # 全球源
        st.markdown("**🌍 全球 RSS 源**")
        gl_cols = st.columns(4)
        gl_keys = []
        for i, src in enumerate([s for s in ALL_SOURCES if s["url"]]):
            key = src["key"]
            val = gl_cols[i % 4].checkbox(
                f"{src['name']}", value=enabled.get(key, True),
                help=src["url"], key=f"ns_{key}")
            gl_keys.append((key, val))

        # 保存开关
        cfg = {k: v for k, v in dom_keys + gl_keys}
        import json as _json
        if _json.dumps(cfg, sort_keys=True) != _json.dumps(enabled, sort_keys=True):
            data_store.set_setting("news_sources", _json.dumps(cfg))
            st.success("新闻源开关已保存")

        # 立即抓取
        if st.button("🔄 立即抓取新闻", type="secondary"):
            from news_fetcher import proxy_alive
            _pok, _pmsg = proxy_alive()
            if not _pok:
                st.warning(f"⚠️ {_pmsg} —— 本次境外源将自动改直连抓取")
            with st.spinner("抓取中..."):
                counts = fetch_all_news(symbols=data_store.list_symbols()[:10],
                                        per_source_timeout=12)
            total = counts.pop("total", 0)
            good = {k: v for k, v in counts.items() if v > 0}
            bad = [k for k, v in counts.items() if v == 0]
            st.success(f"共 {total} 条 · 成功 {len(good)} 源 · 失败/空 {len(bad)} 源")
            if bad:
                st.caption(f"失败源: {', '.join(bad)} (若为境外源请检查代理配置)")
    except ImportError:
        st.caption("news_fetcher 模块不可用")
    except Exception as e:
        st.caption(f"新闻源加载失败: {e}")

    st.divider()
    st.subheader(t("param_preview"))
    pc1, pc2, pc3, pc4 = st.columns(4)
    pc1.metric(t("initial_capital"), fmt_money(st.session_state['initial_capital']))
    pc2.metric(t("hold_days"), f"{st.session_state['hold_days']}{t('tian')}")
    pc3.metric(t("top_n"), f"{st.session_state['top_n']}{t('zhi')} / ETF {st.session_state.get('etf_top_n', 2)}{t('zhi')}")
    pc4.metric(t("limit_up_pct"), f"{st.session_state['limit_up_pct']}%")
    st.caption(f"{t('dash_range')}: {st.session_state['backtest_start']} ~ {st.session_state['backtest_end']}")

    st.info("💡 修改参数后，切换到「量化大师」首页或「策略回测」页即可生效。"
            if lang() == "zh" else
            "💡 Changes take effect on the Home / Backtest page.")

    if st.button(t("restore_default"), type="secondary"):
        st.session_state.pop("lang_radio", None)
        for k, v in DEFAULTS.items():
            st.session_state[k] = v
        st.success("已恢复默认参数" if lang() == "zh" else "Defaults restored")
        st.rerun()


# --- 💾 数据管理 ---
elif page == "data":
    _render_top_nav("data", subtitle=t("data_sub"))

    # ---- 数据库概览 ----
    stats = data_store.db_stats()
    c1, c2, c3, c4 = st.columns(4)
    c1.metric("股票数", stats["symbols"])
    c2.metric("K线条数", f"{stats['bars']:,}")
    c3.metric("策略运行", stats["runs"])
    c4.metric("选股记录", stats["picks"])
    st.caption(f"数据范围: {stats['first_date']} ~ {stats['last_date']} · WAL 模式 · 容器重建不丢数据")

    st.divider()
    st.subheader("📦 数据资产状态")

    cov = data_store.coverage_stats("daily_bar")
    fst = data_store.fundamental_stats()
    rt = data_store.load_realtime_latest()
    rt_latest = max((v.get("ts") or "" for v in rt.values()), default="")
    tasks = data_store.task_list(limit=50)
    pending_n = sum(1 for t in tasks if t["status"] in ("pending", "running"))

    a1, a2, a3, a4 = st.columns(4)
    a1.metric("日线覆盖标的", f"{cov['symbols']:,}", delta=f"{stats['bars']:,} 条K线")
    a2.metric("财务覆盖标的", f"{fst['symbols']:,}",
              delta=f"最新报告期 {fst['latest_report'] or '-'}")
    a3.metric("实时快照标的", f"{len(rt):,}", delta=rt_latest or "尚无")
    a4.metric("数据任务", f"{len(tasks)}", delta=f"{pending_n} 待处理")

    # ETF 覆盖 (ETF 策略候选池, Worker 每日盘后自动同步清单并补缺口)
    etf = data_store.etf_stats()
    f1, f2 = st.columns(2)
    f1.metric("ETF 覆盖标的", f"{etf['symbols']:,}", delta=f"{etf['bars']:,} 条K线")
    f2.metric("ETF 数据区间", f"{etf['first_date']} ~ {etf['last_date']}")

    # ETF 增强数据 (华泰柏瑞数据源: 资金流/规模份额/两融/溢价)
    ex = data_store.etf_ext_stats()
    try:
        import htbr_source
        ok, why = htbr_source.available()
        qs = htbr_source.quota_status()
        quota_txt = f"今日已用 {qs['used']}/{qs['limit']}" if ok else why
    except Exception as e:
        quota_txt = f"数据源未就绪: {e}"
    g1, g2, g3, g4, g5 = st.columns(5)
    g1.metric("ETF 资金流天", f"{ex['flow_bars']:,}", delta=f"最新 {ex['flow_last']}")
    g2.metric("ETF 规模份额", f"{ex['capital_symbols']:,} 只",
              delta=f"{ex['capital_bars']:,} 条 / {ex['capital_last']}")
    g3.metric("ETF 行情增强", f"{ex['quote_symbols']:,} 只",
              delta=f"{ex['quote_bars']:,} 条 / {ex['quote_last']}")
    g4.metric("华泰柏瑞配额", quota_txt, delta=f"两融 {ex['margin_bars']:,} 条")
    g5.metric("沪市官方份额", f"{ex['share_symbols']:,} 只",
              delta=f"{ex['share_bars']:,} 条 / {ex['share_last']}")

    # ETF 跟踪指数估值 (蛋卷 PE/PB, 周频)
    iv = data_store.etf_index_val_stats()
    h1, h2 = st.columns(2)
    h1.metric("ETF 指数估值标的", f"{iv['symbols']:,}",
              delta=f"已映射 {iv['mapped_symbols']} 只")
    h2.metric("指数估值记录", f"{iv['rows']:,}",
              delta=f"最新 {iv['last_date']}（跟踪指数口径）")

    # ETF 份额折算校验告警 (启发式推断 vs 掘金权威 share_ratio, 只告警不改回测逻辑)
    _alert_cn = {"missed_by_heuristic": "启发式漏检", "extra_by_heuristic": "启发式多检",
                 "ratio_mismatch": "比例不符"}
    _alerts = data_store.gm_split_alert_list()
    with st.expander(f"⚠️ 份额折算校验告警（{len(_alerts)} 条）", expanded=bool(_alerts)):
        if not _alerts:
            st.caption("无告警：启发式折算推断与掘金权威 share_ratio 一致，或权威事件尚未同步")
        else:
            st.dataframe(
                pd.DataFrame([{"标的": a["symbol"], "日期": a["date"],
                               "类型": _alert_cn.get(a["kind"], a["kind"]),
                               "明细": a["detail"], "更新时间": a["updated_at"]}
                              for a in _alerts]),
                use_container_width=True, hide_index=True)
            st.caption("口径：启发式 = 单日涨跌幅超 ±25% 判为份额折算（_adjust_fund_splits）；"
                       "权威 = 掘金 share_ratio。漏检只统计事件日已有行情的大幅折算；"
                       "本表仅做校验告警，不改回测推断逻辑。")

    import data_manager
    req_lines = "\n".join(
        f"| {k} | {' + '.join(v['datasets'])} | {v.get('lookback_days', 250)} |"
        for k, v in data_manager.STRATEGY_REQUIREMENTS.items())

    # ---- 涨停研究数据补拉 (需求声明右侧窄栏短进度条; 读 NAS 研究库 zt_research.db) ----
    import sqlite3 as _sqlite3
    zt_db = next((p for p in (os.environ.get("ZT_DB_PATH"),
                              os.path.join("data", "zt_research", "zt_research.db"),
                              os.path.join("data", "zt_research.db"))
                  if p and os.path.exists(p)), None)
    zt_total = {"bars": 8777, "basic": 8777, "limits": 3866,
                "toplist": 5273, "forecast": 68, "express": 68, "suspend": 17}
    zt_cn = {"bars": "日线K线", "basic": "换手率/市值", "limits": "涨跌停价",
             "namechange": "名称变更", "toplist": "龙虎榜",
             "forecast": "业绩预告", "express": "业绩快报", "suspend": "停复牌"}

    def _read_zt_rows():
        """读取研究库进度小表; 库不存在或异常返回空"""
        if not zt_db:
            return []
        try:
            _zc = _sqlite3.connect(zt_db, timeout=10)
            rows = _zc.execute(
                "SELECT dataset, COUNT(*), MAX(day), MAX(updated_at) "
                "FROM zt_day_progress GROUP BY dataset").fetchall()
            _zc.close()
            return rows
        except Exception:
            return []

    def _zt_running(last_at):
        """进度是否仍在推进: 最近 10 分钟内有写入才算"补拉中", 否则视为已停止。
        仅凭 p<100% 判断会让停掉的任务永远显示进度条并触发页面无限轮询。"""
        try:
            return (datetime.now() - datetime.strptime(
                str(last_at), "%Y-%m-%d %H:%M:%S")).total_seconds() < 600
        except Exception:
            return False

    zt_rows = _read_zt_rows()
    lft, rgt = st.columns([3, 2])
    with lft:
        st.markdown(f"""
**策略数据需求声明**（策略需要什么数据，系统就补什么数据）

| 策略 | 数据集 | 回看天数 |
|---|---|---|
{req_lines}
""")
    with rgt:
        st.markdown("📡 **涨停研究补拉** (NAS 后台)")
        zt_ph = {}
        for ds, n, last_day, last_at in zt_rows:
            tot = zt_total.get(ds)
            cn = zt_cn.get(ds, ds)
            ph = st.empty()
            zt_ph[ds] = ph
            if tot:
                p = min(n / tot, 1.0)
                if p >= 1.0:
                    # 已补齐: 不渲染进度条, 避免"100% 进度条常驻"被误读为仍在下载
                    ph.caption(f"✅ {cn} 已完成 {n} 只 · 至 {last_day}")
                elif _zt_running(last_at):
                    ph.progress(p, text=f"🔄 {cn} {n}/{tot} ({p:.1%})")
                else:
                    ph.caption(f"⏸ {cn} {n}/{tot} ({p:.1%}) · 已停止 · 最后 {last_at}")
            else:
                ph.caption(f"✅ {cn} {n} 只 · 至 {last_day}")
        zt_foot = st.empty()
        if zt_rows:
            zt_foot.caption(f"最后更新 {max((r[3] or '') for r in zt_rows)} · 数据源 zt_research.db")
        else:
            zt_foot.caption("暂无补拉进度记录")

    # ---- 任务队列 ----
    st.divider()
    st.subheader("🧩 后台数据任务队列")

    dataset_cn = {"daily_bar": "日线K线", "fundamental": "财务季报", "realtime": "实时行情",
                  "etf": "ETF日线", "etf_extra": "ETF增强数据", "etf_index_val": "ETF指数估值"}
    active_tasks = [t for t in tasks if t["status"] in ("pending", "running")]
    if active_tasks:
        with st.container(border=True):
            for t in active_tasks[:3]:
                label = dataset_cn.get(t["dataset"], t["dataset"])
                try:
                    pct_val = float(str(t["progress"] or "0%").replace("%", "")) / 100
                except ValueError:
                    pct_val = 0.0
                detail = (t["message"] or "").strip()
                if t["status"] == "running":
                    st.progress(min(max(pct_val, 0.0), 1.0),
                                text=f"🔄 {label} · {t['progress']} · {detail}")
                else:
                    st.caption(f"⏳ {label} · 排队等待中 · {detail}")
    q1, q2 = st.columns([3, 1])
    with q2:
        if st.button("⚡ 立即补全缺失数据", use_container_width=True, type="primary"):
            n = 0
            try:
                # 去重: pending 与 running 都算「已有任务在做」, 避免重复入队
                active = [t for t in data_store.task_list(limit=50)
                          if t["status"] in ("pending", "running")]
                if not any(t["dataset"] == "daily_bar" for t in active):
                    p = data_manager.plan_bars(data_store.list_symbols(),
                                               "20200101", datetime.now().strftime("%Y%m%d"))
                    need = sorted({s for syms in p["plan"].values() for s in syms})
                    if need:
                        data_store.task_create("daily_bar",
                                               {"symbols": need, "start": "20200101",
                                                "end": datetime.now().strftime("%Y%m%d")},
                                               f"手动补全 {len(need)} 只标的")
                        n += 1
                    # ETF 清单差集: 让新上市 ETF 也进入补数计划
                    etf_syms = {s for s, _ in data_store.get_etf_codes()}
                    if etf_syms and not any(t["dataset"] == "etf" for t in active):
                        data_store.task_create("etf", {"start": "20200101"}, "ETF 清单同步")
                        n += 1
                # ETF 增强数据 (华泰柏瑞): 已有数据源与凭据时按需补一次
                try:
                    import htbr_source
                    if htbr_source.available()[0] and not any(
                            t["dataset"] == "etf_extra" for t in active):
                        data_store.task_create("etf_extra", {"top_n": 60, "days": 5},
                                               "ETF 增强数据同步")
                        n += 1
                except Exception:
                    pass
                # ETF 跟踪指数估值 (蛋卷 PE/PB): 缺失或超过 7 天未同步时补一次
                try:
                    if not any(t["dataset"] == "etf_index_val" for t in active):
                        iv = data_store.etf_index_val_stats()
                        stale = True
                        if iv["last_date"] not in ("-", None):
                            try:
                                age = (datetime.now() - datetime.strptime(
                                    iv["last_date"][:10], "%Y-%m-%d")).days
                                stale = age >= 7
                            except ValueError:
                                stale = True
                        if iv["symbols"] == 0 or stale:
                            data_store.task_create("etf_index_val", {}, "ETF 指数估值同步")
                            n += 1
                except Exception:
                    pass
                if fst["symbols"] < max(1, stats["symbols"]) * 0.5 \
                        and not any(t["dataset"] == "fundamental" for t in active):
                    data_store.task_create("fundamental", {"quarters": 4}, "财务季报回填")
                    n += 1
                st.success(f"已提交 {n} 个任务，Worker 会自动执行" if n else "没有检测到数据缺口")
                st.rerun()
            except Exception as e:
                st.error(f"提交失败: {e}")
    with q1:
        if tasks:
            df_task = pd.DataFrame(tasks)[["id", "dataset", "status", "progress", "message", "created_at"]]
            df_task.columns = ["ID", "数据集", "状态", "进度", "说明", "创建时间"]
            st.dataframe(df_task.head(15), use_container_width=True, hide_index=True,
                         height=_auto_height(min(len(df_task), 15), max_h=380))
        else:
            st.caption("暂无任务。Worker 会在交易日盘后自动补全，策略运行时也会自动提交缺口任务。")

    # ---- 手动下载 (折叠) ----
    with st.expander("⬇️ 手动下载（一般无需使用，后台已自动补全）"):
        dl_col1, dl_col2 = st.columns([1, 2])
        with dl_col1:
            n_stocks = st.selectbox("下载股票数量", ["样本200", "样本500", "样本1000", "全部A股(~5400)"], index=0)
            n_map = {"样本200": 200, "样本500": 500, "样本1000": 1000, "全部A股(~5400)": None}
            dl_start = st.text_input("开始日期", "20200101")
            dl_end = st.text_input("结束日期", datetime.now().strftime("%Y%m%d"))
            dl_btn = st.button("🚀 下载A股", type="primary", use_container_width=True)
            etf_btn = st.button("🧧 下载全部ETF", use_container_width=True)
            csv_btn = st.button("📥 导入本地CSV缓存", use_container_width=True)

        with dl_col2:
            if dl_btn:
                limit = n_map[n_stocks]
                codes = [c for c, _ in data_store.get_main_board_codes(limit=limit)]
                st.info(f"开始下载 {len(codes)} 只A股 (含主板/创业板/科创板, 排除ST)...")
                prog = st.progress(0.0, text="准备中...")
                log_area = st.empty()

                def cb(done, total, symbol, rows):
                    prog.progress(done / total, text=f"{done}/{total} · {symbol} (+{rows}条)")
                    if done % 100 == 0 or done == total:
                        log_area.caption(f"最近完成: {symbol} ({rows} 条)")

                result = data_store.download_batch(codes, dl_start, dl_end, workers=8, progress_cb=cb)
                prog.progress(1.0, text="完成!")
                st.success(f"✅ 下载完成: {result['done']} 只 · 共入库 {result['ok_rows']:,} 条K线")
                st.cache_data.clear()
                st.rerun()

            if etf_btn:
                etfs = [s for s, _ in data_store.get_etf_codes()]
                st.info(f"开始下载 {len(etfs)} 只场内ETF...")
                prog = st.progress(0.0, text="准备中...")

                def etf_cb(done, total, symbol, rows):
                    prog.progress(done / total, text=f"{done}/{total} · {symbol}")

                result = data_store.download_batch(
                    etfs, dl_start, dl_end, workers=6, progress_cb=etf_cb,
                    fetch_fn=lambda s: data_store.download_etf_one(s, dl_start, dl_end))
                prog.progress(1.0, text="完成!")
                st.success(f"✅ ETF下载完成: {result['done']} 只 · 入库 {result['ok_rows']:,} 条")
                st.cache_data.clear()
                st.rerun()

            if csv_btn:
                n = data_store.import_csv_cache()
                st.success(f"✅ 从 CSV 导入 {n} 只股票到 SQLite")
                st.cache_data.clear()
                st.rerun()

    st.divider()
    st.subheader("📋 下载日志 (最近20)")
    try:
        conn = data_store.get_conn()
        df_log = pd.read_sql(
            "SELECT symbol AS 股票, status AS 状态, rows AS 条数, "
            "first_date AS 起始, last_date AS 截止, updated_at AS 更新时间 "
            "FROM download_log ORDER BY updated_at DESC LIMIT 20", conn)
        conn.close()
        if not df_log.empty:
            st.dataframe(df_log, use_container_width=True, hide_index=True)
        else:
            st.caption("暂无下载记录")
    except Exception as e:
        st.caption(f"无日志: {e}")

    st.divider()
    st.subheader("📰 新闻资讯")

    news_col1, news_col2 = st.columns([1, 4])
    with news_col1:
        news_btn = st.button("🔄 立即抓取新闻", type="primary", use_container_width=True)
        kline_btn = st.button("📈 增量更新K线", use_container_width=True)

    with news_col2:
        if news_btn:
            with st.spinner("抓取新闻中..."):
                res = news_fetcher.fetch_all_news(symbols=data_store.list_symbols()[:10])
                st.success(f"抓取完成: 东方财富 {res['eastmoney']} / 百度 {res['baidu']} / 财联社 {res['cls']} 条")
                st.rerun()

        if kline_btn:
            with st.spinner("更新K线中..."):
                end = datetime.now().strftime("%Y%m%d")
                prog = st.progress(0.0, text="准备...")
                def cb(d, t, s, n):
                    prog.progress(d/t if t else 0, text=f"{d}/{t} {s} (+{n})")
                res = data_store.update_all_bars("20200101", end, workers=8, progress_cb=cb)
                prog.progress(1.0)
                st.success(f"更新完成: {res['done']} 只股票, 新增 {res['rows']} 条K线")
                st.cache_data.clear()
                st.rerun()

    news = news_fetcher.get_recent_news(30)
    if news:
        df_news = pd.DataFrame(news)
        df_news = df_news[["date", "source", "symbol", "title"]]
        df_news.columns = ["日期", "来源", "个股", "标题"]
        st.dataframe(df_news, use_container_width=True, hide_index=True,
                     height=_auto_height(len(df_news), max_h=400))
    else:
        st.caption("暂无新闻，点击「立即抓取新闻」")

    st.caption("💡 Worker 常驻: 交易日 15:35 后自动补当日K线 · 交易时段每 60 秒采样实时快照 · 周五刷新财务 · 新闻每 2 小时")

    st.divider()
    st.subheader("⏱️ 实时行情快照（模拟交易数据源）")
    if rt:
        rt_rows = []
        for sym, v in list(rt.items())[:200]:
            rt_rows.append({
                "代码": sym, "时间": v.get("ts"), "最新价": v.get("price"),
                "涨跌幅%": v.get("pct"), "换手%": v.get("turnover"),
                "成交额": v.get("amount"),
            })
        st.caption(f"共 {len(rt):,} 只标的 · 最新采集 {rt_latest} · 交易时段每 60 秒采样一次")
        st.dataframe(pd.DataFrame(rt_rows), use_container_width=True, hide_index=True,
                     height=_auto_height(len(rt_rows), max_h=360))
    else:
        st.caption("尚无实时快照。交易时段 (9:15-15:05) Worker 会自动采集，无需手动操作。")

    st.divider()
    st.subheader("🧱 数据库分层设计")
    st.markdown("""
| 层 | 表 | 用途 |
|---|---|---|
| **行情历史** | `daily_bar` | 日线行情(前复权), 回测引擎的数据源 |
| **覆盖索引** | `data_coverage` | 每个标的已同步的区间, 只补缺口不重复下载 |
| **基本面** | `fundamental` | 季报: 营收/净利同比、ROE、毛利率、负债率、行业、PE/PB/市值 |
| **实时** | `realtime_quote` | 交易时段快照, 供模拟交易撮合 |
| **调度** | `data_task` | 策略提交的数据需求队列, Worker 消费执行 |
| **策略** | `strategy_run` / `pick_record` | 回测参数绩效 / 选股跟踪 |
| **资讯面** | `news` | 新闻/公告 + 多源去重 |
| **缓存** | `backtest_cache` | 回测中间缓存, 数据指纹变化自动失效 |
| **回测结果** | `backtest_result` | 按「策略+参数」保存最近一次结果(含成交/持仓), 参数不变时页面直接回显 |
| **ETF 估值** | `etf_index_map` / `etf_index_val` | ETF→跟踪指数映射 + 蛋卷 PE/PB 周频历史(跟踪指数口径) |

> 数据流: 策略声明需求 → `data_task` 入队 → Worker 按覆盖索引补缺口 → 落库 → 回测/选股读取。
    """)

    st.divider()
    st.subheader("🛠️ 危险操作")
    if st.button("🗑️ 清空全部数据", type="secondary"):
        import shutil
        shutil.rmtree(data_store.DATA_DIR, ignore_errors=True)
        data_store.init_db()
        st.success("✅ 数据库已清空重建")
        st.cache_data.clear()
        st.rerun()

    # ---- 涨停补拉进度原位刷新 (只更新右侧占位符, 不整页重跑, 避免全页渐变闪烁) ----
    #     放在页面末尾: 页面已完整渲染, 循环仅原地更新进度占位符, 每2秒一次;
    #     全部数据集补完后自动退出循环, 页面恢复完全静态。
    if zt_rows:
        while True:
            rows_now = _read_zt_rows()
            now_map = {r[0]: r for r in rows_now}
            any_running = False
            for ds, ph in zt_ph.items():
                if ds not in now_map:
                    continue
                _, n, last_day, last_at = now_map[ds]
                tot = zt_total.get(ds)
                if not tot:
                    ph.caption(f"✅ {zt_cn.get(ds, ds)} {n} 只 · 至 {last_day}")
                    continue
                p = min(n / tot, 1.0)
                if p >= 1.0:
                    # 补齐后把进度条替换为一行文字, 页面不残留"100% 却像在跑"的进度条
                    ph.caption(f"✅ {zt_cn.get(ds, ds)} 已完成 {n} 只 · 至 {last_day}")
                    continue
                if _zt_running(last_at):
                    ph.progress(p, text=f"🔄 {zt_cn.get(ds, ds)} {n}/{tot} ({p:.1%})")
                    any_running = True
                else:
                    # 进度长时间无更新 = 补拉已停止: 收起进度条, 避免页面每 2 秒无限轮询
                    ph.caption(f"⏸ {zt_cn.get(ds, ds)} {n}/{tot} ({p:.1%}) · "
                               f"已停止 · 最后 {last_at}")
            if rows_now:
                zt_foot.caption(
                    f"最后更新 {max((r[3] or '') for r in rows_now)} · 数据源 zt_research.db")
            if not any_running:
                break
            time.sleep(2)


# --- ❓ 帮助 ---
elif page == "help":
    _render_top_nav("help", subtitle=t("help_sub"))

    # 导航结构说明
    st.subheader("🧭 导航结构")
    st.markdown("""
侧边栏采用**一级菜单 + 二级菜单**结构（参考「量化大师」App）：

| 一级菜单 | 二级菜单 | 说明 |
|---|---|---|
| 🏠 **量化大师** | — | 首页：全球市场、资讯摘要、快捷入口、策略绩效概览 |
| 📊 **量化策略** | 🔬 策略回测 / 🎯 今日选股 / 💼 投资组合 | 策略研究与模拟交易 |
| 📰 **资讯** | — | 多源聚合新闻 |
| ⋯ **更多** | ⚙️ 参数设置 / 💾 数据管理 / ❓ 帮助 | 系统配置与运维 |
    """)

    st.divider()
    st.subheader("🚀 三分钟上手")
    st.markdown("""
| 步骤 | 操作 | 说明 |
|:---:|---|---|
| 1 | 等待数据就绪 | 容器启动后 Worker 自动自举全部A股 + ETF 日线（库为空时全量，之后只补缺口） |
| 2 | **🏠 量化大师** | 首页看全球市场实时行情、Top 资讯摘要，通过快捷入口直达各功能 |
| 3 | **🔬 策略回测** | 选定策略跑详细回测：资金曲线、交易明细、交易日历 |
| 4 | **🎯 今日选股** | 基于最新交易日因子，输出涨停潜力 Top 15，自动入库 |
| 5 | **💼 投资组合** | 以最新选股为基准模拟建仓，跟踪浮盈浮亏 |
| 6 | **⚙️ 参数设置** | 调整初始资金/持有天数/回测区间，实时生效 |
    """)

    st.divider()
    st.subheader("📖 功能页说明")
    hc1, hc2, hc3 = st.columns(3)
    with hc1:
        st.markdown('<div class="help-card"><h4>🏠 量化大师</h4><p>首页聚合全球主要经济体（中国/美洲/欧洲/亚太/商品/汇率/加密）实时行情与涨跌，带国旗图标与红绿箭头，并支持在世界地图上点击区域筛选；Top 资讯以可展开摘要呈现；顶部快捷入口直达选股/回测/组合等模块；策略绩效概览可折叠查看。</p></div>', unsafe_allow_html=True)
    with hc2:
        st.markdown('<div class="help-card"><h4>🔬 策略回测</h4><p>可微调单个策略的专属参数（如市值上限、换手率阈值）。回测完成后展示逐笔交易明细和按月交易日历——红=涨停命中日、橙=有交易、蓝=选股日。</p></div>', unsafe_allow_html=True)
    with hc3:
        st.markdown('<div class="help-card"><h4>🎯 今日选股</h4><p>用最近交易日数据跑一遍选股因子，输出最看好的 Top 15。每次选股自动写入 pick_record 表，供投资组合页跟踪胜率。</p></div>', unsafe_allow_html=True)

    hc4, hc5 = st.columns(2)
    with hc4:
        st.markdown('<div class="help-card"><h4>💼 投资组合</h4><p>以最新一次选股结果作为模拟持仓，等权分配资金（100 股取整），用库内最新收盘价计算浮盈浮亏。未计手续费/滑点，仅供研究。</p></div>', unsafe_allow_html=True)
    with hc5:
        st.markdown('<div class="help-card"><h4>🌍 全球市场</h4><p>首页自动抓取上证/深证/创业板/沪深300/道琼斯/纳斯达克/标普500/德国DAX/英国富时100/法国CAC40/日经225/韩国KOSPI/澳洲标普200/恒生指数/恒生科技/黄金/原油/美元人民币/比特币等 19 个标的，指数与商品 2 秒刷新（东财）、比特币 5 秒刷新（OKX），服务端另有 10 分钟缓存兜底，单源失败不影响整体；世界地图可点区域筛选，正在交易的市场会闪烁提示（北京时间）。</p></div>', unsafe_allow_html=True)

    st.divider()
    st.subheader("🧠 策略原理")
    with st.expander("🧭 核心原则：低买高卖（所有策略必须遵守）", expanded=True):
        st.markdown("""
**仓位管理维持目标仓位占比（默认 75%）基本稳定，通过「跌了补、涨了卖」实现：**

| 场景 | 正确动作 |
|---|---|
| 价格较上次成交价**跌 ≥ 4%** | 买入补足到目标权重（摊低成本） |
| 价格较上次成交价**涨 ≥ 4%** | 卖出超出部分（兑现盈利） |
| 权重偏离 **≥ 5%** | 卖高买低，回到等权 |
| 小偏离 / 碎单 | **不交易**（成交额 < max(3000 元, 持仓 0.5%) 跳过） |

关键认知：75% 仓位下标的涨 4%，权重只变化约 +0.8%。因此**价格触发（4%）是主触发，权重偏离（5%）只是补充**；只用权重阈值会导致标的涨 20% 以上才调仓，长期"坐过山车"。

任何策略逻辑若与该原则冲突（追涨选品、下跌止损与补仓方向相反、排名换股追涨杀跌等），必须先登记冲突并讨论后再修改。
        """)
    with st.expander("💎 小市值轮动·戴维斯双击（基本面增强）", expanded=True):
        st.markdown("""
**戴维斯双击** = 盈利(EPS)提升 × 估值(PE)扩张，两者同时发生带来股价戴维斯双击。

- **高成长（第一击）** — 净利同比 > 20% 且营收同比 > 10%
- **低估值（第二击）** — 0 < PE_TTM < 所属行业中位 PE（有估值修复空间）
- **财务健康** — 资产负债率 < 70%，避免高杠杆暴雷
- **行业竞争力** — ROE 高于所属行业中位数
- **小市值弹性** — 市值上限默认 30 亿
- **趋势确认** — 20日涨幅 > 5%、站上 MA20/MA60、换手 3-20%、不缩量

财务数据按**公告日**取用（ann_date ≤ 回测日），避免未来函数；某日无可用财报时自动退化为纯动量选股。
        """)
    with st.expander("🏆 动量+均线+小市值（回测最优，推荐）"):
        st.markdown("""
- **20日涨幅 > 5%** — 已经有上涨趋势（动量启动）
- **价格在 MA20 上方** — 均线确认趋势有效
- **市值 < 200亿** — 保持弹性
- **换手率 1-15%** — 有人气但不过热

关键教训：**命中率 ≠ 赚钱**，这层的价值在于"涨停后不容易跌回去"。实际收益/回撤请以本页回测结果为准（随参数与区间变化）。
        """)
    with st.expander("小市值+高换手"):
        st.markdown("""
- **市值 < 100亿** — 极致小盘
- **换手率 > 3%** — 资金活跃

涨停命中率不低（17%），但回测亏钱（-16%）：选出的多是散户情绪票，追高后跌回去。
保留它作为对照组，警示"容易涨停"和"能赚钱"是两回事。
        """)
    with st.expander("📉 随机对照"):
        st.markdown("随机买入同数量股票作为基准线（命中率约 7%）。任何策略都必须显著跑赢它才有意义。")
    with st.expander("📈 ETF 轮动策略（动量选品 + 周K MA30 趋势）"):
        st.markdown("""
**选品**（每日/每周检查，按动量排序取前 N）
- 流动性：近 20 日日均成交额 ≥ 门槛；数据长度 ≥ 120 根 K 线
- 趋势：周K MA30 向上
- 优质标的过滤：近 250 日最大回撤 < 30%、站上 MA60 且 MA60 上行、近 20/60 日涨幅非负
- 溢价/资金流：可选过滤，数据缺失视为无信号

**建仓确认（过滤草率建仓，2026-11-22 新增·四重门槛）**
- 周K MA30 连续上升 ≥ N 周（界面「建仓确认(周)」，默认 2）
- 最近 2 个**已完成周**均为阳线（周收盘 > 周开盘）
- **长期趋势向上**：价格站上最长可用周均线（优先周 MA120，不足 120 周降级到周 MA60），且周 MA30 在长均线之上——过滤下跌趋势中的死猫反弹
- 当前价相对周 MA30 溢价 ≤ 10%（不追高）
- 四道门槛任一不满足则不建仓；只拦买入，不延迟存量持仓的调仓与清仓；数据不足时放行

**持仓数与补位（2026-11-22 修订）**
- 设置里的「持仓数」= 目标仓位数（如 1 就始终持有 1 个仓位）；界面已取消「标的列表」，全部标的来自当日标的池
- 持仓被清仓后，**当日**即按当日排名补位买入排名第一的标的，不会留空仓（仅当无标的通过选品+建仓确认时才防御性空仓）

**持仓与调仓（2026-11-23 修订）**
- 按排名换出：持仓跌出 `持仓数+排名缓冲` 名即换出，与股票一致；周K MA30 走弱同步清仓，先触发者为准
- 下跌 ≥ 4% 补仓；权重偏离 ≥ 5% 再平衡；**上涨不因 +4% 削赢**，让强势 ETF 利润奔跑
- 碎单不交易；严格先卖后买（09:30 卖、09:31 买）

**卖出**：周K MA30 走弱 / 绝对动量转弱 / 全市场资金流风控
        """)

    st.divider()
    st.subheader("❔ 常见问题")
    faqs = {
        "页面显示'数据库正在初始化'？": "Worker 正在后台自动下载 200 只股票，约 1-2 分钟。可到「💾 数据管理」页看下载日志，完成后刷新页面即可。",
        "数据多久更新一次？": f"每个交易日 {CLOSE_TIME_DISPLAY} 后自动补全当日K线；交易时段每 60 秒采集实时快照；每周五刷新财务季报；策略运行时还会自动提交缺失数据任务。",
        "回测结果可信吗？": "回测基于真实历史日线（前复权），采用事件驱动架构（行情→信号→订单→成交→持仓），T+1 开盘集合竞价成交（选股日收盘后产生信号，次一交易日 09:30 执行，消除前视偏差）。成本模型采用 A 股真实费率：佣金万2.5（双向、最低5元）、印花税卖出0.1%、过户费0.001%（双向）、滑点0.1%（买卖各单边）、冲击成本（订单占当日成交额>5%时按ratio^1.5计提）。涨跌停无法成交等极端约束仍未完全模拟，结果仅供研究，不构成投资建议。",
        "新闻源有失败怎么办？": "三个新闻源独立容错，单源失败不影响整体。东方财富个股新闻偶尔限流、财联社接口偶有变更，可在数据管理页重试。",
        "怎么改盘后补全时间？": "编辑 docker-compose.yml 中 CLOSE_HOUR / CLOSE_MINUTE（默认 15:35），然后 docker compose up -d 重建。",
        "策略需要什么数据？": "每个策略在 data_manager.STRATEGY_REQUIREMENTS 中声明数据集与回看天数。例如「小市值轮动·戴维斯双击」需要日线 + 财务季报（成长/估值/负债/ROE/行业），系统按需自动补全。",
        "财务数据怎么避免未来函数？": "回测时只使用公告日（ann_date）早于当前回测日期的财报，确保不会用到当时还没披露的业绩。",
        "换仓频率是什么逻辑？": "每周一（或首个交易日）收盘后选股，次一交易日 09:30 开盘换仓；持有满 hold_days 个交易日到期次日开盘卖出；中途涨停按 limit_up_pct 阈值识别后次日开盘止盈卖出。所有交易以开盘价加减 0.1% 滑点成交，并按 A 股真实费率扣除佣金/印花税/过户费。",
    }
    for q, a in faqs.items():
        with st.expander(q):
            st.markdown(a)

    st.divider()
    st.subheader("⚠️ 免责声明")
    st.warning("本系统仅用于量化研究与学习交流。股市有风险，历史回测不代表未来收益，据此实盘操作盈亏自负。")

st.divider()
st.caption("🔬 数据来自 akshare (新浪财经) · 仅供研究参考，不构成投资建议")

# 末尾统一落库: 参数被修改后自动记住最近一次设置
_persist_bt_settings()
