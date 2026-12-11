"""页面: home (拆分自 streamlit_app.py, 块内容逐字搬运)"""
from ui import *   # noqa


def render():
    # 会话参数 (拆分自原 app 顶层读取, 键名不变)
    initial_capital = st.session_state["initial_capital"]
    hold_days = st.session_state["hold_days"]
    top_n = st.session_state["top_n"]
    limit_up_pct = st.session_state["limit_up_pct"]
    backtest_start = pd.Timestamp(st.session_state["backtest_start"])
    backtest_end = pd.Timestamp(st.session_state["backtest_end"])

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
        if results:
            col_perf = st.columns(len(results))
        else:
            col_perf = []          # 无已保存回测结果时不能 st.columns(0), 否则整页崩溃
        for i, (name, r) in enumerate(results.items()):
            # calc_performance 在曲线点数 < 2 时返回空 dict, 取值必须走 .get 兜底
            p = r.get("performance") or {}
            with col_perf[i]:
                st.markdown(f"**{name}**")
                m1, m2 = st.columns(2)
                m1.metric(t("total_return"), f"{p.get('total_return', 0):+.1f}%")
                m2.metric("CAGR", f"{p.get('cagr', 0):+.1f}%")
                m3, m4 = st.columns(2)
                m3.metric(t("max_drawdown"), f"{p.get('max_drawdown', 0):.1f}%")
                m4.metric(t("sharpe"), f"{p.get('sharpe', 0):.2f}")
                m5, m6 = st.columns(2)
                m5.metric(t("final_value"), fmt_money(p.get('final_value', 0)))
                m6.metric(t("hit_rate"), f"{p.get('hit_rate', 0):.1f}%")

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
