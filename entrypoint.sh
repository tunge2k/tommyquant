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

# 1.5 涨停研究数据补拉 (NAS 持久卷 data/zt_research/, 断点续传)
#     容器重建会杀掉 nohup 进程, 挂在 entrypoint 里保证每次启动自动拉起;
#     全部数据集补完后, run_all.sh 每次启动只做秒级检查即退出, 无害。
if [ -f /app/data/zt_research/run_all.sh ]; then
  (
    sh /app/data/zt_research/run_all.sh
  ) &
  echo "涨停补拉守护已启动"
fi

# 1.7 ML 自动研究循环 (常驻): 自动扩展标签/特征直到日均净收益达标
#     达标后写 ml_tb_target_reached.json, 守护不再拉起; 单实例锁由脚本自身保证。
#     暂停开关 (2026-12-12): 界面写 ml_tb_paused 标志文件 → 本守护不再拉起循环;
#     删除该文件即恢复 (10 秒内生效)。暂停期间不消耗 CPU/磁盘。
if [ "${ZT_ML_AUTO_DAEMON:-1}" = "1" ]; then
  (
    while true; do
      if [ -f /app/data/zt_research/ml_tb_target_reached.json ]; then
        echo "[entrypoint] ML 目标已达成, 研究循环停止"
        break
      fi
      if [ -f /app/data/zt_research/ml_tb_paused ]; then
        echo "[entrypoint] ML 研究循环已暂停 (ml_tb_paused), 等待恢复"
        sleep 30
        continue
      fi
      python -X utf8 zt_ml_auto.py || true
      echo "[entrypoint] zt_ml_auto 退出, 10 秒后重启"
      sleep 10
    done
  ) &
  echo "ML 研究循环守护已启动 (pid=$!)"
fi

# 1.8 生产模型月度滚动重训 (cron 替代): 每月 1 号自动用当前冠军重训生产模型
#     prod_export.export() 失败只打日志不中断, 旧模型保持不变
if [ "${ZT_ML_PROD_CRON:-1}" = "1" ]; then
  (
    while true; do
      day=$(date +%d)
      if [ "$day" = "01" ] && [ -f /app/data/zt_research/ml_tb_champion.json ]; then
        echo "[entrypoint] 月度重训: $(date +%Y-%m-%d) 用当前冠军重训生产模型"
        python -X utf8 prod_export.py || true
        echo "[entrypoint] 月度重训完成, 等待下月"
      fi
      # 每小时检查一次, 1 号当天只跑一次
      sleep 3600
    done
  ) &
  echo "月度重训守护已启动 (pid=$!)"
fi

# 2. 前台启动 Streamlit (主进程)
exec streamlit run streamlit_app.py \
    --server.port=8501 \
    --server.address=0.0.0.0 \
    --server.headless=true \
    --browser.gatherUsageStats=false
