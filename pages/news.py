"""页面: news (拆分自 streamlit_app.py, 块内容逐字搬运)"""
from ui import *   # noqa


def render():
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
