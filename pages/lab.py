"""页面: lab (拆分自 streamlit_app.py, 块内容逐字搬运)"""
from ui import *   # noqa


def render():
    # 会话参数 (拆分自原 app 顶层读取, 键名不变)
    initial_capital = st.session_state["initial_capital"]
    hold_days = st.session_state["hold_days"]
    top_n = st.session_state["top_n"]
    limit_up_pct = st.session_state["limit_up_pct"]
    backtest_start = pd.Timestamp(st.session_state["backtest_start"])
    backtest_end = pd.Timestamp(st.session_state["backtest_end"])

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
