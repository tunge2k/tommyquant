#!/bin/sh
echo "== task log 全链关键行 =="
grep -E "nav 深补|goodwill|_i40_audit|任务全部完成" /volume1/docker/limit-up-hunter/data/zt_research/i41_task.log | tail -10
echo "== nav 最终进度 =="
grep -E "^9[0-9]{2}/|^98[0-9]/|nav result" /volume1/docker/limit-up-hunter/data/zt_research/i41_task.log | tail -5
echo "== audit json =="
tail -c 1500 /volume1/docker/limit-up-hunter/data/zt_research/i40_audit_i41.json
