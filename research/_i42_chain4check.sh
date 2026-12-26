#!/bin/sh
echo "== chain4 tail =="; tail -6 /volume1/docker/limit-up-hunter/data/zt_research/i41_task4.log
echo "== audit json head =="; head -c 300 /volume1/docker/limit-up-hunter/data/zt_research/i40_audit_i41.json
echo; echo "== json valid? =="; python3 -m json.tool /volume1/docker/limit-up-hunter/data/zt_research/i40_audit_i41.json > /dev/null 2>&1 && echo VALID || echo INVALID
