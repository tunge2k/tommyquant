"""页面: picks (拆分自 streamlit_app.py, 块内容逐字搬运)"""
from ui import *   # noqa


def render():
    # 会话参数 (拆分自原 app 顶层读取, 键名不变)
    initial_capital = st.session_state["initial_capital"]
    hold_days = st.session_state["hold_days"]
    top_n = st.session_state["top_n"]
    limit_up_pct = st.session_state["limit_up_pct"]
    backtest_start = pd.Timestamp(st.session_state["backtest_start"])
    backtest_end = pd.Timestamp(st.session_state["backtest_end"])

    _render_top_nav("picks", subtitle=t("picks_sub"))
    feat_data = require_data()

    # 今日选股 7 策略: 前 4 个走 STRATEGIES 函数表, 后 3 个走 pick_adapters 适配层
    _pick_strategies = list(PICK_STRATEGIES)
    if st.session_state.get("today_strategy") not in _pick_strategies:
        st.session_state["today_strategy"] = _pick_strategies[0]
    strategy_choice = st.selectbox("选择选股策略", _pick_strategies, index=0, key="today_strategy")
    _is_etf = (strategy_choice in PICK_ETF_STRATEGIES)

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

    # issue #32: ML 模型终判状态(生产 meta 可审计) + 模拟交易口径注记
    # 放在筛选之前渲染: ML 全市场打分可能较慢, 状态行必须首屏可见
    if strategy_choice == "ML涨停概率":
        from engine.pick_adapters import ml_data_health, ml_judge_status
        _ms = ml_judge_status()
        _msg = (f"模型终判状态: {_ms['judge_text']} · 晋升来源: {_ms['promote_source']} · "
                f"冠军文件: {_ms['champion_file']} · 导出时间: {_ms['exported_at']}")
        if _ms["promote_source"] == "manual_override" or not _ms["final_judge"]:
            st.warning("⚠️ " + _msg + "（未经自动终判，仅作研究参考）")
        else:
            st.caption("🏷 " + _msg)
        # issue #34: 数据健康行 —— 换手/市值覆盖率 + 训练源一致性校验
        _dh = ml_data_health()
        _parts = []
        if _dh["turn_cov"] is not None:
            _parts.append(f"换手/股本覆盖 {_dh['turn_cov']:.2%}（最近250交易日，"
                          f"{str(_dh['repair_at'])[:10]} 回填）")
        else:
            _parts.append("换手/股本覆盖 未记录")
        if _dh["consistency"] is not None:
            _parts.append(("训练源一致性 通过" if _dh["consistency"] else "训练源一致性 ✗未通过")
                          + f"（{str(_dh['consistency_at'])[:16]} 校验）")
        else:
            _parts.append("训练源一致性 未记录")
        if _dh["consistency"] is False or (_dh["turn_cov"] or 0) < 0.99:
            st.warning("⚠️ 数据健康: " + " · ".join(_parts))
        else:
            st.caption("🩺 数据健康: " + " · ".join(_parts))
    st.caption("ℹ️ 口径注记: 模拟交易默认策略不含 ML策略，其净值不验证 ML 模型。")

    with st.spinner("🔍 筛选中..."):
        # 后 3 个策略: 适配层返回已按策略优先级排好的候选, facade 只保序不重排
        if strategy_choice == "ML涨停概率":
            from engine.pick_adapters import ml_pick_codes
            picks = get_today_picks(feat_data, selected=ml_pick_codes(feat_data, 15), top_n=15)
        elif strategy_choice == "ETF调仓策略":
            from engine.pick_adapters import rebalance_rank
            picks = get_today_picks(feat_data, selected=rebalance_rank(feat_data, 15), top_n=15)
        elif strategy_choice == "ETF网格策略":
            from engine.pick_adapters import grid_rank
            picks = get_today_picks(feat_data, selected=grid_rank(feat_data, 15), top_n=15)
        else:
            picks = get_today_picks(feat_data, STRATEGIES[strategy_choice],
                                    strategy_params=_pick_params, top_n=15)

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
        st.caption("ℹ️ 口径: 流通市值 = 收盘价 × 流通股本；换手 = 成交量 / 流通股本；"
                   "PE 为 TTM，亏损/无数据显示 —")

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
            display.columns = ["代码", "收盘", "5日涨幅%", "20日涨幅%", "换手%", "流通市值(亿)",
                              "MA20上方", "量能放大", "行业", "PE", "净利同比%", "ROE%"]
            _fmt_cols = ["5日涨幅%", "20日涨幅%", "换手%", "PE", "净利同比%", "ROE%"]
            display["流通市值(亿)"] = display["流通市值(亿)"].round(1)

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
                    "cap": _num(_r["流通市值(亿)"]), "pe": _num(_r["PE"]),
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
                st.subheader("📊 流通市值分布")
                fig_cap = go.Figure(go.Bar(
                    x=display["代码"], y=display["流通市值(亿)"],
                    marker_color="#3b82f6",
                ))
                fig_cap.update_layout(paper_bgcolor="#141430", plot_bgcolor="#141430",
                                      height=300, margin=dict(l=0, r=20, t=20, b=0),
                                      font=dict(color="#f5f8ff"))
                st.plotly_chart(fig_cap, width="stretch", config={"scrollZoom": True})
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
                st.plotly_chart(fig_ret, width="stretch", config={"scrollZoom": True})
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
            st.plotly_chart(fig_ret, width="stretch", config={"scrollZoom": True})


# --- 💼 投资组合 (模拟交易) ---
