#!/bin/sh
set -e

echo "========================================"
echo " 托米量化 · TommyQuant 启动"
echo " 盘后补全: 交易日 ${CLOSE_HOUR:-15}:${CLOSE_MINUTE:-35} | 实时采样: 快频 ${RT_FAST_INTERVAL_SEC:-3}s (降级 ${RT_INTERVAL_SEC:-10}s)"
echo "========================================"

# 1. 后台启动每日更新 worker (崩溃自动重启)
#    worker 是一次性进程, 任何未捕获异常/底层 abort 都会让进程消失;
#    没有守护重启的话, 数据更新会永久停摆 (容器本身仍是 healthy)。
#    用子 shell 循环兜住, 5 秒后拉起。
(
  while true; do
    python update_worker.py || true
    echo "[entrypoint] update_worker 退出, 5 秒后重启"
    sleep 5
  done
) &
echo "worker 守护已启动 (pid=$!)"

# 2. 前台启动 Streamlit (主进程)
exec streamlit run streamlit_app.py \
    --server.port=8501 \
    --server.address=0.0.0.0 \
    --server.headless=true \
    --browser.gatherUsageStats=false
