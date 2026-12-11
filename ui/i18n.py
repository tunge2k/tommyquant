"""i18n: 文案表 + 翻译函数 + 页面导航常量 (拆分自 streamlit_app.py)"""
import streamlit as st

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

