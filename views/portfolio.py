"""页面: portfolio (拆分自 streamlit_app.py, 块内容逐字搬运)"""
from ui import *   # noqa


def render():
    # 会话参数 (拆分自原 app 顶层读取, 键名不变)
    initial_capital = st.session_state["initial_capital"]
    hold_days = st.session_state["hold_days"]
    top_n = st.session_state["top_n"]
    limit_up_pct = st.session_state["limit_up_pct"]
    backtest_start = pd.Timestamp(st.session_state["backtest_start"])
    backtest_end = pd.Timestamp(st.session_state["backtest_end"])

    _render_top_nav("portfolio",
                    subtitle="模拟交易 · 按策略自动运行 · 继承交易费率 · 逐笔记录成交")
    # issue #32: 静态口径注记 —— 模拟盘净值不能用来验证 ML 模型
    st.caption("ℹ️ 口径注记: 模拟交易默认策略不含 ML策略，其净值不验证 ML 模型。")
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

        if st.button("🚀 创建模拟账户", type="primary", width="stretch"):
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
                    if st.button("确认删除", key=f"paper_del_{_aid}", width="stretch"):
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
                st.dataframe(_tdf, width="stretch", hide_index=True,
                             height=_auto_height(len(_tdf), max_h=420))
            else:
                st.caption("暂无成交记录")


# --- 🧪 ML 训练监控 (walk-forward 年度 OOS · 进度可观察) ---  issue #23 P1
