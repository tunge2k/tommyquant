"""页面: data (拆分自 streamlit_app.py, 块内容逐字搬运)"""
from ui import *   # noqa


def render():
    # 会话参数 (拆分自原 app 顶层读取, 键名不变)
    initial_capital = st.session_state["initial_capital"]
    hold_days = st.session_state["hold_days"]
    top_n = st.session_state["top_n"]
    limit_up_pct = st.session_state["limit_up_pct"]
    backtest_start = pd.Timestamp(st.session_state["backtest_start"])
    backtest_end = pd.Timestamp(st.session_state["backtest_end"])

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
    # issue #41: 溢价率依赖单位净值历史, 覆盖未达 90% 前显式标注「仅部分可得」
    _nav_rate = ex.get("nav_rate") or 0.0
    if _nav_rate < 0.9:
        st.caption(f"⚠️ 溢价率仅部分可得：单位净值历史覆盖 {_nav_rate:.1%}，"
                   f"缺失日期无溢价率因子（策略侧不静默、按缺因子处理不拦截）。"
                   f"补完后此提示自动消失。")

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
                width="stretch", hide_index=True)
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
            for _task in active_tasks[:3]:
                label = dataset_cn.get(_task["dataset"], _task["dataset"])
                try:
                    pct_val = float(str(_task["progress"] or "0%").replace("%", "")) / 100
                except ValueError:
                    pct_val = 0.0
                detail = (_task["message"] or "").strip()
                if _task["status"] == "running":
                    st.progress(min(max(pct_val, 0.0), 1.0),
                                text=f"🔄 {label} · {_task['progress']} · {detail}")
                else:
                    st.caption(f"⏳ {label} · 排队等待中 · {detail}")
    q1, q2 = st.columns([3, 1])
    with q2:
        if st.button("⚡ 立即补全缺失数据", width="stretch", type="primary"):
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
            st.dataframe(df_task.head(15), width="stretch", hide_index=True,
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
            dl_btn = st.button("🚀 下载A股", type="primary", width="stretch")
            etf_btn = st.button("🧧 下载全部ETF", width="stretch")
            csv_btn = st.button("📥 导入本地CSV缓存", width="stretch")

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
            st.dataframe(df_log, width="stretch", hide_index=True)
        else:
            st.caption("暂无下载记录")
    except Exception as e:
        st.caption(f"无日志: {e}")

    st.divider()
    st.subheader("📰 新闻资讯")

    news_col1, news_col2 = st.columns([1, 4])
    with news_col1:
        news_btn = st.button("🔄 立即抓取新闻", type="primary", width="stretch")
        kline_btn = st.button("📈 增量更新K线", width="stretch")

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
        st.dataframe(df_news, width="stretch", hide_index=True,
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
        st.dataframe(pd.DataFrame(rt_rows), width="stretch", hide_index=True,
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
| **基本面(研究库)** | `fundamental_ext` / `fundamental_audit`（`zt_research.db`） | 季报 PIT 修正版全量（35 列, 主键含 ann_date/update_flag, 同报告期多版本并存）+ 审计意见, ML 特征研究用; 生产库 `fundamental` 仍为 10 字段口径 |

> 数据流: 策略声明需求 → `data_task` 入队 → Worker 按覆盖索引补缺口 → 落库 → 回测/选股读取。

**三库职责边界**（issue #40 P2 确认）:

| 库 | 路径 | 职责 |
|---|---|---|
| 生产库 | `data/stock.db` | 引擎/回测/选股/模拟盘运行的唯一事实源 |
| 研究库 | `data/zt_research/zt_research.db` | 涨停事件研究的全市场底座（行情/基本面/龙虎榜/名称变更）, 生产库的**上游供应商** |
| ML 产物 | `data/zt_research/ml_tb_*.parquet|json` | ML 训练数据集与实验记录, 由研究库构建 |

**TA 口径**（issue #40 P2 确认）: 研究库行情统一**前复权**（Tushare qfq + 停牌填充剔除）,
ML 标签与特征全部基于前复权价; 生产库 `daily_bar` 同为前复权。两库同源（Tushare）,
研究库滞后 >2 交易日会在 ML 侧触发数据陈旧告警（zt_ml_auto 数据缺口判断）。

**P2 项确认结论**: ① `news.sentiment` 全 NULL 为设计现状（未接情感模型, 列保留）;
② 模拟盘账户持久化于生产库, 无独立 paper 库需求; ③ 停牌时段由行情源天然空缺表达,
无需独立停牌表。三项均非缺陷, 无需改动。
    """)

    st.divider()
    _render_ro_viewer()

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


# ==================== issue #40: 临时只读查库窗口 (验收后删除) ====================
# 背景: 数据链路排错时无法直接进 NAS 容器查库, 补一个页面级查库入口。
# 安全边界: 库路径/表名均为下方硬编码白名单; 连接层 sqlite uri mode=ro;
#           仅执行参数化 SELECT/COUNT, 无任何自由 SQL 输入框; 不提供导出。
_RO_DB_WHITELIST = {
    "生产库 stock.db": None,          # None → db.DB_PATH 运行时取
    "研究库 zt_research.db": "/app/data/zt_research/zt_research.db",
}
_RO_TABLES = {
    "生产库 stock.db": ["daily_bar", "fundamental", "realtime_quote", "pick_cache",
                        "pick_record", "news", "etf_share_daily", "stock_info"],
    "研究库 zt_research.db": ["zt_daily_bar", "zt_daily_basic", "zt_limit_up_events",
                              "zt_toplist", "zt_namechange", "zt_stock_basic",
                              "zt_adj_factor", "zt_suspend_d",
                              "fundamental_ext", "fundamental_audit"],
}
_RO_PAGE = 50


def _render_ro_viewer():
    import os as _os
    import db as _db
    st.subheader("🔍 临时只读查库窗口")
    st.caption("issue #40 调试工具: 选库选表看行数/列非空率/日期范围/翻页预览。"
               "库与表均为硬编码白名单, 连接只读 (mode=ro), 无自由 SQL, 不提供导出。"
               "**验收后删除本节。**")
    db_name = st.selectbox("数据库", list(_RO_TABLES.keys()), key="ro_db")
    path = _RO_DB_WHITELIST[db_name] or _db.DB_PATH
    if not _os.path.exists(path):
        st.warning(f"库文件不存在: {path}")
        return
    tables = [t for t in _RO_TABLES[db_name]
              if _ro_table_exists(path, t)]
    if not tables:
        st.info("白名单内没有该库实际存在的表")
        return
    table = st.selectbox("表 (白名单)", tables, key="ro_tbl")
    try:
        _ro_render_table(path, table)
    except Exception as e:
        st.error(f"查询失败: {type(e).__name__}: {e}")


@st.cache_data(ttl=60, show_spinner=False)
def _ro_table_exists(path, table):
    import db as _db
    conn = _db.get_ro_conn_at(path)
    try:
        return conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name=?",
            (table,)).fetchone() is not None
    finally:
        conn.close()


def _ro_render_table(path, table):
    import db as _db
    conn = _db.get_ro_conn_at(path)
    try:
        cols = [r[1] for r in conn.execute(f'PRAGMA table_info("{table}")')]
        if not cols:
            st.info("表无列信息")
            return
        # 单遍扫描: 行数 + 每列非空数 + 日期列范围 (15M 行表约数秒, 60s 缓存)
        sel = ["COUNT(*)"] + [f'COUNT("{c}")' for c in cols]
        dcol = next((c for c in ("date", "trade_date", "ann_date", "report_date")
                     if c in cols), None)
        if dcol:
            sel += [f'MIN("{dcol}")', f'MAX("{dcol}")']
        row = conn.execute(
            f'SELECT {", ".join(sel)} FROM "{table}"').fetchone()
        total = row[0] or 0
        st.metric("总行数", f"{total:,}")
        if dcol:
            st.caption(f"日期列 `{dcol}` 范围: {row[-2]} ~ {row[-1]}")
        df = pd.DataFrame({
            "列": cols,
            "非空数": [row[1 + i] for i in range(len(cols))],
        })
        df["非空率"] = (df["非空数"] / total).map(
            lambda x: f"{x:.2%}" if total else "-")
        st.dataframe(df, hide_index=True, use_container_width=True)
        # 预览: 固定 ORDER BY rowid, 仅翻页, 无过滤输入
        pages = max(1, -(-total // _RO_PAGE))
        pg = st.number_input("页码 (每页 50 行, 按 rowid 序)", 1, pages, 1,
                             key=f"ro_pg_{table}")
        off = (int(pg) - 1) * _RO_PAGE
        prev = pd.read_sql_query(
            f'SELECT * FROM "{table}" LIMIT ? OFFSET ?', conn,
            params=(_RO_PAGE, off))
        st.dataframe(prev, use_container_width=True)
    finally:
        conn.close()
