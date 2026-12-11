"""页面: backtest (拆分自 streamlit_app.py, 块内容逐字搬运)"""
from ui import *   # noqa


def render():
    # 会话参数 (拆分自原 app 顶层读取, 键名不变)
    initial_capital = st.session_state["initial_capital"]
    hold_days = st.session_state["hold_days"]
    top_n = st.session_state["top_n"]
    limit_up_pct = st.session_state["limit_up_pct"]
    backtest_start = pd.Timestamp(st.session_state["backtest_start"])
    backtest_end = pd.Timestamp(st.session_state["backtest_end"])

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
