#!/bin/sh
echo "== exit lines =="; grep -E "nav 续补 rc|_i40_audit.py exit|chain4 完成" /volume1/docker/limit-up-hunter/data/zt_research/i41_task4.log
echo "== validate in container =="; docker cp /volume1/docker/limit-up-hunter/data/zt_research/i40_audit_i41.json tommyquant:/tmp/a.json && docker exec tommyquant python -m json.tool /tmp/a.json > /dev/null && echo VALID
echo "== full json =="; cat /volume1/docker/limit-up-hunter/data/zt_research/i40_audit_i41.json
