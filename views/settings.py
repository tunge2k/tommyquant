"""页面: settings (拆分自 streamlit_app.py, 块内容逐字搬运)"""
from ui import *   # noqa


def render():
    # 会话参数 (拆分自原 app 顶层读取, 键名不变)
    initial_capital = st.session_state["initial_capital"]
    hold_days = st.session_state["hold_days"]
    top_n = st.session_state["top_n"]
    limit_up_pct = st.session_state["limit_up_pct"]
    backtest_start = pd.Timestamp(st.session_state["backtest_start"])
    backtest_end = pd.Timestamp(st.session_state["backtest_end"])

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

    # 读取当前值 (issue #23 P2.1: 兜底默认对齐 app_settings 真实值 万9)
    _cr = float(data_store.get_setting("cost_commission_rate", 0.0009))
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
                                  help="默认 0.0009 (万9, 与 app_settings 真实值一致), 双向收取")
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
