#!/bin/sh
# issue #42 Step 3: 任务链步骤退出码与产物校验的可复用范式。
# 背景: #41 任务链两次把 exec 失败误记 rc=0（容器重建瞬间 setns 错误 / 缺文件 Errno 2）。
# 规则:
#   1. 每步 docker exec 失败立即终止链（|| exit $? 防止 rc 被后续命令覆盖）;
#   2. JSON 产物落盘后必须校验: 首字符为 '{' 且容器内 python -m json.tool 通过
#      （NAS 宿主机是 BusyBox ash, 没有 python3, 校验必须在容器内跑）;
#   3. 校验不过 → 日志标 FAIL 并 exit 1, 不得写「任务全部完成」。
# 用法: bash _i42_audit_gate.sh <container> <host_json_path> "<audit 命令...>"
#   例: bash _i42_audit_gate.sh tommyquant /volume1/docker/limit-up-hunter/data/zt_research/i40_audit.json \
#         "python -X utf8 /app/research/_i40_audit.py --json"

C=$1; J=$2; CMD=$3
L=$(dirname "$J")/audit_gate.log
echo "[$(date '+%F %T')] audit_gate: $CMD" >> $L
docker exec "$C" sh -c "$CMD" > "$J" 2>&1 || { echo "[$(date '+%F %T')] FAIL: cmd rc=$?" >> $L; exit 1; }
head -c 1 "$J" | grep -q '{' || { echo "[$(date '+%F %T')] FAIL: 首字符非 '{'" >> $L; exit 1; }
docker cp "$J" "$C:/tmp/_gate_check.json" && \
  docker exec "$C" python -m json.tool /tmp/_gate_check.json > /dev/null || {
    echo "[$(date '+%F %T')] FAIL: json.tool 校验不过" >> $L; exit 1; }
echo "[$(date '+%F %T')] PASS: $(wc -c < "$J") bytes, json 合法" >> $L
