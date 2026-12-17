#!/bin/sh
# 临时: 容器内检查 zt_ml_auto 是否在跑（无 ps 环境走 /proc）
for p in /proc/[0-9]*; do
  c=$(tr '\0' ' ' < "$p/cmdline" 2>/dev/null)
  case "$c" in
    *zt_ml_auto*) echo "RUN $c" ;;
  esac
done
echo "--- loop log tail ---"
tail -3 /app/logs/ml_auto.log 2>/dev/null || tail -3 /app/data/zt_research/ml_auto.log 2>/dev/null || echo "(常见日志位无, 看 docker logs)"
