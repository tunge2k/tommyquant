# ============================================================
# 涨停猎手 Pro —— Docker 镜像 (最简版)
# 去掉所有 apt-get, 仅保留 libgomp1 (lightgbm 运行依赖), 其余全用 pip + python
# ============================================================
FROM python:3.13-slim

LABEL maintainer="tommy-quant"
LABEL description="托米量化 —— A股多策略量化平台"

WORKDIR /app

# pip 清华源
ENV PIP_INDEX_URL=https://pypi.tuna.tsinghua.edu.cn/simple
ENV PIP_TRUSTED_HOST=pypi.tuna.tsinghua.edu.cn
ENV PIP_DEFAULT_TIMEOUT=180

# 直接 pip 装所有东西 (仅 apt 安装 lightgbm 运行所需的 libgomp1)
RUN apt-get update \
    && apt-get install -y --no-install-recommends libgomp1 \
    && rm -rf /var/lib/apt/lists/*
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

COPY streamlit_app.py .
COPY ui ./ui
COPY views ./views
COPY backtest_engine.py .
COPY engine ./engine
COPY etf_rebalance.py .
COPY etf_adjust.py .
COPY etf_grid.py .
COPY paper_trading.py .
COPY fast_backtest.py .
COPY price_limits.py .
COPY robust_backtest.py .
COPY data_store.py .
# data_store 拆分产物(2026-12-11): 缺任一个都会 ModuleNotFoundError
COPY db.py .
COPY etf_store.py .
COPY downloaders.py .
COPY feat_cache.py .
COPY bt_best_state.py .
COPY data_manager.py .
COPY danjuan_source.py .
COPY news_fetcher.py .
COPY update_worker.py .
COPY perf_report.py .
COPY doh_patch.py .
COPY htbr_source.py .
COPY exchange_source.py .
COPY ths_source.py .
COPY ths_finance.py .
COPY macro_source.py .
COPY rt_feed.py .
COPY custom_strategy.py .
COPY ml_limit_up.py .
COPY prod_export.py .
COPY ml_monitor.py .
COPY ml_achievement.py .
COPY research/zt_ml_tb ./research/zt_ml_tb
COPY research/env_probe.py ./research/env_probe.py
COPY research/i34_repair_turnover.py ./research/i34_repair_turnover.py
COPY research/i34_consistency.py ./research/i34_consistency.py
COPY research/i34_probe_nan.py ./research/i34_probe_nan.py
COPY research/_i40_audit.py ./research/_i40_audit.py
COPY research/_i40_backfill.py ./research/_i40_backfill.py
COPY zt_ml_auto.py .
# issue #18: 测试随镜像进容器, NAS 容器侧验收可直接 unittest discover
COPY tests ./tests
# issue #12: 事件补数脚本 (update_worker ann 分支 / 盘后步骤运行时 import)
COPY zt_backfill.py .
COPY models ./models
COPY world_map_countries.py .
COPY vectorbt_etf_backtest.py .
COPY gm_source.py .
COPY gm_proto ./gm_proto
COPY docs/vectorbt_etf_strategy.md ./docs/vectorbt_etf_strategy.md
COPY vendor ./vendor
COPY entrypoint.sh .
COPY .streamlit ./.streamlit

RUN chmod +x entrypoint.sh && mkdir -p cache data

ENV AUTO_DOWNLOAD_COUNT=0
ENV CLOSE_HOUR=15
ENV CLOSE_MINUTE=35
ENV RT_FAST_INTERVAL_SEC=3
ENV RT_INTERVAL_SEC=10
ENV PAPER_INTERVAL_SEC=15
ENV NEWS_INTERVAL_MIN=120
ENV CHECK_INTERVAL=5
ENV FUNDAMENTAL_WEEKDAY=4

EXPOSE 8501

HEALTHCHECK --interval=30s --timeout=5s --start-period=20s --retries=3 \
    CMD python -c "import urllib.request; urllib.request.urlopen('http://localhost:8501/_stcore/health').read()" || exit 1

CMD ["./entrypoint.sh"]
